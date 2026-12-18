# 面试一页纸：YiShiXun Agent 化改造设计取舍

> 项目：易师训（教师培训全栈应用）→ 新增 Python Agent Runtime，对标「智能体开发 AI Agent」岗位。
> 用法：面试前 5 分钟快速过一遍「一句话定位 + 6 个必答取舍 + 诚实边界」。

## 1. 一句话定位

在保留 Node Express 业务 BFF 的前提下，新增独立的 Python Agent Service（FastAPI + LangGraph + Qdrant + SQLite FTS5 + LangGraph Store），把 RAG、课堂多智能体、长期记忆、备课工作流、MCP Client 做成**可回退、可评测、可观测**的能力；Node 通过 `AGENT_RUNTIME=node|python` 开关增量切换，旧链永远能兜底。

## 2. 六个必答取舍

| 问题 | 回答要点（带真实证据） |
|---|---|
| 为什么 Node + Python 双服务，不全量迁 Python？ | 现有业务（教案/说课/模拟课堂/反思/导出/语音/前端）已稳定，重写风险高收益低；Python 的 LangGraph/qdrant-client/MCP SDK 生态更成熟。双服务代价是契约维护，用类型化客户端（`agentClient.ts` / `pythonClassroomRuntime.ts` / `lessonWorkflowClient.ts`）、`AGENT_RUNTIME` 开关、失败自动回退和契约测试兜底。课堂状态 owner 仍在 Node，Python 只返回“本轮决策 + 学生反应 + trace”，避免双写。 |
| 为什么 LangGraph，不用 AutoGen 或手写循环？ | 课堂是强状态、需暂停/恢复/重放、要可测的流程：`StateGraph` + `Send` 并行学生 Actor + `interrupt/resume` + `AsyncSqliteSaver` checkpoint（thread_id=sessionId）与需求天然匹配。没有引入第二套框架；MCP 负责工具解耦。 |
| RAG 链路每个选择为什么？ | 中文教研文档层级强 → 清洗（页码/页眉页脚/SimHash 去重）+ 结构感知父子切片（小检大回）；BM25 保术语（课标编号/学科名词），dense（bge-m3，本地 0 token）保同义改写；RRF 免调权重；阈值拒答防幻觉；MMR 去重。**24 条黄金集实测**：Recall@3 88.9%→100%、MRR@5 0.817→0.907、nDCG@5 0.849→0.931、无答案拒答 16.7%→100%、误拒 0%，代价是平均延迟 0.15ms→49.9ms（本地 embedding）。 |
| 为什么 Qdrant？ | 本机 Docker 直接跑 server 版（`docker compose up -d qdrant`，:6333），Python 用 `AsyncQdrantClient(url=...)`，测试可切本地模式；payload 过滤按 baseId 限定知识库，uuid5 确定性点 ID 支持幂等重建。Milvus 太重，Chroma 生产演进与过滤能力弱一些。 |
| 记忆怎么防污染/膨胀，如何可解释？ | 分三层：① 会话摘要每 4 轮增量（LLM 失败回退确定性拼接），控制提示词长度；② 学生表现记忆 `student_type/<uid>/<type>`：课堂反应**确定性**抽取（不额外调 LLM），过置信度阈值（0.55）、精确/包含去重并强化旧条、每命名空间上限 200 按置信度+时间淘汰，召回用 **bge-m3 向量 + 中文关键词混合评分**（embedding 失败自动回退关键词）；③ 豆包式用户长期记忆 `user/<uid>`：显式「记住…」确定性解析（34 条 golden 34/34、零误触发）、回答结束后后台 7B 抽取（20 段标注集：对话召回 92.9%、条目有效 93.8%、噪声误抽 20%、kind 80%）、记忆页手动增改；用户画像摘要 + 开关 + 四条链路注入（主对话 / 教案 / 课堂 orchestrator / 说课，学生提示词不暴露教师画像）；真实 BFF 主对话 A/B 有记忆 4/4 命中、关闭开关 0/4 注入。评测还暴露并修掉两个真问题：7B 照抄提示词示例 `confidence:0.0` 导致自动抽取全部被阈值拦截；multer 回调丢失 AsyncLocalStorage 上下文导致主对话记忆静默失效（`docs/experiments/06-user-memory.md`）。 |
| 工具调用/结构化输出怎么保证稳定？ | Node 侧 `runToolAgent`（参数 JSON Schema 校验、错误回传自纠、步数上限、trace 落库）；Python 侧调度/学生/教案输出全部有白名单清洗、长度与枚举约束、必填章节补全；每步 LLM 失败都有确定性规则回退（规则调度、画像回答、模板教案），失败可见（`generationMode:"fallback"` / `validationPassed:false` / `trace.ok:false`）。 |

