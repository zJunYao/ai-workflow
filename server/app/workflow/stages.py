import asyncio
from pathlib import PurePosixPath, PureWindowsPath

from sqlalchemy import select

from ..ai.image_triage import ImageTriageSkill
from ..db.models import Asset, ProjectRule
from . import return_stages


def runner_path(root, *parts):
    kind = PureWindowsPath if '\\' in root or PureWindowsPath(root).drive else PurePosixPath
    return str(kind(root, *parts))


async def export_assets(engine, run, batch):
    project_id = batch['project_id']
    output = {}
    if batch['workflow_type'] != 'TEXT_ONLY':
        modules = [{'name': name, 'version_range': value} for name, value in batch['version_ranges_json'].items()]
        exported = await engine.runner_job(run, 'images', 'export/images', {
            'project_id': project_id, 'modules': modules, 'run_ocr': True,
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
                    'ocr_text': picture['ocr_text']})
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


async def triage_assets(engine, run, batch):
    with engine.db.read() as session:
        rules = [rule.view() for rule in session.scalars(select(ProjectRule).where(
            ProjectRule.project_id.in_([batch['project_id'], '_global']), ProjectRule.enabled.is_(True)))]
        assets = [item.view() for item in session.scalars(select(Asset).where(
            Asset.batch_id == batch['id'], Asset.human_decision == 'PENDING'))]
    skill = ImageTriageSkill(engine.llm, rules, batch['project_id'])

    async def classify(asset):
        async def load():
            return await engine.runner.preview(batch['project_id'], batch['batch_code'],
                                               asset['module_name'], asset['rel_path'], False)
        return asset['id'], await skill.classify(asset, load)

    counts = {}
    for offset in range(0, len(assets), 32):
        part = assets[offset:offset + 32]
        classified = await asyncio.gather(*(classify(asset) for asset in part))
        with engine.db.write() as session:
            for asset_id, values in classified:
                row = session.get(Asset, asset_id)
                if row and row.human_decision == 'PENDING':
                    for key, value in values.items():
                        setattr(row, key, value)
                    category = values['ai_category']
                    counts[category] = counts.get(category, 0) + 1
        engine.log(run['id'], f'初筛 {min(offset + len(part), len(assets))}/{len(assets)} 张。')
    return {'classified': sum(counts.values()), 'categories': counts}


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
