# AI 本地化工作流平台 — 四期（Phase 4）分阶段完善与健全研发设计文档

> **文档定位**：面向研发工程师与协作 AI 的**可直接落地开发**的分阶段详细设计说明书。涵盖 **3 个交付阶段（Phase 4-M1 / M2 / M3）共 10 个子任务**，每项均明确数据模型、接口契约、逐文件实现细节、安全边界与自动化验收用例。
>
> **前置基线**：已完成主干→分支全自动合并（含 `P0–P3` 复核、AI 融合与台账兜底）、美术图片快速 VLM 网格初筛打包、文本增量 AI 自动翻译（`game.json` 术语库 + 两步思考精简 + 超长二次压缩 + `TRANSLATE_APPLY` 运行时零污染保护 + UTF-8 分目录提交）。
>
> **全局工程约束**：
> - 测试与运行统一使用外置 Python 虚拟环境：`C:\Users\John\.venvs\uet-server\Scripts\python.exe` 与 `C:\Users\John\.venvs\uet-runner\Scripts\python.exe`；
> - 严禁向海外分支原工程提交平台辅助脚本（保持 `UETHeadlessEntry.cs` 与 `TranslateTool.cs` 运行时注入/自动还原机制）；
> - 所有新增 API 字段必须提供向后兼容默认值，确保既有 `165+` Server 单测与 `20+` Runner 单测全绿。

---

## 总览：三阶段演进路线图

```mermaid
flowchart LR
    subgraph M1["Phase 4-M1（P0 · 稳定性与自愈闭环）"]
        T1["M1-1 S2 多轮重翻文件隔离"]
        T2["M1-2 Temp/UnityLockfile 僵尸锁自愈"]
        T3["M1-3 TRANSLATE_APPLY 新增 ? 译文自动纳管"]
        T4["M1-4 任务一键中止与工作区自动清理"]
    end

    subgraph M2["Phase 4-M2（P1 · 策划审校与可观测闭环）"]
        T5["M2-1 文本审查表在线单条改译文 + 避坑规则库"]
        T6["M2-2 S10 已交付文本/图片一键逆向回滚"]
        T7["M2-3 Unity 长任务结构化进度条与空闲监测"]
    end

    subgraph M3["Phase 4-M3（P2 · 统一发布单与团队化运维）"]
        T8["M3-1 统一版本发布单（合并 + 图片 + 文本一单贯通）"]
        T9["M3-2 一键环境体检与配置自检面板"]
        T10["M3-3 AI 质效度量看板与周报增强"]
    end

    M1 --> M2 --> M3
```

| 阶段 | 核心目标 | 建议工期 / 顺序 | 验收门槛 |
| :--- | :--- | :--- | :--- |
| **Phase 4-M1** | 彻底消除日常运行中的人工杀进程、删锁文件、补 `svn add` 与重翻覆写冲突 | 第 1 优先（4 项独立可并行，建议按 `M1-1 → M1-2 → M1-3 → M1-4` 落地） | Server/Runner 新增单测全通 + 前端 `npm run build` + `f8th` 真仓模拟验证 |
| **Phase 4-M2** | 让策划/研发在网页内闭环完成「改译文 → 重导 → 交付 → 误发回滚」 | 第 2 优先（依赖 M1-1 与 M1-3） | 端到端单测覆盖在线编辑、规则注入、多修订逆序回滚与 SSE 进度解析 |
| **Phase 4-M3** | 打通单页发布总览并具备跨项目复制推广与效果度量能力 | 第 3 优先（依赖 M2） | 新接项目体检全绿 + 发布单聚合查询性能 < 200ms |

---

# 第一阶段：Phase 4-M1（P0 · 稳定性与自愈闭环）

本阶段解决生产联调中出现频率最高、最影响无人值守体验的 **4 个稳定性缺口**。

---

## M1-1：每轮 S2 AI 翻译独立版本路径，消除重翻覆写导致的校验和冲突

### 1. 问题与背景
- 现有 `server/app/workflow/stages.py` 中 `_translate_text_batch()` 固定把译文写入 `workspace.art_root / f"{batch['batch_code']}/game.xlsx"`。
- 当用户在批次上执行多次 S2（例如第 1 轮翻 98 条 → 第 2 轮仅重翻 20 条偏长 → 第 3 轮仅重翻 1 条）并回滚 S8 回到旧 S7 时，新生成的 `game.xlsx` 已覆盖旧文件，导致 S8 基线检查报 `回传文本在质检后有变化，请重新质检`。

