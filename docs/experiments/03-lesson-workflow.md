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
| 真实本地模型对比（单次生成 vs 反思闭环） | **已跑三轮，见下节**：默认配置下 7B 评委打分 80–85 从不触发修订；阈值调到 85 后 3/3 触发修订，但盲评单次 2:1 闭环、耗时约 3 倍，**未验证出质量提升** |

（mock 测试中第一轮 critic 打分 70、修订后 92；这是验证图逻辑，不代表真实模型一定提升。）

## 真实模型 A/B：单次生成 vs 反思闭环（2026-12-17）

**设置**：3 个课题（小学数学《分数的初步认识》、初中语文朱自清《春》、小学科学《声音的传播》），本地 Ollama `qwen2.5:7b`，`search=None`（不接 RAG，隔离变量）；单次生成 = 同样的 draft 提示词直接产出一稿；反思闭环 = `draft → critic →（revise → critic）*`，`maxRevisions=1`。质量评估采用盲评 pairwise（同模型当独立评委、奇偶课题交换 A/B，存在自评偏好）+ 客观结构指标。脚本 `agent-service/scripts/lesson_ab.py`，三轮原始结果 `docs/experiments/data/lesson-ab-v1.json`（原评委+阈值 80）、`lesson-ab-v2.json`（严格评委+阈值 80）、`lesson-ab.json`（严格评委+阈值 85）。

| 轮次 / 配置 | 是否触发修订 | 修改前→后 critic 分数 | 平均耗时（单次 vs 闭环） | 平均 LLM 调用 | 盲评结果（单次 : 闭环） | 盲评均分（单次 vs 闭环） |
|---|---|---|---|---|---|---|
| v1 原评委提示词 + 阈值 80 | 0/3 | 85.0（全部不低于阈值） | 24.7s vs 30.2s | 1 vs 2 | 2 : 1 | 86.0 vs 85.0 |
| v2 严格评委提示词 + 阈值 80 | 0/3 | 82 / 80 / 82 | 35.3s vs 49.6s | 1 vs 2 | 3 : 0 | 86.0 vs 82.3 |
| v3 严格评委提示词 + 阈值 85 | 3/3 | 82→82 / 78→80 / 82→82 | 35.0s vs 102.5s | 1 vs 4 | 2 : 1 | 86.7 vs 85.0 |

**过程与发现**：

1. **v1：7B 评委过宽，回环根本不触发**。原评审提示词下 critic 对三份教案都给 85 分（≥阈值 80），`revisionCount=0`，闭环实际只多做了一次 critic 调用，盲评略输（2:1），说明“有回环代码”不等于“会有反思”。
2. **校准评审提示词**（`LESSON_CRITIC_SYSTEM` v2）：加入分档标准（优秀 85–95、合格 70–84、待改进 50–69）、要求每个维度 comment 引用教案原文依据、要求 issues ≥1 条可执行问题。v2 下分数降到 82/80/82 且给出具体问题（如“缺少针对区分分子和分母的具体环节”），区分度与可读性明显更好，但 80 分不满足 `< 80`、82 分高于阈值，仍 0/3 触发修订。
3. **v3：阈值 85 让回环跑通，但没看到质量收益**。3 个课题全部触发修订且 `changed=true`，修订后复评分数几乎没有变化（82→82、78→80、82→82）；耗时从 35.0s 涨到 102.5s（约 2.9 倍，4 次 LLM 调用）；盲评中单次生成 2:1 胜出（均分 86.7 vs 85.0），与 v1 一样没有证据表明反思闭环提升教案质量。
4. **结论（如实记录）**：在本地 7B 模型 + 同模型自评 + 3 个课题的小样本下，反思闭环**没有可验证的质量提升**，反而增加约 3 倍延迟；因此**默认配置保留阈值 80**（避免无收益的额外耗时），不宣称“反思闭环让教案更好”。可能原因：同模型既写又评存在自评偏好、7B 修改能力有限、单轮评审意见不够具体、样本太小。

