# 在 Antigravity 里让 Gemini 指挥 Codex

打开 Antigravity，在 Gemini 对话框里描述任务。例如：

> 新建项目「记账小工具」。你负责方案和验收，用 codex_worker 把实现交给 Codex。先做一个支持录入和合计的本地页面，做完告诉我文件在哪、验证了什么。

继续同一个任务时可以说：

> 接着刚才的 Codex 会话，加上删除一条记录的功能，再验一遍。

换了 Gemini 对话也可以按项目名找回会话。例如「找出记账小工具最近的 Codex 会话，让它继续做」。如果同一项目有多个会话，可以指定先前返回的会话编号。

## 在 Codex 桌面版查看

派单、续接和查询会话时，Gemini 会收到两个本地链接。工作期间可以留在 Gemini，想查看时再点：

- **在 Codex 打开本次对话**，查看该次派单的原始记录。后台派单采用 `codex exec`，桌面版默认的交互会话列表会过滤这类记录。想长期在侧栏看到某条对话，可以打开后将它置顶。
- **在 Codex 打开项目**，在桌面版选中本地文件夹，进入该目录的新对话输入框。本机 Windows 桌面版首次打开该目录后，项目会出现在左侧项目列表。

老会话也可以这样打开。在 Gemini 里说「列出记账小工具的 Codex 会话，给我桌面版链接」。链接沿用原会话编号，打开链接不发送任务。[Codex 桌面链接说明](https://learn.chatgpt.com/docs/app/commands#deep-links)

## 项目与会话

Gemini 负责拆任务和验收。工具通过本地标准输入输出启动 Codex CLI，使用本机已有的 Codex 登录。每次新派单会建立独立的 Codex 会话。交给 Codex 的是本次派单内容，Gemini 需要把相关方案和验收要求一起发给它。

| Gemini 工具 | 用途 |
| --- | --- |
| `start_task(project, instruction, read_only=False, title=None, reasoning_effort=None, model=None, worktree=None)` | 新建会话。可写任务按需创建托管目录，只读任务要求目录已存在。标题最多 80 字，省略时取指令的首个非空行。 |
| `continue_task(session_id, instruction, read_only=None, reasoning_effort=None, model=None)` | 回到同一会话的实际工作目录。省略权限时沿用上次成功轮次的设置，显式传入可切换本轮权限。 |
| `list_sessions(project=None, limit=20)` | 按创建顺序从新到旧列出全局或指定项目的会话。可取 1 至 50 条，含项目短名、标题、实际目录、权限、成功轮数、创建及活跃时间和两个桌面链接。 |
| `list_projects()` | 汇总托管目录、外部注册与历史项目，包括路径、来源、是否存在、是否有执行锁，以及最近活跃会话的编号、标题和时间。同秒活跃时取较晚创建的会话。 |

托管项目位于本工具同级的 `projects\项目名`。项目名支持中文和空格，也可使用下文注册的外部别名。一个实际工作目录同时运行一个任务。`locked` 汇总项目主目录及其工作树当前持有的执行锁。锁释放后磁盘上可以保留空的 `.lock` 文件。

任务返回的 `project` 与 `workdir` 都是本轮实际目录的绝对路径。用 `session_id` 续接，读 `reply` 验收。`changed_files` 最多保留 100 条相对路径。可写 Git 项目缺少文件事件时，通过前后状态差集补充，排除任务开始时已脏的路径。`commands_run` 提供最近 20 条命令摘要，`usage` 来自 CLI 的本轮统计，缺失时为 `null`。支持 MCP 进度的客户端可接收会话、命令、文件改动和完成通知。

CLI 每轮限时 30 分钟。中断时查看报错中的会话编号和已识别的文件改动。新会话一旦取得编号就会入库，此时 `turns=0`，只有成功取得非空答复才累计轮数并更新权限。升级前的四列会话保留原编号、创建时间和权限，初始轮数为 1。桌面版提示会话写入锁被占用时，关闭或切走该对话后重试，也可用 `start_task` 新开会话。

### 只读审阅后在同一会话实施

先用 `list_projects()` 确认目录，用 `list_sessions(project="记账小工具")` 查找已有会话。以下为主控传参示例。

```python
review = start_task(project="记账小工具", instruction="检查删除记录的实现，给出方案",
                    title="删除记录审阅", read_only=True, reasoning_effort="high")
# 用户批准方案后
continue_task(session_id=review["session_id"], instruction="按已批准的方案实施并验证",
              read_only=False, reasoning_effort="medium")
```

推理强度可选 `low`、`medium`、`high`、`xhigh`。`model` 接受 1 至 64 个 ASCII 字母、数字、点、横线或下划线，具体模型须对本机账号可用。向用户汇报时，使用返回的 `desktop_project_url` 和 `desktop_chat_url` 分别生成「在 Codex 打开项目」和「在 Codex 打开本次对话」两个 Markdown 链接。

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

覆盖时建议使用绝对路径。无管理参数运行安装器时，会把显式设置的路径写入该 MCP 服务的启动环境。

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

默认测试读取已有 MCP 注册（存在时），在独立临时目录中运行真实 stdio 服务、PowerShell 注册命令、Git worktree 和 SQLite 迁移，并以模拟 CLI 验证管道、超时、写入锁提示、事件、权限与轮数。测试结束后清理临时目录。`--project "项目名"` 会从现有数据库取得只读快照，在副本上核对历史会话的实际工作目录与桌面链接。

`--live` 还需要可用的 Codex 登录与模型连接。首轮只读记住口令并核对目录仍为空，第二轮在同一会话切换为可写，创建 `receipt.txt` 并复述口令。回执、联调项目和 worker 数据库随测试清理。真实 CLI 会按自身配置记录模型会话。
