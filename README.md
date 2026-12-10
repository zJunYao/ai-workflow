# UET 工作流平台

UET 面向使用 SVN 和 Unity 的游戏本地化团队，把版本合并、图片外发翻译和文本回导放在同一工作台。操作员在浏览器里选择修订范围、审图、质检和审批；Windows 构建机上的 Runner 负责操作工作副本和调用工具。启动工作台并不需要接入大模型，也不意味着构建机已经具备执行真实任务的条件。

## 工作台能做什么

| 入口 | 用途 |
| --- | --- |
| 版本合并 `/workflows/merge` | 按修订和目录规划合并，预演后检查冲突，再核对实际改动。渠道台账记录合并进度。 |
| 美术批次 `/workflows/art` | 按模块增量导出图片，经 OCR、可选的视觉模型和人工筛选生成外发包，跟踪回传、质检、回导、构建及最终提交。 |
| 文本翻译 `/workflows/text` | 导出文本、接收翻译表、校验后合入分支文本数据；纯文本回导不依赖图片打包。 |
| 项目规则 `/settings`、系统设置 `/system-settings` | 分别维护筛选规则，以及项目工作区、工具链、模型和通知。首页和 AI 副驾驶支持提交检索、计划草案、失败分析、图集诊断和周报。计划或规则草稿需人工确认才会启动或保存。 |

## 仓库结构

- [frontend/src](frontend/src)：React、TypeScript 和 Vite 工作台，浏览器通过 `/api` 访问 Web 服务。
- [server/app](server/app)：FastAPI 服务、工作流、质量检查、AI 和通知；SQLite 保存项目、批次与审批状态。Web 服务也负责提供构建好的前端。
- [runner/app](runner/app)：独立 FastAPI 执行服务，封装 SVN 命令行、图片文字提取工具（ITE）及 Unity 无头构建，管理目录锁、后台任务和日志。
- [configs](configs)：Server 与 Runner 的 YAML 模板；[start_local.py](start_local.py) 是同机启动入口。

## 本机快速开始（Windows PowerShell）

准备 Python（建议 3.12）、Node.js（建议 22 LTS）和 npm。从仓库根目录执行；两个 Python 服务共用同一个虚拟环境，无需激活：

```powershell
py -3.12 -m venv .venv
$python = '.\.venv\Scripts\python.exe'
& $python -m pip install -r server/requirements.txt -r runner/requirements.txt
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build

if (!(Test-Path configs/server.yaml)) { Copy-Item configs/server.example.yaml configs/server.yaml }
if (!(Test-Path configs/runner.yaml)) { Copy-Item configs/runner.example.yaml configs/runner.yaml }
```

**首次启动前先修改两份本地配置。** 模板只用于说明结构，不代表可访问的项目。若只想先看空工作台，可将 Server 的 `projects` 设为 `[]`、`qa_workspaces` 设为 `{}`，Runner 的 `projects` 设为 `{}`，保留模板中的 `runner` 配置，并将工具路径改为本机路径或可执行文件名。需要跑业务时，再按下一节配置隔离的验收项目。

```powershell
& $python start_local.py
```

