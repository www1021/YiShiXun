# 易师训 Zhijiaoxun

面向师范生教学能力成长的多智能体实训平台 —— 从对话开始训练，从证据形成成长。

## 项目简介

易师训以师范生真实教学过程为训练对象，通过多智能体技术串联「教案 — 说课 — 模拟课堂 — 实习反思」全链路实训。每一次训练都会产生结构化数据，每一份数据都沉淀为可追溯的成长证据，实现「可复现、可汇聚、可复盘」的教学能力培养闭环。

## 核心功能

- 模拟课堂：多智能体学生实时参与课堂，支持跑题、插嘴、纪律等课堂事件的触发与处理，教师以真实输入完成事件闭环；系统提供拟稿预览、点名路由与控场提醒，坚持「系统不替教师发言」的交互原则。
- 说课训练：阶段结构检测，研究员、教研员、专家多角色提问，追问应答与答辩，自动生成训练报告。
- 教案模块：教案生成、诊断、优化与 docx 导出全闭环。
- 实习反思：基于课堂观察证据的反思生成、诊断与优化。
- 成长档案与看板：汇聚四类训练，自动生成多维度诊断报告（提问、语言、控场、应变、公平等维度），形成成长趋势。
- 知识库：课件与文档上传、检索与引用。
- 易班生态联动：易班优课、易班实践、易班社群的场景接入展示。

## 技术栈

- 前端：React 19 + Vite 6 + TypeScript
- 后端：Express 5 + TypeScript（tsx watch 热更新）
- 实时通信：WebSocket
- 存储：better-sqlite3 本地数据库
- AI 能力：统一模型网关（`server/ai/gateway.ts`）接入多家大模型与语音服务（通义千问、MiniMax、小米 MIMO、讯飞语音、可选 Ollama），统一超时/重试/回退/用量统计；训练评价采用 **LLM 评委**（rubric 追问证据 + 严格 JSON 校验 + 修复重试），不再使用关键词规则打分。
- Agent Runtime（Python）：`agent-service/` 独立服务（FastAPI + LangGraph + qdrant-client + pytest + ruff），承载 RAG 2.0、课堂多智能体图（`app/graphs/`）、长期记忆/摘要、备课工作流、Pydantic 工具注册表（`app/tools/`）与 MCP Client；checkpoint / 长期记忆 / 索引元数据统一落在 `agent_runtime.db`；Node BFF 通过 `AGENT_RUNTIME=node|python` 开关切换，Python 不可用时自动回退旧链。
- 向量库：Qdrant（`QDRANT_MODE=server` 走 Docker `docker compose up -d qdrant` :6333；`QDRANT_MODE=local` 本地文件模式无需容器）+ SQLite FTS5 混合检索；本地 embedding 为 Ollama `bge-m3`（1024 维），本地课堂/教案模型为 Ollama `qwen2.5:7b`，全程零云端 token 成本。
- 可观测性：Node 与 Python 两侧均接入 Langfuse（traces / generations / prompt management / datasets）；Python 侧未配置 `LANGFUSE_*` 时全部 no-op，不影响本地运行。

## 模型网关与 LLM 评委

