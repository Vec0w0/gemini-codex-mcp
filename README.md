# 在 Antigravity 里让 Gemini 指挥 Codex

**Gemini Codex MCP v0.5.2** 把本机 Codex CLI 和 Desktop 接入 Antigravity。先在本目录运行 `.\install.ps1` 并重载 Antigravity，再在 Gemini 对话框里描述任务。

> 新建项目「记账小工具」。你负责方案和验收，用 codex_worker 把实现交给 Codex。先做一个支持录入和合计的本地页面，做完告诉我文件在哪、验证了什么。

继续同一个任务时可以说：

> 接着刚才的 Codex 会话，加上删除一条记录的功能，再验一遍。

换了 Gemini 对话也可以按项目名找回会话。例如「找出记账小工具最近的 Codex 会话，让它继续做」。如果同一项目有多个会话，可以指定先前返回的会话编号。

也可以直接说「打开 Gemini Codex MCP 面板查看 GPT 剩余额度与各项目会话上下文占用率」或「用另一个可用模型审查当前仓库未提交的改动，给我 Codex 对话链接」。

## 在 Codex 桌面版查看

从 v0.3.0 起，worker 通过 `codex app-server --stdio` 以 `Codex Desktop` 身份派单。它按基础项目目录复用或创建桌面项目，把新会话和任务标题保存到该项目。关闭再打开 Codex 桌面版后，项目和对话仍保留在左侧栏，无需手动打开目录或置顶对话。

派单、续接、分叉、原生代码审查和查询会话时，Gemini 都会收到两个本地链接。向用户汇报每个会话时，链接目标分别使用该条记录的 `desktop_chat_url` 和 `desktop_project_url` 原值。

- **在 Codex 打开本次对话**，直接进入该次派单的原始对话。
- **在 Codex 打开项目**，在本轮实际工作目录打开新对话输入框。使用 Git 工作树时，这个链接打开工作树，侧栏里的会话归在基础项目下。