## 3. 可以现场展示的证据

- `docs/experiments/01-rag.md`：RAG 黄金集对比表 + 阈值标定 + 误拒分析（24 条黄金集，Recall@5 94.4%→100%、拒答 16.7%→100%）；
- `docs/experiments/02-classroom-multiagent.md`：课堂 LangGraph 图、pytest 单测 + 真实模型 A/B（node vs python，3 主题 × 4 轮 × 2 重复 = 24 轮/运行时，独立 14B 评委盲评 python 14:10、p≈0.54 不显著；python 均轮 19.7s vs node 32.6s、LLM 100% vs 61.9%、校验 100% vs 71.4%，但 node 覆盖 5 类学生/2.63 人/轮/27 事件更丰富；首轮曾暴露并修复 python 调度只选 1 人），原始数据在 `docs/experiments/data/`；
- `docs/experiments/03-lesson-workflow.md`：备课条件回环 + SSE + 真实模型 A/B——7B 自评时阈值 80 从不触发修订、阈值 85 盲评单次 2:1 闭环；扩到 5 课题 × 2 重复并换独立评委 `qwen2.5:14b` 后闭环 7:3 胜、均分 82.8→85.3，但耗时 3.1 倍、n=10 符号检验 p≈0.34 不显著，且评委 reason 有与分数不一致的样本 → 如实记录为“依赖评委的正向信号”，默认阈值保留 80；
- `docs/experiments/04-memory.md`：学生表现记忆写入/去重/淘汰/召回设计 + 真实开/关 A/B（10 轮 × 2 重复 = 20 样本，独立 14B 评委盲评 12:8、p≈0.50 不显著，延迟无差异）；
- `docs/experiments/05-prompt-versions.md`：Prompt 版本 A/B——调度提示词 v0→v1（每轮平均回应 1.29→2.0 人、类型覆盖 3.5→4.83、off_topic 41.9%→16.7%）；评审提示词 v1→v2（打分 85/85/85→82/80/82、3/3 给出具体问题）；
- `docs/experiments/07-chat-team.md`：延迟 profiling + 主对话 A2A 多智能体协同——先量出主对话体感瓶颈是「回答后同步等 25s 本地评委」而非生成，改 `answer_ready` 提前解锁后体感 30s→9.1s（评价异步化、质量不变）；再把 A2A 从单评审 Agent 扩成编排 Agent + 三个子智能体（学情 / 评审 / 资源）`asyncio.gather` 真并行，复杂问题自动触发、SSE 进度前端可见、运行诊断留痕；实测三子智能体 0.24s 内同时 working、简单问题 0 次触发；本轮补两项可讲证据：① **触发判定可观测**——`explainTeamTrigger` 返回命中规则+信号，每次判定落库（只存问题 hash+长度不存原文），`GET /api/ai/team-trigger-stats` 查触发率/规则分布/空产出率；30 条人工标注 golden 量出**误触发率 FPR 0.176**、漏触发 0.077（并明确区分「空产出率」只是白跑代理信号、不是误触发率，避免自证式指标），评测暴露并修掉一个真 bug：句首「帮我记一下…」记忆指令被 `帮我` 命中深问词误触发协同；② **协同流式输出**——子任务开始/完成各写一条 streamLog 经 SSE 增量推送，实测 0.24s 出 3 条 start、22.75s 聚合完 6 条，把空白等待变成可见进展（明确不缩短总时长、不包装成加速）；诚实边界：触发轮 answer_ready 约 55–74s，子智能体是同服务内 A2A Task 而非跨进程 Agent；
- `docs/experiments/06-user-memory.md`：豆包式用户长期记忆可复现评测——显式解析 34/34（零误触发）、7B 抽取 20 段对话（召回 92.9% / 条目有效 93.8% / 噪声误抽 20% / kind 80%）、四条链路注入检查 6/6、主对话真实 BFF A/B 有记忆 4/4 命中 vs 关闭 0/4；脚本 `agent-service/scripts/user_memory_eval.py`、`scripts/experiments/user_memory_chat_ab.mjs`；
- `docs/architecture.md`：mermaid 架构图 + 一轮课堂时序图 + 接口清单 + 运行方式；
- 评测：`evals/` 四套 promptfoo 配置（judge / orchestrator 6 例 / rag / tool），均通过 `promptfoo validate`；`scripts/rag_eval.py`、`scripts/experiments/classroom_ab.ts`、`agent-service/scripts/{classroom_judge,lesson_ab,memory_ab,user_memory_eval}.py`、`scripts/experiments/user_memory_chat_ab.mjs` 可复现全部指标。