- **统一协议层**：`server/ai/providers.ts` 同时实现 OpenAI 兼容与 Anthropic Messages 两套协议（非流式 + SSE 流式），屏蔽 Qwen / MiniMax / MiMo / Ollama 的接口差异。
- **可靠性与回退**：`server/ai/gateway.ts` 统一超时、指数退避重试（仅超时/网络/408/409/425/429/5xx；401/403/400 不重试）、跨服务商回退链，并记录每次尝试。
- **用量可观测**：每次调用写入 SQLite（provider / model / 延迟 / tokens / 是否估算 / 是否回退），同时挂到 Langfuse generation；`GET /api/ai/usage` 返回按服务商、按任务聚合与 p50/p95，`GET /api/ai/providers` 查看可用服务商。
- **LLM 评委**：`server/ai/judge.ts` + `server/evaluationService.ts` 按量规对训练记录评分，要求每个维度引用原文证据，输出严格 JSON；结构不合法自动修复重试一次，仍失败则明确报错而不是退回规则打分。评价结果附带 `evaluator`（服务商/模型/量规版本/token 用量/预检统计）并持久化。
- **规则前置门禁**：`server/ai/precheck.ts` 在调用评委前做确定性校验（是否为空、有效字符是否过短、是否重复灌水、是否缺少教师/学员输入），不通过直接返回 `invalid_input`（HTTP 422）且不消耗任何模型 token；通过后语义质量才交给 LLM 评委。前端评价卡片会展示预检通过信息，评委失败时展示 `evaluation_error` 原因。
- **工具调用 Agent Loop**：`server/ai/toolLoop.ts` 在网关之上实现 Function Calling 循环（同时适配 OpenAI `tools/tool_calls` 与 Anthropic `tools/tool_use/tool_result`）：参数 JSON 解析 + JSON Schema 确定性校验，未知工具/参数非法/执行异常都作为结构化错误回传模型让其自纠，带 `maxSteps`、单步超时、结果截断与 AbortSignal；每次运行的工具调用轨迹写入 `data/agent-runs.db`，`GET /api/ai/agent-runs` 可查。
- **课堂调度智能体**：`server/classroom/classroomOrchestratorAgent.ts` 用工具调用决定本轮应答学生（`select_responders`，限名单内 1–3 人）、是否触发课堂事件（`trigger_classroom_event`，去重且每轮最多一个）、观察提示（`add_observer_tip`）；工具层做状态约束校验，未配置模型或调用失败时自动回退到原规则引擎，规则仍作为确定性护栏。
- **学生行为蓝图**：每个虚拟学生除类型/性格外还带有 `behaviorBlueprint`（目标、触发条件、表达风格、发言策略），同时进入调度智能体选人上下文与学生 Agent 提示词，让学生回应由稳定的行为规则驱动，而不是一次性随机生成。
- **课堂调控（暂停 / 继续 / steer）**：`POST /api/classroom/control` 支持 `pause`、`resume`、`steer`、`clear_steer`。暂停后 `teacher-speak` / `action` 返回 409 且不调用模型；调控指令持久化在课堂状态（最多 5 条），下一轮教师发言起以最高优先级注入调度智能体 prompt，并作为硬性约束附加到学生 Agent prompt（不得改写 `answerQuality` 等硬约束）。前端提供「课堂调控」面板展示状态与已生效指令。
- **MCP Server（`/mcp`）**：`server/mcp/classroomMcp.ts` 基于官方 `@modelcontextprotocol/server`（v2）+ `@modelcontextprotocol/node` 以无状态 Streamable HTTP 暴露 7 个工具：`list_classroom_sessions`、`get_classroom_state`、`get_classroom_timeline`、`control_classroom`、`search_knowledge`、`list_agent_runs`、`get_ai_usage`，复用应用内真实服务，外部 Agent 可通过标准 MCP 查询课堂、检索知识库、查看轨迹，甚至暂停/调控模拟课堂。
- **Prompt 管理（Langfuse）**：`server/ai/prompts.ts` 让评委与调度智能体的 system prompt 优先从 Langfuse Prompt Management 按名称 + label 拉取（带本地 TTL 缓存、超时与内置文案兜底），支持版本灰度/回滚；未配置或拉取失败时不影响业务，`LANGFUSE_PROMPT_MANAGEMENT=off` 可强制使用内置文案。
- **Agent 评测（promptfoo）**：`evals/` 下四套 YAML 评测直接调用生产代码路径——`judge`（规则预检 / 六维评委 / evidence）、`orchestrator`（工具调用选人/事件/提示上限/点名/steer/既有事件去重共 6 例）、`rag`（混合检索拒答与引用）、`tool`（`runToolAgent` 必须调计算器并算对）；`npm run eval:validate` 校验全部配置，`eval:judge` / `eval:orchestrator` / `eval:rag` / `eval:tool` 分别运行。评测默认关闭遥测且不使用缓存。

## Agent Service（Python · LangGraph · RAG · 记忆 · 工作流）

