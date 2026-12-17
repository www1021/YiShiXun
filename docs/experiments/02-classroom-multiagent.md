# 实验 02：课堂多智能体 LangGraph 运行时

## 假设

把课堂一轮「调度 → 学生回应 → 观察提示」从 Node 手写链迁移到 Python LangGraph 状态图后：

1. 一轮课堂可以拆成可观测的固定节点（retrieve → orchestrate → student_actor × N → observer），每个节点耗时、成败都有 trace；
2. 用 `Send` 并行学生 Actor、用 `interrupt/resume` + checkpointer 承载暂停/继续/调控指令，比手写控制状态更清晰、可恢复；
3. LLM 失败或结构化输出不合规时有确定性回退，课堂不因模型不可用而卡死。

## 改动

- 新增 Python Agent Service（`agent-service/`，FastAPI + LangGraph 1.3.4）：
  - **回合子图** `classroom_turn.py`：`retrieve`（RAG 混合检索 top3，失败写 warning 不阻塞）→ `orchestrate`（结构化 JSON 调度，输出清洗：学生 id 白名单、最多 3 人、事件白名单每轮 ≤1、提示 ≤2 条）→ 条件边 `Send` 并行 `student_actor` → `observer`；
  - **线程图** `classroom_thread.py`：`START → wait_for_teacher(interrupt) → run_turn → wait_for_teacher`，thread_id = sessionId，`AsyncSqliteSaver` 落盘到 `agent_runtime.db`，每 session 一把 `asyncio.Lock`；
  - **暂停/继续/调控**：`/agent/classroom/control` 写入 checkpointer state；pause 时 `run_turn` 不调用任何模型直接返回 `paused`；steer 指令 ≤5 条、每条 ≤200 字，注入调度提示词（“最高优先级，必须落实”）与学生提示词（“不得改变 answerQuality”）；
  - **会话摘要**：每 `AGENT_SUMMARY_TURN_INTERVAL`（默认 4）轮增量摘要一次（保存 `sessionSummary` 并在后续调度提示词中注入“课堂前情摘要”），LLM 摘要失败时回退确定性拼接；
  - **长期记忆**：每轮结束后从学生反应确定性抽取表现记忆写入 LangGraph `AsyncSqliteStore`（命名空间 `("student_type", <type>)`），下轮按学生类型召回 top-k 注入学生提示词（详见 04-memory）。
- Node BFF 集成（`AGENT_RUNTIME=python`）：
  - `server/classroom/pythonClassroomRuntime.ts`：Node `ClassroomState` → Python `stateSummary`；Python `plan/reactions` → Node `ClassroomOrchestrationPlan` / `StudentReaction`；trace 映射为 `AgentTraceStep`；
  - `classroomService.teacherSpeak` 在 python 模式下先走 Python，失败自动回退 Node 原链；`applyAgentReactions` 把外部反应落回学生记忆/状态/指标；
  - `/api/classroom/control` 与 MCP `control_classroom` 在 python 模式下同步到 Python 运行时；`AGENT_RUNTIME=node`（默认）完全走旧实现。

## 验证与指标

| 项目 | 结果 | 说明 |
|---|---|---|
| Python 单元测试（含课堂） | 7 个课堂用例全绿（全量 pytest 45 passed / 2 skipped） | mock LLM，不打真实 token；覆盖并行、pause/steer/clear、上限、LLM 失败回退、计划清洗、点名覆盖、重启后 checkpoint 恢复 |
| Node 契约测试 | 5 个用例全绿（`pythonClassroomRuntime.test.ts`） | 假 Agent 服务验证请求体、反应回落、plan/trace 映射、控制同步、服务不可达自动回退 |
| 真实本地模型冒烟 | 一轮 14.1s（qwen2.5:7b，1 名学生回应，其余 mock 环节同轮完成） | 输入“谁能说说分数表示什么？可以把一个整体平均分成几份呢？”，返回 `partial_answer`、`generationMode=llm`、`validationPassed=true`，并生成 `no_response` 事件（仅 1 人有效回应）与 1 条观察提示 |
| 控制同步 | pause/resume/steer 后 Python session state 的 `control.directives` 与 Node 一致 | 通过 `/agent/classroom/sessions/{id}/state` 校验 |
| 回退 | Python 服务不可达时 `teacherSpeak` 正常返回 Node 规则链结果 | 单测覆盖（`ECONNREFUSED`） |

真实冒烟一轮的 trace 节点：`retrieve → orchestrate → student_actor ×1 → observer`；本轮模型返回的学生回答：“我把一个蛋糕分成4份，每份是1/4，这样对吗？”（weak_student，partial）。

## 观察与结论

1. **LangGraph 的 checkpoint + interrupt 与课堂“暂停/调控”语义天然对应**：控制状态只存一份（Python 线程 state），Node 侧只同步业务时间线，避免双写状态。
2. **并行学生 Actor** 在单测中被验证确实并发（同一时刻活跃调用 ≥2）；本地 7B 模型在 Ollama 端可能串行执行，但图结构为并发做好了准备。
3. **输出清洗与回退是必须的**：mock 与真实模型都出现过非法/越界候选，白名单清洗保证前端契约稳定；LLM 不可用时既不抛错也能给出一致结构的课堂反应。
4. 本地 7B 模型一轮约 14s，主要耗时在 `orchestrate` 与 `student_actor`；真实课堂若部署可用更大模型或云端网关（契约不变）。

## 局限

- 尚无与 Node 规则/手写编排链的**同题对比**（样本只有 1 轮真实冒烟 + mock 单测），不能声称“质量提升”；
- 真实冒烟只覆盖 1 名学生回应的场景，未覆盖 3 人并行、长会话（>4 轮）摘要与跨会话记忆累积的真实模型表现；
- 摘要与记忆抽取会额外增加本地模型调用（摘要每 4 轮一次；记忆抽取为确定性、无额外 LLM 调用）。

## 下一步

- 用同一组课堂脚本分别跑 `AGENT_RUNTIME=node` 与 `python`，对比响应时长、事件命中、回答质量人工评分；
- 将 promptfoo orchestrator 用例扩到 python 运行时（HTTP provider），并覆盖 steer/点名/未处理事件场景；
- 在真实 3 人并行场景下测量本地模型并发收益。