在浏览器打开 [本机工作台](http://127.0.0.1:8000/)。[Web 健康检查](http://127.0.0.1:8000/api/health) 应返回 `{"status":"ok"}`；[Runner 健康检查](http://127.0.0.1:8081/health) 可查看工具能否定位，但不能验证 SVN 权限、Unity 授权或共享目录访问。两个服务的接口文档分别在各自端口的 `/docs`。

本机入口只监听回环地址：Runner 的 `host`、`port` 必须是 `127.0.0.1`、`8081`，Server 的 `runner.base_url` 必须是 `http://127.0.0.1:8081`。未注入 `RUNNER_TOKEN` 时，入口会为本次运行生成两端共用的临时令牌。若提示前端不存在，请先构建 `frontend/dist`；若端口占用，请先确认旧服务没有在途任务，再自行停止。用 `Ctrl+C` 关闭本次运行的两个服务。

## 配置真实项目

| 本地配置 | 必须核对的内容 |
| --- | --- |
| Server：`configs/server.yaml` | `runner.base_url` 指向执行端。`projects` 用于初始化数据库；已有数据库请在系统设置中管理项目。`qa_workspaces` 按项目 ID 配置回传根 `art_root`、分支根 `branch_root`、Unity 相对路径及模块映射；若翻译涉及嵌套工作副本，也要配置 `status_paths`。 |
| Runner：`configs/runner.yaml` | 在 `runner.defaults` 配置 `svn_exe`、`ite_exe`、`unity_exe`。在 `projects` 配置对应项目 ID、主干和分支的绝对白名单根、`art_export_root` 和导出模块。确认 Web 质检和 Runner 看到的是同一批回传文件。 |

构建账号须有 SVN 认证、共享目录读写权限和 Unity 授权；共享目录优先使用 UNC 路径，不要依赖交互式登录的映射盘。执行无头任务时，Runner 会将[平台入口模板](runner/unity_bridge/UETHeadlessEntry.cs)临时注入目标工程，Unity 退出后清理；已有入口脚本会直接复用。目标工程须有 `Assets` 和入口依赖的编辑器工具；文本翻译还要求 `TranslateTool` 支持批处理并在批处理模式下跳过弹窗。默认构建目标为 `Win64`，其他目标需要相应的 Unity 支持模块。真实联调请使用独立工作副本，并核对项目侧编辑器脚本是否会自行提交 SVN。

视觉模型默认关闭，图片可走 OCR 初筛，无法判断的留给人工。启用时设置 `llm.vlm_enabled`、受信任的 OpenAI 兼容 `llm.base_url` 和 `llm.vlm_model`；通过 `VLM_API_KEY` 注入密钥。文本模型留空可复用视觉模型；不使用副驾驶可设 `llm.copilot_enabled: false`。可用 `TRIAGE_WEBHOOK_URL` 配置企微、钉钉或飞书群通知。检查模型和通知的接收方，再允许发送项目内容。

启用 VLM 后，增量导出跳过 ITE。初筛优先匹配路径规则，其次按原图 MD5 和模型名复用历史结果。其余小图按每组最多 16 张拼网格，疑似有字或网格识别失败的图片再走单图精筛；`Texture` 仍走单图并标记为特效待跟进。网格和单图共用 `llm.max_vlm_concurrency`。

## 从图片批次到提交

1. **计划与导出（S0–S3）**：选择项目、模块及 SVN 修订区间，或先生成可编辑计划。初筛会预填高置信度的保留和剔除决定，策划仍可修改。图片翻译计划卡默认勾选「高置信度自动剔除并直接打包外发」；勾选后直接保留待确认项并启动打包，取消勾选则等待策划确认。纯图片批次没有待翻译图片时直接结束。
2. **打包与回传（S4–S5）**：审批后生成外发包。**打包会删除导出批次中未保留的图片**；事后可以修订保留图的文案再打包，不能用页面恢复已删除的图片。按严格或分批模式接收回传文件。
3. **质检与回导（S6–S8）**：检查缺图、大小、尺寸及文本问题。审核人可退回、修复后复检或豁免警告。词表修复作用于回传文件，不会直接替换分支 Lua。确认后才回导到工作副本并按需调用 Unity；保留返回的 `backup_id`。
4. **提交与交付（S9–S10）**：对照回导前的 SVN 状态，仅提交已核实的文件；未纳管文件须先加入版本控制。失败或断线先续接原任务，回滚前核对后续人工改动，避免覆盖。完成后可复制 Markdown 交付报告。

图集诊断只读配置的 `UISprite` 工作副本，输入一级图集目录名即可。面积占比不计打包间距，仅用于预判，不能替代实际 Unity 构建。

## 分开运行与开发

完成本机快速开始中的依赖安装和配置后，推荐使用通用一键启动入口（同时启动 Web `8000` 和 Runner `8081`，工作台地址 `http://127.0.0.1:8000/`）：

- **双击启动**：直接双击仓库根目录的 `start_platform.bat`。
- **PowerShell 启动**：在仓库根目录运行 `.\start_platform.ps1`（修改前端后可加 `-Build` 先重新构建前端，或运行 `npm.cmd run dev`）。
- 如本机终端无法读取 TortoiseSVN 凭据缓存，可复制 `.env.example` 为 `.env.local` 填入 `SVN_USERNAME` / `SVN_PASSWORD`（启动脚本会自动加载）。用 `Ctrl+C` 关闭两个服务。

分别启动时，请通过部署环境为两个进程注入**同一个强随机 `RUNNER_TOKEN`**，不要使用模板占位值。可用 `SERVER_CONFIG`、`RUNNER_CONFIG` 指定配置文件。在两个 PowerShell 窗口分别从仓库根目录执行：

```powershell
# 窗口一：构建机 Runner
.\.venv\Scripts\python.exe -m runner.app.main
```

```powershell
# 窗口二：Web 服务
.\.venv\Scripts\python.exe -m uvicorn server.app.main:app --host 127.0.0.1 --port 8000
```

前端开发可另开窗口运行 `npm.cmd --prefix frontend run dev`，打开 Vite 打印的地址；`/api` 会代理到本机 8000 端口。正式运行仍使用构建产物。每个 SQLite 数据库只运行一个 Web 进程，每台构建机运行一个 Runner；目录锁保护共享工作副本，`max_unity_concurrency` 默认是 `1`。

## 验证与排障

```powershell
# 从仓库根目录执行；使用快速开始中创建的虚拟环境
$python = '.\.venv\Scripts\python.exe'
& $python -m pip install -r server/requirements-dev.txt -r runner/requirements-dev.txt
& $python -m pytest server/tests -q
& $python -m pytest runner/tests -q
# Runner 运行后做只读 HTTP 自检
& $python -m runner.smoke --url http://127.0.0.1:8081
```

- Web 测试包含模拟 Runner 和模型的工作流用例；部分 Runner 测试使用临时 SVN 仓库。上述测试不代替真实工具链验收。冒烟脚本的 `--version`、`--build-batch` 会执行写操作，仅对隔离项目使用。
- Runner 的耗时接口返回 `202` 和 `job_id`。用 `X-Runner-Token` 请求 `/api/v1/jobs/{job_id}` 查状态，或在其 `/logs` 子路径订阅 SSE。断线可传 `Last-Event-ID`，收到 `done` 后再查最终状态。支持幂等键的操作可用 `Idempotency-Key` 避免重复发起。
- 配置保存后热加载；Runner 有排队任务、运行任务或目录锁时可能返回 `409 RUNNER_BUSY`，等其空闲再同步。Unity 报 `UNITY_PROJECT_IN_USE` 时先检查编辑器占用，不要强制清锁。

## 部署与仓库隐私

审核人字段是操作记录，不是身份认证。不要将 Web、Runner 或接口文档直接暴露到公网；多人访问应置于有身份认证、访问控制和 HTTPS 的反向代理后。`UET_SETTINGS_HOSTS` 为空格分隔的设置接口主机白名单，不能代替管理员认证。

仅提交经脱敏的模板。实际 YAML、同目录自动生成的 `.yaml.bak`、SQLite 数据、任务日志、导出包及工作副本均应留在受控环境；备份也可能含有完整凭据。限制配置和数据目录的访问权限，提交前逐项检查暂存内容，不要仅依赖 `.gitignore`。分享排障信息时移除真实地址、本机路径、项目标识、令牌和业务素材。
