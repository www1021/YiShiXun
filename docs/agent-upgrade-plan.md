# YiShiXun Agent 化改造规划（对标「智能体开发 AI Agent」JD）

> 目标岗位：深圳市锐明像素科技 · 智能体开发（AI Agent）
> 改造目标：把 YiShiXun 从「教师培训应用 + 内置若干 LLM 调用」升级为
> **「可复用的 Agent Runtime + 第一个垂直落地场景（教师培训）」**，
> 让 RAG、LangGraph、多智能体、记忆、评测、MCP 每一条 JD 关键词都有**真实代码 + 可量化证据 + 可讲清的取舍**。

---

## 1. JD 拆解 × 现状盘点

| JD 要求 | 关键词 | 现状（2026-12） | 差距 | 改造后怎么答 |
|---|---|---|---|---|
| 大模型接入 / Prompt 工程 | 多模型、降级、Prompt 版本 | ✅ 统一网关（OpenAI/Anthropic 协议、多 provider 降级、流式、usage/延迟统计）；Langfuse Prompt Management + 回退；**Prompt 版本 A/B 已完成**（实验 05：调度 v0→v1、评审 v1→v2） | 已补：版本化对比报告 | 用实验 05 的客观指标/分差说明 prompt 迭代收益 |
| 工具调用与稳定性 | Function Calling、参数校验、自纠 | ✅ 手写 `toolLoop`（JSON Schema 校验、错误回传自纠、trace） | 手写循环非框架；缺稳定性指标 | LangGraph 工具节点 + Pydantic schema + 自纠 ≤2 次；统计工具成功率/校验失败率/步数分布 |
| RAG 知识库 | 清洗、切片、向量库、召回链路 | ⚠️ 仅 FTS5(BM25) + 固定 900/140 字符窗口切片 + 关键词兜底打分；**无向量、无清洗、无 rerank、无拒答、无引用评测** | **最大短板** | 全链路重构：清洗 → 结构感知父子切片 → bge-m3 → Qdrant 混合检索（BM25+dense+RRF+rerank）→ 拒答/引用；黄金集指标对比 |
| LangGraph / AutoGen、多轮对话、任务规划、记忆管理 | 图编排、checkpoint、HITL、记忆 | ⚠️ 单轮手写编排（orchestrator 选人 + 学生/观察员角色）+ 会话内 timeline；无图状态机、无 checkpoint、无跨会话长期记忆 | 缺框架级编排与记忆 | LangGraph `StateGraph` + `Send` 并行 + `interrupt/resume` + `SqliteSaver` + 长期记忆 Store |
| 任务工作流编排 / POC 验证 | 条件分支、回环、SSE 进度 | ⚠️ 教案/反思是串行生成，无「生成→评审→修订」闭环 | 中等 | 备课子图：retrieve → outline → draft → critic →（低于阈值且轮次<2）revise 回环，SSE 推进度 |
| 测试用例、效果评测、问题复盘、持续迭代 | 评测集、回归、复盘记录 | ✅ promptfoo 两套配置（评委 3 例 + 调度 2 例）+ 本地 mock 跑通 | 缺 RAG/工具/多智能体评测；缺复盘文档 | 四套评测配置 + 黄金集 + `docs/experiments/*.md` 复盘记录 |
| MCP 协议、多智能体协作、可复用组件 | MCP、A2A | ✅ Node 侧 MCP Server（`/mcp`，7 工具）；Python MCP Client 支持多服务器（内置 Node + 第三方官方 Filesystem MCP，stdio / HTTP 可配）；外部 MCP 教研资料已接入课堂/教案 retrieve 节点并进入教案引用；**A2A 最小 demo 已完成**（教研评审 Agent：Agent Card + JSON-RPC `message/send` / `tasks/get` + Task 生命周期 + Artifact，BFF 客户端调用并写入运行诊断） | 未组件化 | A2A 仅作协议演示（非产品主链路）；可抽 `agent-kit` 包 |
| 熟练 Python、异步编程 | FastAPI、asyncio、uv、pytest | ❌ 全项目 TS，无 Python 代码 | **硬门槛** | 新增 `agent-service/`：FastAPI + asyncio 并发检索/并行学生 + uv + pytest + ruff |
| 接口文档、开发说明 | OpenAPI、架构图 | ⚠️ README 较全，无 OpenAPI/时序图 | 小 | FastAPI 自动 OpenAPI `/docs`、mermaid 架构图、`docs/interview-notes.md` |
| 加分：前后端/业务落地/开源/竞赛 | 全栈、真实业务 | ✅ React+Express 全栈、真实教师培训场景、已有公开仓库 | 开源规范/CI 不足 | LICENSE + GitHub Actions（`test:ai` + `pytest` + `eval:validate`）+ README 指标化 |