> 设计取舍、接口清单与 mermaid 架构/时序图见 [`docs/architecture.md`](docs/architecture.md)；每项实验的假设、指标、局限见 [`docs/experiments/`](docs/experiments/)；面试一页纸见 [`docs/interview-notes.md`](docs/interview-notes.md)。

| 能力 | 实现 | 关键结果（如实记录） |
|---|---|---|
| RAG 2.0 | 清洗（零宽字符/页码/页眉页脚/SimHash 近重复）→ 结构感知父子切片（1200/400，句级 15% overlap，表格独立）→ bge-m3 → Qdrant + SQLite FTS5 混合检索（BM25/dense 并行 → RRF k=60 → 拒答阈值 → MMR）→ citations | 24 条中文黄金集：Recall@3 88.9%→**100%**、Recall@5 94.4%→**100%**、MRR@5 0.817→**0.907**、nDCG@5 0.849→**0.931**、无答案拒答 16.7%→**100%**、误拒 0%；平均延迟 0.15ms→49.9ms（本地 bge-m3） |
| 课堂多智能体（LangGraph） | 回合子图 `retrieve → orchestrate → Send 并行 student_actor ×N → observer`；线程图 `interrupt/resume` + `AsyncSqliteSaver`（thread_id=sessionId）；暂停/继续/steer 注入提示词；LLM 失败确定性回退；输出白名单清洗 | pytest 课堂 7 例 + Node 契约 5 例全绿（并行、pause/steer/clear、上限、回退、plan 清洗、点名覆盖、checkpoint 重启恢复、服务不可达回退）；真实模型 A/B（3 轮同题脚本，qwen2.5:7b，node vs python）：node 均轮 19.7s / 9 条回应（8 LLM + 1 规则），python 修复后 11.6s / 6 条全 LLM；盲评 node 2:1 python（n=3 仅作弱信号；首轮曾暴露 python 调度只选 1 人且内容带姓名前缀，修提示词与清洗后覆盖多类型学生） |
| 长期记忆 + 摘要 | LangGraph `AsyncSqliteStore`（按 `student_type` 命名空间）；每轮确定性写入表现记忆，置信度过滤/去重/容量淘汰；按类型召回 top-k 注入学生提示词；每 4 轮增量摘要注入调度提示词，失败确定性回退；可查/可删/可清空 | pytest 记忆 7 例 + HTTP 端到端 1 例全绿；真实模型记忆开/关 A/B（3 轮点名脚本）：盲评 2:1 偏向开记忆、平均延迟无显著差异（5.59s vs 5.74s）、注入 3/3 轮；n=3 弱信号，不宣称稳定收益 |
| 备课工作流 | `retrieve → draft → critic →（低于阈值且轮次<上限）revise → critic`，带 trace 与 SSE 进度；Node `generate` 路径在 python 模式下接入并映射回现有 `LessonPlanDraft`，失败回退原链 | pytest 4 例 + Node 契约 3 例全绿（修订闭环/免修订/模板回退/SSE）；真实模型 A/B（3 课题，qwen2.5:7b）：默认阈值 80 时 7B 评委打分 80–85 从不触发修订；阈值调到 85 触发 3/3 修订，平均 4 次调用 102.5s vs 单次 35.0s，盲评单次 2:1 闭环（均分 86.7 vs 85.0）→ **未验证出质量提升，保留默认阈值并如实记录** |
| MCP Client | Python 官方 `mcp` SDK `Client(url)` 连接 Node `/mcp`，提供 `/agent/mcp/tools` 与 `/agent/mcp/call` | 真实联调：列出 Node 7 个工具并成功调用 `list_classroom_sessions`；`MCP_NODE_INTEGRATION=1` 时可复现 |

