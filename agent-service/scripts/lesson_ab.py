"""备课工作流真实模型 A/B：单次生成 vs 反思闭环（draft -> critic -> revise -> critic）。

- 评测模型：本地 Ollama qwen2.5:7b（零 token 成本）；
- 对比对象：单次 draft 直接产出 vs 备课工作流最终稿（max_revisions=1，阈值 80）；
- 质量评估：盲评 pairwise（同一模型当独立评委，存在自评偏好，结论需保守解读）+ 客观结构指标；
- 结果增量写入 docs/experiments/data/lesson-ab.json，可中断恢复。

用法（仓库根目录）：
    uv run --directory agent-service python scripts/lesson_ab.py
    uv run --directory agent-service python scripts/lesson_ab.py --topics 1   # 只跑第一个课题冒烟
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import get_settings  # noqa: E402
from app.llm.ollama_chat import LlmError, OllamaChatClient  # noqa: E402
from app.workflows.lesson_workflow import (  # noqa: E402
    LESSON_DRAFT_SYSTEM,
    REQUIRED_HEADINGS,
    build_initial_state,
    build_lesson_draft_prompt,
    build_lesson_graph,
    rule_critique,
    sanitize_draft,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
OUT_PATH = REPO_ROOT / "docs" / "experiments" / "data" / "lesson-ab.json"

TOPICS: list[dict[str, str]] = [
    {
        "id": "fraction",
        "subject": "数学",
        "grade": "小学三年级",
        "topic": "分数的初步认识",
        "duration": "1课时",
        "studentProfile": "学生已认识整数和平均分，第一次接触分数，容易把分母和分子混淆。",
        "textbookContext": "《义务教育数学课程标准（2022年版）》第二学段：结合具体情境初步认识分数，会读写简单的分数，能比较简单分数的大小。",
    },
    {
        "id": "spring",
        "subject": "语文",
        "grade": "初中七年级",
        "topic": "朱自清《春》",
        "duration": "1课时",
        "studentProfile": "学生能朗读课文，但对写景散文的比喻、拟人赏析容易停留在套话。",
        "textbookContext": "统编版七年级上册第一单元：重视朗读课文，想象文中描绘的情景，领略景物之美；把握好重音和停连，感受汉语声韵之美。",
    },
    {
        "id": "sound",
        "subject": "科学",
        "grade": "小学四年级",
        "topic": "声音的传播",
        "duration": "1课时",
        "studentProfile": "学生知道声音由物体振动产生，但对声音需要介质传播缺乏直观经验。",
        "textbookContext": "《义务教育科学课程标准（2022年版）》：知道声音可以在空气、水和固体中传播，真空不能传声。",
    },
]

JUDGE_SYSTEM = """你是独立的教学设计评审专家。请盲评两份教案（A 与 B），从五个维度综合比较：
目标对齐（是否对齐学情与课标）、学情适配、活动设计（师生活动具体可操作）、评价闭环（目标-活动-评价一致）、可操作性（时间分配与课堂落地）。
要求：只依据教案文本本身判断，不因篇幅长短自动给高分；如果两份质量接近可以判 tie。
只输出 JSON：{"scores":{"A":0-100,"B":0-100},"winner":"A|B|tie","reason":"不超过 60 字的中文理由"}，禁止 Markdown 和额外解释。"""


def _draft_text(draft: dict[str, Any]) -> str:
    return json.dumps(draft, ensure_ascii=False)[:3500]


def build_judge_prompt(topic: dict[str, str], draft_a: dict[str, Any], draft_b: dict[str, Any]) -> str:
    return (
        f"课题：{topic['subject']}／{topic['grade']}／《{topic['topic']}》，{topic['duration']}\n"
        f"学情：{topic['studentProfile']}\n教材/课标依据：{topic['textbookContext']}\n\n"
        f"教案 A：\n{_draft_text(draft_a)}\n\n教案 B：\n{_draft_text(draft_b)}\n\n请输出盲评 JSON。"
    )


def objective_metrics(draft: dict[str, Any]) -> dict[str, Any]:
    sections = draft.get("sections") or []
    headings = [str(section.get("heading") or "") for section in sections]
    text = json.dumps(draft, ensure_ascii=False)
    return {
        "headingsPresent": sum(1 for heading in REQUIRED_HEADINGS if heading in headings),
        "headingsTotal": len(REQUIRED_HEADINGS),
        "totalChars": len(text),
        "timeAllocations": len(re.findall(r"\d+\s*(?:分钟|min)", text)),
        "ruleScore": rule_critique(draft, {})["overallScore"],
    }


async def run_topic(
    llm: OllamaChatClient, graph, topic: dict[str, str], index: int
) -> dict[str, Any]:
    started = time.perf_counter()
    single_error: str | None = None
    single_source = "llm"
    try:
        raw = await llm.chat_json(
            LESSON_DRAFT_SYSTEM,
            build_lesson_draft_prompt(topic, []),
            max_tokens=1100,
            temperature=0.3,
        )
        single_draft = sanitize_draft(raw, topic)
    except LlmError as exc:
        from app.workflows.lesson_workflow import fallback_draft

        single_draft = fallback_draft(topic)
        single_source = "fallback"
        single_error = str(exc)[:160]
    single_ms = round((time.perf_counter() - started) * 1000, 1)

    started = time.perf_counter()
    state = await graph.ainvoke(
        build_initial_state(topic, max_revisions=1, quality_threshold=85.0)
    )
    workflow_ms = round((time.perf_counter() - started) * 1000, 1)
    workflow_draft = state.get("draft") or {}
    trace = list(state.get("trace") or [])
    workflow_error = next(
        (item.get("detail") for item in trace if item.get("ok") is False),
        None,
    )

    # 盲评：奇偶课题交换 A/B，消除固定位置偏好
    swapped = index % 2 == 1
    draft_a, draft_b = (
        (workflow_draft, single_draft) if swapped else (single_draft, workflow_draft)
    )
    started = time.perf_counter()
    judge: dict[str, Any] = {}
    try:
        raw_judge = await llm.chat_json(
            JUDGE_SYSTEM,
            build_judge_prompt(topic, draft_a, draft_b),
            max_tokens=400,
            temperature=0.1,
        )
        winner_raw = str(raw_judge.get("winner") or "").strip()
        scores = raw_judge.get("scores") if isinstance(raw_judge.get("scores"), dict) else {}
        single_label, workflow_label = ("B", "A") if swapped else ("A", "B")
        if winner_raw == "tie":
            winner = "tie"
        elif winner_raw == single_label:
            winner = "single"
        elif winner_raw == workflow_label:
            winner = "workflow"
        else:
            winner = "unknown"
        judge = {
            "winner": winner,
            "scores": {
                "single": scores.get(single_label),
                "workflow": scores.get(workflow_label),
            },
            "reason": str(raw_judge.get("reason") or "")[:200],
            "swapped": swapped,
        }
    except LlmError as exc:
        judge = {"winner": "error", "reason": str(exc)[:160], "swapped": swapped}
    judge_ms = round((time.perf_counter() - started) * 1000, 1)

    return {
        "topic": topic,
        "single": {
            "latencyMs": single_ms,
            "llmCalls": 1,
            "source": single_source,
            "error": single_error,
            "draft": single_draft,
            "metrics": objective_metrics(single_draft),
        },
        "workflow": {
            "latencyMs": workflow_ms,
            "llmCalls": len([item for item in trace if item.get("node") in ("draft", "critic", "revise")]),
            "revisionCount": state.get("revisionCount"),
            "stoppedBy": state.get("stoppedBy"),
            "criticScore": (state.get("critique") or {}).get("overallScore"),
            "criticSource": (state.get("critique") or {}).get("source"),
            "draftSource": state.get("draftSource"),
            "error": workflow_error,
            "draft": workflow_draft,
            "metrics": objective_metrics(workflow_draft),
            "trace": trace,
            "critiques": [
                {
                    "round": item.get("round"),
                    "overallScore": item.get("overallScore"),
                    "source": item.get("source"),
                    "issues": item.get("issues"),
                }
                for item in (state.get("critiques") or [])
            ],
        },
        "judge": {**judge, "latencyMs": judge_ms},
    }


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    wins = {"single": 0, "workflow": 0, "tie": 0, "unknown": 0, "error": 0}
    single_scores: list[float] = []
    workflow_scores: list[float] = []
    for item in results:
        judge = item.get("judge") or {}
        wins[judge.get("winner", "unknown")] = wins.get(judge.get("winner", "unknown"), 0) + 1
        scores = judge.get("scores") or {}
        if isinstance(scores.get("single"), (int, float)):
            single_scores.append(float(scores["single"]))
        if isinstance(scores.get("workflow"), (int, float)):
            workflow_scores.append(float(scores["workflow"]))

    def avg(values: list[float]) -> float | None:
        return round(sum(values) / len(values), 1) if values else None

    return {
        "topics": len(results),
        "judgeWins": wins,
        "avgJudgeScoreSingle": avg(single_scores),
        "avgJudgeScoreWorkflow": avg(workflow_scores),
        "avgLatencyMsSingle": avg([item["single"]["latencyMs"] for item in results]),
        "avgLatencyMsWorkflow": avg([item["workflow"]["latencyMs"] for item in results]),
        "avgLlmCallsSingle": avg([float(item["single"]["llmCalls"]) for item in results]),
        "avgLlmCallsWorkflow": avg([float(item["workflow"]["llmCalls"]) for item in results]),
        "workflowRevisedCount": sum(1 for item in results if (item["workflow"].get("revisionCount") or 0) > 0),
    }


def write_output(payload: dict[str, Any]) -> None:
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--topics", type=int, default=len(TOPICS))
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()

    settings = get_settings()
    llm = OllamaChatClient(
        base_url=settings.ollama_root,
        model=settings.ollama_model,
        timeout_s=240.0,
    )
    graph = build_lesson_graph(llm=llm, search=None)

    existing: dict[str, Any] = {}
    if args.resume and OUT_PATH.exists():
        existing = json.loads(OUT_PATH.read_text(encoding="utf-8"))
    done_ids = {item["topic"]["id"] for item in existing.get("results", [])} if args.resume else set()

    results: list[dict[str, Any]] = list(existing.get("results", [])) if args.resume else []
    for index, topic in enumerate(TOPICS[: args.topics]):
        if topic["id"] in done_ids:
            continue
        print(f"[lesson-ab] topic={topic['id']} start")
        item = await run_topic(llm, graph, topic, index)
        results.append(item)
        payload = {
            "generatedAt": datetime.now(timezone.utc).isoformat(),
            "model": settings.ollama_model,
            "config": {
                "maxRevisions": 1,
                "qualityThreshold": 85.0,
                "criticPrompt": "strict-evidence-v2",
            },
            "results": results,
            "summary": summarize(results),
        }
        write_output(payload)
        print(
            f"[lesson-ab] topic={topic['id']} single={item['single']['latencyMs']}ms "
            f"workflow={item['workflow']['latencyMs']}ms critic={item['workflow'].get('criticScore')} "
            f"judge={item['judge'].get('winner')} {item['judge'].get('scores')}"
        )

    print(f"[lesson-ab] summary={json.dumps(summarize(results), ensure_ascii=False)}")
    print(f"[lesson-ab] written to {OUT_PATH}")


if __name__ == "__main__":
    asyncio.run(main())