**结论：** 最强的是「模型网关 + Prompt 管理 + MCP + 评测雏形」，最缺的是 **RAG 全链路（JD 第 2 条）** 和 **LangGraph 多智能体/记忆（JD 第 3 条）**，以及 **Python 信号（任职要求 2、3）**。改造资源应集中在这三块。

---

## 2. 技术路线选择

| 方案 | 做法 | 成本 | 对 JD 的匹配 | 结论 |
|---|---|---|---|---|
| A. 全量迁 Python | FastAPI 重写全部 23k 行后端 | 2–4 周，风险高，前端/导出/语音都要重验 | Python ✓，但白白丢掉已稳定的业务代码 | ❌ 不建议 |
| **B. Node BFF + Python Agent Runtime（推荐）** | Express 保留为业务 BFF/前端/导出/语音；新增 `agent-service/`（Python）承载 LangGraph 编排、RAG、记忆、MCP client | 中等，可增量、可回退 | Python ✓ LangGraph ✓ RAG ✓ 异步 ✓ 全栈 ✓；还能讲「业务与模型能力解耦」 | ✅ **推荐** |
| C. 纯 TS + LangGraph.js | 全部留在 Node，用 `@langchain/langgraph` | 最低 | LangGraph ✓，但 Python 仍是空白（任职要求里唯一写死的语言） | 备选（时间极紧时） |

**推荐 B**：两条服务用 HTTP/JSON 契约通信（内部端口，不对外），每个能力带 feature flag（`AGENT_RUNTIME=node|python`），旧链路随时可回退，产品不中断。

### 目标架构

```mermaid
flowchart LR
  FE["React 前端<br/>（基本不改）"] -->|REST / SSE| BFF["Node Express BFF<br/>server/（保留）"]
  BFF -->|"内部 HTTP<br/>AGENT_SERVICE_URL"| AG["Python Agent Service<br/>agent-service/ · FastAPI"]
  BFF -.->|"/mcp 已存在"| MCP["MCP Server<br/>7 个工具"]
  AG -->|"MCP Client"| MCP

  subgraph AGENT["agent-service（Python 3.13 / uv）"]
    G1["graphs/classroom_turn<br/>LangGraph StateGraph<br/>Send 并行 + interrupt/resume"]
    G2["graphs/lesson_workflow<br/>retrieve→draft→critic→revise"]
    R["rag/<br/>清洗 → 父子切片 → 索引 → 混合检索"]
    M["memory/<br/>checkpoint + 长期记忆 Store"]
    T["tools/ + mcp_client/"]
  end
  AG --- G1 & G2 & R & M & T

  R --> QD[("Qdrant<br/>local mode → 可切 server")]
  R --> BM[("SQLite FTS5<br/>BM25")]
  G1 --> M
  AG --> EMB["Ollama bge-m3<br/>本地 embedding"]
  AG --> LF["Langfuse<br/>traces / prompt / datasets"]
  BFF --- DB[("SQLite<br/>业务数据（不变）")]
  M --- RT[("agent_runtime.db<br/>checkpoint / 记忆 / 索引元数据")]
```

