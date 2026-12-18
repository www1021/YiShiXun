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
- 复杂教学问题：SSE `agent_event` 4 次（3 次进度 + 1 次 final，无重复）；三个子智能体 **0.24s 同时进入 working**（真并行派发），1.75s 资源检索完成、17.93s 教研评审完成、22.75s 学情分析完成并聚合；回答引用了聚合 context（793 字）。
- 简单问题「你好」：`agent_event` 0 次，不触发协同。
- 运行诊断：`a2a.chat_team` 成功记录，轨迹含 `a2a.chat_team` + 3 条 `subagent.*`。
- 代价：触发协同的整轮 `answer_ready` 约 65–74s（协同 21–30s + 本地 7B 基于更长 context 生成长回答），明显慢于未触发的 9s。这是自动触发策略的成本，已如实记录；如需更快可关闭协同或换更小/更快模型。
- e2e 断言（`npm run eval:chat-team`）覆盖：Agent Card 技能、三子任务同时 working、单次 final、运行记录成功、简单问题不触发，全部通过。

### 回归验证

- Python：`96 passed / 2 skipped`（`tests/test_a2a_team.py` 4 例：barrier 验证真并行、LLM 失败回退规则、Agent Card 技能暴露、未注入编排器时回退评审 Agent；本轮新增 streamLog 断言）。
- Node：`test:ai` 新增结构化判定（`explainTeamTrigger`）与判定记录 store 测试。
- 构建：`npm run build` 通过。

## 3. 触发判定可观测与误触发率

协议演示容易停留在「能触发」，但阈值好不好需要证据。本节把判定从布尔升级为可解释、可记录、可评测。

### 结构化判定（`explainTeamTrigger`）

`shouldUseTeamCollaboration` 改为布尔薄包装，核心是 `explainTeamTrigger(text)`：返回 `{ triggered, rule, signals }`，`rule` 标明命中哪条规则（explicit / teaching_deep_question / long_teaching / memory_instruction / too_short / no_teaching_hint / shallow_question / disabled），`signals` 保留长度、是否显式指令、是否含教学词、是否深问句、阈值等，便于定位「为什么触发/没触发」。阈值仍可用 `AGENT_A2A_CHAT_TEAM_ENABLED` / `AGENT_A2A_CHAT_TEAM_MIN_CHARS` 覆盖。

### 运行期记录（`teamTriggerStore`）

- 每次主对话都写一条判定（含未触发），存 `data/team-triggers.db`（可用 `TEAM_TRIGGER_DB_PATH` 改路径）；**只存问题 hash + 长度，不存原文**（隐私友好，也够用于阈值分析）。协同完成后回填 outcome（子任务成功数、context 长度、延迟）。
- `GET /api/ai/team-trigger-stats` 暴露判定总数、触发/跳过数、触发率、规则分布，以及**空产出率**（触发了但 context 为空 / 全失败 / 状态 failed）。
- **严格区分两个指标**：空产出率只是「这次协同白跑了」的代理信号，**不是误触发率**——真误触发（问题本不该触发）必须由人工标注判定，见下节。文档与端点注释都写明了这一点，避免自证式指标。

### 误触发率评测（golden 集，确定性、零 token）

脚本：`npm run eval:team-trigger`（`scripts/experiments/team_trigger_eval.mjs`），标注集 `docs/experiments/data/team-trigger-golden.json`（30 条：显式指令、复杂教学设计、简单问候、单句事实、含教学词但无需协同、长闲聊、学科情感分析等边界）。标注依据是**产品价值**（该问题是否同时需要学情/评审/资源三个视角），不是照抄关键词规则，否则无法量出规则自身的误判。

原始数据：`docs/experiments/data/team-trigger-eval.json`。结果：

| 指标 | 值 | 说明 |
|---|---|---|
| TP / FP / TN / FN | 12 / 3 / 14 / 1 | — |
| **误触发率 FPR** | **0.176** | 不该触发却触发的比例（严格定义） |
| 漏触发率 FNR | 0.077 | 该触发却漏掉 |
| precision / recall | 0.8 / 0.923 | — |
| accuracy | 0.867 | — |

- 首轮 FPR 为 0.235，暴露出一个**真实逻辑错误**：句首「帮我记一下…」这类显式记忆指令（已有专用写入链路）被 `帮我` 命中深问词而误触发协同。修复方式是在判定中优先排除句首记忆指令（与 Python `extract.py` 的 `_REMEMBER_RE` 对齐），FPR 降到 0.176。这个修复有独立理由，不是为刷标注集。
- 剩余 3 条误触发是「帮我设计一个课堂导入活动」与两条长闲聊（含教学词 + `怎么`），属于标注边界争议；**如实保留，不再调规则**，避免过拟合 30 条小样本。要进一步降 FPR 应先扩标注集，而不是继续改规则。
- 评测用 tsx 子进程直接调用 `explainTeamTrigger`，保证量的是线上同一份规则，不存在评测实现与生产实现漂移。

## 4. 协同流式输出（降低等待体感）

**问题**：协同阶段（21–30s）前端只看到状态圆点、没有文字，是「黑盒等待」；回答要等协同全部完成才开始流式。总时长不变，但等待期体验差。

**做法**：Python `team.py` 在每个子任务**开始**和**完成/失败**时各写一条 `streamLog`（`{ skill, name, phase, text, timestamp }`），存进 Task metadata。BFF `runA2aTeam` 的轮询签名纳入 `streamLog.length`，`onProgress` 回调携带完整日志，经 SSE `agent_event.streamLog` 增量推送。前端 `TeamCollaborationView` 新增 `streamLog` 字段，在消息卡片里按时间线渲染「开始…/完成…」文字（带 phase 颜色），`aria-live` 播报。

**效果**（e2e 实测时间线）：

```
[0.24s] 3 条 start 文字同时出现（三个子智能体启动）
[1.75s] 资源检索完成  → streamLog 4 条
[17.93s] 教研评审完成 → streamLog 5 条
[22.75s] 学情分析完成、聚合 → streamLog 6 条
```

子任务一启动（0.24s）就能看到「开始读取画像与长期记忆 / 开始教研评审 / 开始检索依据」，随后各子任务完成即时显示其结论摘要——把 22s 空白等待变成逐条可见进展。**注意这不缩短总时长**（协同本身仍需 ~23s，本轮 `answer_ready` 约 55s），改善的是体感与可解释性；这一点如实记录，不包装成「加速」。

**验证**：`tests/test_a2a_team.py` 断言每个子任务各写 start + completed 两条（共 6 条）；`a2aClient.test.ts` 断言 streamLog 经 `onProgress` 增量透传（首次 1 条、最终 2 条）；`chat_team_e2e.mjs` 断言首条进度含 ≥3 条 start 文字、final 含 6 条（3 start + 3 completed）并输出时间线。
