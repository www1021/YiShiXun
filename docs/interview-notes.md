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
| 记忆怎么防污染/膨胀，如何可解释？ | 分两层：① 会话摘要每 4 轮增量（LLM 失败回退确定性拼接），控制提示词长度；② 长期记忆用 LangGraph `AsyncSqliteStore`：课堂表现记忆由学生反应**确定性**抽取（不额外调 LLM），过置信度阈值（0.55）、精确/包含去重并强化旧条、每命名空间上限 200 按置信度+时间淘汰；召回用 jieba 关键词重叠 + 5% 新近度，零重叠直接丢弃；提供查/删/清空 API。真实开/关 A/B（10 轮 × 2 重复 = 20 样本，独立 14B 评委）：注入 20/20 轮、延迟无显著差异（9.51s vs 9.16s）、盲评开记忆 12:8——**p≈0.50 不显著，不宣称稳定收益**；开记忆时沉默学生出现 3 次 silent（关 0 次），说明记忆会强化画像倾向；召回仍是关键词不是向量。 |
| 工具调用/结构化输出怎么保证稳定？ | Node 侧 `runToolAgent`（参数 JSON Schema 校验、错误回传自纠、步数上限、trace 落库）；Python 侧调度/学生/教案输出全部有白名单清洗、长度与枚举约束、必填章节补全；每步 LLM 失败都有确定性规则回退（规则调度、画像回答、模板教案），失败可见（`generationMode:"fallback"` / `validationPassed:false` / `trace.ok:false`）。 |

## 3. 可以现场展示的证据

- `docs/experiments/01-rag.md`：RAG 黄金集对比表 + 阈值标定 + 误拒分析（24 条黄金集，Recall@5 94.4%→100%、拒答 16.7%→100%）；
- `docs/experiments/02-classroom-multiagent.md`：课堂 LangGraph 图、pytest 单测 + 真实模型 A/B（node vs python，3 主题 × 4 轮 × 2 重复 = 24 轮/运行时，独立 14B 评委盲评 python 14:10、p≈0.54 不显著；python 均轮 19.7s vs node 32.6s、LLM 100% vs 61.9%、校验 100% vs 71.4%，但 node 覆盖 5 类学生/2.63 人/轮/27 事件更丰富；首轮曾暴露并修复 python 调度只选 1 人），原始数据在 `docs/experiments/data/`；
- `docs/experiments/03-lesson-workflow.md`：备课条件回环 + SSE + 真实模型 A/B——7B 自评时阈值 80 从不触发修订、阈值 85 盲评单次 2:1 闭环；扩到 5 课题 × 2 重复并换独立评委 `qwen2.5:14b` 后闭环 7:3 胜、均分 82.8→85.3，但耗时 3.1 倍、n=10 符号检验 p≈0.34 不显著，且评委 reason 有与分数不一致的样本 → 如实记录为“依赖评委的正向信号”，默认阈值保留 80；
- `docs/experiments/04-memory.md`：记忆写入/去重/淘汰/召回设计 + 真实开/关 A/B（10 轮 × 2 重复 = 20 样本，独立 14B 评委盲评 12:8、p≈0.50 不显著，延迟无差异）；
- `docs/experiments/05-prompt-versions.md`：Prompt 版本 A/B——调度提示词 v0→v1（每轮平均回应 1.29→2.0 人、类型覆盖 3.5→4.83、off_topic 41.9%→16.7%）；评审提示词 v1→v2（打分 85/85/85→82/80/82、3/3 给出具体问题）；
- `docs/architecture.md`：mermaid 架构图 + 一轮课堂时序图 + 接口清单 + 运行方式；
- 评测：`evals/` 四套 promptfoo 配置（judge / orchestrator 6 例 / rag / tool），均通过 `promptfoo validate`；`scripts/rag_eval.py`、`scripts/experiments/classroom_ab.ts`、`agent-service/scripts/{classroom_judge,lesson_ab,memory_ab}.py` 可复现全部指标。

## 4. 诚实边界（主动说，反而加分）

- 真实模型 A/B 已扩样本并用独立 14B 评委，但均未达统计显著，只能当方向性信号：**课堂** 24 轮盲评 python 14:10（p≈0.54）且更快（19.7s vs 32.6s），node 覆盖面/事件更丰富；**备课反思闭环** 5 课题 × 2 重复盲评 7:3（82.8→85.3，p≈0.34）但耗时 3.1 倍；**记忆** 20 样本盲评 12:8（p≈0.50）、延迟无差异。且评委与生成模型同属 Qwen 系列、评委理由文本较模板化。结论都如实写进实验文档，不宣称未验证的收益；
- 备课工作流只接入了 Node 的 `generate`（非流式），`refine`/流式教案仍走 Node 链；
- 记忆召回是关键词而非向量；虚拟学生按 `student_type` 聚合而非个体；
- 本地 7B 模型纯文本一轮约 0.6–0.65s/字（一轮课堂 8–20s），长会话摘要、真实 3 人并行与 20+ 轮对话未压测；
- 长期记忆的“教师偏好”命名空间与抽取接口已就绪，但业务侧还没传入真实 teacherId。

## 5. 如果被追问“你会怎么继续做”

1. 补大样本与独立评委：把 A/B 扩到 10+ 轮/5–10 课题、重复 3 次，固定温度与种子，用更强模型或人工 rubric 复核，再决定默认阈值与是否启用反思闭环；
2. 长期记忆接 bge-m3 向量召回（`MemoryStore.search` 预留 embedder），并加前端记忆管理入口；
3. 备课 `refine` 与 Node 流式接口接入 LangGraph SSE，前端展示节点进度；
4. 把 RAG + MCP + eval harness 抽成 `packages/agent-kit`（或独立小仓库，MIT + 示例 + CI）。
