# 实验 03：备课工作流（生成 → 评审 → 修订 → 复评）

## 假设

把教案生成从“单次生成”改为 LangGraph 条件回环「retrieve → draft → critic →（低于阈值且轮次 < 上限）revise → critic」后：

- 评审意见能被显式消费到修订提示词中，低分教案会被要求重写；
- 每个节点可单独观测（trace），并可通过 SSE 推进度；
- 模型不可用时仍能产出结构完整的模板教案。

## 改动

- `agent-service/app/workflows/lesson_workflow.py`：LangGraph `StateGraph`，节点：
  - `retrieve`：复用 RAG 混合检索（top5）拉取课标/教材依据；
  - `draft`：结构化 JSON 教案（必含 6 个章节：教学目标、教学重难点、学情分析、教学过程、评价设计、作业设计），失败回退确定性模板；
  - `critic`：五维评分（目标对齐、学情适配、活动设计、评价闭环、可操作性）+ issues + suggestions；LLM 失败回退规则评审（按章节完整度/篇幅打分，分数刻意低于阈值以触发回退链路验证）；
  - 条件边：`overallScore < qualityThreshold(默认 80)` 且 `revisionCount < maxRevisions(默认 1，最大 3)` → `revise`，否则 `finalize`；
  - `revise`：把原教案 + 评审意见交给修改提示词，输出新教案；LLM 失败则标记 `revisionCount = maxRevisions` 结束回环，避免死循环；
  - `finalize`：给出 `stoppedBy`（`quality_met` / `max_revisions`）。
- `POST /agent/lesson/draft`：返回 `draft / draftSource / critique / critiques / knowledge / revisionCount / stoppedBy / trace / provider / model / latencyMs`；
- `POST /agent/lesson/draft/stream`：SSE，逐节点推送 `event: step`（node + 更新字段），结束推送 `event: done`（完整结果），异常 `event: error`；
- Node 集成（`AGENT_RUNTIME=python` 且 `mode=generate`）：`server/lessonWorkflowClient.ts` 调 Python 工作流并将结果映射回现有 `LessonPlanDraft`，`/api/lesson-plans/generate` 后续诊断/对比/导出/保存逻辑不变；失败自动回退 Node 教案链。

## 验证与指标

| 项目 | 结果 |
|---|---|
| pytest（`tests/test_lesson_workflow.py`） | 4 个用例全绿：① 70 分触发修订、92 分通过，trace = retrieve/draft/critic/revise/critic，修订提示词包含上轮 issue；② 首稿 88 分不进入修订；③ LLM 失败走模板 + 规则评审、回环在 `max_revisions` 停止；④ HTTP 接口与 SSE 事件序列（6 个 step + done） |
| Node 契约测试（`server/lessonWorkflowClient.test.ts`） | 3 个用例全绿：响应映射（章节/评分/修订轮次/sourceNote）、不完整教案拒绝以触发回退、请求体字段映射 |
| 真实本地模型对比（单次生成 vs 反思闭环） | **未跑**（见局限），只有 mock 图的确定性验证 |

（mock 测试中第一轮 critic 打分 70、修订后 92；这是验证图逻辑，不代表真实模型一定提升。）

## 观察与结论

1. **回环条件必须有双重终止**（分数达标 或 轮次用尽），且修订失败要把轮次推进到底，否则模型反复失败会拖死请求；
2. **结构化教案 schema 校验**（至少 3 章、补全缺失必需章节）保证下游 Node 诊断与导出不因模型输出波动而崩溃；
3. 规则评审刻意给出中低分，让“LLM 不可用”时仍能演示完整回环并终止。

## 局限

- 真实 LLM（qwen2.5:7b）下「单次生成 vs 反思闭环」的分数差与耗时没有实测数据，不能宣称有效；
- Node 仅接入 `generate` 模式，`refine` 与流式 `/api/lesson-plans/generate/stream` 仍走原链；
- 评审是 LLM-as-judge，存在自评偏好（同一模型既写又评），真实评测应引入独立评委或人工 rubric。

## 下一步

- 写 `scripts/lesson_eval.py` 用 3–5 个课题对比单次/反思闭环的 critic 分数、修订触发率、时延与字数（同一评委模型、固定 temperature）；
- 用人工 rubric 或独立评委模型复核 LLM 评分偏差；
- 将 `refine` 与 Node SSE 也接到 LangGraph 工作流，实现前端逐节点进度展示。
