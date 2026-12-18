# YiShiXun Agent 架构说明

> 业务与模型能力解耦：Node Express 仍是业务 BFF 与状态 owner；Python Agent Service 承载 LangGraph 编排、RAG、记忆与工作流。
> 所有能力通过 `AGENT_RUNTIME=node|python` 开关切换，默认 `python`（`node` 为旧实现，随时可回退；Python 不可用时自动降级）。

## 1. 总体架构

```mermaid
flowchart LR
  FE["React 前端<br/>src/（基本不改）"] -->|REST / SSE| BFF["Node Express BFF<br/>server/ · 端口 8787（保留）"]
  BFF -->|"内部 HTTP<br/>AGENT_SERVICE_URL=8790"| AG["Python Agent Service<br/>agent-service/ · FastAPI"]
  BFF -.->|"/mcp · 7 个工具"| MCP["内置 MCP Server<br/>server/mcp/"]
  AG -->|"MCP Client（Python SDK）<br/>/agent/mcp/tools · /call"| MCP
  AG -->|"MCP Client（stdio / HTTP）"| EXT["第三方 MCP Server<br/>Filesystem 等"]

  subgraph AGENT["agent-service（Python 3.13 / uv）"]
    G1["graphs/classroom_turn<br/>LangGraph StateGraph · Send 并行 student_actor"]
    G2["graphs/classroom_thread<br/>interrupt/resume + AsyncSqliteSaver"]
    G3["graphs/lesson_workflow<br/>retrieve → draft → critic → (revise → critic)*"]
    R["rag/<br/>清洗 → 父子切片 → 索引 → 混合检索"]
    M["memory/<br/>checkpoint + 长期记忆 Store + 会话摘要"]
    T["tools/（Pydantic 工具注册表）<br/>+ mcp_client/"]
  end
  AG --- G1 & G2 & G3 & R & M & T

  R --> QD[("Qdrant<br/>local mode → 可切 server")]
  R --> BM[("SQLite FTS5<br/>BM25（jieba tokens）")]
  G2 --> RT[("agent_runtime.db<br/>checkpoint / 长期记忆 / 索引元数据")]
  M --> RT
  R --> RT
  AG --> EMB["Ollama bge-m3<br/>1024 维本地 embedding"]
  AG --> LLM["Ollama qwen2.5:7b<br/>本地对话模型"]
  AG --> LF["Langfuse（可选）<br/>traces / prompt / datasets"]
  BFF --- DB[("SQLite<br/>业务数据（不变）")]
  BFF -->|"上传/删除文档同步"| R
```

**目录结构（agent-service/app）**

```
app/
├─ main.py              # FastAPI 装配：rag / memory / tools / classroom / lesson / mcp / a2a + /health
├─ config.py            # pydantic-settings；QDRANT_MODE、数据库路径、Langfuse 配置
├─ observability.py     # Langfuse traces / generations / prompt management（无 key 时 no-op）
├─ graphs/
│  ├─ classroom_turn.py     # 回合子图：retrieve → orchestrate → Send 并行 student_actor → observer
│  ├─ classroom_thread.py   # 线程图：wait_for_teacher(interrupt) ↔ run_turn，会话摘要 + 长期记忆
│  └─ lesson_workflow.py    # 备课工作流：generate: retrieve→draft→critic→(revise→critic)*→finalize；refine: retrieve→critic→(revise→critic)*→finalize
├─ memory/              # checkpoint.py（AsyncSqliteSaver）+ AsyncSqliteStore 长期记忆、确定性/LLM 抽取、记忆 API
├─ tools/               # Pydantic 工具注册表（rag_search / memory_search）+ /agent/tools
├─ mcp_client/          # Python MCP Client：多服务器（内置 Node /mcp + 第三方 stdio / Streamable HTTP），状态探测缓存与工具路由
├─ a2a/                 # A2A 最小演示：Agent Card、JSON-RPC message/send / tasks/get、Task 生命周期与 Artifact（复用 critic）
├─ rag/                 # 清洗、结构感知父子切片、bge-m3、Qdrant（local/server）、FTS5、RRF/MMR/拒答
├─ agents/              # 课堂域模型、提示词、HTTP 路由
├─ workflows/           # 教案域模型、HTTP 路由（/draft、/draft/stream SSE）
└─ llm/                 # OllamaChatClient（JSON 输出；自动记录 Langfuse generation）
```

**数据落盘**：`agent_runtime.db` 一个文件同时保存 LangGraph checkpoint、长期记忆 Store 表、RAG 索引元数据（`rag_*` 表 + FTS5）；向量在 Qdrant（`QDRANT_MODE=server` 走 Docker/远程，`local` 走本地文件模式，数据在 `data/qdrant_local`）。