v0.1 和 v0.2 使用 `codex exec` 创建的会话可能被桌面侧栏过滤。它们仍可通过原会话链接打开。在 Gemini 里说「列出记账小工具的 Codex 会话，给我桌面版链接」。续接时，worker 会检查旧会话的项目归属，并在需要时补绑。如果本机 app-server 的项目接口返回错误，本轮仍可执行，项目归属要等下次成功绑定后才能确认。[Codex 桌面链接说明](https://learn.chatgpt.com/docs/app/commands#deep-links)

## 18 个 MCP 工具

Gemini 负责拆任务和验收。工具通过本地标准输入输出启动 Codex CLI，使用本机已有的 Codex 登录。每次新派单会建立独立的 Codex 会话。交给 Codex 的是本次派单内容，Gemini 需要把相关方案和验收要求一起发给它。

| 模型可见工具（14 个） | 用途 |
| --- | --- |
| `list_projects()` | 汇总托管目录、外部注册与历史项目，包括路径、来源、是否存在、是否有执行锁，以及最近活跃会话的编号、标题和时间。 |
| `list_sessions(project=None, limit=20)` | 按创建顺序从新到旧列出全局或指定项目的会话。可取 1 至 50 条，含项目短名、标题、实际目录、权限、成功轮数、创建及活跃时间和两个桌面链接。 |
| `start_task(project, instruction, read_only=False, title=None, reasoning_effort=None, model=None, worktree=None)` | 新建会话。可写任务按需创建托管目录，只读任务要求目录已存在。标题最多 80 字，省略时取指令的首个非空行。 |
| `continue_task(session_id, instruction, read_only=None, reasoning_effort=None, model=None, fork_on_conflict=True)` | 续接原工作目录，默认沿用上次成功轮次的权限与会话偏好。遇到桌面写锁时自动分叉续跑。 |
| `fork_task(session_id, instruction, read_only=None, title=None, reasoning_effort=None, model=None, worktree=None)` | 显式创建继承完整历史的新会话并执行任务。可切换权限、模型、档位或同项目的工作树。 |
| `get_session_context(session_id, max_turns=10)` | 查询上下文窗口占用率、已用 Token 数和容量，附带累计消耗、轮数等会话元数据及桌面链接。保留旧参数 `max_turns`，结果不含对话正文。 |
| `set_session_model(session_id, model=None, reasoning_effort=None)` | 保存 worker 或 Desktop 会话的偏好。至少传一项，省略保留原值，空字符串清空该项。 |
| `list_models(include_hidden=False)` | 从本机 CLI 分页读取当前模型目录，返回 ID、默认模型、输入模态以及各模型默认和支持的推理档位。 |
| `open_codex_quota(include_usage=True)` | 打开 **Gemini Codex MCP** 右侧面板，也可从同名的宿主全局入口启动。 |
| `get_quota(include_usage=True)` | 返回结构化额度快照，支持 MCP Apps 的对话可显示内联卡片。 |
| `review_changes(project, target_type="uncommitted", branch=None, commit_sha=None, instructions=None, title=None, reasoning_effort=None, model=None, worktree=None)` | 在独立的持久只读会话中发起原生代码审查，返回审查正文和桌面链接。 |
| `list_worktrees(project)` | 列出归属该项目的受管工作树，包括路径、分支、HEAD、脏状态、执行锁及相对基础项目 HEAD 的领先和落后提交数。 |
| `diff_worktree(project, worktree, stat_only=False)` | 汇总已提交、暂存、未暂存及未跟踪文件。返回文件清单、分类计数和最多 65,536 个 UTF-8 字节的补丁；`truncated` 指示截断，`stat_only=True` 跳过补丁。 |
| `cleanup_worktree(project, worktree, force=False, delete_branch=False)` | 移除工作树并停用该目录的旧会话，默认保留分支。显式请求删分支时，回执单独报告删除结果。 |

| 面板专用工具（4 个） | 用途 |
| --- | --- |
| `app_refresh_quota(include_usage=True)` | 手动刷新和自动轮询都沿用打开时的 `include_usage`。 |
| `app_open_in_codex(session_id=None, project_path=None)` | 在本机 Codex 桌面版打开指定会话或已知的项目、工作树目录。 |
| `app_get_session_context(session_id, max_turns=10)` | 查询单个会话的窗口占用指标与元数据，返回字段与 `get_session_context` 相同。 |
| `app_set_session_model(session_id, model=None, reasoning_effort=None)` | 保存行内选择的模型与推理档位，与模型侧偏好工具共用实现。 |

## Gemini Codex MCP 面板

点击面板顶部的「外观」，可选择「完整光效」「专注编码」或「静默省电」，也可单独设置主题、底部光晕、数字矩阵、卡片白光和动效节奏。设置页顶部会实时预览效果。宿主允许本地存储时，面板会记住你的选择。系统开启「减少动态效果」时，面板会暂停动画。

右侧面板和内联卡片共用 MCP App 资源 `ui://codex-worker/quota.html`。主、次窗口的大字和进度条都显示剩余百分比，模型专项配额同样以剩余为主。旁边可看已用百分比和重置倒计时。剩余 15% 及以下标红，超过 15% 至 35% 标为琥珀色，未知数值显示为「—」。

三个额度工具都接受空参数 `{}`。默认附带账号用量摘要、最近最多 14 条日用量、兼容旧版的最近 5 条 worker 会话、可用模型及项目分组。只看额度可传 `include_usage=False`。账号或用量接口不可用时仍可查看已取得的额度窗口。面板和模型目录共用按需启动的只读控制连接。

桌面项目与 Codex Desktop 侧栏 1:1 对齐，包括 0 个会话的空项目。「桌面顺序」默认按 `projects.position` 排列，worker 独有的注册或托管项目按最近活跃时间接在后面。选择「最近活跃」可按活跃时间重排全部项目，「仅协作项目」可筛选 worker 项目。

面板合并最近 60 条 worker 会话和最多 500 条未归档的桌面会话（来源为 VS Code 或已置顶），相同会话编号只列一次。工作树会话缺少 `project_id` 时，面板读取桌面数据库同目录的 `.codex-global-state.json`，用会话分配记录中的项目 ID、旧 ID 映射或项目根路径匹配所属项目。Windows 路径匹配忽略大小写。会话标题优先使用 `threads.name`，缺失时取 `threads.title` 的前 120 个字符。

每条会话直接显示**上下文窗口占用率**（`context_used_percent`）及已用量／容量（`context_used_tokens` ／ `context_window_tokens`）。数据取自 rollout 末尾最近的有效 `token_count` 事件。占用率达到 65% 时进度条变为琥珀色，达到 85% 时变为红色，未知时显示「上下文 —」。会话行和上下文查询工具均不展示对话正文。`tokens_used` 单独记录累计消耗。

点项目标题可折叠或展开，点「↗ 打开项目」或会话标题可跳转到 Codex。行内下拉框可保存模型与推理档位，包括仅存在于 Desktop 的会话。面板可手动刷新，可见时默认每 45 秒刷新一次并保留项目折叠状态。

新任务、续接和代码审查都会在自己的连接握手后做**配额预检**。当 `ordinaryUsageAllowed` 明确为 `false`，worker 在桌面项目绑定、线程创建或恢复以及会话写库前结束本轮，提示耗尽窗口、UTC 重置时间和倒计时；缺失的时间标为未知。仅在旧版 CLI 返回方法不存在（`-32601`）时跳过这个接口错误。主窗口或次窗口用量达到 85% 会提示高用量，仍允许使用的任务可继续。

派单前可用 `list_models()` 核对模型 ID 和 `supported_reasoning_efforts`。worker 接受七档 `reasoning_effort`：`minimal`、`low`、`medium`、`high`、`xhigh`、`max`、`ultra`。选择当前模型支持的档位。续接与分叉时，显式参数优先，省略的项采用该会话已保存的偏好，其余交由 CLI 决定。

## 项目与会话

托管项目位于本工具同级的 `projects\项目名`。项目名支持中文和空格，也可使用下文注册的外部别名。一个实际工作目录同时运行一个任务。`locked` 汇总项目主目录及其工作树当前持有的执行锁。锁释放后磁盘上可以保留空的 `.lock` 文件。

任务返回的 `project` 与 `workdir` 都是本轮实际目录的绝对路径。用 `session_id` 续接，读 `reply` 验收。`changed_files` 最多保留 100 条相对路径。可写 Git 项目缺少文件事件时，通过前后状态差集补充，排除任务开始时已脏的路径。`commands_run` 提供最近 20 条命令摘要，`usage` 来自 CLI 的本轮统计，缺失时为 `null`。支持 MCP 进度的客户端可接收会话、命令、文件改动和完成通知。

每轮限时 30 分钟。超时时，worker 使用已取得的会话和轮次编号请求中断。连接结束时，worker 在关闭标准输入前终止仍在运行的 Windows 进程树，以便子进程释放管道。收到成功完成通知和非空正文后就累计轮数并更新权限。新会话一旦取得编号就会入库，首轮失败时仍可用原编号续接，此时 `turns=0`。

任务和审查回执的 `quota` 取自本轮额度快照，未取得有效快照时为 `null`。Gemini 在汇报末尾附上非空的 `quota.summary_line`，并用粗体突出非空的 `quota.warning_message`。

中断时可在报错中查看会话编号和已识别的文件改动。升级前的四列会话保留原编号、创建时间和权限，初始轮数为 1。

桌面版占用会话写锁时，`continue_task` 默认在同一连接将 `thread/resume` 回退到 `thread/fork`，在继承完整历史的新会话继续本轮。回执的 `forked_from` 是源编号，`session_id` 和桌面链接指向新会话。必须沿用原编号时，传 `fork_on_conflict=False`，遇到提示后关闭或切走桌面对话再试。要主动尝试另一种实现，可调用 `fork_task`，也可为可写分叉指定新的工作树。普通续接、显式分叉都遵守原项目授权与工作目录锁。

### 只读审阅后在同一会话实施

先用 `list_projects()` 确认目录，用 `list_sessions(project="记账小工具")` 查找已有会话，用 `get_quota(include_usage=False)` 查看额度。以下为主控传参示例。

```python
review = start_task(project="记账小工具", instruction="检查删除记录的实现，给出方案",
                    title="删除记录审阅", read_only=True, reasoning_effort="high")
# 用户批准方案后
continue_task(session_id=review["session_id"], instruction="按已批准的方案实施并验证",
              read_only=False, reasoning_effort="medium")
```

### 独立跨模型代码审查

`review_changes` 用原生 `review/start` 审查指定目标。在 `model` 中填入 `list_models()` 返回的另一可用模型 ID，即可让独立模型复核实施结果。`reply` 优先返回原生审查正文。`worktree` 可指向已有受管工作树，省略时审查基础目录。

| `target_type` | 对应参数和审查范围 |
| --- | --- |
| `uncommitted`（默认） | 审查当前未提交改动。 |
| `branch` | 传 `branch` 指定已存在的基准分支，例如 `branch="main"`。 |
| `commit` | 传 `commit_sha` 指定可解析为提交的修订，例如 `commit_sha="HEAD"`。worker 会解析完整提交 ID。 |
| `custom` | 传非空 `instructions` 描述审查问题与范围。 |

前三种目标要求授权目录本身是 Git 仓库顶层。每次只传所选目标对应的参数。`title`、`model` 和 `reasoning_effort` 对四种目标均可选。

### 注册外部项目

在本机 PowerShell 维护白名单。管理命令在虚拟环境初始化之前处理，可使用系统 Python 3.12。下面的例子把本工具本身注册为项目。

```powershell
.\install.ps1 -RegisterProject codex-worker -ProjectPath "D:\develop\agent\GPT+Gemini\codex-worker"
.\install.ps1 -ListProjects
.\install.ps1 -UnregisterProject codex-worker
```

注册目标须为已有目录，别名不能与托管目录重名。改绑先撤销再注册。续接会重新核对原项目授权，包括运行在 worktree 中的旧会话。撤销或改绑后，旧会话仍可在全局历史里找到。注册入口仅在本机安装脚本中提供。白名单应放在所有受委派项目可写范围之外。

| 环境变量 | 默认位置 |
| --- | --- |
| `CODEX_WORKER_PROJECTS_FILE` | `~/.gemini/config/codex_worker_projects.json` |
| `CODEX_WORKER_STATE_DIR` | `worker.py` 同目录下的 `state/` |
| `CODEX_WORKER_PROJECTS_DIR` | 本工具同级的 `projects/` |
| `CODEX_WORKER_DESKTOP_DB` | 默认只读打开 `~/.codex/state_5.sqlite`。可指定其他库的路径，设为 `none` 可关闭 Desktop 数据融合。 |

覆盖时建议使用绝对路径。无管理参数运行安装器时，会把显式设置的项目目录、状态目录及注册表路径写入该 MCP 服务的启动环境。Desktop 库路径从 worker 进程环境动态读取。

### 用 Git 工作树并行派单

在已有提交的 Git 项目根目录上，主控可同时派发以下两个独立任务。每个任务都在自己的分支、目录和会话里执行。

```python
start_task(project="记账小工具", instruction="实现汇总导出", worktree="export")
start_task(project="记账小工具", instruction="改进筛选界面", worktree="filters")
```

工作树位于 `state/worktrees/<项目哈希>/<worktree>`。首次创建 `codex/<worktree>` 分支，已有同名分支时保留其提交并尝试检出。复用须通过所属仓库、目录和当前分支核对。只读任务只可复用已有工作树。续接及桌面项目链接均指向原工作树。同一工作树需等待前一任务结束。

## 安装与验证

在本目录运行 `.\install.ps1` 可注册或更新 Antigravity 用户级 MCP 工具及版本哈希。手动选 CLI 时可传 `-CodexExe` 和原生可执行文件的绝对路径。运行时优先使用有效的 `CODEX_WORKER_CLI`，路径失效后查找 PATH，再查找最新的 Codex Appx 安装，成功后缓存路径。

如需手动重新加载工具，在 Antigravity 左侧栏打开 **Customizations → Installed**，向下找到 **MCP Servers**，点 `codex_worker` 右侧的 **⋮ → Restart**。如果 Installed 里只有插件，个人账号可在 **Settings → General → Interface Layout** 选择 **Software Engineering** 查看 MCP 列表。Knowledge Work 布局下，已安装的工具仍可在聊天中使用。

安装程序使用 Python 3.12 和独立的 MCP SDK 环境，保留其他 MCP 工具，备份用户配置。它仅在当前有无凭据的本机回环代理时，将代理地址加入该工具的启动环境。Codex 的 ChatGPT 登录由 Codex 管理。

```powershell
.\.venv\Scripts\python.exe -I -B -X utf8 verify.py
.\.venv\Scripts\python.exe -I -B -X utf8 verify.py --live
```

默认离线测试需要 Node.js。VM 执行面板业务脚本，验证项目排序、占用进度条、桌面跳转、偏好保存与 45 秒刷新。Python 测试读取已有 MCP 注册（存在时），在临时目录中验证 stdio 工具和资源传输、PowerShell 注册、Git 工作树和 SQLite 迁移。临时桌面数据库、全局状态文件和 rollout 日志用于核对空项目、工作树归属、占用率和缓存更新。模拟 app-server 通过双向 JSON-RPC 验证会话续接、写锁分叉、上下文继承、权限、超时中断和慢退出回收。测试结束后清理临时目录。`--project "项目名"` 会从现有数据库取得只读快照，在副本上核对历史会话的实际工作目录与桌面链接。

`--live` 还需要可用的 Codex 登录与模型连接。首轮只读记住口令并核对目录仍为空，第二轮在同一会话切换为可写，创建 `receipt.txt` 并复述口令。本机存在 `~/.codex/state_5.sqlite` 时，测试以只读方式核对该会话的来源为 `vscode`、客户端为 `Codex Desktop`、项目编号非空且标题与派单一致。临时工作目录、回执、worker 数据库及联调产生的临时桌面项目和对话均随测试自动清理。
