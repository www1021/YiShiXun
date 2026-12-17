"""备课工作流真实模型 A/B：单次生成 vs 反思闭环（draft -> critic -> revise -> critic）。

- 生成模型：本地 Ollama qwen2.5:7b（零 token 成本）；
- 评委模型：独立评委 qwen2.5:14b（--judge-model 可改），避免同模型自评偏好；
- 对比对象：单次 draft 直接产出 vs 备课工作流最终稿（max_revisions=1，阈值 85）；
- 样本：5 个课题 × 2 次重复；
- 分阶段执行：先全部生成（7B 常驻），再全部盲评（14B 常驻），避免模型反复换入换出；
- 结果写入 docs/experiments/data/lesson-ab-expanded.json，可中断恢复。

用法（仓库根目录）：
    uv run --directory agent-service python scripts/lesson_ab.py
    uv run --directory agent-service python scripts/lesson_ab.py --phase generate   # 只生成
    uv run --directory agent-service python scripts/lesson_ab.py --phase judge      # 只盲评
    uv run --directory agent-service python scripts/lesson_ab.py --topics 1 --repeats 1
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
from app.graphs.lesson_workflow import (  # noqa: E402
    LESSON_DRAFT_SYSTEM,
    REQUIRED_HEADINGS,
    build_initial_state,
    build_lesson_draft_prompt,
    build_lesson_graph,
    fallback_draft,
    rule_critique,
    sanitize_draft,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
OUT_PATH = REPO_ROOT / "docs" / "experiments" / "data" / "lesson-ab-expanded.json"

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
    {
        "id": "season",
        "subject": "英语",
        "grade": "小学五年级",
        "topic": "My favourite season",
        "duration": "1课时",
        "studentProfile": "学生已掌握四季和常见天气词汇，但用完整句子描述喜好和原因时容易只会说 I like...。",
        "textbookContext": "《义务教育英语课程标准（2022年版）》一级：能围绕季节话题用简单句交流喜好及原因，在语境中运用 because 表达理由。",
    },
    {
        "id": "qin",
        "subject": "历史",
        "grade": "初中七年级",
        "topic": "秦统一中国",
        "duration": "1课时",
        "studentProfile": "学生知道秦始皇统一六国，但对统一后采取的措施及其历史作用缺乏整体认识。",
        "textbookContext": "统编版七年级上册第三单元：知道秦统一中国的史实，理解中央集权制度、统一文字货币度量衡等措施对巩固统一的作用。",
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


async def generate_topic(
    llm: OllamaChatClient, graph, topic: dict[str, str]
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
        "judge": None,
    }


async def judge_topic(
    judge_llm: OllamaChatClient, item: dict[str, Any], swapped: bool
) -> dict[str, Any]:
    topic = item["topic"]
    single_draft = item["single"]["draft"]
    workflow_draft = item["workflow"]["draft"]
    draft_a, draft_b = (
        (workflow_draft, single_draft) if swapped else (single_draft, workflow_draft)
    )
    started = time.perf_counter()
    try:
        raw_judge = await judge_llm.chat_json(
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
        judge: dict[str, Any] = {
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
    judge["latencyMs"] = round((time.perf_counter() - started) * 1000, 1)
    return judge


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    wins = {"single": 0, "workflow": 0, "tie": 0, "unknown": 0, "error": 0}
    single_scores: list[float] = []
    workflow_scores: list[float] = []
    for item in results:
        judge = item.get("judge") or {}
        key = judge.get("winner", "unknown")
        wins[key] = wins.get(key, 0) + 1
        scores = judge.get("scores") or {}
        if isinstance(scores.get("single"), (int, float)):
            single_scores.append(float(scores["single"]))
        if isinstance(scores.get("workflow"), (int, float)):
            workflow_scores.append(float(scores["workflow"]))

    def avg(values: list[float]) -> float | None:
        return round(sum(values) / len(values), 1) if values else None

    return {
        "samples": len(results),
        "judgeWins": wins,
        "avgJudgeScoreSingle": avg(single_scores),
        "avgJudgeScoreWorkflow": avg(workflow_scores),
        "avgLatencyMsSingle": avg([item["single"]["latencyMs"] for item in results]),
        "avgLatencyMsWorkflow": avg([item["workflow"]["latencyMs"] for item in results]),
        "avgLlmCallsSingle": avg([float(item["single"]["llmCalls"]) for item in results]),
        "avgLlmCallsWorkflow": avg([float(item["workflow"]["llmCalls"]) for item in results]),
        "workflowRevisedCount": sum(1 for item in results if (item["workflow"].get("revisionCount") or 0) > 0),
        "avgCriticScoreBefore": avg(
            [
                float(item["workflow"]["critiques"][0]["overallScore"])
                for item in results
                if item["workflow"].get("critiques")
                and isinstance(item["workflow"]["critiques"][0].get("overallScore"), (int, float))
            ]
        ),
        "avgCriticScoreAfter": avg(
            [
                float(item["workflow"]["criticScore"])
                for item in results
                if isinstance(item["workflow"].get("criticScore"), (int, float))
            ]
        ),
    }


def write_output(payload: dict[str, Any], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def build_payload(
    results: list[dict[str, Any]],
    settings,
    *,
    judge_model: str,
    repeats: int,
) -> dict[str, Any]:
    return {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "model": settings.ollama_model,
        "judgeModel": judge_model,
        "config": {
            "topics": len({item["topic"]["id"] for item in results}),
            "repeats": repeats,
            "maxRevisions": 1,
            "qualityThreshold": 85.0,
            "criticPrompt": "strict-evidence-v2",
        },
        "results": results,
        "summary": summarize(results),
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--topics", type=int, default=len(TOPICS))
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--phase", choices=["all", "generate", "judge"], default="all")
    parser.add_argument("--judge-model", default="qwen2.5:14b")
    parser.add_argument("--out", default=str(OUT_PATH))
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()

    out_path = Path(args.out)
    settings = get_settings()
    existing: dict[str, Any] = {}
    # judge 阶段必然基于已有生成结果；--resume 用于 generate 阶段断点续跑
    if out_path.exists() and (args.resume or args.phase == "judge"):
        existing = json.loads(out_path.read_text(encoding="utf-8"))
    results: list[dict[str, Any]] = list(existing.get("results", []))
    if args.phase == "judge" and not results:
        raise SystemExit(f"no generated results in {out_path}; run --phase generate first")
    done_keys = {
        (item["topic"]["id"], item.get("repeat", 1))
        for item in results
        if item.get("judge") is not None or args.phase == "generate"
    }

    if args.phase in ("all", "generate"):
        llm = OllamaChatClient(
            base_url=settings.ollama_root,
            model=settings.ollama_model,
            timeout_s=240.0,
        )
        graph = build_lesson_graph(llm=llm, search=None)
        for repeat in range(1, args.repeats + 1):
            for topic in TOPICS[: args.topics]:
                key = (topic["id"], repeat)
                if args.resume and key in done_keys and args.phase == "all":
                    continue
                print(f"[lesson-ab] generate topic={topic['id']} repeat={repeat} start")
                item = await generate_topic(llm, graph, topic)
                item["repeat"] = repeat
                results.append(item)
                payload = build_payload(
                    results, settings, judge_model=args.judge_model, repeats=args.repeats
                )
                write_output(payload, out_path)
                print(
                    f"[lesson-ab] topic={topic['id']} r{repeat} single={item['single']['latencyMs']}ms "
                    f"workflow={item['workflow']['latencyMs']}ms critic={item['workflow'].get('criticScore')} "
                    f"rev={item['workflow'].get('revisionCount')}"
                )
        if args.phase == "generate":
            print(f"[lesson-ab] generate done, written to {out_path}")
            return

    if args.phase in ("all", "judge"):
        judge_llm = OllamaChatClient(
            base_url=settings.ollama_root,
            model=args.judge_model,
            timeout_s=180.0,
        )
        for index, item in enumerate(results):
            if item.get("judge") is not None:
                continue
            swapped = index % 2 == 1
            item["judge"] = await judge_topic(judge_llm, item, swapped)
            payload = build_payload(
                results, settings, judge_model=args.judge_model, repeats=args.repeats
            )
            write_output(payload, out_path)
            print(
                f"[lesson-ab] judge {item['topic']['id']} r{item.get('repeat', 1)}: "
                f"{item['judge'].get('winner')} {item['judge'].get('scores')}"
            )

    payload = build_payload(results, settings, judge_model=args.judge_model, repeats=args.repeats)
    write_output(payload, out_path)
    print(f"[lesson-ab] summary={json.dumps(payload['summary'], ensure_ascii=False)}")
    print(f"[lesson-ab] written to {out_path}")


if __name__ == "__main__":
    asyncio.run(main())
