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
| `start_task` | 接受项目名和任务，返回项目绝对路径、Codex 会话编号和答复。允许写入时自动创建缺失的项目目录。检查现有项目可设置 `read_only=true`。 |
| `continue_task` | 按编号继续原会话，沿用原项目和读写权限。 |
| `list_sessions` | 列出指定项目最近创建的 20 个会话。 |

项目位于本工具同级的 `projects\项目名`。项目是普通本地文件夹，各自作为 Codex 的工作目录。同一个项目一次运行一个任务。项目名支持中文和空格。每次工具调用最长 30 分钟，若中断，可先查看已有文件，再按编号续接。

## 安装与验证

本机已注册为 Antigravity 用户级 MCP 工具。若 Codex 桌面版升级导致找不到可执行文件，可在本目录用 PowerShell 运行 `.\install.ps1` 重新注册。需要手动选 CLI 时可传入 `-CodexExe` 和新版原生可执行文件的绝对路径。

如需手动重新加载工具，在 Antigravity 左侧栏打开 **Customizations → Installed**，向下找到 **MCP Servers**，点 `codex_worker` 右侧的 **⋮ → Restart**。如果 Installed 里只有插件，个人账号可在 **Settings → General → Interface Layout** 选择 **Software Engineering** 查看 MCP 列表。Knowledge Work 布局下，已安装的工具仍可在聊天中使用。

安装程序使用 Python 3.12 和独立的 MCP SDK 环境，保留其他 MCP 工具，备份用户配置。它仅在当前有无凭据的本机回环代理时，将代理地址加入该工具的启动环境。Codex 的 ChatGPT 登录由 Codex 管理。

```powershell
.\.venv\Scripts\python.exe -I -B -X utf8 verify.py
.\.venv\Scripts\python.exe -I -B -X utf8 verify.py --live
```

第一条检查 MCP 工具发现、项目路径限制及未知会话处理。第二条还会实际调用 Codex 两轮，在新建的联调样例项目里保留 `receipt.txt` 并检查原会话的记忆。
加上 `--project "项目名"` 可以验证已有会话的桌面链接，无需调用模型。
