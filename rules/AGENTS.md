# Codex 会话回执

每次调用 `start_task`、`continue_task`、`review_changes` 或 `list_sessions` 向用户汇报会话时，每个汇报的会话都必须附上以下两个 Markdown 链接。用该条结果中的字段原值替换占位符，保留完整 URL、路径编码和查询参数。

- `[在 Codex 打开项目](<desktop_project_url>)`
- `[在 Codex 打开本次对话](<desktop_chat_url>)`

如果结果中的 `quota.summary_line` 非空，在汇报末尾原样展示这条实时额度摘要。如果 `quota.warning_message` 非空，在末尾用 **粗体** 高亮该提示原文。
