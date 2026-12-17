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
- Node 课堂链路 LLM 超时改为可用 `CLASSROOM_LLM_TIMEOUT_MS` 统一放大（默认仍保留原短超时：学生回答 4.5s / 调度 6s / 观察 8s），便于用本地 Ollama 做真实 A/B。

## 验证与指标

| 项目 | 结果 | 说明 |
|---|---|---|
| Python 单元测试（含课堂） | 7 个课堂用例全绿（全量 pytest 45 passed / 2 skipped） | mock LLM，不打真实 token；覆盖并行、pause/steer/clear、上限、LLM 失败回退、计划清洗、点名覆盖、重启后 checkpoint 恢复 |
| Node 契约测试 | 5 个用例全绿（`pythonClassroomRuntime.test.ts`） | 假 Agent 服务验证请求体、反应回落、plan/trace 映射、控制同步、服务不可达自动回退 |
| 真实本地模型冒烟 | 一轮 14.1s（qwen2.5:7b，1 名学生回应，其余 mock 环节同轮完成） | 输入“谁能说说分数表示什么？可以把一个整体平均分成几份呢？”，返回 `partial_answer`、`generationMode=llm`、`validationPassed=true`，并生成 `no_response` 事件（仅 1 人有效回应）与 1 条观察提示 |
| 控制同步 | pause/resume/steer 后 Python session state 的 `control.directives` 与 Node 一致 | 通过 `/agent/classroom/sessions/{id}/state` 校验 |
| 回退 | Python 服务不可达时 `teacherSpeak` 正常返回 Node 规则链结果 | 单测覆盖（`ECONNREFUSED`） |

真实冒烟一轮的 trace 节点：`retrieve → orchestrate → student_actor ×1 → observer`；本轮模型返回的学生回答：“我把一个蛋糕分成4份，每份是1/4，这样对吗？”（weak_student，partial）。

## 真实模型 A/B：Node 运行时 vs Python 运行时（2026-12-17）

**设置**：同一份课堂脚本（小学数学三年级《分数的初步认识》，3 句教师提问），通过 HTTP 打给两种模式启动的 Node BFF（`AGENT_RUNTIME=node` / `python`），对话模型均为本地 Ollama `qwen2.5:7b`（`LLM_DEFAULT_PROVIDER=ollama` 走 OpenAI 兼容网关，`CLASSROOM_LLM_TIMEOUT_MS=60000`，`LLM_MAX_RETRIES=0`）。脚本 `scripts/experiments/classroom_ab.ts`，原始结果 `docs/experiments/data/classroom-{node,python}.json`，盲评脚本 `agent-service/scripts/classroom_judge.py`。

**首轮暴露的问题（修复前）**：Python 运行时 3 轮都只选了 1 名学生，且连续选中同一位调皮学生（`naughty_student/off_topic`）或沉默学生（`silent_student`），回答内容还带“王子涵：”姓名前缀；Node 每轮 2–3 人、覆盖不同水平且回答切题。定位为 Python 调度提示词对“未被点名时选几人、如何轮换”的约束弱于 Node 的工具 schema 循环，且回答清洗未去姓名前缀。**修复**：`ORCHESTRATOR_SYSTEM` 明确“提问/追问通常选 2–3 人、覆盖不同水平、优先最近未发言者”，提示词补充“最近已发言学生”，`sanitize_student_answer` 剥离姓名前缀。

| 指标（3 轮合计） | node | python（修复前 v0） | python（修复后） |
|---|---|---|---|
| 平均每轮耗时 | 19.7s | 7.8s | 11.6s |
| 学生回应条数 | 9 | 3 | 6 |
| LLM 生成回应占比 | 8/9 = 88.9%（1 条规则回退） | 3/3 = 100% | 6/6 = 100% |
| 契约校验通过率 | 100% | 100% | 100% |
| 回答质量分布 | correct 3 / partial 5 / off_topic 1 | off_topic 2 / silent 1 | partial 3 / correct 1 / off_topic 1 / misconception 1 |
| 每轮回应人数 | 3 / 3 / 3 | 1 / 1 / 1 | 2 / 2 / 2 |
| 盲评（同模型匿名对比，3 轮） | node 2 : python 1 | — | — |

**原始数据**：`docs/experiments/data/classroom-python-v0.json`（修复前）、`classroom-node.json`、`classroom-python.json`、`classroom-judge.json`。

**观察**：

1. **真实 A/B 抓到了单测抓不到的问题**：mock 单测下调度“合法”就通过，真实 7B 模型却会只选 1 人并连续选中同一调皮学生；修提示词 + 清洗后覆盖了学优/薄弱/沉默/误解等不同类型学生，说明评测必须跑真实模型。
2. **Python 运行时更快但参与面更小**：11.6s vs 19.7s 主要因为 Python 每轮选 2 人且无 Node 工具循环的额外步骤；Node 每轮 3 人、回答更切题，盲评 2:1 小胜（n=3，仅参考）。
3. **修复后仍有 7B 质量问题**：沉默学生连续两轮给出相同回答（“我不太确定，看看其他同学怎么说。”），`naughty_student` 在追问轮提及下一问题内容；后续可在学生提示词加入“避免重复此前表述”，或换更大模型。

## 观察与结论

1. **LangGraph 的 checkpoint + interrupt 与课堂“暂停/调控”语义天然对应**：控制状态只存一份（Python 线程 state），Node 侧只同步业务时间线，避免双写状态。
2. **并行学生 Actor** 在单测中被验证确实并发（同一时刻活跃调用 ≥2）；本地 7B 模型在 Ollama 端可能串行执行，但图结构为并发做好了准备。
3. **输出清洗与回退是必须的**：mock 与真实模型都出现过非法/越界候选，白名单清洗保证前端契约稳定；LLM 不可用时既不抛错也能给出一致结构的课堂反应。
4. 本地 7B 模型一轮约 14s，主要耗时在 `orchestrate` 与 `student_actor`；真实课堂若部署可用更大模型或云端网关（契约不变）。

## 局限

- 真实 A/B 样本小：1 个课题 3 轮 × 单次运行，未固定随机种子/做多次重复，盲评由同一 7B 模型担任（存在自评与位置偏好，已奇偶轮交换 A/B），**只能作为方向性信号，不能下统计结论**；
- 未在真实模型下覆盖 steer/点名/暂停恢复、>4 轮摘要与跨会话记忆累积（这些目前只有 mock 单测）；
- 摘要每 4 轮会多一次 LLM 调用；记忆抽取为确定性、无额外 LLM 调用。

## 下一步

- 扩到 3–5 个课题 / 每课题重复 3 次，固定温度与种子，引入独立更强模型或人工 rubric 复核盲评；
- 把 python 运行时接入 promptfoo HTTP provider，覆盖 steer/点名/未处理事件场景；
- 修复沉默学生重复回答：学生提示词补充“不要重复上一轮原话”，必要时把最近发言更完整地注入学生提示词。
