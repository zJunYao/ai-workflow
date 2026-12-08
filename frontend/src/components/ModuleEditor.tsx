import { Plus, Trash2 } from 'lucide-react';
import { useRef, useState } from 'react';
import { ExportModule } from '../api/client';

const packTypes = ['None', 'UIAtlas', 'UITexture'] as const;
const flags = { reverse_ignore: '反向忽略', auto_create_atlas: '自动重构图集', auto_packing: '自动打包' } as const;

export function ModuleEditor({ modules, change, json, setJson }: {
  modules: ExportModule[]; change: (value: ExportModule[]) => void;
  json: string | null; setJson: (value: string | null) => void;
}) {
  const keys = useRef(modules.map((_, index) => index));
  const nextKey = useRef(modules.length);
  const [jsonError, setJsonError] = useState('');
  function edit(index: number, fields: Partial<ExportModule>) {
    change(modules.map((module, i) => i === index ? { ...module, ...fields } : module));
  }
  function applyJson() {
    try {
      const parsed: unknown = JSON.parse(json ?? '');
      if (!Array.isArray(parsed) || parsed.length > 30 || !parsed.every((item) => item && typeof item.name === 'string' &&
        typeof item.relative_path === 'string' && (item.branch_relative_path == null || typeof item.branch_relative_path === 'string') &&
        (item.ignore_folders == null || Array.isArray(item.ignore_folders) && item.ignore_folders.every((folder: unknown) => typeof folder === 'string')) &&
        (item.packing_type == null || packTypes.includes(item.packing_type)) &&
        Object.keys(flags).every((flag) => item[flag] === undefined || typeof item[flag] === 'boolean'))) {
        throw new Error();
      }
      keys.current = parsed.map(() => nextKey.current++);
      change(parsed);
      setJson(null);
      setJsonError('');
    } catch { setJsonError('请检查 JSON 格式及模块字段。须为不超过 30 项的模块数组。'); }
  }
  return <div className="form-stack module-editor">
    <div className="actions"><button type="button" className="button" disabled={json !== null || modules.length >= 30} onClick={() => {
      keys.current.push(nextKey.current++);
      change([...modules, { name: '', relative_path: '', packing_type: 'None' }]);
    }}><Plus size={15} />添加模块</button>
    <button type="button" className="button" aria-expanded={json !== null} onClick={() => {
      setJsonError(''); setJson(json === null ? JSON.stringify(modules, null, 2) : null);
    }}>{json === null ? '高级 JSON 模式' : '放弃 JSON 草稿'}</button></div>
    {json !== null ? <><label>导出模块 JSON 草稿<textarea className="mono" rows={10} spellCheck={false} value={json} onChange={(event) => setJson(event.target.value)} /></label>
      {jsonError && <p className="notice error" role="alert">{jsonError}</p>}
      <button className="button" type="button" onClick={applyJson}>应用到可视化编辑器</button></> :
      modules.length === 0 ? <p className="muted">暂无导出模块。</p> : <div className="table-scroll"><table>
        <thead><tr><th scope="col">模块名</th><th scope="col">主干 / 分支相对路径</th><th scope="col">忽略目录</th><th scope="col">处理和打包</th><th scope="col">操作</th></tr></thead>
        <tbody>{modules.map((module, index) => <tr key={keys.current[index]}>
          <td><input aria-label={`模块 ${index + 1} 名称`} required pattern="[A-Za-z0-9][A-Za-z0-9_\-]{0,63}" value={module.name} onChange={(event) => edit(index, { name: event.target.value })} /></td>
          <td><div className="form-stack"><input aria-label={`模块 ${index + 1} 主干相对路径`} required value={module.relative_path} onChange={(event) => edit(index, { relative_path: event.target.value })} />
            <input aria-label={`模块 ${index + 1} 分支相对路径`} placeholder="留空沿用主干" value={module.branch_relative_path ?? ''} onChange={(event) => edit(index, { branch_relative_path: event.target.value || null })} /></div></td>
          <td><input aria-label={`模块 ${index + 1} 忽略目录`} placeholder="逗号分隔" defaultValue={module.ignore_folders?.join(', ')} onChange={(event) => edit(index, { ignore_folders: event.target.value.split(/[,，]/).map((item) => item.trim()).filter(Boolean) })} /></td>
          <td><div className="form-stack">{Object.entries(flags).map(([key, name]) => <label key={key} className="check-label"><input type="checkbox" checked={!!module[key as keyof typeof flags]} onChange={(event) => edit(index, { [key]: event.target.checked })} />{name}</label>)}
            <select aria-label={`模块 ${index + 1} 打包类型`} value={module.packing_type ?? 'None'} onChange={(event) => edit(index, { packing_type: event.target.value as ExportModule['packing_type'] })}>
              {packTypes.map((value) => <option key={value} value={value}>{value === 'None' ? '不打包' : value}</option>)}
            </select></div></td>
          <td><button type="button" className="icon-button" aria-label={`删除模块 ${module.name || index + 1}`} onClick={() => {
            keys.current.splice(index, 1); change(modules.filter((_, i) => i !== index));
          }}><Trash2 size={16} /></button></td>
        </tr>)}</tbody>
      </table></div>}
  </div>;
}
