import asyncio
from pathlib import Path, PurePosixPath, PureWindowsPath

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from ..ai.contact_sheet import GRID_CAPACITY, TILE_SIZE, build_contact_sheet
from ..ai.image_triage import AUTO_REVIEWER, ImageTriageSkill, triage_values
from ..ai.text_translator import extract_untranslated_and_glossary, translate_incremental_texts, write_incremental_excel
from ..ai.translation_qa import QAError, under
from ..db.models import Asset, Project, ProjectRule, StageRun, VLMTriageCache, now
from . import return_stages


def runner_path(root, *parts):
    kind = PureWindowsPath if '\\' in root or PureWindowsPath(root).drive else PurePosixPath
    return str(kind(root, *parts))


async def export_assets(engine, run, batch):
    project_id = batch['project_id']
    output = {}
    if batch['workflow_type'] != 'TEXT_ONLY':
        checkpoint = run['output_payload']
        if 'run_ocr' in checkpoint:
            run_ocr = checkpoint['run_ocr']
        else:
            # 旧版本已受理的导出任务一律开启了 OCR。
            run_ocr = bool(checkpoint.get('runner_jobs', {}).get('images')) or not engine.llm.enabled
            # 断点续跑时保持同一 Runner 幂等键对应的请求参数不变。
            return_stages.record(engine, run, run_ocr=run_ocr)
        engine.log(run['id'], '使用 ITE 离线 OCR。' if run_ocr else 'VLM 已开启，跳过 ITE OCR。')
        modules = [{'name': name, 'version_range': value} for name, value in batch['version_ranges_json'].items()]
        exported = await engine.runner_job(run, 'images', 'export/images', {
            'project_id': project_id, 'modules': modules, 'run_ocr': run_ocr,
        })
        if exported['batch_code'] != batch['batch_code']:
            raise ValueError('Runner 返回的批次号与计划不一致。')
        items = []
        if {module['name'] for module in exported['modules']} != set(batch['version_ranges_json']):
            raise ValueError('Runner 返回的导出模块与计划不一致。')
        for module in exported['modules']:
            for picture in module['files']:
                items.append({'module_name': module['name'], 'rel_path': picture['rel_path'],
                    'source_rel_path': picture['source_rel_path'], 'src_md5': picture['md5'],
                    'src_abs_path': runner_path(exported['batch_path'], module['name'], picture['rel_path']),
                    'width': picture['width'], 'height': picture['height'], 'file_size': picture['size_bytes'],
                    'ocr_text': picture['ocr_text'] if run_ocr else ''})
        with engine.db.write() as session:
            previous = {(asset.module_name, asset.rel_path): asset for asset in session.scalars(
                select(Asset).where(Asset.batch_id == batch['id']))}
            keys = {(item['module_name'], item['rel_path']) for item in items}
            if len(keys) != len(items):
                raise ValueError('Runner 返回了重复图片。')
            if previous.keys() - keys:
                raise ValueError('重跑返回的图片清单与原批次不一致。')
            for item in items:
                asset = previous.get((item['module_name'], item['rel_path']))
                if asset is None:
                    session.add(Asset(batch_id=batch['id'], **item))
                else:
                    if asset.src_md5 != item['src_md5']:
                        raise ValueError('重跑返回的原图与原批次不一致。')
                    for key, value in item.items():
                        setattr(asset, key, value)
        output.update(batch_path=exported['batch_path'], version_path=exported['version_path'],
                      modules=[{'name': m['name'], 'excel_path': m['excel_path'], 'count': len(m['files'])}
                               for m in exported['modules']], image_count=len(items))
    if batch['workflow_type'] != 'ART_ONLY':
        output['text'] = await engine.runner_job(run, 'text', 'translate/export', {'project_id': project_id})
    return output


GRID_NO_TEXT = triage_values('NO_TEXT_DROP', .95, 'VLM 网格粗筛确认无文字')
CACHE_FIELDS = tuple(GRID_NO_TEXT)


