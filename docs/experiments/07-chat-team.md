# 实验 07：链路延迟 profiling 与主对话 A2A 多智能体协同

> 所有数据采集于本机 Ollama（`qwen2.5:7b` + `bge-m3`），零云端 token 成本。
> 目的：先量清楚主对话/课堂/教案的延迟大头，再做低风险优化；并把 A2A 从单 Agent
> 协议演示升级为「主对话里真实可见的多智能体并行协同 + 子智能体」。

## 1. 延迟 profiling

脚本：`scripts/experiments/latency_profile.mjs`（`npm run profile:latency`，`--chat-only` 只测主对话、`--model qwen2.5:14b` 换模型）。
原始数据：`docs/experiments/data/latency-profile.json`、`latency-profile-chat.json`。

| 链路 | 总耗时 | 分解 |
|---|---|---|
| 主对话（优化前） | 30–39s | headers 0.05–0.27s，TTFT 0.5–1.5s，回答生成 1.4–11.4s，**训练评价 25.6s** 阻塞在 done 前 |
| 课堂回合 | 14.6s | retrieve 0.2s、orchestrate 7.4s、student_actor 6.7s（两个学生并行分支各 2.7–7.3s） |
| 教案工作流 | 66.4s | draft 22s、critic 12s、revise 22s、复审 9s，四次串行 LLM 调用 |
| LLM 用量（按 task） | — | `chat.stream` 8.8s/次、`training.evaluation` 25.6s/次 |

**结论**：主对话体感瓶颈不是模型生成，而是回答流式完成后同步等待本地 7B 训练评价。检索与记忆加载都不到 0.3s，不是瓶颈。

### 低风险优化：answer_ready 提前解锁

- 服务端 `server/index.ts`：回答与引用落库后立刻发 `answer_ready` 事件，训练评价继续计算并以 `evaluation` / `evaluation_error` 事件异步推送；`writeSse` 增加连接已关闭的保护。
- 前端 `src/main.tsx`：`onAnswerReady` 收到即把消息置为 done 并解除输入阻塞；评价事件随后更新评价卡片；增加守卫避免旧请求收尾覆盖新请求状态。
- 复测（`latency-profile-chat.json`）：**体感解锁（answer_ready）平均 9.1s**（优化前 ~30s），done 仍约 39s，仅用于后台评价落库。不改模型、不改 prompt、不降低评价质量。

## 2. 主对话 A2A 多智能体协同

### 设计取舍

- **触发**：确定性启发式 `shouldUseTeamCollaboration`——显式「多智能体 / 多个老师 / 一起看看」，或「教学线索词 + 深问句（设计/怎么/如何/分析/建议…）」，或长问题（≥60 字）含教学线索词。简单问答不触发，避免把 9s 体感拉回 30s+。可用 `AGENT_A2A_CHAT_TEAM_ENABLED=0` 关闭、`AGENT_A2A_CHAT_TEAM_MIN_CHARS` 调阈值。
- **三个子智能体**：学情分析（用户画像 + 长期记忆 + LLM 整理）、教研评审（目标/活动/评价/可操作性四维要点）、资源检索（RAG + 外部 MCP + 记忆引用，纯检索不调 LLM）。职责不重叠，各自有确定性回退。
- **真并行**：Python `asyncio.gather` 同时执行三个子任务，每个子是独立 A2A Task（共享 TaskStore，可用 `tasks/get` 查询），Task metadata 暴露 `subtasks` 状态供 BFF 轮询；聚合 Artifact 含结构化 `data` 与 Markdown `text`。
- **主对话可见**：BFF 非阻塞 `message/send` + 轮询，进度经 SSE `agent_event` 推送；前端消息卡片展示三个子智能体状态、摘要与耗时，完成后自动折叠。聚合 context 注入回答 prompt，运行诊断写入 `a2a.chat_team` 轨迹。
- **边界**：子智能体是同一 Python Agent Service 内的 A2A Task，不是跨进程远程 Agent；Task 存内存（TTL 1h）；本地 7B 并发三路时延迟仍高，属于「用延迟换多角度依据」的显式取舍。

### 端到端结果

脚本：`scripts/experiments/chat_team_e2e.mjs`（`npm run eval:chat-team`），独立端口 18795/18794，需本机 Ollama。
原始数据：`docs/experiments/data/chat-team-e2e.json`。

- Agent Card 技能：`lesson_review, chat_team, student_analyst, lesson_critic, resource_scout`（5 个）。
- 复杂教学问题：SSE `agent_event` 4 次（3 次进度 + 1 次 final，无重复）；三个子智能体 **0.26s 同时进入 working**（真并行派发），0.76s 资源检索完成、21.64s 教研评审完成、29.8s 学情分析完成并聚合；回答引用了聚合 context（1272 字）。
- 简单问题「你好」：`agent_event` 0 次，不触发协同。
- 运行诊断：`a2a.chat_team` 成功记录，轨迹含 `a2a.chat_team` + 3 条 `subagent.*`。
- 代价：触发协同的整轮 `answer_ready` 约 65–74s（协同 21–30s + 本地 7B 基于更长 context 生成长回答），明显慢于未触发的 9s。这是自动触发策略的成本，已如实记录；如需更快可关闭协同或换更小/更快模型。
- e2e 断言（`npm run eval:chat-team`）覆盖：Agent Card 技能、三子任务同时 working、单次 final、运行记录成功、简单问题不触发，全部通过。

### 回归验证

- Python：`96 passed / 2 skipped`（`tests/test_a2a_team.py` 4 例：barrier 验证真并行、LLM 失败回退规则、Agent Card 技能暴露、未注入编排器时回退评审 Agent）。
- Node：`test:ai` 61 passed（新增复杂度判定与 `runA2aTeam` 轮询/解析 2 例）。
- 构建：`npm run build` 通过。
