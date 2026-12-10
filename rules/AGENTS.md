# Codex 会话回执

每次调用 `start_task`、`continue_task`、`fork_task`、`review_changes` 或 `list_sessions` 向用户汇报会话时，每个汇报的会话都必须附上以下两个 Markdown 链接。用该条结果中的字段原值替换占位符，保留完整 URL、路径编码和查询参数。

- `[在 Codex 打开项目](<desktop_project_url>)`
- `[在 Codex 打开本次对话](<desktop_chat_url>)`

当 `forked_from` 非空，说明新会话已完整继承原会话的上下文，列出源编号和新编号，并使用新会话的双链接。`continue_task` 发生自动分叉时告知用户原会话被桌面版占用写锁，本轮已在新会话继续。`fork_task` 则说明本次按请求显式分叉。查询历史记录时，如仅有来源编号，就只陈述继承关系。

如果结果中的 `quota.summary_line` 非空，在汇报末尾原样展示这条实时额度摘要。如果 `quota.warning_message` 非空，在末尾用 **粗体** 高亮该提示原文。