**可观测性（Langfuse，可选）**：配置 `LANGFUSE_PUBLIC_KEY/SECRET_KEY` 后，课堂一轮、备课工作流、RAG 检索、每次 Ollama 调用都会上报 trace/span/generation；Prompt Management 可按名称拉取并 TTL 缓存、失败回退本地常量；`scripts/langfuse_datasets.py` 把 RAG 黄金集同步为 dataset 并跑 experiment。未配置 key 时全部 no-op。

**为什么双服务**：现有 TS 业务（教案/反思/语音/导出/前端）稳定，全量重写风险高；Python 的 LangGraph / qdrant-client / 评测生态更成熟，把 Agent 能力做成独立 Runtime 用 OpenAPI + 契约测试接入，是收益最高的方案。代价是要维护契约，用 `AGENT_RUNTIME` 开关与回退路径兜底。

## 2. 一轮课堂时序（python 运行时）

```mermaid
sequenceDiagram
  participant FE as 前端
  participant BFF as Node BFF
  participant PY as Python Agent Service
  participant QD as Qdrant + SQLite FTS
  participant OL as Ollama
  participant CK as checkpoint / memory

  FE->>BFF: POST /api/classroom/teacher-speak
  BFF->>BFF: analyzeTeacherAction + updateHandledEvents
  BFF->>PY: POST /agent/classroom/turn {stateSummary, action, control, ...}
  PY->>CK: aget_state(thread_id=sessionId)
  alt 已暂停
    PY-->>BFF: {status:"paused", plan:null, reactions:[]}
  else running
    PY->>CK: 召回学生类型长期记忆
    PY->>PY: retrieve（RAG search top3）
    PY->>OL: orchestrate（调度 JSON）
    par Send 并行
      PY->>OL: student_actor × N（含历史记忆与调控指令）
    end
    PY->>CK: 写入本轮表现记忆
    PY->>OL: 每 4 轮增量摘要（失败回退确定性摘要）
    PY->>CK: ainvoke(Command(resume=payload)) 持久化
    PY-->>BFF: {plan, reactions, observerTips, trace, turnCount, latencyMs}
  end
  BFF->>BFF: applyAgentReactions 更新学生状态/指标/时间线/事件
  BFF-->>FE: ClassroomSpeakResponse（前端契约不变）
```

**Node 与 Python 的职责边界**：Node 拥有业务状态（学生列表、时间线、事件、指标、训练者控制、报告、导出）；Python 只负责“这一轮谁回答、说什么、触发什么事件、给什么观察提示”，返回后由 Node 落状态，避免双写冲突。

**失败回退**：Python 不可达 / 返回结构异常 → `teacherSpeak` 自动走 Node 原链；单步 LLM 失败 → 调度走确定性规则、学生回答走画像回退（`generationMode:"fallback"`）；RAG 失败 → 仅用 BM25 或跳过检索并写 warning。

## 3. RAG 2.0 链路

```mermaid
flowchart LR
  A["上传/导入文档"] --> B["清洗<br/>unicode 归一·零宽字符·页码行·重复页眉页脚·SimHash 近重复·噪声行"]
  B --> C["结构感知父子切片<br/>Markdown 标题路径栈 · parent 1200 / child 400 · 15% overlap · 表格独立"]
  C --> D["bge-m3 embedding<br/>heading_path + content"]
  C --> E["SQLite agent_runtime.db（rag_* 表）<br/>documents/parents/chunks + FTS5(jieba search tokens)"]
  D --> F[("Qdrant yishixun_chunks<br/>uuid5 确定性点 id + payload 过滤")]
  Q["查询"] --> G["BM25 top20"] & H["dense top20"]
  E --> G
  F --> H
  G & H --> I["RRF(k=60) 融合 + 归一化"]
  I --> J["拒答判定<br/>max dense < 0.5 且无关键词重合 ≥2"]
  J --> K["MMR(λ=0.7) 去重"]
  K --> L["Citations<br/>父块全文 + snippet + headingPath + page + score"]
```

- 检索参数：`RAG_TOP_K=6`、`RAG_CANDIDATE_K=20`、`RAG_RRF_K=60`、`RAG_MIN_VECTOR_SCORE=0.5`、`RAG_MMR_LAMBDA=0.7`、`RAG_PARENT_SIZE=1200`、`RAG_CHILD_SIZE=400`、`RAG_CHILD_OVERLAP_RATIO=0.15`。
- 评测：`evals/rag_golden.jsonl` 24 条（18 有答案 + 6 域外），`scripts/rag_eval.py` 对比旧 FTS5 窗口切片链路 vs 新链路，结果见 `docs/experiments/01-rag.md`：Recall@3 88.9%→100%、Recall@5 94.4%→100%、MRR@5 0.817→0.907、nDCG@5 0.849→0.931、无答案拒答 16.7%→100%、误拒 0%，平均延迟 0.15ms→49.9ms（本地 bge-m3 在线只编码 query）。