### 2. 设计方案
- **目录隔离规则**：
  - 将每轮 S2 产出的增量译文表路径改为：`{batch_code}/ai_a{run['attempt']}/game.xlsx`（保留文件名必须为 `game.xlsx`，完全兼容 `schemas.ReturnReady.check_filename` 校验）。
  - 保留最新一轮路径写入 `S2.output_payload['text_translation']['excel_rel_path']` 及 `S5.output_payload['ai_excel_rel_path']`。
- **历史数据兼容**：
  - 既有批次已记录在数据库中的 `{batch_code}/game.xlsx` 继续可读可回导，不受影响。

### 3. 逐文件改动清单
| 文件 | 改动点 |
| :--- | :--- |
| `server/app/workflow/stages.py` | `_translate_text_batch()` 中将 `excel_rel_path = f"{batch['batch_code']}/game.xlsx"` 改为 `f"{batch['batch_code']}/ai_a{run['attempt']}/game.xlsx"`；`write_incremental_excel` 已有 `output_path.parent.mkdir(parents=True, exist_ok=True)`，会自动建子目录。 |
| `server/tests/test_text_translation.py` | 更新端到端断言为 `ai_a1/game.xlsx`，并新增用例 `test_retranslate_isolates_excel_per_attempt`：验证 `attempt=1` 写 `ai_a1/game.xlsx`、`attempt=2` 写 `ai_a2/game.xlsx`，两个文件互不覆盖且各自 sha256 独立保存。 |

### 4. 验收标准
- 同一批次连续执行 2 次 S2 后，`art_root/{batch_code}/ai_a1/game.xlsx` 与 `ai_a2/game.xlsx` 同时存在且内容互不干扰。
- 回退至 `S6 #1` 对应的 `S7` 仍可通过 sha256 校验。

---

## M1-2：`Temp/UnityLockfile` 僵尸锁自动识别与安全清理

### 1. 问题与背景
- 现有 `runner/app/adapters/unity_batch.py` 的 `check_lock(project)` 仅判断 `inside(project, 'Temp/UnityLockfile').exists()`。
- 当无头 Unity 因脚本编译失败、超时或被中止非正常退出时，会遗留 0 字节 `Temp/UnityLockfile`，导致后续所有任务立即报错 `UNITY_PROJECT_IN_USE`。
- **关键安全红线**：如果用户本机确实用 Unity 编辑器打开了该工程（或者 Runner 正在跑另一个 Unity 任务），**绝对不能误删锁文件**！

### 2. 设计方案（双保险判定）
在 `runner/app/adapters/unity_batch.py` 新增辅助函数 `inspect_unity_lock(project: Path) -> Literal['free', 'active', 'stale']`：

