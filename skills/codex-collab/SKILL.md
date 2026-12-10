---
name: codex-collab
description: 在 Antigravity 中由 Gemini 向本机 Codex 派单或续接会话、按额度选择模型、并行处理 Git 工作树或发起独立代码审查时使用。
---

# 与本机 Codex 协作

1. 先用 `list_projects()` 确认项目短名、路径与执行锁，用 `list_sessions(project=...)` 找原会话，再用 `get_quota(include_usage=False)` 查普通额度和重置时间。用户要看实时面板时调用 `open_codex_quota()`。
2. 结合任务难度和实时额度选择模型。用 `list_models()` 读取模型 ID、默认档位及 `supported_reasoning_efforts`。worker 接受 `minimal`、`low`、`medium`、`high`、`xhigh`、`max`、`ultra`，从所选模型支持的档位中指定 `reasoning_effort`。例行检查可用较低档，复杂设计或审查可用较高档。额度偏高时优先把低成本档位用于非核心子任务。
3. 派单时给出目标、实际目录、允许改动的范围和验收条件。复杂任务先用 `start_task(..., read_only=True)` 对齐方案。获得实施授权后，带同一个 `session_id` 调用 `continue_task(..., read_only=False)`。用户只要求评审时，交付评审结果即止。
4. 独立的 Git 子任务分别用不同的 `worktree` 名称派单。首次创建工作树使用可写的新任务，只读任务可复用已有工作树。用 `list_worktrees(project)` 查分支、执行锁和领先提交，用 `diff_worktree(project, worktree)` 验收已提交与本地改动。确认成果已妥善保留后，按授权调用 `cleanup_worktree`。工作树移除后，其旧会话不能续接。
5. 需要交叉代码审查时，用 `review_changes` 在独立只读会话审查实际改动。指定对应的项目和工作树，跨模型审查时选择不同于实施模型的可用 `model`。按审查对象选择未提交改动、基准分支、提交或自定义说明。核对审查发现和验证结果后，按插件会话回执规则向用户汇报。