## 4. 记忆体系

| 层 | 实现 | 生命周期 | 写入 | 读取 |
|---|---|---|---|---|
| 短期对话 | 线程图 state（history、pending）+ Node stateSummary.recentTimeline(最近10条) | 单会话 | 每轮追加 | 每轮注入调度/学生提示词 |
| 会话摘要 | `sessionSummary`（线程 checkpoint 字段） | 单会话，可跨重启恢复 | 每 4 轮增量摘要（LLM，失败确定性回退） | 调度提示词“课堂前情摘要” |
| 长期记忆（学生侧） | LangGraph `AsyncSqliteStore`（`agent_runtime.db` 内 Store 表）+ `memory_embeddings` 向量表 | 跨会话（按 `student_type/<userId>/<type>` 命名空间，按匿名用户隔离） | 每轮反应确定性抽取；LLM 抽取 API；置信度/去重/容量淘汰；写入时 bge-m3 向量化（失败不阻塞，检索时按需补齐） | 按学生类型召回 top-k（bge-m3 向量 + 中文关键词混合评分，embedding 失败自动回退关键词）注入学生提示词 |
| 用户长期记忆（教师侧，豆包式） | 同一 Store 的 `user/<userId>` 命名空间（kind：`preference` 教学偏好 / `fact` 个人信息 / `note` 备注）+ `memory_settings`（开关，按 `user_id` 独立，默认开启）+ `memory_profile`（按 `user_id` 一行的画像摘要） | 跨会话、跨四条链路、按匿名用户隔离 | ① 显式「记住…」确定性正则解析（不调 LLM）立即写入；② 主对话回答结束后后台调用本地 7B 抽取（`/agent/memory/extract`，`user=true`，ADD-only + 去重强化，`AGENT_MEMORY_AUTO_EXTRACT_ENABLED=0` 可关）；③ 记忆页手动新增 / 编辑；记忆变化后异步刷新画像（LLM 整理，失败回退确定性摘要，手动编辑的画像不被自动覆盖） | 主对话注入最后一条用户消息末尾（画像 + top4 记忆，SSE 回传 `memory` / `memory_saved`）；教案工作流 retrieve 节点注入 draft/critic 提示词；虚拟课堂只注入 orchestrator 提示词（不改学生提示词）；说课训练注入追问/答辩点评 system；每条链路返回引用的记忆供前端展示；关闭开关后不新增不召回、已有数据保留 |
| 工具知识 | RAG 索引（Qdrant + FTS5） | 持久 | 文档同步/重建 | retrieve 节点 / 教案 retrieve 节点 |
| 外部教研资料 | 第三方 Filesystem MCP（只读目录，如 `agent-service/data/mcp-files`） | 按需读取（文档缓存 30s） | 不写入，由教师 / 教研组维护目录 | 课堂 / 教案 retrieve 节点（`McpKnowledgeSource`：列目录 + 读文本 + 关键词挑片段） |

## 5. 接口清单

### Python Agent Service（FastAPI，自动文档 `/docs`）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 版本、langgraph 版本、runtimeDb/memoryDb/ragDb、qdrantMode、Langfuse 是否启用、RAG 配置、记忆配置（`autoExtract` / `userTopK`） |
| POST | `/rag/search` | 混合检索（query/baseIds/topK/minScore）→ citations + refused + debug |
| POST | `/rag/ingest` | 直接传入文本入库（清洗/切片/向量化） |
| POST | `/rag/ingest-from-node` | 从 Node `knowledge.db` 读取指定文档并入库 |
| POST | `/rag/reindex` | 重建 Node 全部知识库文档索引 |
| GET | `/rag/stats` `/rag/documents` | 索引统计 / 文档列表 |
| DELETE | `/rag/documents/{document_id}` | 删除文档的父块、子块与向量点 |
| POST | `/agent/classroom/session` | 初始化/恢复课堂线程（thread_id=sessionId） |
| POST | `/agent/classroom/turn` | 执行一轮课堂（resume interrupt） |
| POST | `/agent/classroom/control` | pause / resume / steer / clear_steer |
| GET | `/agent/classroom/sessions/{session_id}/state` | 线程状态（control、turnCount、history、sessionSummary、lastResult） |
| POST | `/agent/memory/remember` `/search` `/extract` | 长期记忆写入 / 召回（支持 `kinds` 过滤与 `track` 引用计数）/ LLM 抽取（`user=true` 用用户记忆抽取器；开关关闭时 `/extract` 不调用 LLM 并返回 `disabled:true`）；命名空间须属于当前用户（否则 403） |
| POST | `/agent/memory/ingest` | 解析显式「记住…」指令并写入当前用户的 `user/<userId>`（确定性正则、敏感词与疑问句过滤、按句拆分去重），返回 `{explicit, enabled, saved:[{key,text,kind,duplicate}], stored, skipped}`；开关关闭时 `disabled:true` |
| GET/PUT | `/agent/memory/settings` | 读取 / 更新当前用户的记忆开关（持久化到 `memory_settings` 的 `enabled:<userId>`，默认开启） |
| GET/PUT | `/agent/memory/profile`，POST `/agent/memory/profile/refresh` | 读取当前用户画像（无存储画像时由 `user/<userId>` 记忆确定性整理，`source=derived`）/ 手动保存（`source=manual`）/ 重新生成（默认不覆盖 manual，`force=true` 才覆盖；LLM 失败回退确定性摘要） |
| GET | `/agent/memory/items` `/stats` `/all` | 查询（按命名空间）/ 当前用户统计（含 `enabled`、`kinds`、`profile`、`vector: {enabled, model, embedded}`）/ 列出当前用户的全部命名空间记忆（按 `updatedAt` 降序） |
| PATCH/DELETE | `/agent/memory/items/{key}` | 编辑单条（`namespace` + `text`/`kind`，内容变化时重算向量并标记 `edited`）/ 删除单条 |
| DELETE | `/agent/memory/namespaces` | 清空命名空间（支持前缀 `exact=false`） |