```
YiShiXun/
├─ server/                 # Node BFF（保留，新增 agent-service 代理层 + flag）
├─ src/                    # React 前端（不动架构，只加记忆/控制面板小改）
├─ evals/                  # promptfoo：judge / orchestrator / rag / tool 四套
├─ agent-service/          # 新增：Python
│  ├─ pyproject.toml       # uv 管理；fastapi uvicorn pydantic-settings langgraph
│  │                       # qdrant-client httpx mcp sqlalchemy? pytest ruff
│  ├─ app/main.py          # FastAPI，自动 /docs
│  ├─ app/observability.py # Langfuse traces / prompt management（无 key no-op）
│  ├─ app/graphs/          # classroom_turn.py classroom_thread.py lesson_workflow.py
│  ├─ app/rag/             # clean.py chunk.py embed.py index.py search.py eval
│  ├─ app/memory/          # checkpoint.py long_term.py summarize.py
│  ├─ app/tools/           # 工具定义（Pydantic）
│  ├─ app/mcp_client/      # 调 Node /mcp
│  ├─ tests/               # pytest（mock LLM，不打真实 token）
│  └─ scripts/             # reindex.py、rag_eval.py
└─ docs/                   # architecture.md、experiments/*.md、interview-notes.md
```

本机环境已确认：Python 3.13.12 ✓、uv ✓、Ollama ✓（`bge-m3`、`qwen2.5:7b`）、Node 22 ✓、Docker ✓（Qdrant 用 Docker 容器；`QDRANT_MODE=local` 可无容器切换，数据落本地文件）。

---

## 3. 分阶段改造清单

按每天有效 4–6 小时估算，总计约 **12–16 人日**；分为 3 个里程碑，每阶段都有独立可展示成果。

### M0 底座（0.5–1 天）
- `uv init agent-service`，FastAPI + pydantic-settings，`/health`；pytest + ruff 配置；`Dockerfile` 与 `docker-compose.yml` 可选（本机无 Docker，只做配置不验证）。
- Node：`AGENT_SERVICE_URL` 配置、统一代理函数（超时/错误映射）、`AGENT_RUNTIME=node|python` flag；`npm run dev` 用 concurrently 同时起 server/client/agent-service。
- LangGraph 最小图 + `SqliteSaver` 冒烟测试（mock LLM）。
- **验收**：`uv run pytest` 通过；`npm run test:ai` 30/30 不回归；Node 能探活 Python。

### M1 RAG 2.0（3–4 天）— 对应 JD 职责 2，权重最高
1. **数据清洗**：空白/乱码/页眉页脚/水印去噪、重复段落与近重复文档（SimHash）、过短块过滤；保留页码/标题路径。
2. **结构感知切片**：按 Markdown/PDF 标题层级切父块（~1000–1500 字），父块内再切子块（~300–500 字，overlap 10–15%）；表格独立成块并保留表头；每块带 metadata（`baseId/docId/subject/stage/headingPath/page/hash`）。
3. **索引**：`bge-m3`（1024 维，Ollama 本地，**0 token 成本**）批量异步编码 + hash 去重缓存 → **Qdrant**（`QdrantClient(path=...)` 本地模式，部署时改 URL 即切 server）；同时建 SQLite FTS5 做 BM25。
4. **召回链路**：BM25 与 dense 并行（`asyncio.gather`）→ **RRF** 融合（k=60）→ 可选 rerank（cross-encoder 或 LLM listwise，按评测收益决定是否开）→ MMR 去重 → topK；**低分拒答**（"知识库中没有足够依据"）；返回结构化 citation（doc/chunk/heading/page/score）。
5. **接口**：Python `POST /rag/search`、`POST /rag/ingest`、`POST /rag/reindex`；Node `/api/knowledge/search` 按 flag 转发，响应结构兼容现有 `KnowledgeCitation`；迁移脚本重灌已有知识库。
6. **评测**：`evals/rag_golden.jsonl` 30–40 条（事实题/多跳/口语化改写/无答案），对比 **旧链路（FTS5）vs 新链路** 的 Recall@3/5、MRR、nDCG@5、无答案拒答准确率；抽样 10 条跑 LLM-as-judge 的 faithfulness。结果写 `docs/experiments/01-rag.md`。
- **验收**：pytest 覆盖清洗、切片边界、RRF、拒答；有真实对比数字（样本量与局限如实写）。

