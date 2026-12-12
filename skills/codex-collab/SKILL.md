---
name: codex-collab
description: 在 Antigravity 中用本机 Codex 派单、续接或分叉会话、查询剩余额度与上下文窗口占用率、切换模型、并行处理 Git 工作树或发起独立代码审查时使用。
---

# 与本机 Codex 协作（v0.5.2）

1. 先用 `list_projects()` 确认项目短名、路径与执行锁，用 `list_sessions(project=...)` 找原会话，再用 `get_quota(include_usage=False)` 查普通额度和重置时间。用户要看 Gemini Codex MCP 面板时调用 `open_codex_quota()`。
2. 结合任务难度和剩余额度选择模型。用 `list_models()` 读取模型 ID、默认档位及 `supported_reasoning_efforts`。worker 接受 `minimal`、`low`、`medium`、`high`、`xhigh`、`max`、`ultra`，从所选模型支持的档位中指定 `reasoning_effort`。剩余额度偏低时，优先把低成本档位用于非核心子任务。`set_session_model(session_id, model=..., reasoning_effort=...)` 保存会话偏好，省略的项沿用原值，空字符串清空该项。续接与分叉默认采用已保存的偏好。
3. 派单时给出目标、实际目录、允许改动的范围和验收条件。复杂任务先用 `start_task(..., read_only=True)` 对齐方案。获得实施授权后，带同一个 `session_id` 调用 `continue_task(..., read_only=False)`。用户只要求评审时，交付评审结果即止。
4. 独立的 Git 子任务分别用不同的 `worktree` 名称派单。首次创建工作树使用可写的新任务，只读任务可复用已有工作树。用 `list_worktrees(project)` 查分支、执行锁和领先提交，用 `diff_worktree(project, worktree)` 验收已提交与本地改动。确认成果已妥善保留后，按授权调用 `cleanup_worktree`。工作树移除后，其旧会话不能续接。
5. 需要交叉代码审查时，用 `review_changes` 在独立只读会话审查实际改动。指定对应的项目和工作树，跨模型审查时选择不同于实施模型的可用 `model`。按审查对象选择未提交改动、基准分支、提交或自定义说明。核对审查发现和验证结果后，按插件会话回执规则向用户汇报。

## 分叉与上下文

`continue_task` 默认 `fork_on_conflict=True`。恢复会话时遇到桌面写锁，worker 在同一连接调用 `thread/fork` 继承完整历史，然后用新编号执行本轮。必须使用原编号时传 `fork_on_conflict=False`，按写锁提示处理。要主动保留两条对话时，用 `fork_task(session_id, instruction, ...)`，可指定标题、权限、模型、档位和同一项目的工作树，可写分叉可以创建新工作树。回执中用 `forked_from` 指明源编号，后续续接使用返回的 `session_id`。

用 `get_session_context(session_id)` 查询窗口占用率 `context_used_percent`、已用 Token 数 `context_used_tokens` 和窗口容量 `context_window_tokens`。结果附带会话元数据和桌面链接，对话正文不在返回结果中。`tokens_used` 是累计消耗。占用率为 `null` 时报告未知。

## 交互面板与工具可见性

用户询问面板外观时，引导其在顶部「外观」中选择「完整光效」「专注编码」或「静默省电」。调整外观不影响额度刷新和会话偏好。

Gemini Codex MCP 面板的桌面项目与 Codex Desktop 侧栏 1:1 对齐，包括空项目。默认按 `projects.position` 排列，worker 独有项目按最近活跃时间列在其后。可切换「最近活跃」或筛选「仅协作项目」。工作树会话缺少 `project_id` 时，按 `.codex-global-state.json` 的分配记录匹配项目 ID 或根路径。会话标题优先使用 `threads.name`。

额度卡片显示 GPT 剩余额度。会话行直接显示上下文占用百分比、已用 Token 数与窗口容量，缺少数据时显示「上下文 —」。点击会话可打开桌面对话，行内下拉框可保存模型与档位。45 秒刷新保留项目折叠状态。

以上工作流涉及全部 14 个模型可见工具。另有 4 个面板专用工具，共 18 个。`app_refresh_quota` 刷新额度、项目和行内占用指标，`app_open_in_codex` 打开会话或已知项目，`app_get_session_context` 可单独查询同一组窗口指标，`app_set_session_model` 保存偏好。