1. **锁文件不存在** → 返回 `'free'`。
2. **第一道锁：进程归属探测（最可靠）**
   - 在 Windows 上通过 `Win32` API 或 PowerShell / `wmic` / `ctypes`（推荐直接用轻量 `psutil` 或 `subprocess` 调用 `powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='Unity.exe'\" | Select-Object -ExpandProperty CommandLine"`，超时 3s）：
     - 收集所有正在运行的 `Unity.exe` 命令行；
     - 若任意 `Unity.exe` 命令行包含该工程路径（不区分大小写、统一 `/` 与 `\` 规范化后比对 `project.resolve()`），直接判定为 **`'active'`**（拒绝清理，抛出 `UNITY_PROJECT_IN_USE`）！
     - 若存在**无 `-projectPath` 参数**的交互式 `Unity.exe` 且锁文件无法被独占重命名/打开，同样保守判定为 **`'active'`**！
3. **第二道锁：OS 独占文件句柄探测（Windows 内核级防误删）**
   - Unity 运行期间在 Windows 上以 `FILE_SHARE_READ` / 独占方式打开 `Temp/UnityLockfile`，无法删除或以独占写模式打开。
   - 尝试通过 Windows `CreateFileW(lock_path, GENERIC_READ | GENERIC_WRITE, 0, None, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None)`（`dwShareMode = 0` 表示要求独占访问）：
     - 若返回 `INVALID_HANDLE_VALUE` 且 `GetLastError() == ERROR_SHARING_VIOLATION (32)` → 说明内核有进程正打开此文件 → 判定为 **`'active'`**！
     - 若成功拿到独占句柄（立即关闭句柄）**且**第 1 步确认无匹配该工程的 `Unity.exe` → 判定为 **`'stale'`（僵尸锁）**！
   - **测试环境与非 Windows 降级策略**：
     - 为了不破坏现有单测（`test_unity_preflight_error_codes` 通过 `lock.touch()` 模拟锁文件），新增开关参数 `auto_clean_stale: bool = True`（或仅当 `lock` 满足「非正在占用 + 可选配置项 `runner.defaults.auto_clean_stale_unity_lock: true`」时自动清理；单测中通过 monkeypatch 模拟 `CreateFileW` 共享冲突 vs 可独占来分别测试 `active` 与 `stale` 两条路径！）。
     - 注意：`GET /health` 只读接口**严禁**执行删除，仅通过只读 `is_lock_active()` 展示 `unity_project_in_use`；真正自动清理只在 `preflight()` 执行任务前触发，并向 `ctx.log` 记录 `[UNITY] 检测到无进程占用的残留 UnityLockfile，已自动清理。`。

### 3. 逐文件改动清单
| 文件 | 改动点 |
| :--- | :--- |
| `runner/app/adapters/unity_batch.py` | 新增 `_unity_processes_using(project)`、`_can_acquire_exclusive_lock(lock_path)`、`inspect_unity_lock(project)`；更新 `check_lock(project, log=None)`：`'active'` 抛 `UNITY_PROJECT_IN_USE`，`'stale'` 删除锁文件并写日志。 |
| `runner/app/main.py` | `/health` 中 `unity_project_in_use` 调用只读判断 `unity_batch.inspect_unity_lock(item.unity_project) == 'active'`，不再被僵尸锁误报为使用中。 |
| `runner/tests/test_runner.py` | 保留 `test_unity_preflight_error_codes`（monkeypatch `inspect_unity_lock -> 'active'` 验证仍报 `UNITY_PROJECT_IN_USE`），新增 `test_stale_unity_lockfile_auto_cleaned` 与 `test_active_unity_lockfile_still_blocks`。 |

### 4. 边界异常与验收标准
- 真实打开 `I:\f8th` 的 Unity 编辑器时，`check_lock` 必拦截且不触碰锁文件；
- 强杀无头 `Unity.exe` 留下 0 字节 `Temp/UnityLockfile` 后，下一次任务自动清理该文件并正常启动 Unity；
- 当本机另开其他工程（如 `D:\f8tw`）的 Unity 编辑器时，不影响清理 `I:\f8th` 的僵尸锁。

---

## M1-3：`TRANSLATE_APPLY` 新生成的未纳管文件（`?`）自动 `svn add` 纳管提交

### 1. 问题与背景
- 当主干合并了新功能模块（例如新增 `.lua` / 道具 `.xml` / 后台 `.php`），Unity 执行 `TRANSLATE_APPLY` 会在翻译输出目录生成全新的译文文件，SVN 状态为 `?`（`unversioned`）。
- 目前 `return_stages.py` 的 `commit_ready()` 仅允许 `status in {'A', 'M', 'R'}`，导致 S8/S10 全自动提交会**遗漏**这些新生成的译文文件。

### 2. 设计方案
- **精准范围与白名单（严防把垃圾临时文件提交进 SVN）**：
  - 在 `runner/app/workflows.py` 定义允许自动纳管的译文文件扩展名白名单：
    ```python
    TRANSLATE_OUTPUT_EXTENSIONS = frozenset({
        '.lua', '.xml', '.json', '.php', '.prefab', '.asset', '.txt', '.bytes', '.csv',
    })
    ```
  - 在 `translate_apply()` 中：
    1. 启动 Unity 前已有基线快照 `post_update = status_map(svn, root, scopes)`；
    2. 明确区分 `translate_output_dirs`（仅含本次勾选的 `request.translate_types` 对应的 `pattern['Output']` 目录，**不包含 `project.scripts`**，避免误纳管 `TranslateTool` 临时文件或备份）；
    3. Unity `TRANSLATE_APPLY` 成功后，重新扫描 `after = status_map(svn, root, scopes)`；
    4. 找出满足以下 **5 个条件全部成立** 的新文件：
       - `rel not in post_update`（本次 `TRANSLATE_APPLY` 新产生，排除原本就存在的本地杂项文件）；
       - `entry.item == 'unversioned'`（SVN `?`）；
       - `full = inside(root, rel)` 存在且为普通文件（非符号链接、非目录）；
       - `full` 位于 `translate_output_dirs` 之一内部；
       - `full.suffix.lower() in TRANSLATE_OUTPUT_EXTENSIONS`。
    5. 调用 `svn.add(full, parents=True)`（在 `runner/app/adapters/svn_cli.py` 为 `add()` 增加 `parents: bool = False`，支持 `--parents` 自动纳管新子目录，并同步处理新增目录本身的状态）。
    6. 在 `translate_apply()` 返回结果中新增 `'added_files': sorted(added_rels)`，并在日志打印 `[SVN] 已自动纳管新生成的译文文件 N 项`。
- **回滚联动（安全闭环）**：
  - `server/app/workflow/return_stages.py` 在 `import_build()` 中保存 `added_text_files = apply_result.get('added_files', [])` 到 S8 `output_payload`。
  - `qa.py` 的 `rollback_plan()` 将 `added_text_files` 透传到回滚计划；`return_stages.py` 的 `revert()` 若检测到 `added_text_files`，先调用 Runner `import/revert` 对这些文件执行 `svn revert` 并删除新建的本地文件（或让 Runner `revert_import` 支持回退 `A` 状态文件时删除原新建文件），确保回滚后工作区 100% 恢复到 `baseline`！
- **多目录提交联动**：
  - 因为这些新文件在 S8 结束前已被 `svn add` 变为 `A` 状态，`return_stages.py` 的 `commit_ready()` 自动放行，S9/S10 会把它们纳入对应目录的分组提交中；若 `svn add --parents` 同时新增了尚未提交的父目录（状态为 `A` 且为目录），`SvnCli.commit()` 需支持在提交 `A` 文件时连同其 `A` 父目录一起提交（或按 `dir` 节点以 `--depth empty` 放进 `commit_targets` 的 `kinds`，复用 `merge_commit` 已验证成熟的逻辑！）。

> [!WARNING]
> **新增子目录的 SVN 提交陷阱**：如果 `TRANSLATE_APPLY` 在一个**全新的子目录**里生成了新 `.lua` 文件，`svn add --parents` 会把父目录也标为 `A`。若直接用 `svn commit --depth empty` 只传文件路径而不传 `A` 父目录，SVN 会报 `E200009: ... is not known to exist in the repository and is not part of the commit`！
> **解法**：在 `SvnCli.commit()` 中检查待提交文件的所有祖先目录（截止到工作副本根），若某祖先目录的 SVN 状态为 `A`，自动以 `'dir'` 身份加入 `commit_targets` 的 `kinds`（`--depth empty` 提交目录本身 + 指定文件），彻底杜绝 `E200009`！

### 3. 逐文件改动清单
| 文件 | 改动点 |
| :--- | :--- |
| `runner/app/adapters/svn_cli.py` | `add(path, *, parents=False)` 支持 `--parents`；`commit()` 自动收集待提交 `A` 文件的 `A` 状态祖先目录一并传入 `commit_targets`。 |
| `runner/app/workflows.py` | `translate_apply()` 在 Unity 成功后过滤新增 `?` 译文文件并自动 `svn.add(..., parents=True)`，返回 `added_files`；`revert_import()` 回退 `target_paths` 时，若原状态为 `added` 则在 `svn.revert` 后删除本地新文件。 |
| `server/app/workflow/return_stages.py` | `import_build()` 记录 `added_text_files`；`revert()` 支持清理 `added_text_files`。 |
| `server/app/api/qa.py` | `rollback_plan()` 透传 `added_text_files`。 |
| `runner/tests/test_runner.py` | 新增真实/模拟测试：验证新生成的 `.lua` 自动 `svn add`，非白名单 `.tmp` 及原本已存在的 `?` 文件**不被** `svn add`，且新增子目录下的 `A` 文件可一次提交成功。 |

---

## M1-4：页面一键「中止当前运行任务」并自动清理/恢复工作区（Cancel API）

### 1. 问题与背景
- 现有 Runner `JobManager` 没有任何取消接口，Server `WorkflowEngine` 也没有任务中止接口。
- 遇到误触发或 Unity 跑 10 分钟想临时改操作时，用户只能人工杀进程、删锁文件、手工 `svn revert`、手工改数据库状态。

### 2. 完整架构与取消时序

```mermaid
sequenceDiagram
    participant UI as 前端 PipelineDetailPage
    participant Srv as Server API + WorkflowEngine
    participant Run as Runner JobManager
    participant Proc as 外部进程 (Unity / SVN)

    UI->>Srv: POST /api/batches/{id}/cancel (含 revert_partial=true)
    Srv->>Srv: 1. 校验批次状态 == RUNNING，标记 batch 正在取消
    Srv->>Run: 2. POST /api/v1/jobs/{job_id}/cancel（若当前阶段持有活跃 Runner job）
    Run->>Proc: 3. 置位 ctx.cancel_event → run_process 轮询检出 → stop_tree(PID) 杀进程树
    Proc-->>Run: 4. 进程退出，finally 自动清理 UETHeadlessEntry.cs & 还原 TranslateTool.cs & 清僵尸锁
    Run-->>Srv: 5. Job 状态置为 CANCELLED/FAILED (code=JOB_CANCELLED)，返回部分结果
    Srv->>Srv: 6. cancel asyncio.Task(drive)，按阶段安全回退/重置批次状态
    Srv-->>UI: 7. 返回取消结果与最新阶段状态，刷新页面