### M2 课堂多智能体 LangGraph 化（4–5 天）— 对应 JD 职责 1、3，最能讲
- **State**：把 `ClassroomState` 核心字段映射为 Pydantic 模型（students 含 blueprint、timeline 用 reducer 合并、metrics、control、events），继续兼容前端现有类型。
- **图（`classroom_turn`）**：
  `guard(precheck) → analyze(意图/动作) → retrieve(RAG 工具，可选) → orchestrate(结构化输出+工具选人) → 条件边 Send 并行 → student_actor × N → event_engine → observer → control_gate → finalize`
- **暂停/继续/steer**：用 LangGraph `interrupt()` + `Command(resume=directive)` + checkpointer 重写，替换手写 control state（这对面试是强概念对齐：HITL = 教学暂停/调控）；时间线仍返回 `control_pause/steer/...` 事件，前端不变。
- **持久化**：`SqliteSaver`（thread_id = sessionId），每 session 加锁；支持从任意 step 恢复/重放（时间旅行）；Node 仍为业务数据 owner，Python 返回新状态由 Node 落库（契约清晰、不双写冲突）。
- **工具稳定性**：Pydantic 参数校验；未知学生 id / 非法事件类型回传错误让模型自纠（≤2 次）；结构化输出解析失败走修复重试；每轮记录 `toolCalls / validationFailures / selfCorrections / steps / latency / tokens` 到 agent run 表并给 `/api/ai/agent-runs` 加分项。
- **Node 契约**：`POST /api/classroom/turn`、`/control`、`/report` 内部改调 Python `/agent/classroom/*`，响应结构不变；`AGENT_RUNTIME=node` 回退旧实现。
- **验收**：promptfoo orchestrator 扩到 6–8 例（加 paused/steered/工具参数错误恢复）；`npm run test:ai` 全绿；mock 模型下跑通一轮完整课堂；pytest 覆盖 interrupt/resume/checkpoint 恢复。

### M3 记忆 + 工作流 + MCP Client（3–4 天）— 对应 JD 职责 1、3、5
- **短期记忆**：token 预算超阈值时增量摘要（summary + 最近 N 轮原文 + 关键事件），避免上下文线性膨胀。
- **长期记忆**：LangGraph Store（Sqlite）按 `("teacher", id)` / `("student", sessionId/type)` 命名空间存教师画像（偏好、薄弱点、常犯问题）与学生历史表现；写入走「记忆抽取节点」→ 候选经置信度/去重过滤再入库；读取 top-k 注入 prompt；前端加只读/删除入口（隐私）。
- **备课工作流（`lesson_workflow` 子图）**：`retrieve(课标/教材 RAG) → outline → draft → critic(六维评委) → 条件边：分数低于阈值且轮次<2 → revise → critic`；SSE 推进度；最终结果回写现有教案导出；promptfoo 对比「单次生成 vs 反思闭环」分数（诚实报告是否真有提升）。
- **MCP Client**：Python 官方 `mcp` SDK 连接 Node `/mcp`，让 Agent 的工具调用走标准协议（展示解耦：工具在独立 MCP Server，Agent 换语言/框架也能用）；已默认接入第三方官方 Filesystem MCP（stdio，只读挂载示例教研资料目录），`AGENT_MCP_SERVERS` 可追加任意 stdio / HTTP MCP 服务器；`McpKnowledgeSource` 让课堂/教案 retrieve 节点按需读取 Filesystem 中的本地教研资料（零 LLM 成本、失败不阻塞），教案结果以「外部教研资料（MCP）」引用展示。
- ✅ **A2A 最小 demo（已完成）**：`agent-service/app/a2a/` 把备课 critic 复用为「教研评审 Agent」，暴露 Agent Card（`/.well-known/agent-card.json`）与 JSON-RPC `POST /a2a`（`message/send` / `tasks/get` / `tasks/cancel`），支持 `submitted → working → completed | failed` 状态流转与 Artifact（结构化五维评审 + 可读报告）；Node BFF `POST /api/a2a/lesson-review` 作为 A2A 客户端调用并写入运行诊断（`a2a.lesson_review`），`npm run a2a:demo` 可直连演示。讲清「MCP 管工具、A2A 管 agent 间协作」；标注为协议演示，不在产品主链路中。
- ✅ **豆包式用户长期记忆（已完成）**：对照豆包 / ChatGPT 的 saved memories + profile 设计，补上教师侧记忆：`user/default` 命名空间（`preference` / `fact` / `note`）、默认开启的开关（`memory_settings`）、用户画像摘要（`memory_profile`，LLM 整理 + 确定性回退 + 手动编辑不被自动覆盖）；写入三条路径（显式「记住…」确定性正则 / 主对话结束后后台 7B 抽取 / 记忆页手动新增编辑），读取注入四条链路（主对话、教案 draft+critic、虚拟课堂 orchestrator、说课追问与答辩点评），每条链路回传引用的记忆供前端轻提示；记忆页支持开关、画像编辑与重新生成、新增、编辑、单条删除、按组/全部清空、来源与引用次数展示。设计边界：教案/课堂/说课只读不写，避免把学生表现或模型输出写回用户画像；关闭开关后不新增不召回、已有数据保留。