> 多用户隔离：Node BFF 从 `ysx_uid` cookie（或 `X-User-Id` 请求头）解析匿名 `userId`，通过 AsyncLocalStorage 在每次调用 Python 时附带 `X-User-Id`；Python 侧 `resolve_user_id` 校验格式后落到 `user/<userId>` 与 `student_type/<userId>/<type>`，未带合法 id 时退回 `default`（兼容脚本与旧数据）。
| POST | `/agent/lesson/draft` `/draft/stream` | 备课工作流（JSON / SSE 节点进度；`mode=generate\|refine`，refine 需传 `currentDraft`，step 事件含 round/score/issues/changed/stoppedBy，retrieve step 含 `hits`、`externalHits` 与 `memories`；`knowledge` 中 `source="mcp"` 为外部 MCP 教研资料；响应/done 带 `memories` 与 `userProfile`） |
| GET | `/agent/tools`，POST `/agent/tools/call` | 本地工具注册表（rag_search / memory_search）：列出 schema 与直接调用 |
| GET | `/agent/mcp/servers` | 列出 MCP 服务器（内置 Node + 第三方 Filesystem + `AGENT_MCP_SERVERS` 配置项），并发探测状态 / 工具数 / 延迟（30s 缓存，`fresh=true` 强制重探） |
| GET | `/agent/mcp/tools?server=` | 列出指定服务器工具（`server=all` 合并全部，失败服务器不影响成功项；不传默认 node） |
| POST | `/agent/mcp/call` | 调用工具 `{server?, name, arguments}`，不传 `server` 默认路由到 Node `/mcp` |
| GET | `/.well-known/agent-card.json` | A2A Agent Card：`protocolVersion=0.3.0`、`url=/a2a`、`preferredTransport=JSONRPC`、技能 `lesson_review`、`capabilities.stateTransitionHistory=true` |
| POST | `/a2a` | A2A JSON-RPC 2.0：`message/send`（`configuration.blocking` 默认 true；false 时先返回 `submitted` Task，后台执行可轮询）、`tasks/get`（`id`）、`tasks/cancel`（返回 `-32002` 不可取消）；错误码 `-32700 / -32600 / -32601 / -32602 / -32603 / -32001 / -32002` |