```bash
# 依赖与环境
npm install
uv sync --directory agent-service
docker compose up -d qdrant          # Qdrant :6333
ollama pull bge-m3 && ollama pull qwen2.5:7b
npm run rag:reindex                   # Node knowledge.db -> Python RAG 索引

# 开发（Node BFF :8787 + Vite :5173 + Python Agent :8790）；默认 AGENT_RUNTIME=node，启用 python 在 .env 设置
npm run dev

# 测试
npm run test:agent                    # pytest（mock LLM，0 token）
npm run test:ai                       # Node AI 单测（含契约/回退/控制/教案适配）
RAG_QDRANT_INTEGRATION=1 uv run --directory agent-service pytest tests/test_qdrant_integration.py
MCP_NODE_INTEGRATION=1 uv run --directory agent-service pytest tests/test_mcp_client.py

# 评测
npm run eval:validate
npm run eval:rag                      # 需先启动 Qdrant + Ollama + Agent Service
uv run --directory agent-service python scripts/rag_eval.py   # 黄金集聚合指标

# 真实模型 A/B（需 Ollama；原始数据与结论见 docs/experiments/）
# 课堂：分别以 AGENT_RUNTIME=node / python 启动 Node 服务后各跑一次
npx tsx scripts/experiments/classroom_ab.ts
uv run --directory agent-service python scripts/classroom_judge.py   # 两次课堂记录盲评
uv run --directory agent-service python scripts/lesson_ab.py         # 备课单次 vs 反思闭环
uv run --directory agent-service python scripts/memory_ab.py         # 记忆开 vs 关

# Langfuse（可选，需 LANGFUSE_PUBLIC_KEY/SECRET_KEY）：同步 RAG 黄金集 dataset 并跑 experiment
uv run --directory agent-service python scripts/langfuse_datasets.py --sync --run
```

```bash
# 运行网关、评委、MCP、课堂调控单测（本地 mock HTTP / 内存传输，不消耗真实 API Token）
npm run test:ai

# 校验 / 运行 promptfoo 评测（需要先配置模型服务商）
npm run eval:validate
npm run eval:judge
npm run eval:orchestrator
```

## 快速开始

环境要求：Node.js 20+（推荐 22）；使用 Agent Service 时另需 Python 3.12+ / uv、Ollama（bge-m3、qwen2.5:7b）与 Docker（Qdrant）。

```bash
npm install
cp .env.example .env   # 按需填写模型服务的 API Key；本地 Agent 全链路可零云端 Key 运行
npm run dev
```

启动后：

- 前端：http://127.0.0.1:5173
- 后端：http://127.0.0.1:8787
- 健康检查：GET /api/health（含 `agentRuntime`）、GET /api/agent/status（Python Agent 探活）
- Python Agent Service：http://127.0.0.1:8790（OpenAPI 文档 `/docs`，健康检查 `/health`）
- MCP 端点：http://127.0.0.1:8787/mcp（Streamable HTTP，无状态）

## 目录结构

```
src/          前端页面与组件（React + TypeScript）
server/       后端服务（Express + TypeScript）
server/ai/    模型网关、工具调用循环、LLM 评委、规则预检、Prompt 管理、用量/轨迹存储
server/mcp/   MCP Server（虚拟课堂与知识检索工具）
agent-service/ Python Agent Service（FastAPI + LangGraph：graphs/ 课堂与备课图、rag/、memory/、tools/、mcp_client/、observability.py；含 pytest/ruff/scripts）
scripts/experiments/  课堂 A/B 脚本（真实模型，HTTP 调 Node BFF）
evals/        promptfoo 四套评测配置、自定义 provider、RAG 黄金集（评测复用生产代码）
docs/         设计文档（architecture.md / interview-notes.md / experiments/* 复盘与 data/ 原始结果）
docker-compose.yml  Qdrant 向量库编排
data/         本地数据库目录（运行时自动生成，不入库）
generated/    训练成果导出目录（运行时自动生成，不入库）
```

## 说明

- `.env` 包含模型服务密钥，不随仓库分发，请从 `.env.example` 复制生成。
- 构建产物可通过 `npm run build` 重新生成。
- `/mcp` 与 `/api/classroom/control` 为本地开发/演示端点，当前未接入登录鉴权，请勿直接暴露公网；上线前需补充鉴权、Host/Origin 校验与速率限制。