```

### 3. 核心实现细节

#### (A) Runner 取消机制（`external_exe.py` + `job_manager.py` + `main.py`）
1. **`JobContext` 增加取消信号**（`runner/app/job_manager.py`）：
   - 新增 `self.cancel_event = threading.Event()` 与 `def cancel(self) -> None: self.cancel_event.set()`。
   - `JobManager` 新增 `cancel(job_id: str) -> JobView`：
     - 查找 `self.active.get(job_id)`；若不在活跃表中但 `get(job_id)` 已在终态，幂等返回当前 `JobView`；
     - 调 `context.cancel()` 并记日志 `收到取消请求，正在安全中止任务并清理现场…`；
     - 返回当前状态（或等待最多 5s 至进程树退出）。
2. **`run_process` 响应 `cancel_event`**（`runner/app/adapters/external_exe.py`）：
   - `run_process(...)` 新增可选参数 `cancel_event: threading.Event | None = None`；
   - 在主循环每 `0.2s` 检查一次 `if cancel_event is not None and cancel_event.is_set(): raise RunnerError('JOB_CANCELLED', '任务已被用户手动中止。', 499)`；
   - 异常触发后立即进入现有 `except BaseException: stop_tree(process)`（Windows 用 `taskkill /PID ... /T /F` 杀整棵子进程树，绝不波及用户另开的 GUI Unity 编辑器！）→ 继而触发外层 `with injected_headless_entry(...), guarded_translate_tool(...):` 的 `finally` 块自动还原 `TranslateTool.cs` 与删除 `UETHeadlessEntry.cs`！
   - 在 `unity_batch.run_unity` 的 `finally` 中，如果 `cancel_event` 被置位导致 Unity 被强杀，顺手调用 `inspect_unity_lock(project)` 清理本次留下的僵尸 `Temp/UnityLockfile`！
3. **透传 `cancel_event` 到 `SvnCli` 和 `unity_batch.run_unity`**：
   - `SvnCli(..., cancel_event=ctx.cancel_event)`、`unity_batch.run_unity(..., cancel_event=ctx.cancel_event)`，确保无论卡在 Unity 还是卡在慢 SVN 命令都能在 0.2s 内响应中止。
4. **Runner 新增接口**（`runner/app/main.py`）：
   - `POST /api/v1/jobs/{job_id}/cancel`（依赖 `authorize` 鉴权，返回 `JobView`）。

#### (B) Server 取消编排与阶段恢复策略（`runner_client.py` + `engine.py` + `batches.py`）
1. **`RunnerClient.cancel_job(job_id)`**（`server/app/clients/runner_client.py`）：调用 `POST /api/v1/jobs/{job_id}/cancel`。
2. **`WorkflowEngine.cancel(batch_id, *, decided_by: str)`**（`server/app/workflow/engine.py`）：
   - 读取当前 `RUNNING` 的 `StageRun` 及其 `output_payload.get('runner_jobs', {})`；
   - 对所有已记录的 `job_id` 调用 `runner.cancel_job(job_id)`（容忍已结束的任务）；
   - 取消 `self.tasks.get(batch_id)`（`task.cancel()`）并 `await asyncio.gather(task, return_exceptions=True)`；
   - 将当前 `StageRun` 标记为 `status='FAILED'`, `error_message=f'已由 {decided_by} 手动中止任务。'`, `finished_at=now()`；
   - **工作区安全提示与恢复**：
     - 若中止在 `S1 / S2 / S4 / S6`：无分支提交风险，直接设为 `batch.status = 'FAILED'`，用户可随时点「从此节点重跑」；
     - 若中止在 `S8`：若 `output_payload` 已有 `baseline`，自动标记 `terminal_failure = True`（使前端显示「核对并回滚本次回导」），甚至支持一键传入 `auto_revert=True` 直接将 S8 半途修改的 `game.json` 与 `status_paths` 差异文件执行 `svn revert` 并自动回到 `S7 WAITING_APPROVAL`！
     - 若中止在 `S10`：仅中止未开始提交的目录，已提交到 SVN 的目录保留其真实修订号记录，绝不篡改已发生的 SVN 历史。
3. **Server 接口**（`server/app/api/batches.py`）：
   - `POST /api/batches/{batch_id}/cancel`
   - 请求体：`{"decided_by": "Yao", "revert_workspace": true}`
   - 响应：`200 OK`，返回最新 `BatchDetail` 摘要与清理说明。

#### (C) 前端交互（`frontend/src/api/client.ts` + `PipelineDetailPage.tsx`）
- 当 `batch.status === 'RUNNING'` 时，在页面头部状态栏旁边展示红色次级按钮 **「中止当前任务」**；
- 点击弹出确认 Modal：
  - 提示「将立即终止后台运行中的大模型或 Unity 无头进程，自动还原临时注入文件并释放 Unity 锁」；
  - 若处于 `S8`，默认勾选「中止后自动回退本次半途修改的本地文件并返回 S7」；
  - 提交后展示加载态，完成后自动刷新批次详情。

### 4. 验收标准与测试用例
- `runner/tests/test_runner.py`：新增 `test_cancel_running_job_kills_process_and_restores_translate_tool`：启动一个 `python -c "import time; time.sleep(30)"` 模拟长跑 Unity，调用 `POST /api/v1/jobs/{id}/cancel`，验证 3 秒内返回 `FAILED (JOB_CANCELLED)`、子进程已消失、`UETHeadlessEntry.cs` 已删除、`TranslateTool.cs` 逐字节还原。
- `server/tests/test_text_translation.py`：新增 `test_cancel_running_batch_stops_s2_or_s8_cleanly`：验证中止 S2 文本翻译后批次立即转为 `FAILED` 且不进入 S6/S8。

---

# 第二阶段：Phase 4-M2（P1 · 策划审校与交付体验闭环）

在 M1 把底层稳定性补牢后，M2 聚焦让**策划与本地化同学 100% 在网页内闭环完成审查、精修、进度追踪与误发回滚**。

---

## M2-1：文本审查面板在线单条编辑译文 + 项目翻译避坑规则库

### 1. 问题与背景
- 目前发现单条译文不满意（如人名/技能名想微调、或历史脏词 `(换行)` 被直译），用户必须去硬盘手动改 `game.xlsx` 再手动上传走 S6。
- 人工纠正过的优质译法或「禁止直译词」无法沉淀给后续批次复用。

### 2. 数据与接口设计
- **复用 `ProjectRule` 表（无需新建表）**，扩展 `server/app/schemas.py` 中 `RuleData.rule_type` 字面量：
  - 新增 `'TEXT_GLOSSARY_FORCE'`（强制术语映射：`pattern` 为原文词，例如 `金阙圣龙`，`note` 为强制译文 `มังกรเทพวังทอง`）
  - 新增 `'TEXT_FORBID_PHRASE'`（翻译避坑/替换规则：`pattern` 为原文特殊标记如 `(换行)`，`note` 为处理指令如 `保留原意转为 <br>，严禁直译为泰语括号说明`）
- **新增在线改译文接口**（`server/app/api/qa.py`）：
  - `PATCH /api/batches/{batch_id}/text-items/{item_id}`
  - 请求体：`{"translation": "新译文", "edited_by": "Yao", "save_as_glossary_rule": false}`
  - 处理逻辑：
    1. 校验批次非 `RUNNING`；定位最新非空 S2 的 `items[item_id]`；
    2. 立即调用 `qa_rules.check_line(src, new_translation, target_lang, ...)` 做实时红线校验；
    3. 更新该条 `translation`、`status`、`priority`（人工确认通过可降为 `P2` 并标记 `edited_by`），重新生成新的 `ai_a{attempt}/game.xlsx`；
    4. 若 `save_as_glossary_rule=True`，自动 `upsert` 一条 `TEXT_GLOSSARY_FORCE` 规则到 `project_rules`；
    5. 若当前处于 `S7` 或 `S5`，返回 `needs_recheck=True`，前端提供一键「保存并重新质检进入回导」按钮直接触发 S6。
- **翻译引擎接入项目规则**（`server/app/ai/text_translator.py`）：
  - `GlossaryIndex` 加载时，将 `project_rules` 中的 `TEXT_GLOSSARY_FORCE` 以**最高优先级**覆盖 `game.json` 同名术语；
  - 将 `TEXT_FORBID_PHRASE` 注入系统提示词的「项目专属避坑规则」段落。

### 3. 前端交互（`PipelineDetailPage.tsx` & `RulesPage.tsx`）
- 审查面板表格的「AI 译文」列支持点击「编辑」变为可编辑 `<textarea>`，失焦或点「保存」即时调用 `PATCH`，右侧实时显示占位符/富文本红线校验绿勾或红错，并支持一键勾选「记住为项目术语」；
- 顶部显示「已修改 N 条译文，点击【保存并重新进入质检回导】生效」。

---

## M2-2：S10 已交付文本 / 图片批次支持一键「按修订号逆向回滚」

### 1. 问题与背景
- 版本合并模块（`merges.py`）已实现成熟的单模块与整批逆序回滚（`svn/merge-reverse`），但 `release_batches`（文本/图片批次）在 S10 提交后缺乏一键回滚能力。

### 2. 数据与接口设计
- **数据库扩展**（`server/app/db/models.py` & `session.py` 自动迁移）：
  - `release_batches` 新增字段：`rollback_revs_json: Mapped[list] = mapped_column(JSON, default=list)`、`rolled_back_at: Mapped[str | None]`、`rolled_back_by: Mapped[str] = mapped_column(default='')`。
- **S10 输出已记录分目录 `commits`**（本次改造已完成：`[{'label', 'scope', 'revision', 'paths'}, ...]`）。
- **新增接口**（`server/app/api/qa.py`）：
  - `POST /api/batches/{batch_id}/rollback`
  - 请求体：`{"decided_by": "Yao", "reason": "线上发现译文超框需回退"}`
  - 处理逻辑：
    1. 校验 `batch.status == 'COMPLETED'` 且 S10 存在有效 `commits`（含 `scope` 与 `revision`）且未回滚过；
    2. 校验无其他同工作区批次正在执行 S8/S9/S10；
    3. **按提交逆序**（先回滚 `Center / ManagerTool / Prefabs / Server / Lua`，最后回滚 `Scripts` 的 `game.json`），对每个 commit 调用 Runner 既有接口 `POST /api/v1/svn/merge-reverse`（复用合并模块已经过真实 SVN 验证的反向合并 + 无冲突精准提交 + 冲突暂停保护！）；
    4. 全部逆向提交成功后，记录 `rollback_revs_json`、更新 `batch.status = 'ROLLED_BACK'`、追加回滚记录到 `summary_md`。
- **前端交互**：已交付（`COMPLETED`）且有 SVN 版本号的批次详情页顶部增加危险按钮 **「一键逆向回滚本次提交」**（需二次确认并填写原因）。

---

## M2-3：Unity 长任务结构化进度条与空闲心跳展示

### 1. 问题与背景
- `TRANSLATE_APPLY` 跑 5 类翻译需 10~20 分钟，Unity 日志刷满 C# StackTrace，用户很难判断「现在跑到第几类了、有没有卡住」。

### 2. 设计方案
- **日志清洗与结构化进度提取**（`runner/app/adapters/external_exe.py` 或 `server/app/workflow/engine.py`）：
  - 在 `WorkflowEngine.log()` 写入 SSE 事件时，识别关键里程碑正则：
    - `DisplayProgressbar:\s*同步变更内容:(\w+)` → 发射结构化进度事件 `{"type": "progress", "current_item": "Lua", "index": 1, "total": 5}`；
    - `正在导出.*` / `Remove old json file:` → 标记阶段子步骤；
  - 过滤纯冗余堆栈噪音（保留错误堆栈，折叠 `TranslateTool:Log` 重复的 10 行 `UnityEngine.DebugLogHandler` 正常日志调用栈），让实时日志清晰度提升 10 倍。
- **前端可视化**（`PipelineDetailPage.tsx`）：
  - `LiveLogs` 上方新增轻量进度条组件：展示 `正在执行：2 / 5（Server）· 已耗时 04:12 · 最近日志输出 3 秒前（运行正常）`；若超过 120 秒无任何新日志则显示黄色提醒「Unity 正在处理大文件或可能卡顿，可随时中止」。

---

# 第三阶段：Phase 4-M3（P2 · 统一发布单与团队化运维）

本阶段将平台从「三大独立工具页」升级为面向多项目、多角色推广的 **企业级本地化发布中心**。

---

## M3-1：统一「版本发布单（Release Pipeline）」聚合看板

### 1. 数据模型设计
- 新增轻量聚合表 `release_tickets`（不推翻现有 `merge_batches` 与 `release_batches`，纯外键关联，零迁移风险）：
  - `id`, `project_id`, `title`（如 `f8th 2026-12-10 主干同步版本`）, `created_by`, `status`（`MERGING / LOCALIZING / DELIVERED / PARTIAL_ROLLED_BACK`）
  - `merge_batch_id`（外键 → `merge_batches.id`）
  - `art_batch_id`（外键 → `release_batches.id`）
  - `text_batch_id`（外键 → `release_batches.id`）
  - `auto_chain_localization: bool`（是否勾选「合并全部提交后自动触发图片导出初筛 + AI 文本翻译」）
  - `created_at`, `updated_at`
- **联动触发**：当 `merge_batch` 的最后一个模块提交完成（`COMMITTED`）且 `release_ticket.auto_chain_localization == True` 时，自动：
  1. 根据合并涉及的 `UISprite / UITexture / Texture` 版本范围创建并启动 `ART_ONLY` 批次（开启 `auto_package=True` 自动剔除无字图打包外发）；
  2. 同时创建并启动 `TEXT_ONLY` 批次（开启 `auto_translate=True, auto_commit_text=True`），实现**从主干合并到多语言文本提交 + 美术外发包产出的一单贯通**！
- **前端单页总览**：顶部展示 3 列并排进度卡片（版本合并 `19/19` · 美术筛图 `外发中` · 文本 AI 翻译 `98/98 已提交`）及全部关联 SVN 修订号汇总与一键复制发版公告。

---

## M3-2：一键环境体检与配置自检面板

### 1. 体检项清单（新增 `POST /api/projects/{project_id}/preflight-check`）
在系统设置页与新建任务前提供一键「环境体检」，5 秒内返回绿/黄/红检查报告：

| 检查维度 | 检查内容 | 失败/告警时的一键修复指引 |
| :--- | :--- | :--- |
| **SVN 连通与凭据** | `svn info` 校验主干/分支 URL 连通、无 WC 锁（`E155004`） | 提示具体目录并支持一键执行 `svn cleanup` |
| **Unity 与僵尸锁** | 校验 `unity_exe` 存在、无活跃编辑器占用、无僵尸 `UnityLockfile` | 僵尸锁提供一键清理按钮 |
| **`TranslateTool` 兼容性** | 调用 `_inspect_translate_tool()` 校验 `TRANSLATE_EXPORT / APPLY` 是否原生支持或可安全运行时注入 | 直接显示「原生已保护 / 运行时自动保护 / 需人工适配」 |
| **目录配置一致性** | 校验 `config.json` 的 `TranslatePatterns` 路径、`qa_workspaces.status_paths` 与 `export_modules_json` 均真实存在 | 标出不匹配路径并建议一键修正 |
| **内网大模型可用性** | 发送极简 JSON 测试探测文本模型与 VLM 响应延迟与 JSON 遵从性 | 显示实测延迟与当前 `reasoning_effort` 建议 |

---

## M3-3：AI 质效度量看板与周报增强

### 1. 轻量指标采集
- 新增表 `ai_metrics`（每次 AI 调用/阶段结束异步写入一行，零阻塞主流程）：
  - `project_id`, `batch_id`, `task_type`（`CONFLICT_ANALYZE / IMAGE_TRIAGE / TEXT_TRANSLATE / TEXT_COMPRESS`）, `model_name`, `item_count`, `success_count`, `retry_count`, `compressed_count`, `fallback_count`, `duration_ms`, `prompt_tokens`, `completion_tokens`, `created_at`。
- **价值产出**：
  - 现有「周报生成」（`POST /api/copilot/weekly-report`）自动汇总本周：合并模块数、AI 自动解冲突率、图片初筛自动剔除率（省去人工筛图量）、AI 文本翻译条数与一次红线通过率、平均压缩比例与人工回滚率；
  - 可直观向团队和管理层量化平台 ROI，也能快速发现模型切换或提示词调整后的质量波动。

---

## 附录：各阶段统一验收命令清单

每完成一个子任务，须按以下标准命令完成回归验收（严禁使用仓库内 `.venv`）：

```powershell
# 1. Server 全量回归测试（含新增单测）
cd "D:\f8tw\Tools\AI 自动化\ai-workflow-platform"
C:\Users\John\.venvs\uet-server\Scripts\python.exe -m pytest server\tests -k "not real_svn and not local_svn" -q

# 2. Runner 测试套件（含僵尸锁、取消任务、新增文件自动纳管单测）
C:\Users\John\.venvs\uet-runner\Scripts\python.exe -m pytest runner\tests\test_runner.py -k "not real_svn and not local_svn" -q

# 3. 前端类型检查与生产构建
cd "D:\f8tw\Tools\AI 自动化\ai-workflow-platform\frontend"
npm run build

# 4. 格式与空白检查
cd "D:\f8tw\Tools\AI 自动化\ai-workflow-platform"
git diff --check
```