## 4. 诚实边界（主动说，反而加分）

- 真实模型 A/B 已扩样本并用独立 14B 评委，但均未达统计显著，只能当方向性信号：**课堂** 24 轮盲评 python 14:10（p≈0.54）且更快（19.7s vs 32.6s），node 覆盖面/事件更丰富；**备课反思闭环** 5 课题 × 2 重复盲评 7:3（82.8→85.3，p≈0.34）但耗时 3.1 倍；**记忆** 20 样本盲评 12:8（p≈0.50）、延迟无差异。且评委与生成模型同属 Qwen 系列、评委理由文本较模板化。结论都如实写进实验文档，不宣称未验证的收益；
- 教案 generate / refine（含流式 SSE 节点进度）都已走 Python LangGraph 工作流，失败回退 Node 链；
- 学生表现记忆按 `student_type/<uid>/<type>` 聚合而非学生个体；用户长期记忆按匿名 `user/<uid>` 隔离（不是登录鉴权，清 cookie 即新用户）；7B 后台抽取仍有噪声（20 段标注集：噪声误抽 20%、kind 80%、漏抽「我们学校用北师大版教材」这类表达）；用户记忆注入效果目前只做了主对话 A/B（4 题），教案/课堂只验证了提示词注入，说课未做生成 A/B；
- 本地 7B 模型纯文本一轮约 0.6–0.65s/字（一轮课堂 8–20s，主对话普通问答解锁约 9s、done 约 39s），长会话摘要、真实 3 人并行与 20+ 轮对话未压测；主对话多智能体协同触发轮体感约 65s（本地 7B 跑三路子智能体 + 长回答），是用延迟换多角度依据的显式取舍，可一键关闭；

## 5. 如果被追问“你会怎么继续做”

1. 补大样本与独立评委：把课堂/教案 A/B 扩到 10+ 轮/5–10 课题、重复 3 次，固定温度与种子，用更强模型或人工 rubric 复核，再决定默认阈值与是否启用反思闭环；
2. 用户记忆评测扩样本：抽取标注集 50–100 段、主对话 10+ 题 × 3 次重复，补教案/说课生成 A/B；抽取后处理过滤「助手内容泄漏」并按关键词校正 `kind`；把 `user_memory_eval.py --skip-llm`（约 1s）接入 CI 作为回归门禁；
3. 外部 MCP 支持 PDF 等二进制教研资料解析（当前只读 md / txt / json / csv / yaml）；
4. 把 RAG + MCP + eval harness 抽成 `packages/agent-kit`（或独立小仓库，MIT + 示例 + CI）。