## 扩展实验：5 课题 × 2 重复 + 独立评委 qwen2.5:14b（2026-12-17）

**设置**：为排除“同模型自评”的干扰，把盲评交给独立的更大模型 `qwen2.5:14b`（生成与 critic 仍为 `qwen2.5:7b`），课题扩到 5 个（fraction / spring / sound / season / qin）× 2 次重复，共 10 组配对；`maxRevisions=1`、`qualityThreshold=85`、严格评审提示词 v2，`search=None`。脚本分两阶段：`lesson_ab.py --phase generate --repeats 2` → `--phase judge --judge-model qwen2.5:14b`，原始结果 `docs/experiments/data/lesson-ab-expanded.json`。

| 指标（10 组配对） | 单次生成 | 反思闭环 |
|---|---|---|
| 盲评胜场（14B 独立评委） | 3 | **7** |
| 盲评平均分 | 82.8 | **85.3** |
| 平均耗时 | 36.3s | 112.7s（3.1 倍） |
| 平均 LLM 调用次数 | 1.0 | 4.0 |
| 修订触发 | — | 10/10 |
| critic 修订前 → 后均分 | — | 81.4 → 81.6 |

**观察**：

1. **换独立评委后方向反转**：7B 自评时单次 2:1 胜，14B 盲评下闭环 7:3 胜、均分 +2.5，说明之前“无提升”的结论至少部分受同模型自评偏好影响。
2. **但证据仍不足以宣称“有效”**：n=10 的 7:3 在符号检验下 p≈0.34（不显著）；14B 与 7B 同属 Qwen 系列，仍可能有风格偏好；且部分样本的评委 `reason` 与分数方向不一致（如 fraction r2 判 single 90 / workflow 85，理由却写“教案B更全面…”），说明 14B 评委的理由生成并不可靠，只能看它给出的分数与胜场。
3. **critic 分数几乎不动（81.4→81.6），盲评却提高**：说明提升来自修订稿整体质量（活动设计更具体、评价闭环更完整），而不是 critic 自己打高分。
4. **成本明确**：平均耗时 36.3s → 112.7s、调用 1 → 4 次；因此默认阈值仍保留 80（默认不触发修订），需要时显式调高阈值启用闭环。

## 观察与结论

1. **回环条件必须有双重终止**（分数达标 或 轮次用尽），且修订失败要把轮次推进到底，否则模型反复失败会拖死请求；
2. **结构化教案 schema 校验**（至少 3 章、补全缺失必需章节）保证下游 Node 诊断与导出不因模型输出波动而崩溃；
3. 规则评审刻意给出中低分，让“LLM 不可用”时仍能演示完整回环并终止。

## 局限

- 真实 A/B 样本仍小：首轮 3 课题 × 3 配置（7B 自评）+ 扩展 5 课题 × 2 重复（14B 独立评委），均未做显著性检验（7:3 符号检验 p≈0.34）；评委与生成模型同属 Qwen 系列，且部分 reason 与分数方向不一致，评委可靠性有限；
- 实验 `search=None`，没有测“接入 RAG 依据”后的单次 vs 闭环差异；
- Node 仅接入 `generate` 模式，`refine` 与流式 `/api/lesson-plans/generate/stream` 仍走原链；
- 规则评审（LLM 不可用时的回退）按章节完整度/篇幅打分，分数刻意偏低用于触发回退链路验证，不代表质量。

## 下一步

- 用非 Qwen 系列的第三模型复核盲评，扩到更大样本并做显著性检验（如 bootstrap 置信区间 / 符号检验）；
- 实验接入真实 RAG 检索（`knowledgeBaseIds`），验证“有课标依据”是否让闭环修订更有价值；
- 将 `refine` 与 Node SSE 也接到 LangGraph 工作流，实现前端逐节点进度展示；
- 评估更强 critic（如更大模型或两阶段评审）能否让修订真正提升盲评分数，再决定是否提高默认阈值。