- **主对话 A2A 多智能体协同**（`a2a/team.py`，2026-12-18 加入）：Agent Card 追加 `chat_team` 与三个子智能体技能（`student_analyst` 学情分析 / `lesson_critic` 教研评审 / `resource_scout` 资源检索）。复杂教学问题由确定性启发式 `shouldUseTeamCollaboration`（`server/a2a/a2aClient.ts`）触发；BFF 经 `message/send(blocking=false)` 提交 `chat_team` Task 并轮询 `tasks/get`，Python 编排器用 `asyncio.gather` **真并行**执行三个子智能体（各自独立 A2A Task、共享 TaskStore、metadata 暴露 `subtasks` 进度），聚合 Artifact 的 `data.context` 注入回答 prompt；进度经 SSE `agent_event` 推送并在前端消息卡片展示，运行诊断写 `a2a.chat_team` 轨迹。每个子智能体有确定性回退（LLM 失败回退规则评审 / 记忆 / 检索）。`AGENT_A2A_CHAT_TEAM_ENABLED=0` 可整体关闭。详见 `docs/experiments/07-chat-team.md`。
- **A2A 教研评审 Agent**（`a2a/agent.py`）：复用备课工作流的 `review_lesson_draft`（与 critic 节点同一实现，LLM 不可用时回退规则评审），`message.parts` 支持 `data`（`{skill, lessonInput, draft}`）或 `text`（JSON 或 Markdown 教案）；Task 内存存储（TTL 1h、容量 200），状态流转 `submitted → working → completed | failed` 记录在 `metadata.stateTransitions`；完成后 Artifact「教研评审报告」含 `data`（五维评审）与 `text`（Markdown 报告）两个 part，`metadata.trace` 含 `a2a.receive → critic → a2a.artifact`。协议演示，不在课堂 / 教案主链路。
- **外部 MCP 教研资料**（`mcp_client/knowledge.py`）：`McpKnowledgeSource` 通过 `registry.session(server)` 复用一条 MCP 连接，调用 `directory_tree` 列目录、`read_text_file` 读文本（默认只读 Filesystem，`AGENT_MCP_KNOWLEDGE_SERVER` 可指定其他支持这两个工具的 MCP）；按标题/空行拆段、用中文关键词重叠挑最相关片段，输出 `{documentName, headingPath, snippet, score, source:"mcp", server}`；文档列表缓存 30s，MCP 失败/超时返回空列表不阻塞主流程。

### Node BFF 新增/变化（`AGENT_RUNTIME=python` 时生效）

| 路径 | 行为 |
|---|---|
| `GET /api/health` | 返回 `{ok, agentRuntime}` |
| `GET /api/agent/status` | 探测 Python Agent Service 可达性与 `/health` 摘要 |
| `POST /api/knowledge/search` | 全部 baseId 以 `kb_` 开头且 query 非空时转发 `/rag/search`，失败回退本地 FTS5 |
| 上传/删除知识库文档 | 异步触发 `/rag/ingest-from-node` / `DELETE /rag/documents/{id}` |
| `POST /api/classroom/teacher-speak`、`/action` | python 模式转发 `/agent/classroom/turn`（响应含 `memoryRefs`：本轮实际注入记忆并应答的学生及其记忆摘要；`teacherMemoryRefs`：本轮注入的教师长期记忆；课堂 retrieve 节点同时合并外部 MCP 教研资料）；失败回退 Node 链 |
| `POST /api/classroom/control`、MCP `control_classroom` | 同步控制状态到 `/agent/classroom/control` |
| `POST /api/lesson-plans/generate` | python 模式且 generate：走 `/agent/lesson/draft` 并映射回 `LessonPlanDraft`；失败回退 Node 教案链 |
| `POST /api/lesson-plans/generate/stream`、`/refine/stream` | 消费 `/agent/lesson/draft/stream`；SSE `done` 事件带 `review`（`LessonReviewSummary`：初评/复评分、修订轮次、`stoppedBy`、issues、suggestions、rounds）与 `memoryRefs`（本轮注入的教师记忆）；工作流命中的外部 MCP 资料（`meta.externalCitations`）映射为 `source:"external"`、`knowledgeBaseName:"外部教研资料（MCP）"` 的引用，追加进 `citation` 事件与 `done.citations` 并随训练记录保存 |
| `POST /api/chat/stream` | 主对话：加载用户画像 + top4 记忆拼成 `[用户长期记忆]` 块追加到最后一条用户消息（不改 system prompt）；识别「记住…」并立即写入；SSE 新增 `memory`（`{profile, items, saved}`）与 `memory_saved`（`{items}`），`done` 带 `memoryRefs` / `memorySaved`；回答结束后后台异步调用 `/agent/memory/extract` 自动提炼并刷新画像 |
| `GET /api/memory` | 代理 `/agent/memory/all`、`/stats` 与 `/profile`，返回 `{enabled, total, namespaces, kinds, items, settings:{enabled}, profile:{content, source, updatedAt, exists}, vector}`（非 python 运行时 `enabled:false`） |
| `GET/PUT /api/memory/settings` | 读取 / 更新记忆开关（关闭后 `POST /api/memory/items` 返回 `stored:false, reason:"disabled"`） |
| `POST /api/memory/items`，`PATCH /api/memory/items/:key` | 手动新增 / 编辑用户记忆（校验 ≥4 字、kind 白名单），成功后异步刷新用户画像 |
| `GET/PUT /api/memory/profile`，`POST /api/memory/profile/refresh` | 读取 / 保存 / 重新生成用户画像（`force` 透传） |
| `DELETE /api/memory/items/:key`、`DELETE /api/memory` | 代理删除单条（需传 `namespace`）/ 清空全部或指定命名空间，返回 `{removed}` |
| 说课训练 `/api/speak-training/turn`、`/answer`（含实时 WS） | 注入用户画像与长期记忆到追问 / 答辩点评提示词；响应（WS `session` 事件）带 `memoryRefs` 供前端展示 |
| `GET /api/ai/agent-runs` | 运行记录（`limit` / `task` 过滤）：课堂回合 `classroom.turn`（Python）、课堂调度 `classroom.orchestrator`（Node）、备课工作流 `lesson.workflow.generate\|refine`（Python）、A2A 教研评审 `a2a.lesson_review`（Python），含逐节点轨迹、工具调用、耗时、token |
| `GET /api/mcp/servers` | 代理 `/agent/mcp/servers`，返回 `{enabled, servers}`（非 python 运行时 `enabled:false`）；`fresh=1` 强制重探 |
| `GET /api/mcp/tools`，`POST /api/mcp/call` | 代理 MCP 工具列表与调用（`server` 可选，默认 node）；前端「运行诊断 → MCP 工具」使用 |
| `GET /api/a2a/agent-card` | 代理 Python `/.well-known/agent-card.json`，返回 `{enabled, card, latencyMs}`（非 python 运行时 `enabled:false`） |
| `POST /api/a2a/lesson-review` | BFF 作为 A2A 客户端：先发现 Agent Card，再 JSON-RPC `message/send` 发教案，解析 Task / Artifact 返回 `{ok, agent, task, review, latencyMs}`；并把 `a2a.discover → critic → a2a.receive/artifact → a2a.message/send` 轨迹写入 `agent_runs`（`task=a2a.lesson_review`），运行诊断页可按「A2A 协作」筛选 |