def auto_prefill(row, reviewed_at):
    if row.ai_category == 'NO_TEXT_DROP' and row.ai_confidence >= .90 and not row.is_effect_risk:
        row.human_decision = 'DROP'
    elif row.ai_category == 'NEED_TRANSLATE' and row.ai_confidence >= .85:
        row.human_decision = 'KEEP'
        row.human_final_text, row.highlight_hint = row.ai_text, row.ai_highlight_hint
    else:
        return None
    row.reviewer, row.reviewed_at = AUTO_REVIEWER, reviewed_at
    return row.human_decision


async def run_workers(items, process, concurrency):
    remaining = iter(items)

    async def worker():
        for item in remaining:
            await process(item)

    await asyncio.gather(*(worker() for _ in range(min(concurrency, len(items)))))


async def _translate_text_batch(engine, run, batch):
    if 'text_translation' in run['output_payload']:
        return run['output_payload']
    workspace = engine.settings.qa_workspaces.get(batch['project_id'])
    if not workspace:
        raise QAError('启用 AI 自动翻译前，请先配置该项目的 qa_workspaces。')
    with engine.db.read() as session:
        project = session.get(Project, batch['project_id'])
        target_lang = project.target_lang if project else 'th-TH'
        s1 = session.scalar(
            select(StageRun)
            .where(StageRun.batch_id == batch['id'], StageRun.stage_key == 'S1', StageRun.status == 'SUCCEEDED')
            .order_by(StageRun.attempt.desc())
            .limit(1)
        )
        s1_excel = ((s1.output_payload.get('text') or {}).get('excel_path') if s1 else '') or ''

    game_json = under(workspace.branch_root, f'{workspace.unity_path}/Translated/Scripts/game.json')
    game_xlsx = under(workspace.branch_root, f'{workspace.unity_path}/Translated/Scripts/game.xlsx')
    if s1_excel:
        candidate = Path(s1_excel)
        try:
            resolved = candidate.resolve(strict=True)
            allowed_roots = (workspace.branch_root.resolve(strict=True), workspace.art_root.resolve(strict=True))
            if resolved.is_file() and any(resolved.is_relative_to(root) for root in allowed_roots):
                game_xlsx = resolved
        except OSError:
            pass

    def report(message):
        engine.log(run['id'], message)

    untranslated, glossary, source_files = await asyncio.to_thread(
        extract_untranslated_and_glossary,
        game_xlsx if game_xlsx.is_file() else None,
        game_json if game_json.is_file() else None,
    )
    override_sources = run['input_payload'].get('override_sources')
    if isinstance(override_sources, list) and override_sources:
        untranslated = list(dict.fromkeys(str(item) for item in override_sources if isinstance(item, str) and item.strip()))
        # 重翻时把待重翻词条自身从术语表中剔除，避免模型照抄上一版的冗长旧译文。
        for src in untranslated:
            glossary.pop(src, None)
        mode_label = '仅重翻偏长条目' if run['input_payload'].get('retranslate_mode') == 'verbose_only' else '整批重翻'
        report(f'重翻模式（{mode_label}）：待重翻文本 {len(untranslated)} 条，已加载项目术语库 {len(glossary)} 条（目标语言：{target_lang}）。')
    else:
        report(f'增量扫描完成：待翻译新增文本 {len(untranslated)} 条，已加载项目术语库 {len(glossary)} 条（目标语言：{target_lang}）。')

    if not untranslated:
        translation = {
            'total': 0,
            'translated': 0,
            'failed': 0,
            'retried_count': 0,
            'compressed_count': 0,
            'glossary_size': len(glossary),
            'priority_counts': {'P0': 0, 'P1': 0, 'P2': 0},
            'items': [],
            'excel_rel_path': None,
            'target_lang': target_lang,
        }
    else:
        result = await translate_incremental_texts(
            engine.llm,
            untranslated,
            target_lang,
            glossary,
            source_files=source_files,
            progress=report,
        )
        excel_rel_path = None
        if result['translated'] > 0:
            excel_rel_path = f"{batch['batch_code']}/game.xlsx"
            excel_target = under(workspace.art_root, excel_rel_path)
            written = await asyncio.to_thread(write_incremental_excel, excel_target, result['items'])
            report(f'已写入增量译文表 {excel_rel_path}（共 {written} 条通过质检的译文）。')
        translation = {**result, 'excel_rel_path': excel_rel_path, 'target_lang': target_lang}

    output = {
        'classified': 0,
        'categories': {},
        'prefilled': {'KEEP': 0, 'DROP': 0},
        'text_translation': translation,
    }
    with engine.db.write() as session:
        session.get(StageRun, run['id']).output_payload = output
    return output


