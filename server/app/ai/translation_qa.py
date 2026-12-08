import asyncio
import hashlib
import io
import os
import stat
from tempfile import NamedTemporaryFile
from zipfile import BadZipFile, ZipFile

from ..schemas import relative_file
from .qa_rules import apply_mask_patches, check_excel, check_mask, issue


class QAError(Exception):
    pass


def under(root, relative):
    try:
        relative = relative_file(relative)
        current = root.resolve(strict=True)
        for part in relative.split('/'):
            current = current / part
            if current.exists() or current.is_symlink():
                info = current.lstat()
                if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                    raise ValueError('linked path')
        return current
    except (OSError, ValueError) as exc:
        raise QAError(f'无法访问受信任工作区内的相对路径：{relative}') from exc


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_return(root, relative, limit):
    path = under(root, relative)
    if not path.is_file():
        raise QAError(f'回传文件不存在：{relative}')
    with path.open('rb') as stream:
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise QAError(f'回传文件超过质检大小限制：{relative}')
    return path, content


def check_text(workspace, options, target_lang):
    issues, checksums = [], {}
    for key in ('text_excel_path', 'mask_lua_path'):
        relative = options.get(key)
        if not relative:
            continue
        try:
            if not workspace:
                raise QAError('未配置此项目的回传共享目录（qa_workspaces）。')
            _, content = read_return(workspace.art_root, relative, 24 * 1024**2 if key == 'text_excel_path' else 8 * 1024**2)
            checksums[key] = digest(content)
            if key == 'text_excel_path':
                with ZipFile(io.BytesIO(content)) as archive:
                    if sum(entry.file_size for entry in archive.infolist()) > 128 * 1024**2:
                        raise QAError('Excel 解压后超过质检大小限制。')
                issues.extend(check_excel(io.BytesIO(content), target_lang))
            else:
                issues.extend(check_mask(content.decode('utf-8-sig')))
        except QAError as exc:
            issues.append(issue('RETURN_FILE_INVALID', '回传文件不可用', str(exc)))
        except Exception:
            issues.append(issue('RETURN_FILE_INVALID', '回传文件无法解析', relative))
    return issues, checksums


def fix_mask(workspace, relative, original_digest, patches, backup):
    path, original = read_return(workspace.art_root, relative, 8 * 1024**2)
    prefix = b'\xef\xbb\xbf' if original.startswith(b'\xef\xbb\xbf') else b''
    before = original if digest(original) == original_digest else (backup.read_bytes() if backup.is_file() else b'')
    if digest(before) != original_digest:
        raise QAError('屏蔽词文件已变更，请重新质检。')
    try:
        updated = prefix + apply_mask_patches(before.decode('utf-8-sig'), patches).encode('utf-8')
    except (ValueError, UnicodeError) as exc:
        raise QAError(str(exc)) from exc
    if original == updated:
        return
    if original != before:
        raise QAError('屏蔽词文件已变更，请重新质检。')
    backup.parent.mkdir(parents=True, exist_ok=True)
    if not backup.exists():
        atomic_write(backup, original)
    if path.read_bytes() != before:
        raise QAError('屏蔽词文件在修复期间变更，未写回。')
    atomic_write(path, updated)


def atomic_write(path, data):
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = type(path)(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def original_image(workspace, batch_code, asset):
    if not workspace:
        return None
    try:
        archive = under(workspace.art_root, f"{batch_code}/{asset['module_name']}.zip")
        with ZipFile(archive) as book:
            entry = book.getinfo(f"{asset['module_name']}/{asset['rel_path'].replace(chr(92), '/')}")
            if entry.file_size < 5 * 1024**2:
                data = book.read(entry)
                if hashlib.md5(data, usedforsecurity=False).hexdigest() == asset['src_md5'].lower():
                    return data
    except (OSError, ValueError, KeyError, BadZipFile, QAError):
        pass
    return None


def returned_signatures(workspace, code, paths):
    return {f'{module}/{path}': digest(read_return(workspace.art_root, f'{code}/{module}/{path}', 5 * 1024**2)[1])
            for module, path in sorted(paths)}


class TranslationQA:
    def __init__(self, runner, llm, workspace, log):
        self.runner, self.llm, self.workspace, self.log = runner, llm, workspace, log

    async def run(self, batch, target_lang, options, assets):
        by_path = {(asset['module_name'], asset['rel_path']): asset for asset in assets}
        expected = [dict(module=module, rel_path=path, width=asset['width'], height=asset['height'], src_md5=asset['src_md5'])
                    for (module, path), asset in by_path.items()]
        project_id, code = batch['project_id'], batch['batch_code']
        validation = (await self.runner.validate_returned_images(project_id, code, options['mode'], options['svn_update_first'], expected)
                      if expected else {'valid': True, 'checked': 0, 'issues': [], 'pending_next_batch': []})
        issues, checksums = await asyncio.to_thread(check_text, self.workspace, options, target_lang)
        invalid = set()
        for row in validation['issues']:
            key = row['module'], row['rel_path']
            invalid.add(key)
            asset = by_path.get(key)
            issues.append(issue(row['code'], '回传图片未通过校验', f"{'/'.join(key)}：{row['message']}",
                                asset_id=asset['id'] if asset else None))
        if not validation['valid'] and not invalid:
            issues.append(issue('IMAGE_VALIDATION_FAILED', '回传图片未通过校验', 'Runner 未提供具体图片错误。'))
        pending = {(row['module'], row['rel_path']) for row in validation['pending_next_batch']}
        passing = sorted(set(by_path) - invalid - pending)
        try:
            image_checksums = await asyncio.to_thread(returned_signatures, self.workspace, code, passing) if self.workspace else {}
        except (QAError, OSError):
            image_checksums = {}
            issues.append(issue('RETURN_IMAGE_CHANGED', '共享目录中的回传图不可读或已变化', '请核对回传目录后重新提交质检。'))
        effects = sorted(path for (module, path) in by_path if module == 'Texture' and (module, path) not in pending)
        if effects:
            issues.append(issue('EFFECT_NEEDS_VFX_TEAM', '派发特效岗二次验收', '\n'.join(effects), 'INFO'))

        async def visual(module, path):
            asset = by_path[module, path]

            async def load():
                return await self.runner.preview(project_id, code, module, path, False)

            async def original():
                return await asyncio.to_thread(original_image, self.workspace, code, asset)

            try:
                result = await self.llm.review_return(load, target_lang, original)
            except Exception:
                self.log(f'视觉质检未完成：{module}/{path}，请人工检查。')
                return []
            kinds = {'residual_han': ('VLM_RESIDUAL_HAN', '回传图疑似残余汉字'),
                     'clipping': ('VLM_TEXT_CLIPPED', '回传图疑似文字裁切或越界'),
                     'overlap': ('VLM_TEXT_OVERLAP', '回传图疑似美术字重叠')}
            return [issue(*kinds[key], result[key], 'WARNING', asset_id=asset['id']) for key in kinds
                    if result[key].strip() and not (key == 'residual_han' and target_lang.casefold().startswith('zh'))]

        if self.llm.enabled and options['run_vlm_qa']:
            for offset in range(0, len(passing), 32):
                for found in await asyncio.gather(*(visual(*key) for key in passing[offset:offset + 32])):
                    issues.extend(found)
        return issues, {'checked': validation['checked'], 'pending_next_batch': validation['pending_next_batch'],
                        'text_checksums': checksums, 'image_checksums': image_checksums,
                        'modules': sorted({module for module, _ in by_path})}