## 6. 配置与本地运行

```bash
# 1) 启动向量库（Docker）与本地模型（Ollama，需已 pull bge-m3 与 qwen2.5:7b）
docker compose up -d qdrant
ollama serve &
ollama pull bge-m3
ollama pull qwen2.5:7b

# 2) 安装依赖
npm install
uv sync --directory agent-service

# 3) 重建知识库索引（Node knowledge.db -> Python RAG）
npm run rag:reindex

# 4) 一键起三个进程：Node BFF(8787) + Vite(5173) + Python Agent(8790)
npm run dev
# 默认 AGENT_RUNTIME=python（同时启动三端）；切回旧 TS 实现可设 AGENT_RUNTIME=node
```

关键环境变量见 `.env.example`：`AGENT_RUNTIME`、`AGENT_SERVICE_URL`、`AGENT_CLASSROOM_TIMEOUT_MS`、`AGENT_LESSON_TIMEOUT_MS`、`OLLAMA_MODEL`、`OLLAMA_BASE_URL`、`AGENT_LESSON_LLM_TIMEOUT_S`、`QDRANT_MODE`（`server|local`）、`QDRANT_URL`、`QDRANT_COLLECTION`、`AGENT_EMBEDDING_MODEL/DIM`、`RAG_*`、`AGENT_MEMORY_VECTOR_ENABLED`、`AGENT_MEMORY_MIN_VECTOR_SCORE`、`AGENT_MEMORY_VECTOR_WEIGHT`、`NODE_KNOWLEDGE_DB_PATH`、`NODE_MCP_URL`、`AGENT_MCP_SERVERS`、`AGENT_MCP_FILESYSTEM_*`、`AGENT_MCP_KNOWLEDGE_*`、`AGENT_A2A_ENABLED`、`AGENT_A2A_PUBLIC_URL`、`AGENT_A2A_TASK_TTL_S`、`LANGFUSE_*` 等。

无 Docker 时切到 Qdrant 本地模式：在 `.env` 设 `QDRANT_MODE=local` 后重新 `npm run rag:reindex` 即可。

Langfuse（可选）：配置 `LANGFUSE_PUBLIC_KEY/SECRET_KEY` 后自动上报 traces / generations；`uv run --directory agent-service python scripts/langfuse_datasets.py --sync --run` 同步 RAG 黄金集 dataset 并跑 experiment。

## 7. 测试与质量

```bash
npm run test:ai     # Node AI 单测（47 用例，含契约/回退/控制/教案适配/外部引用/运行轨迹映射）
npm run test:knowledge
npm run test:agent  # pytest（92 passed / 2 skipped；集成用例需 env 开关）
npm run eval:validate
```

- `agent-service/pyproject.toml`：`asyncio_mode=auto`、`addopts="--basetemp=.pytest-tmp"`、ruff line-length=100；mock LLM 全部走 `tests/fakes.py` 或测试内 Fake，不消耗真实 token。
- 新增 `tests/test_tools.py`（工具注册表/入参校验/HTTP 接口/统一 DB 路径/Qdrant 模式切换）与 `tests/test_observability.py`（无 key no-op、prompt 回退与缓存）。
- Qdrant 集成测试：`RAG_QDRANT_INTEGRATION=1 uv run --directory agent-service pytest tests/test_qdrant_integration.py`（需 Qdrant 容器运行）。
- MCP 联调测试：`MCP_NODE_INTEGRATION=1` 且 Node 服务在 8787 运行时执行 `tests/test_mcp_client.py`；其中第三方 Filesystem MCP 的 stdio 集成用例（列表工具、列目录、只读拦截）在已 `npm install` 且本机有 `node` 时默认运行，无需开关。`tests/test_mcp_knowledge.py` 覆盖外部资料检索的片段排序、缓存、失败隔离、配置解析与真实 stdio 读取。

