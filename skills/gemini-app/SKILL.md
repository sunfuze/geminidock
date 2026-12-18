---
name: gemini-app
description: 把独立的代码编写、重构、调研或排查任务派给本机 Gemini 桌面版（Task 模式）在后台执行，拿回结果或在同一对话里追问。
---

# 用本机 Gemini App 当子代理

当需要把一件独立的活（如实现功能、写测试、代码审查、仓内调研）分派给本机 `/Applications/Gemini.app` 的 Task 模式处理时，使用 `gemini-app-run`（或已配置的 `gemini-app` MCP 工具）。

## 适用与限制
- **适用**：目标目录已关联到 Gemini App（或其父目录已预连，如 `~/work`），任务可独立在项目目录内读写文件并跑本地命令。
- **不适用**：
  - 目标目录不在任何已连接父目录内（先跑 `gemini-app-run resolve-mount --dir <目录>` 确认，或让用户在 Gemini App「设置 → 已连接的文件夹」添加父目录）。
  - 任务需要联网（`curl`、装包、`git push`）或本机钥匙串/登录态命令（`gh`、`ssh` 等），且尚未按 `MAIN-USE.md` 配置好 `desktop-commander` MCP。

## 怎么写任务书（brief.md）
把完整要求写进一个临时 `.md` 文件（例如 `/tmp/gemini-brief.md`），包含：
1. **目标与背景**：要改什么、解决什么问题。
2. **明确范围与约束**：允许改哪些文件/目录、禁止做什么。
3. **验收标准**：要求它跑哪些测试或检查，并把实测结果写进交付。
4. **交接约定**（`gemini-app-run` 开场词会自动补充，任务书里也可重申）：把结果写进任务目录的 `result.md`，全部完成后最后一行写 `DONE`。

## 怎么派活、读结果与追问
1. **派一件新活并等待结果**（默认超时 15 分钟，退出码 0 时 stdout 最后一行就是 `result.md` 绝对路径；可用 `--model` 指定模型）：
   ```bash
   gemini-app-run --dir /path/to/project --brief /tmp/gemini-brief.md --timeout 20 [--model Neon]
   ```
   拿到输出的 `result.md` 路径后直接读取内容验收。若使用 `gemini-app` MCP，直接调 `dispatch(dir, brief_text, timeout_min, model, background, wait_seconds)`；长任务若返回 `status: "running"` 与 `task_id`，**切勿重派**，稍后调用 `status(task_id=...)` 回收结果即可。如果宿主已把 `dispatch`/`followup` 转成后台 MCP 任务（如 Claude Code 的 `/tasks`），不要再调 `status` 轮询或重派，等宿主送回结果；只有工具直接返回 `status: "running"` + `task_id` 时才用 `status(task_id)` 回收。

2. **在同一对话里继续追问**（补改、接着修测试、要求补充说明）：
   从 `gemini-app-run status --all` 或状态文件里拿到该任务的 `conv_id`，把追问写进新文件再调：
   ```bash
   gemini-app-run --dir /path/to/project --conv-id <conv_id> --brief /tmp/followup.md
   ```
   或直接调 MCP 的 `followup(conv_id, dir, text, model, background, wait_seconds)`。

3. **查运行状态与按 ID 回收结果**：
   ```bash
   gemini-app-run status --all
   ```
   MCP 下可调 `status(task_id="<task_id>")` 直接拿到结构化状态与最新 `result.md`。

4. **Gemini 在等确认时**（`status` 返回 `pending_confirmation`，例如「Allow access to mod?」）：
   把问题原文和涉及的目录告诉用户，按用户的决定调用 `respond(task_id, choice)`，`choice` 取 `allow` 或 `deny`。不要替用户做决定。
   用户想以后都自动放行这个目录时，请用户自己执行 `gemini-app-run respond --task-id <任务ID> --choice always`；`respond` 工具不接受 `always`。
   宿主若已在界面里弹出这个问题（如 Claude Code 的 MCP 任务确认），由用户在那里回答，不用再调 `respond`。

## 常见退出码处理
- `0`：成功完成，读 stdout 返回的 `result.md`。
- `10`：缺少 macOS 辅助功能权限，提示用户到「系统设置 → 隐私与安全性 → 辅助功能」勾选终端和 `gemini-ax-helper`。
- `13`：目录未关联到 Gemini App 或暂无可用会话槽位，先跑 `gemini-app-run prepare-pool --dir <已连父目录> --count 2` 或引导用户在 App 里关联父目录。
- `16` / `17` / `124`：对话未写完 `DONE` / 等人工确认超时（转交的确认 30 分钟没人回答）/ 总超时，可先读已生成的 `result.md` 看做到哪，再用 `--conv-id` 追问续跑。