async def triage_assets(engine, run, batch):
    if batch['workflow_type'] == 'TEXT_ONLY' and batch.get('auto_translate'):
        return await _translate_text_batch(engine, run, batch)
    if 'classified' in run['output_payload']:
        # S2 已写完分类与预填，重启只需补做阶段流转。
        return run['output_payload']
    llm = engine.llm
    model = llm.model if llm.enabled else ''
    with engine.db.read() as session:
        rules = [rule.view() for rule in session.scalars(select(ProjectRule).where(
            ProjectRule.project_id.in_([batch['project_id'], '_global']), ProjectRule.enabled.is_(True)))]
        assets = [item.view() for item in session.scalars(select(Asset).where(
            Asset.batch_id == batch['id'], Asset.human_decision == 'PENDING').order_by(Asset.module_name, Asset.rel_path))]
        digests = sorted({asset['src_md5'] for asset in assets if asset['src_md5'] and asset['module_name'] != 'Texture'})
        cached = {}
        if model:
            for offset in range(0, len(digests), 500):
                for row in session.scalars(select(VLMTriageCache).where(VLMTriageCache.model_name == model,
                        VLMTriageCache.src_md5.in_(digests[offset:offset + 500]))):
                    cached[row.src_md5] = {key: getattr(row, key) for key in CACHE_FIELDS}

    skill = ImageTriageSkill(llm, rules, batch['project_id'])
    results, grouped, singles = {}, [], []
    stats = dict(rule_hits=0, cache_hits=0, grids=0, grid_fallbacks=0, suspects=0, single_images=0)

    def report(message):
        engine.log(run['id'], message)

    for asset in assets:
        item_id = asset['id']
        if values := skill.path_rule(asset):
            results[item_id] = (values, False)
            stats['rule_hits'] += 1
        elif asset['module_name'] != 'Texture' and (values := cached.get(asset['src_md5'])):
            results[item_id] = (values, False)
            stats['cache_hits'] += 1
        elif (llm.enabled and asset['module_name'] != 'Texture' and asset['rel_path'].lower().endswith('.png')
                and all(size is not None and 0 < size <= TILE_SIZE for size in (asset['width'], asset['height']))):
            grouped.append(asset)
        else:
            singles.append(asset)
    report(f"路径规则命中 {stats['rule_hits']} 张，VLM 缓存命中 {stats['cache_hits']} 张；"
           f'小图网格 {len(grouped)} 张，直接单图 {len(singles)} 张。')

    concurrency = llm.max_vlm_concurrency
    preview_limit = asyncio.Semaphore(min(32, 2 * concurrency))

    async def load_image(asset):
        async with preview_limit:
            return await engine.runner.preview(batch['project_id'], batch['batch_code'], asset['module_name'],
                                               asset['rel_path'], False)

    async def classify(asset, data=None):
        async def load():
            return data if data is not None else await load_image(asset)

        values = await skill.classify_unmatched(asset, load)
        results[asset['id']] = (values, llm.enabled)
        stats['single_images'] += 1

    async def classify_grid(numbered_group):
        index, group = numbered_group
        data = await asyncio.gather(*(load_image(asset) for asset in group), return_exceptions=True)
        stats['grids'] += 1
        try:
            if any(isinstance(png, BaseException) for png in data):
                raise ValueError('网格图片读取失败。')
            sheet = await asyncio.to_thread(build_contact_sheet, data)
            result = await llm.classify_grid(sheet, len(group))
            suspects = set(result['suspect_indices'])
        except Exception:
            stats['grid_fallbacks'] += 1
            report(f'网格 {index}/{len(grids)} 不可用，{len(group)} 张全部回退单图精筛。')
            suspects = set(range(1, len(group) + 1))
        else:
            stats['suspects'] += len(suspects)
            report(f'网格 {index}/{len(grids)}：{len(group)} 张，疑似有字 {len(suspects)} 张。')
        refinements = []
        for number, (asset, png) in enumerate(zip(group, data), 1):
            if number in suspects:
                refinements.append(classify(asset, png if isinstance(png, bytes) else None))
            else:
                results[asset['id']] = (GRID_NO_TEXT, True)
        await asyncio.gather(*refinements)
        if refinements:
            report(f"网格 {index} 单图精筛完成，累计处理 {stats['single_images']} 张单图。")

    grids = [grouped[offset:offset + GRID_CAPACITY] for offset in range(0, len(grouped), GRID_CAPACITY)]
    # 控制同时在内存中的原图数量；网格与精筛共用模型并发上限。
    await run_workers(list(enumerate(grids, 1)), classify_grid, concurrency)
    refined = stats['single_images']

    async def classify_direct(asset):
        await classify(asset)
        completed = stats['single_images'] - refined
        if completed % 32 == 0 or completed == len(singles):
            report(f'直接单图 {completed}/{len(singles)} 张。')

    await run_workers(singles, classify_direct, concurrency * 2)

    counts, prefilled, cache_updates = {}, {'KEEP': 0, 'DROP': 0}, {}
    reviewed_at = now()
    with engine.db.write() as session:
        rows = session.scalars(select(Asset).where(Asset.batch_id == batch['id'], Asset.human_decision == 'PENDING'))
        for row in rows:
            if row.id not in results:
                continue
            values, live = results[row.id]
            for key, value in values.items():
                setattr(row, key, value)
            category = row.ai_category
            counts[category] = counts.get(category, 0) + 1
            if decision := auto_prefill(row, reviewed_at):
                prefilled[decision] += 1
            if live and model and row.src_md5 and category in {'NEED_TRANSLATE', 'NO_TEXT_DROP'} and row.ai_confidence >= .85:
                cache_updates[row.src_md5] = {'src_md5': row.src_md5, 'model_name': model, **values, 'updated_at': reviewed_at}
        if cache_updates:
            stmt = insert(VLMTriageCache)
            stmt = stmt.on_conflict_do_update(index_elements=['src_md5', 'model_name'],
                set_={key: stmt.excluded[key] for key in (*CACHE_FIELDS, 'updated_at')})
            session.execute(stmt, list(cache_updates.values()))
        output = {'classified': sum(counts.values()), 'categories': counts, 'prefilled': prefilled, **stats}
        session.get(StageRun, run['id']).output_payload = output
    report(f"初筛完成 {output['classified']} 张；预填保留 {prefilled['KEEP']} 张、剔除 {prefilled['DROP']} 张。")
    return output


async def package_assets(engine, run, batch):
    outputs = {}
    for module, keep in run['input_payload']['keep_by_module'].items():
        # 直到人工恢复文件前，拒绝把可能已被 M1 删除的项重新纳入包。
        outputs[module] = await engine.runner_job(run, f'package-{module}', 'filter/package', {
            'project_id': batch['project_id'], 'batch_code': batch['batch_code'], 'module_name': module,
            'keep_items': keep, 'generate_zip': True,
        })
    return {'modules': outputs}


AUTOMATED = {'S1': export_assets, 'S2': triage_assets, 'S4': package_assets,
             'S6': return_stages.qa, 'S8': return_stages.import_build, 'S10': return_stages.commit}
