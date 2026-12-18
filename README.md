<div align="center">

# 易师训 · YiShiXun

**面向师范生的多智能体教学实训平台**

从对话开始训练，从证据形成成长

[![CI](https://img.shields.io/github/actions/workflow/status/www1021/YiShiXun/ci.yml?branch=main&label=CI&logo=github)](https://github.com/www1021/YiShiXun/actions)
[![License](https://img.shields.io/github/license/www1021/YiShiXun?color=blue)](LICENSE)
[![Node](https://img.shields.io/badge/Node.js-22-339933?logo=node.js&logoColor=white)](https://nodejs.org)
[![Python](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)](https://www.python.org)
[![LangGraph](https://img.shields.io/badge/LangGraph-1.x-1C3C3C?logo=langchain&logoColor=white)](https://langchain-ai.github.io/langgraph/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.1x-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![Qdrant](https://img.shields.io/badge/Qdrant-1.x-DC244C?logo=qdrant&logoColor=white)](https://qdrant.tech)

[核心能力](#核心能力) · [架构](#架构) · [评测结果](#评测结果) · [快速开始](#快速开始) · [测试与评测](#测试与评测) · [文档](#文档)

</div>

---

易师训把师范生的真实教学过程（**教案 → 说课 → 模拟课堂 → 实习反思**）变成一条可复现、可复盘、可沉淀的训练闭环：多智能体虚拟学生实时参与课堂，每一次训练都产生结构化证据，并汇聚为可追溯的成长档案。

后端采用 **Node BFF + Python Agent Service** 双服务架构：Express 保留业务与状态，FastAPI + LangGraph 承载多智能体编排、RAG 2.0、长期记忆、反思闭环工作流、MCP Client 与 A2A 协议演示，默认走 Python Agent Runtime（`AGENT_RUNTIME=node` 可切回旧 TS 实现），Python 不可用时自动回退旧链路。

## 核心能力

### 教学实训

| 模块 | 能力 |
|---|---|
| **模拟课堂** | 多智能体虚拟学生（学优 / 中等 / 薄弱 / 沉默 / 调皮）实时应答；跑题、插嘴、纪律等课堂事件触发与闭环；点名路由、观察提示、课堂报告；**暂停 / 继续 / steer 调控**；坚持「系统不替教师发言」；引用长期记忆时给出轻提示（哪名学生、哪条记忆），并参考教师画像与长期偏好；检索节点按需读取第三方 Filesystem MCP 中的本地教研资料 |
| **说课训练** | 阶段结构检测，研究员 / 教研员 / 专家多角色提问与追问答辩，自动生成训练报告；追问与答辩点评会参考教师画像与长期记忆，并展示本轮参考的记忆 |
| **教案** | 教案生成、诊断、优化与 docx 导出；Python 侧提供 `draft → critic → revise` 反思闭环工作流与 SSE 进度；结果页展示教研评审（初评/复评分、修订轮次、问题与建议、引用文档）与本轮参考的长期记忆；检索节点按需读取外部 MCP 教研资料，并以「外部教研资料（MCP）」引用展示 |
| **实习反思** | 基于课堂观察证据的反思生成、诊断与优化 |
| **成长档案** | 汇聚四类训练，自动生成提问、语言、控场、应变、公平等多维诊断与成长趋势 |
| **知识库** | 课件 / 文档上传、混合检索与引用；与 RAG 2.0 索引实时同步 |
| **长期记忆** | 豆包式用户长期记忆（`user/<匿名用户id>` 命名空间，**按浏览器匿名用户隔离**）：**默认开启**，对话中自动提炼偏好与个人信息，也支持在对话里说「记住…」立即写入；记忆管理页可查看/新增/编辑/删除单条、按组或全部清空、编辑或重新生成**用户画像摘要**、一键开关（关闭后不新增不召回、已有记忆保留）；召回采用 **bge-m3 向量 + 关键词混合评分**（向量不可用时自动回退关键词），页面显示向量索引状态；画像与记忆同时注入**主对话、教案生成、虚拟课堂、说课训练**四条链路；课堂学生表现记忆（`student_type/<匿名用户id>/*`）继续独立沉淀；匿名身份由前端 `ysx_uid` cookie 提供（脚本可用 `X-User-Id` 请求头），清空 cookie 即新用户，不是登录鉴权 |
| **运行诊断** | 每次课堂回合 / 课堂调度 / 备课工作流与 A2A 教研评审都写入运行记录：成功率、平均耗时、工具调用、参数校验失败步骤与 Token；可展开查看逐节点轨迹（检索 → 调度 → 学生 Actor → 评审 → 修订 / Agent Card 发现 → critic → message/send）；「MCP 工具」页可查看并试调用内置与第三方 MCP 工具 |
| **易班联动** | 易班优课、易班实践、易班社群场景接入 |

### Agent 工程

- **课堂多智能体（LangGraph）**：回合子图 `retrieve → orchestrate → Send 并行 student_actor ×N → observer`；线程图 `wait_for_teacher(interrupt) ↔ run_turn`，`AsyncSqliteSaver` 持久化（`thread_id = sessionId`），支持暂停、恢复、指令注入与断点重放。
- **RAG 2.0**：清洗（零宽字符 / 页码 / 页眉页脚 / SimHash 近重复）→ 结构感知父子切片（1200 / 400，句级 15% overlap，表格独立）→ `bge-m3` → **Qdrant 向量 + SQLite FTS5（jieba）混合检索** → RRF（k=60）→ 拒答 → MMR → 引用。
- **长期记忆 + 会话摘要**：LangGraph `AsyncSqliteStore` 按匿名用户隔离：`student_type/<userId>/*` 沉淀该用户课堂里的学生表现记忆（每轮确定性抽取、置信度过滤、去重、容量淘汰）；`user/<userId>` 保存教师侧用户记忆（`preference` 教学偏好 / `fact` 个人信息 / `note` 备注），用户画像摘要（`memory_profile`，按 `user_id` 一行）与记忆开关（`memory_settings`，按用户独立）同样按用户隔离。用户记忆有显式「记住…」确定性解析、对话结束后后台 LLM 抽取（ADD-only + 去重强化，可用 `AGENT_MEMORY_AUTO_EXTRACT_ENABLED=0` 关闭）和手动新增/编辑三条写入路径；召回为 **bge-m3 向量（独立 `memory_embeddings` 表，缺失向量按需补齐）与中文关键词重叠的混合评分**，embedding 不可用时自动退回纯关键词；每 4 轮增量摘要注入调度提示词，失败确定性回退。
- **运行可观测**：课堂回合（Python）、课堂调度（Node 工具循环）、备课工作流（Python）与 A2A 教研评审统一落库到 `agent_runs`（任务、模型、状态、逐节点轨迹、工具调用、耗时、token），`/api/ai/agent-runs`、MCP `list_agent_runs` 与前端「运行诊断」页共享同一份记录。
- **统一数据落盘**：checkpoint、长期记忆 Store、RAG 索引元数据统一保存在 `agent_runtime.db`；向量在 Qdrant（`QDRANT_MODE=server` 走 Docker，`local` 为本地文件模式）。
- **工具层 + MCP**：Pydantic 工具注册表（`rag_search` / `memory_search`）；Node `/mcp` 暴露 7 个工具（课堂状态 / 时间线 / 调控 / 知识检索 / 轨迹 / 用量）；Python 官方 SDK MCP Client 支持多服务器（Streamable HTTP / stdio），内置 Node 工具并默认接入**第三方官方 Filesystem MCP**（只读挂载 `agent-service/data/mcp-files` 示例教研资料），`AGENT_MCP_SERVERS` 可追加任意 stdio / HTTP MCP；「运行诊断 → MCP 工具」可直接查看服务器状态、工具列表并试调用；**课堂与教案的 retrieve 节点按需通过 MCP 读取 Filesystem 中的本地教研资料**（复用同一连接列目录 + 读文本，关键词挑片段、30s 缓存、失败不阻塞），不依赖是否选择知识库，教案结果作为外部引用展示。
- **A2A 协议演示（Agent-to-Agent）**：把备课 critic 复用包装为「教研评审 Agent」（`agent-service/app/a2a/`），暴露 Agent Card（`/.well-known/agent-card.json`）与 JSON-RPC `POST /a2a`（`message/send` / `tasks/get` / `tasks/cancel`），支持 Task 生命周期（`submitted → working → completed | failed`）与 Artifact（结构化五维评审 + 可读 Markdown 报告）；Node BFF 提供 `POST /api/a2a/lesson-review` 作为 A2A 客户端调用并把协作轨迹写入「运行诊断」（`a2a.lesson_review`），`npm run a2a:demo` 可直连演示协议。用于讲清「MCP 管工具、A2A 管 agent 间协作」；**协议演示，不在产品主链路中**。
- **模型网关**：统一 OpenAI 兼容与 Anthropic Messages 协议，超时 / 指数退避重试 / 跨服务商回退 / 用量落库；**LLM 评委**（rubric + 原文证据 + 严格 JSON 校验），规则前置门禁不通过不消耗 token。
- **可观测性（可选）**：Node 与 Python 双侧接入 Langfuse（traces / generations / prompt management / datasets），未配置 key 时全部 no-op。
- **评测体系**：promptfoo 四套配置（judge / orchestrator / rag / tool）+ 24 条中文 RAG 黄金集 + 可复现的真实模型 A/B 脚本。

## 架构

```mermaid
flowchart LR
  FE["React 19 前端<br/>src/"] -->|REST / SSE / WS| BFF["Node Express BFF<br/>server/ · :8787"]
  BFF -->|"内部 HTTP<br/>AGENT_SERVICE_URL"| AG["Python Agent Service<br/>agent-service/ · :8790"]
  BFF -.->|"/mcp · 7 工具"| MCP["内置 MCP Server"]
  AG -->|"MCP Client"| MCP
  AG -->|"stdio / HTTP"| EXT["第三方 MCP<br/>Filesystem 等"]
  BFF -->|"A2A Client<br/>Agent Card + message/send"| A2A["A2A 教研评审 Agent<br/>/.well-known/agent-card.json · /a2a"]

  subgraph AGENT["agent-service（FastAPI + LangGraph）"]
    G1["graphs/classroom_turn<br/>Send 并行 student_actor"]
    G2["graphs/classroom_thread<br/>interrupt / resume"]
    G3["graphs/lesson_workflow<br/>draft → critic → revise"]
    R["rag/<br/>混合检索 + 拒答 + MMR"]
    M["memory/<br/>长期记忆 + 摘要"]
    T["tools/ + mcp_client/"]
  end
  AG --- G1 & G2 & G3 & R & M & T

  G2 & M & R --> RT[("agent_runtime.db<br/>checkpoint / Store / rag_*")]
  R --> QD[("Qdrant<br/>server 或 local")]
  AG --> EMB["Ollama bge-m3"]
  AG --> LLM["Ollama qwen2.5:7b"]
  AG -.-> LF["Langfuse（可选）"]
  BFF --- DB[("SQLite 业务库")]
```

> 完整架构图、一轮课堂时序图、接口清单与配置说明见 [`docs/architecture.md`](docs/architecture.md)。

## 评测结果

> 所有数字均来自可复现脚本，原始数据在 [`docs/experiments/data/`](docs/experiments/data/)，结论与局限如实记录在 [`docs/experiments/`](docs/experiments/)。

### RAG 2.0（24 条中文黄金集）

| 指标 | 升级前 | 升级后 |
|---|---|---|
| Recall@3 | 88.9% | **100%** |
| Recall@5 | 94.4% | **100%** |
| MRR@5 | 0.817 | **0.907** |
| nDCG@5 | 0.849 | **0.931** |
| 无答案拒答准确率 | 16.7% | **100%**（误拒 0%） |

### 真实模型 A/B（本地 Ollama，零云端 token 成本）

| 实验 | 设置 | 结果 |
|---|---|---|
| 课堂：Node 运行时 vs Python 运行时 | 3 主题 × 4 轮 × 2 重复（24 轮/运行时），独立评委 `qwen2.5:14b` | Python 盲评 **14:10**（p≈0.54 不显著）、均轮 19.7s vs 32.6s、48 条回应全 LLM 且契约校验 100%；Node 每会话覆盖 5 类学生、2.63 人/轮、27 个事件，但 29% 回应回退（18 fallback + 6 rule）；3 轮 7B 自评时曾 node 2:1 → 结论依赖评委 |
| 备课：单次生成 vs 反思闭环 | 5 课题 × 2 重复，独立评委 `qwen2.5:14b` | 闭环盲评 **7:3** 胜、均分 82.8 → 85.3，但耗时 36.3s → 112.7s（3.1 倍）、调用 1 → 4 次；7B 自评时曾 2:1 偏向单次 → 结论依赖评委，n=10 符号检验 p≈0.34 不显著，默认阈值仍保留 80 |
| 记忆：开 vs 关 | 10 轮 × 2 重复（20 样本），独立评委 `qwen2.5:14b` | 注入 20/20 轮，盲评开记忆 **12:8**（p≈0.50 不显著）、延迟无显著差异（9.51s vs 9.16s）；开记忆时沉默学生出现 3 次 silent（关 0 次），体现“强化画像”的双刃性 |
| Prompt 版本：调度 v0→v1 / 评审 v1→v2 | 调度 3 主题 × 4 轮 × 2 重复；评审 3 课题 | 调度：每轮平均回应 1.29→**2.0** 人、会话类型覆盖 3.5→**4.83**、`off_topic` 占比 41.9%→**16.7%**；评审：打分 85/85/85→**82/80/82** 且 3/3 给出具体问题（详见[实验 05](docs/experiments/05-prompt-versions.md)） |
| 用户长期记忆：解析 / 抽取 / 注入 | 显式解析 34 条 golden；7B 抽取 20 段对话标注集；真实 BFF 主对话 4 题 × 开关 | 显式解析 **34/34**、负例零误触发；7B 抽取对话召回 **92.9%**、条目有效 **93.8%**、噪声误抽 20%、kind 80%（修正 `confidence:0.0` 示例后 16/16 入库）；主对话 A/B 有记忆 **4/4** 命中、关闭开关 **0/4** 注入（详见[实验 06](docs/experiments/06-user-memory.md)） |
| 链路延迟与主对话 A2A 多智能体 | 真实 BFF 分阶段计时；复杂教学问题触发三个子智能体并行 | 主对话体感解锁（answer_ready）由 ~30s 降至 **9.1s**（训练评价异步化，不降质量）；协同触发时三子智能体 **0.24s 内同时 working**、~23s 聚合完成，简单问题 0 次触发；子任务开始/完成经 SSE 流式推送（streamLog 3→6 逐条可见），把空白等待变成可见进展（不缩短总时长）；判定可观测（30 条人工标注 golden：**误触发率 FPR 0.176**、漏触发 0.077）；代价是触发轮 answer_ready 约 55–74s（详见[实验 07](docs/experiments/07-chat-team.md)） |

<details>
<summary>测试与实验覆盖</summary>

- **Node**：`npm run test:ai` 59 passed（网关 / 评委 / Prompt / 工具循环 / 课堂调度 / 调控 / Python 运行时契约 / 运行轨迹映射 / 教案工作流适配 / MCP / A2A Client / 用户记忆格式化与注入 / 匿名用户上下文与 multipart 上下文恢复），`npm run test:knowledge` 1 passed。
- **Python**：`pytest` 92 passed / 2 skipped（Qdrant 集成与 MCP Node 联调需环境变量开关；Filesystem MCP 集成用例在已 `npm install` 时默认运行；A2A 用例覆盖 Agent Card、message/send、tasks/get 轮询、规则回退与 JSON-RPC 错误码；记忆用例覆盖开关/编辑/画像/显式记住/抽取、四条链路注入、多用户隔离与旧画像表迁移），mock LLM 不消耗真实 token。
- **真实模型冒烟**：本地 `qwen2.5:7b` + `bge-m3`；A2A 教研评审约 12–19s（综合得分 75–82，5 步运行记录）；课堂回合约 15s、引用记忆 2–3 条；教案流式生成约 52–90s（6 章节，外部 MCP 引用 1 条）；`npm run smoke` 13/13 通过（含记忆向量、用户记忆增改删与开关、跨用户隔离 403、外部 MCP 引用与 A2A 运行记录断言）。

</details>

## 快速开始

**环境要求**：Node.js 20+（推荐 22）。完整 Agent 链路另需 Python 3.12+ / [uv](https://docs.astral.sh/uv/)、[Ollama](https://ollama.com)（`bge-m3`、`qwen2.5:7b`）与 Docker（Qdrant）。

### 1. 仅启动 Node 服务（最小体验）

```bash
npm install
cp .env.example .env        # 按需填写模型 API Key；不填也可启动，AI 能力回退规则链
npm run dev:server          # 后端 http://127.0.0.1:8787
npm run dev:client          # 前端 http://127.0.0.1:5173
```

### 2. 启用完整 Agent Service（全本地、零云端 Key）

```bash
uv sync --directory agent-service
docker compose up -d qdrant                       # 或 QDRANT_MODE=local 免容器
ollama pull bge-m3 && ollama pull qwen2.5:7b
npm run rag:reindex                               # 将 knowledge.db 索引进 RAG 2.0

# 启动三端（默认即 AGENT_RUNTIME=python，同时起 Node BFF / Vite / Python Agent Service）
npm run dev                                       # server :8787 + client :5173 + agent :8790
```

启动后可访问：

| 服务 | 地址 |
|---|---|
| 前端 | http://127.0.0.1:5173 |
| Node BFF 健康检查 | http://127.0.0.1:8787/api/health（含 `agentRuntime`） |
| Python Agent Service | http://127.0.0.1:8790/health · OpenAPI `/docs` |
| MCP 端点 | http://127.0.0.1:8787/mcp（Streamable HTTP，无状态） |
| 第三方 MCP | 默认 Filesystem（stdio，只读挂载 `agent-service/data/mcp-files`）；`AGENT_MCP_SERVERS` 可配置更多 stdio / HTTP MCP |
| A2A 协议演示 | Agent Card：http://127.0.0.1:8790/.well-known/agent-card.json · JSON-RPC：`POST http://127.0.0.1:8790/a2a` · BFF 客户端：`POST /api/a2a/lesson-review` |

## 测试与评测

```bash
# 单元测试（全部 mock，不消耗真实 token）
npm run test:ai
npm run test:knowledge
npm run test:agent                                # 等价于 pytest（92 passed / 2 skipped）

# 端到端冒烟（自动起 Python Agent + Node BFF，走通 MCP、A2A、课堂回合与教案生成）
npm run smoke                                     # 约 2 分钟，需本机 Ollama 已 pull qwen2.5:7b / bge-m3
npm run smoke -- --skip-lesson                    # 跳过较慢的教案生成

# A2A 最小 demo（需 Python Agent Service 已启动）
npm run a2a:demo                                  # 纯 A2A：Agent Card 发现 → message/send → tasks/get 轮询 → Artifact
npm run a2a:demo -- --blocking                    # 同步模式：message/send 直接等评审完成
npm run a2a:demo -- --via-bff                     # 经 Node BFF 调用，并写入「运行诊断」（a2a.lesson_review）

# 用户长期记忆评测（解析 / 抽取 / 注入检查 + 主对话真实链路 A/B，需本机 Ollama）
npm run eval:user-memory                          # 约 5 分钟；只跑确定性部分：uv run --directory agent-service python scripts/user_memory_eval.py --skip-llm

# 链路延迟 profiling + 主对话 A2A 多智能体协同（需本机 Ollama）
npm run profile:latency                           # 全链路分阶段耗时；--chat-only 只测主对话
npm run eval:chat-team                            # 复杂问题触发三个子智能体并行 + 流式文字 + 运行记录 + 判定可观测断言
npm run eval:team-trigger                         # 触发判定误触发率评测（30 条人工标注 golden，确定性零 token，无需 Ollama）

# 集成测试（需真实环境）
RAG_QDRANT_INTEGRATION=1 uv run --directory agent-service pytest tests/test_qdrant_integration.py
MCP_NODE_INTEGRATION=1   uv run --directory agent-service pytest tests/test_mcp_client.py   # Node /mcp 联调

# promptfoo 评测
npm run eval:validate                             # 校验四套配置
npm run eval:judge                                # LLM 评委
npm run eval:orchestrator                         # 课堂调度智能体（6 例）
npm run eval:rag                                  # RAG 检索与拒答
npm run eval:tool                                 # 工具调用 Agent Loop
uv run --directory agent-service python scripts/rag_eval.py   # 黄金集聚合指标

# 真实模型 A/B（需 Ollama；见 docs/experiments/）
npx tsx scripts/experiments/classroom_ab.ts       # 课堂（分别以 node / python 启动服务各跑一次）
uv run --directory agent-service python scripts/classroom_judge.py
uv run --directory agent-service python scripts/lesson_ab.py
uv run --directory agent-service python scripts/memory_ab.py
uv run --directory agent-service python scripts/prompt_ab.py         # 调度提示词 v0 vs v1（客观指标）

# Langfuse（可选，需 LANGFUSE_PUBLIC_KEY/SECRET_KEY）
uv run --directory agent-service python scripts/langfuse_datasets.py --sync --run
```

## 项目结构

```
├─ src/                      React 19 前端（模拟课堂、说课、教案、反思、知识库、长期记忆、运行诊断、成长档案）
├─ server/                   Express 5 BFF：业务状态 owner、模型网关、LLM 评委、MCP Server、A2A Client
│  ├─ ai/                    多服务商网关、工具调用循环、Prompt 管理、用量/轨迹
│  ├─ classroom/             课堂服务、虚拟学生、调度智能体、课堂事件、Python 运行时适配
│  ├─ mcp/                   MCP Server（7 个工具）
│  └─ a2a/                   A2A Client（Agent Card 发现 + JSON-RPC message/send + Artifact 解析）
├─ agent-service/            Python Agent Service（FastAPI + LangGraph + qdrant-client）
│  ├─ app/
│  │  ├─ graphs/             课堂回合图、课堂线程图、备课工作流
│  │  ├─ rag/                清洗、父子切片、混合检索、拒答、MMR
│  │  ├─ memory/             长期记忆 Store、checkpoint、记忆抽取与 API
│  │  ├─ tools/              Pydantic 工具注册表
│  │  ├─ mcp_client/         MCP Client（多服务器：Node + 第三方 stdio / HTTP）
│  │  ├─ a2a/                A2A 教研评审 Agent（Agent Card、JSON-RPC、Task 生命周期、Artifact）
│  │  └─ observability.py    Langfuse traces / prompt management
│  └─ data/mcp-files/        第三方 Filesystem MCP 只读挂载的示例教研资料目录
├─ evals/                    promptfoo 四套配置、RAG 黄金集（复用生产代码）
├─ scripts/                 端到端冒烟 smoke.mjs、A2A demo（a2a-demo.mjs）与课堂 A/B 实验脚本
├─ docs/                     架构、实验复盘、面试笔记、规划文档
└─ docker-compose.yml        Qdrant 编排
```

## 文档

- [架构设计](docs/architecture.md)：架构图、课堂时序图、接口清单、配置与取舍
- [实验复盘](docs/experiments/)：[RAG 2.0](docs/experiments/01-rag.md) · [课堂多智能体](docs/experiments/02-classroom-multiagent.md) · [备课工作流](docs/experiments/03-lesson-workflow.md) · [长期记忆](docs/experiments/04-memory.md) · [Prompt 版本 A/B](docs/experiments/05-prompt-versions.md) · [用户记忆评测](docs/experiments/06-user-memory.md) · [延迟 profiling 与主对话多智能体协同](docs/experiments/07-chat-team.md)
- [面试一页纸](docs/interview-notes.md)：项目亮点、技术选型与诚实边界
- [Agent 改造规划](docs/agent-upgrade-plan.md)：目标架构、里程碑与指标

## 已知局限

- 真实模型 A/B 样本较小（3 轮 / 3 课题、单次运行、同模型盲评），仅作方向性信号，不宣称统计显著；
- 默认运行时为 `python`（`AGENT_RUNTIME=node` 可切回旧 TS 实现）；教案的生成与优化（`generate` / `refine`）都走 Python LangGraph 工作流并推送逐节点进度（检索 → 初稿/诊断 → 评审打分 → 修订 → 复评 → 定稿），失败自动回退 Node 链；
- 长期记忆按 `student_type` 聚合而非学生个体；召回阈值为保守默认（`AGENT_MEMORY_MIN_VECTOR_SCORE=0.55`，bge-m3 对无关文本约 0.3–0.5），短查询语义命中偏保守，可按需调低；用户记忆的自动提炼只在主对话回答结束后后台触发（教案/课堂/说课只读不写），画像自动生成依赖本地 7B 模型，模型不可用时退回确定性整理；7B 自动抽取仍有噪声（20 段标注集：对话召回 92.9%、条目有效 93.8%、噪声误抽 20%、kind 80%），显式解析与注入检查由 `npm run eval:user-memory` 可复现；
- 多用户隔离基于**匿名身份**而非登录鉴权：前端首次访问写入 `ysx_uid` cookie（BFF 同时接受 `X-User-Id` 请求头），记忆 / 画像 / 开关 / 学生表现记忆按该 id 隔离；清空 cookie 即视为新用户、原数据仍留在库中；匿名 id 可被伪造，不可当作访问控制，请勿直接暴露公网；
- 本地 7B 模型纯文本约 0.6–0.65s/字，长会话摘要与高并发未压测；本地 Ollama 不返回 token 用量，运行诊断页对 Python 运行显示「—」；教案 draft/revise 单次可能接近 30s，已单独放宽到 90s（`AGENT_LESSON_LLM_TIMEOUT_S`）；
- 第三方 MCP 资料已接入课堂 / 教案 retrieve 节点，但自动接入目前面向 Filesystem 类 MCP（需支持 `directory_tree` / `read_text_file`），只读取文本类文件（md / txt / json / csv / yaml），不支持 PDF / 图片；资料不写入 RAG 索引，每次检索按需读取并缓存 30s；Filesystem MCP 默认 `--read-only` 只读挂载示例目录；
- A2A 教研评审 Agent + 主对话多智能体协同：Agent Card + JSON-RPC `message/send` / `tasks/get`，支持同步或非阻塞轮询；三个子智能体是**同一服务内的独立 A2A Task**（共享内存 TaskStore，TTL 1h、重启清空），不是跨进程远程 Agent；不支持 streaming / push notification / 取消任务。协同由确定性启发式触发，触发轮本地 7B 延迟显著升高（见实验 07），简单问题不触发；判定每次落 `data/team-triggers.db`（只存问题 hash + 长度，不存原文），`GET /api/ai/team-trigger-stats` 可查触发率/规则分布/空产出率（后者是代理指标，**不等于误触发率**，误触发率须由 `npm run eval:team-trigger` 的人工标注集测得，当前 FPR 0.176）；协同的 streamLog 流式文字只改善等待体感，不缩短总时长；课堂 / 教案主链路仍未走 A2A；
- `/mcp`、`/api/mcp/*`、`/a2a`、`/.well-known/agent-card.json`、`/api/a2a/*` 与 `/api/classroom/control` 为本地开发 / 演示端点，当前未接入鉴权，请勿直接暴露公网。

## 贡献与许可

欢迎 Issue 与 PR。提交前请确保 `npm run test:ai`、`npm run test:knowledge` 与 `npm run test:agent` 全部通过（CI 会同时检查 `ruff`、类型检查与构建）。

本项目基于 [MIT License](LICENSE) 开源。