### M4 评测、可观测、文档与组件化（2–3 天）— 对应 JD 职责 4、5 与加分项
- **评测体系**：promptfoo 四套配置（judge / orchestrator / rag / tool），统一 `npm run eval:*` 脚本；Langfuse dataset/experiment 做 prompt 版本对比；全部走本地 mock / 本地 Ollama，不烧云端 token。
- **复盘记录**：`docs/experiments/` 至少 4 篇（切片策略、混合检索、LangGraph 迁移、记忆开关 A/B），固定模板：假设 → 改动 → 指标 → 结论 → 下一步。
- **文档**：`docs/architecture.md`（mermaid 架构图 + 一轮课堂时序图）、FastAPI `/docs`、`docs/interview-notes.md`（一页纸设计取舍，面试前看）。
- **组件化 + 开源**：把 `rag/`、eval harness、MCP server 整理为可独立复用的 `packages/agent-kit`（或独立仓库，MIT + README + 示例）；补 LICENSE、GitHub Actions（`test:ai` + `pytest` + `eval:validate`）、README 加指标表格与截图。

---

## 4. 面试必问的设计取舍（提前准备）

| 问题 | 回答要点 |
|---|---|
| 为什么 Node + Python 双服务？ | 现有 23k 行 TS 业务 + 前端/导出/语音都稳定，重写风险高收益低；LangGraph/向量库/评测生态 Python 优先，把 Agent 做成独立 Runtime 通过契约接入 = 业务与模型能力解耦。代价是双语言与契约维护，用 OpenAPI、契约测试、feature flag 兜底。 |
| 为什么 LangGraph 不用 AutoGen？ | 课堂是强状态、需暂停/恢复/重放、要可测试的流程 → 状态图 + checkpointer + interrupt 天然匹配；AutoGen 偏对话驱动群聊，流程确定性/可观测弱。保留 Supervisor+Workers 思想但不引第二套框架。 |
| 为什么 Qdrant local mode？ | 无 Docker 可本地跑，API 与 server 一致，部署只改 URL；过滤/混合检索成熟；Milvus 太重，Chroma 生产演进弱一些。 |
| 检索链路为什么这样设计？ | 中文教研文档标题层级强 → 结构切片 + 父子块（小检大回）；BM25 保术语专名（课标编号、学科名词），dense 保同义改写；RRF 免调权重；rerank 提精度；阈值拒答防幻觉。每个选择都有黄金集数字支撑（xx→xx）。 |
| 记忆怎么防止膨胀/污染？ | 学生侧只存抽取+置信度过滤+去重后的候选、按 `student_type` 容量淘汰；教师侧只存关于用户本人的稳定偏好与背景（`user/default`），显式指令走确定性解析、隐式抽取只在主对话后台 ADD-only 写入（教案/课堂/说课只读不写）；用户可查可改可删可一键关闭；注入只取画像 + top-k（默认 4 条）；摘要与原文分层。 |
| 工具调用稳定性怎么保证？ | schema 双端校验、错误回传自纠上限、超时/重试、失败降级、每步 trace 落库与指标看板、回归评测覆盖。 |