## 8. 已知取舍与待办

- **Lesson workflow** 已接入 Node 的 `generate` 与 `refine` 路径；流式接口直接消费 Python `/agent/lesson/draft/stream` 的节点事件并转成前端进度（含评审分数、问题数、修订轮次），失败回退 Node 链。默认运行时为 `python`（`AGENT_RUNTIME=node` 可切回旧实现）。
- **长期记忆向量召回**：`MemoryStore` 可选 `embedder`（复用 `bge-m3`，`AGENT_EMBEDDING_MODEL/DIM`）；向量归一化后以 float32 存入同库 `memory_embeddings` 表（不进入记忆 value，避免管理页 payload 膨胀），写入时生成、检索时对缺失向量按需补齐（单次最多 32 条）；检索一次 embed 调用同时编码 query 与缺失记忆；评分 `vectorWeight × 向量余弦 + (0.95 - vectorWeight) × 关键词重叠 + 0.05 × 新近度`，`cosine < minVectorScore` 且无关键词重叠则过滤；embedding 异常自动退回纯关键词评分并记录 warning。默认阈值 0.55 偏保守（bge-m3 对无关中文文本约 0.3–0.5），可按需调低。
- **长期记忆消费可观测**：`GET /api/memory` 与记忆管理页（开关 / 画像编辑与重新生成 / 新增与编辑 / 单条删除 / 清空 / 向量索引状态）直接读同一份 `agent_runtime.db` Store；课堂回合响应带 `memoryRefs` 与 `teacherMemoryRefs`、主对话 SSE 带 `memory` / `memory_saved`、教案 `done` 带 `memoryRefs`、说课响应带 `memoryRefs`，前端据此展示「参考了你的记忆 / 已记住」。教案流式 `done.review` 让教研评审的分数、问题、修订轮次与引用文档对教师可见。
- **豆包式用户记忆的边界**：只存关于教师本人的稳定偏好与背景（`user/<userId>`，与 `student_type/<userId>/*` 学生表现记忆隔离，不混用）；显式「记住…」走确定性正则不消耗 LLM，隐式抽取只在主对话回答结束后后台触发（教案 / 课堂 / 说课只读不写，避免把学生表现或模型输出写回用户画像）；关闭开关后 `remember` 返回 `disabled`、带 query 的 `search` 返回空、`extract` 不调用 LLM，但已有数据保留，管理页仍可查看删除；画像由 LLM 整理失败时退回确定性按类型合并（≤400 字），手动编辑的画像默认不被自动刷新覆盖（`force=true` 才覆盖）。
- **多用户隔离（匿名身份，非鉴权）**：前端启动时生成 `ysx_uid` cookie（一年有效）；Node 中间件从 `X-User-Id` 请求头或 cookie 解析 `userId`（都没有则生成新 id 并 Set-Cookie），存入 `AsyncLocalStorage`；`callAgentService`、教案流式 fetch 与说课实时 WS 都透传 `X-User-Id`，后台记忆抽取 / 画像刷新继承同一上下文。Python 侧所有记忆接口与命名空间归属校验（跨用户读写 / 删除返回 403）、画像表 `memory_profile(user_id PRIMARY KEY)` 与开关 `enabled:<userId>` 均按用户隔离；教案 retrieve 与课堂线程按 `userId` 读写 `user/<userId>` 与 `student_type/<userId>/<type>`（`default` 用户兼容旧的 `student_type/<type>` 读路径；旧单行画像表启动时自动迁移到 `default`）。局限：匿名 id 可被伪造，清空 cookie 即新用户，不可作为访问控制，勿直接暴露公网。
- **MCP 多服务器（第三方接入）**：`McpServerRegistry` 统一管理内置 Node（Streamable HTTP）与外部 MCP（stdio / HTTP），每次调用建立短连接（`session()` 供同一连接内连续调用，避免反复拉起子进程）；服务器状态探测并发执行并缓存 30s，单台失败只标记该服务器 `error`，不影响其他服务器；官方 Filesystem MCP 默认以 `--read-only` 只读挂载 `agent-service/data/mcp-files`（示例教研资料），`AGENT_MCP_SERVERS` 用 JSON 追加任意 MCP（如 fetch）。外部 MCP 教研资料已接入课堂/教案 retrieve 节点（`McpKnowledgeSource`，零 LLM 成本、按需读取、30s 缓存、失败不阻塞），目前自动接入面向支持 `directory_tree`/`read_text_file` 的 Filesystem 类 MCP，只读文本类文件，不写入 RAG 索引；其他 MCP 工具仍可在「运行诊断 → MCP 工具」与 `/api/mcp/*` 发现与试调用。
- **A2A 协议演示（非产品主链路）**：`agent-service/app/a2a/` 把备课 critic 包装为「教研评审 Agent」，暴露 Agent Card 与 JSON-RPC `POST /a2a`（`message/send` / `tasks/get` / `tasks/cancel`），Task 状态 `submitted → working → completed | failed`，Artifact 含结构化评审（data）与 Markdown 报告（text）；`review_lesson_draft` 与教案工作流 critic 节点共用同一实现，模型不可用时回退规则评审并在 `metadata.source` 标注。BFF 的 `POST /api/a2a/lesson-review` 作为 A2A 客户端调用并写入运行诊断（`a2a.lesson_review`），`npm run a2a:demo` 直连演示协议。局限：Task 存内存（TTL 1h，重启清空），不支持 streaming / push notification / 取消任务，仅 1 个技能；用于讲清「MCP 管工具、A2A 管 agent 间协作」。
- **运行诊断与冒烟**：Python 运行时的节点 trace（`retrieve / orchestrate / student_actor / observer / draft / critic / revise`）经 `pythonTraceToAgentSteps` 映射为统一轨迹并写入 `agent_runs`，前端「运行诊断」页按任务筛选展示；本地 Ollama 不返回 token 用量，此类记录 token 记 0、页面显示「—」。`npm run smoke` 在独立端口（18790 / 18787）起服务并跑通健康检查 → 记忆（含向量召回状态）→ 豆包式用户记忆（新增 / 编辑 / 开关拦截 / 显式「记住…」/ 跨用户隔离 403 / 自动清理）→ MCP → A2A（Agent Card 发现 + 教研评审 + 运行记录）→ 检索 → 建课 → 课堂回合 → 运行记录 → 教案流式生成（含外部 MCP 引用断言），不依赖已有 dev 进程；每次冒烟使用独立匿名用户 id，不污染开发库里的个人记忆与画像。教案 draft/revise 单次输出较长，单独使用 90s 超时（`AGENT_LESSON_LLM_TIMEOUT_S`），避免本地 7B 贴近 30s 超时回退模板。
- **用户长期记忆可复现评测**（2026-12-18，`npm run eval:user-memory`，详见 `docs/experiments/06-user-memory.md`）：显式「记住…」解析 34 条 golden 34/34、负例零误触发；7B 自动抽取 20 段对话（14 正例 + 5 噪声 + 1 边界）对话召回 92.9%、条目有效 93.8%、噪声误抽 20%、kind 80%；四条链路提示词注入检查 6/6；真实 BFF 主对话 A/B（4 题 × 真实开关）有记忆 4/4 命中、无记忆 0/4，SSE `memory` 事件 4/4 vs 0/4。评测暴露并修复：抽取提示词示例 `confidence:0.0` 被 7B 照抄导致自动抽取全部被阈值拦截；multer 回调丢失 AsyncLocalStorage 上下文导致主对话记忆静默失效（`resumeUserContext`）。
- **真实 A/B 已跑但样本小**（2026-12-17，本地 qwen2.5:7b，详见 `docs/experiments/` 与 `docs/experiments/data/`）：课堂 node vs python（3 主题 × 4 轮 × 2 重复 = 24 轮/运行时，独立 14B 评委盲评 python 14:10、p≈0.54 不显著；python 均轮 19.7s vs 32.6s、LLM 100% vs 61.9%；node 每会话 5 类学生/2.63 人/轮/27 事件更丰富）；备课单次 vs 反思闭环（3 课题 7B 自评时盲评单次 2:1；扩到 5 课题 × 2 重复 + 独立 14B 评委后闭环 7:3 胜、82.8→85.3，但耗时 3.1 倍、p≈0.34 不显著）；记忆开/关（10 轮 × 2 重复 = 20 样本，独立 14B 评委盲评 12:8、p≈0.50 不显著、延迟无显著差异）。均未达统计显著，只作方向性信号；下一步用非 Qwen 系列评委复核。
- **Langfuse 未配置真实云端 key**：traces/prompt/datasets 代码链路已接入并通过无 key no-op 与 fake client 单测，但未在真实 Langfuse 项目上验证上报与 dataset experiment（与 Node 侧一致，属可选观测能力）。
- **不做**：全量 Python 重写、前端重做、同时引入多个向量库、为凑关键词堆砌组件。