---

## 5. 改完后的简历 bullets（已填入 2026-12-17 真实验证数据）

- 主导 YiShiXun 后端 Agent 化改造：保留 Node BFF，新增 **Python FastAPI + LangGraph** Agent Runtime，实现师生课堂多智能体编排（Supervisor + `Send` 并行学生 Actor + Observer），支持**中断/恢复/指令注入**（`interrupt/resume` + checkpointer）与断点重放；Node 通过 `AGENT_RUNTIME` 开关增量切换，失败自动回退旧链。
- 重构 RAG 链路：数据清洗 → 结构感知父子切片 → bge-m3 向量 + BM25 混合检索（RRF / 拒答 / MMR）→ 引用；自建 **24 条中文黄金集**，Recall@5 从 94.4% → **100%**，MRR@5 0.817 → **0.907**，nDCG@5 0.849 → **0.931**，无答案拒答准确率 16.7% → **100%**（0 误拒）。
- 建立真实模型评测与复盘体系：**promptfoo** 四套配置 + 可复现 A/B 脚本（本地 Ollama，零 API 成本，独立 14B 评委）；课堂 node vs python（3 主题 × 4 轮 × 2 重复 = 24 轮/运行时）：python 盲评 14:10（p≈0.54 不显著）、均轮 19.7s vs 32.6s、LLM 100% vs 61.9%，node 覆盖面/事件更丰富，并在过程中定位修复“python 调度只选 1 人”的真实缺陷；备课反思闭环（5 课题 × 2 重复）：盲评 7:3 胜（82.8→85.3）但耗时 3.1 倍、p≈0.34 不显著，据此校准评审提示词并保留保守默认阈值；记忆开/关（10 轮 × 2 重复 = 20 样本）：盲评 12:8（p≈0.50 不显著）、延迟无显著差异。全部如实标注为方向性信号，不宣称未验证的收益。
- Prompt 工程与版本迭代：调度提示词 v0→v1 使每轮平均回应 1.29→2.0 人、会话学生类型覆盖 3.5→4.83、`off_topic` 占比 41.9%→16.7%；评审提示词 v1→v2 使打分从全 85 变为 80–82 并 3/3 给出具体问题（`docs/experiments/05-prompt-versions.md`）。
- 工程与解耦：TS + Python 双栈、uv / pytest / ruff、OpenAPI、GitHub Actions CI；MCP Server + Client 解耦工具（Python 官 SDK 联调列出 Node 7 个工具并调用）；长期记忆 AsyncSqliteStore（置信度过滤/去重/容量淘汰/可查可删）+ bge-m3 向量与关键词混合召回 + 每 4 轮增量摘要。

---

## 6. 不做清单与风险

**不做**：全量 Python 重写；前端重做；语音/导出重写；同时引入 Milvus + Chroma + Qdrant 凑关键词（只选 Qdrant 讲透）；必须 Docker 的依赖；编造指标。

**风险与对策**
- 本地 Ollama `bge-m3` CPU 编码慢 → 离线批量索引，在线只编码 query；embedding provider 抽象，可切云端/API。
- 课堂链路迁移打断现有功能 → `AGENT_RUNTIME` flag 双路并存 + 契约测试 + 旧测试全绿才切默认。
- 双服务本地启动复杂 → `npm run dev` 一并拉起；README 写清 3 条命令。
- 时间不够 → 收敛为「M0 + M1 最小闭环 + M2 核心图」，M3/M4 的评测与文档边做边写。

---

## 7. 待拍板

1. **路线**：B（Node + Python 双服务，推荐）/ C（纯 TS + LangGraph.js）/ A（全量 Python）。
2. **时间预算**：1 周内 / 2 周 / 1 个月+（决定做到 M2 还是 M4）。
3. **环境**：是否允许 `uv add langgraph fastapi qdrant-client mcp ...` 与 `ollama pull bge-m3`（约 1–2 GB，本地推理 0 token 费用）。
