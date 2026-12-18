"""豆包式用户长期记忆可复现评测（解析 / 抽取 / 注入提示词检查）。

三个阶段：
- remember：显式「记住…」指令解析（确定性，零 LLM），golden 集 34 条；
- extract：后台自动抽取（本地 qwen2.5:7b，20 段对话标注集，确定性关键词判定）；
- injection：教案 / 虚拟课堂生产提示词的记忆注入与隔离检查（确定性）。

主对话真实链路 A/B（有/无记忆，本地 7B）见 scripts/experiments/user_memory_chat_ab.mjs。

用法（仓库根目录，需要本地 Ollama 已启动并拉取 qwen2.5:7b）：
    uv run --directory agent-service python scripts/user_memory_eval.py
    uv run --directory agent-service python scripts/user_memory_eval.py --skip-llm
    uv run --directory agent-service python scripts/user_memory_eval.py --phase extract --extract-limit 5
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agents.prompts import build_orchestrator_prompt, build_student_prompt  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.graphs.lesson_workflow import (  # noqa: E402
    build_critic_prompt,
    build_lesson_draft_prompt,
)
from app.llm.ollama_chat import OllamaChatClient  # noqa: E402
from app.memory.extract import (  # noqa: E402
    extract_memory_candidates,
    infer_user_memory_kind,
    parse_remember_command,
)
from app.memory.store import MemoryStore  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "docs" / "experiments" / "data"
REMEMBER_GOLDEN = DATA_DIR / "user-memory-remember-golden.json"
EXTRACT_GOLDEN = DATA_DIR / "user-memory-extract-golden.json"
DEFAULT_OUTPUT = DATA_DIR / "user-memory-eval.json"


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. 显式「记住…」指令解析（确定性）
# ---------------------------------------------------------------------------


def eval_remember(golden: dict[str, Any]) -> dict[str, Any]:
    cases = golden.get("cases") or []
    expected_parts_total = 0
    matched_parts = 0
    returned_parts_total = 0
    false_parts = 0
    exact_cases = 0
    positive_cases = 0
    negative_cases = 0
    false_triggered = 0
    kind_total = 0
    kind_correct = 0
    details: list[dict[str, Any]] = []

    for case in cases:
        text = str(case.get("text") or "")
        expected = case.get("expected") or []
        expected_texts = [str(item.get("text") or "") for item in expected]
        expected_kinds = {
            str(item.get("text") or ""): str(item.get("kind") or "") for item in expected
        }
        actual_texts = parse_remember_command(text)
        actual_kinds = {part: infer_user_memory_kind(part) for part in actual_texts}

        expected_parts_total += len(expected_texts)
        matched = [part for part in actual_texts if part in expected_texts]
        matched_parts += len(matched)
        returned_parts_total += len(actual_texts)
        extra = [part for part in actual_texts if part not in expected_texts]
        false_parts += len(extra)
        case_exact = actual_texts == expected_texts
        if case_exact:
            exact_cases += 1

        if expected_texts:
            positive_cases += 1
        else:
            negative_cases += 1
            if actual_texts:
                false_triggered += 1

        for part in matched:
            expected_kind = expected_kinds.get(part)
            if expected_kind:
                kind_total += 1
                if actual_kinds.get(part) == expected_kind:
                    kind_correct += 1

        if not case_exact:
            details.append(
                {
                    "id": case.get("id"),
                    "category": case.get("category"),
                    "text": text,
                    "expected": expected,
                    "actual": [
                        {"text": part, "kind": actual_kinds.get(part)} for part in actual_texts
                    ],
                }
            )

    recall = matched_parts / expected_parts_total if expected_parts_total else 0.0
    precision = (
        (returned_parts_total - false_parts) / returned_parts_total if returned_parts_total else 0.0
    )
    return {
        "summary": {
            "cases": len(cases),
            "positiveCases": positive_cases,
            "negativeCases": negative_cases,
            "caseExactRate": round(exact_cases / len(cases), 4) if cases else 0.0,
            "partRecall": round(recall, 4),
            "partPrecision": round(precision, 4),
            "falseTriggerRate": round(false_triggered / negative_cases, 4) if negative_cases else 0.0,
            "kindAccuracy": round(kind_correct / kind_total, 4) if kind_total else 0.0,
            "kindSamples": kind_total,
        },
        "failures": details,
    }


# ---------------------------------------------------------------------------
# 2. 后台自动抽取（本地 LLM + 关键词判定）
# ---------------------------------------------------------------------------


def _hits_keywords(text: str, keywords: list[str]) -> bool:
    return any(keyword and keyword in text for keyword in keywords)


async def eval_extract(
    golden: dict[str, Any], llm: OllamaChatClient, *, limit: int | None = None
) -> dict[str, Any]:
    dialogues = golden.get("dialogues") or []
    if limit:
        dialogues = dialogues[:limit]

    positive_total = 0
    positive_with_hit = 0
    points_total = 0
    points_matched = 0
    candidate_total = 0
    candidate_hit = 0
    kind_total = 0
    kind_correct = 0
    noise_total = 0
    noise_false = 0
    borderline: list[dict[str, Any]] = []
    confidences: list[float] = []
    latencies: list[float] = []
    kind_counts: dict[str, int] = {}
    stored = 0
    skipped_reasons: dict[str, int] = {}
    repeat_checked = 0
    repeat_duplicate = 0
    details: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="ysx-memory-eval-") as tmp:
        store = await MemoryStore.create(Path(tmp) / "memory.db")
        try:
            for dialogue in dialogues:
                text = str(dialogue.get("text") or "")
                expected = dialogue.get("expected") or []
                category = str(dialogue.get("category") or "")
                started = time.perf_counter()
                candidates = await extract_memory_candidates(
                    llm, text=text, user=True, max_items=3
                )
                elapsed = round(time.perf_counter() - started, 2)
                latencies.append(elapsed)

                matched_points: set[int] = set()
                hits: list[bool] = []
                for candidate in candidates:
                    candidate_text = str(candidate.get("text") or "")
                    kind = str(candidate.get("kind") or "note")
                    kind_counts[kind] = kind_counts.get(kind, 0) + 1
                    confidences.append(float(candidate.get("confidence") or 0.0))
                    hit_points = [
                        index
                        for index, point in enumerate(expected)
                        if _hits_keywords(candidate_text, list(point.get("keywords") or []))
                    ]
                    hit = bool(hit_points)
                    hits.append(hit)
                    if hit:
                        matched_points.update(hit_points)
                        expected_kinds = {
                            str(expected[index].get("kind") or "") for index in hit_points
                        }
                        if any(item for item in expected_kinds):
                            kind_total += 1
                            if kind in expected_kinds:
                                kind_correct += 1

                    result = await store.remember(
                        ["user", "eval"],
                        text=candidate_text,
                        kind=kind,
                        confidence=float(candidate.get("confidence") or 0.0),
                        source="eval_extract",
                    )
                    if result.get("stored"):
                        stored += 1
                        repeat_checked += 1
                        second = await store.remember(
                            ["user", "eval"],
                            text=candidate_text,
                            kind=kind,
                            confidence=float(candidate.get("confidence") or 0.0),
                            source="eval_extract",
                        )
                        if second.get("reason") == "duplicate":
                            repeat_duplicate += 1
                    else:
                        reason = str(result.get("reason") or "unknown")
                        skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1

                candidate_total += len(candidates)
                candidate_hit += sum(1 for hit in hits if hit)

                if category == "noise":
                    noise_total += 1
                    if candidates:
                        noise_false += 1
                elif category == "borderline":
                    borderline.append(
                        {
                            "id": dialogue.get("id"),
                            "text": text,
                            "candidates": candidates,
                        }
                    )
                else:
                    positive_total += 1
                    if matched_points:
                        positive_with_hit += 1
                    points_total += len(expected)
                    points_matched += len(matched_points)

                details.append(
                    {
                        "id": dialogue.get("id"),
                        "category": category,
                        "latencySeconds": elapsed,
                        "expected": expected,
                        "candidates": candidates,
                        "hitCandidateCount": sum(1 for hit in hits if hit),
                        "matchedExpectedCount": len(matched_points),
                    }
                )
        finally:
            await store.close()

    return {
        "summary": {
            "dialogues": len(dialogues),
            "model": llm.model,
            "positiveDialogues": positive_total,
            "dialogueRecall": round(positive_with_hit / positive_total, 4)
            if positive_total
            else 0.0,
            "expectedPoints": points_total,
            "pointRecall": round(points_matched / points_total, 4) if points_total else 0.0,
            "candidates": candidate_total,
            "candidateValidity": round(candidate_hit / candidate_total, 4)
            if candidate_total
            else 0.0,
            "kindAccuracy": round(kind_correct / kind_total, 4) if kind_total else 0.0,
            "kindSamples": kind_total,
            "kindCounts": kind_counts,
            "meanConfidence": round(sum(confidences) / len(confidences), 3)
            if confidences
            else 0.0,
            "noiseDialogues": noise_total,
            "noiseFalseExtractRate": round(noise_false / noise_total, 4)
            if noise_total
            else 0.0,
            "storedIntoMemory": stored,
            "skippedReasons": skipped_reasons,
            "repeatDuplicateSuppressed": repeat_duplicate,
            "repeatChecked": repeat_checked,
            "meanLatencySeconds": round(sum(latencies) / len(latencies), 2)
            if latencies
            else 0.0,
            "borderline": [
                {
                    "id": item["id"],
                    "candidateCount": len(item["candidates"]),
                    "candidates": [candidate.get("text") for candidate in item["candidates"]],
                }
                for item in borderline
            ],
        },
        "details": details,
    }


# ---------------------------------------------------------------------------
# 3. 注入提示词检查（教案 / 虚拟课堂，确定性）
# ---------------------------------------------------------------------------

_LESSON_INPUT: dict[str, Any] = {
    "subject": "数学",
    "grade": "小学五年级",
    "topic": "分数的意义",
    "duration": "1课时",
    "textbookContext": "北师大版五年级下册",
    "studentProfile": "学生已经认识简单的分数，但对单位“1”的理解不稳定。",
}

_PROFILE = "- 小学五年级数学教师\n- 偏好情境导入与小组合作\n- 每节课课堂活动不超过 2 个"

_MEMORIES = [
    {"key": "m1", "text": "偏好用生活情境导入新课", "kind": "preference"},
    {"key": "m2", "text": "每节课课堂活动不超过 2 个", "kind": "preference"},
]


def eval_injection() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def record(check_id: str, label: str, passed: bool, detail: str = "") -> None:
        checks.append({"id": check_id, "label": label, "passed": bool(passed), "detail": detail})

    draft_with = build_lesson_draft_prompt(
        _LESSON_INPUT, [], memories=_MEMORIES, user_profile=_PROFILE
    )
    draft_without = build_lesson_draft_prompt(_LESSON_INPUT, [])
    record(
        "lesson_draft_injected",
        "教案 draft 提示词注入画像与记忆",
        "教师画像与长期记忆" in draft_with
        and "偏好用生活情境导入新课" in draft_with
        and "小学五年级数学教师" in draft_with,
    )
    record(
        "lesson_draft_clean",
        "无记忆时教案 draft 提示词不出现记忆块",
        "教师画像与长期记忆" not in draft_without,
    )

    critic_with = build_critic_prompt(
        {"title": "分数的意义", "sections": []},
        _LESSON_INPUT,
        memories=_MEMORIES,
        user_profile=_PROFILE,
    )
    critic_without = build_critic_prompt({"title": "分数的意义", "sections": []}, _LESSON_INPUT)
    record(
        "lesson_critic_injected",
        "教案 critic 提示词把教师偏好作为检查项",
        "教师长期偏好与要求" in critic_with and "每节课课堂活动不超过 2 个" in critic_with,
    )
    record(
        "lesson_critic_clean",
        "无记忆时教案 critic 提示词不出现记忆块",
        "教师长期偏好与要求" not in critic_without,
    )

    classroom_payload = {
        "stateSummary": {
            "topic": "分数的意义",
            "students": [{"name": "林小满", "type": "weak_student", "status": "confused"}],
            "recentTimeline": [],
            "openEvents": [],
        },
        "action": {"actionType": "question", "contentFocus": "分数的意义"},
        "control": {},
        "knowledge": [],
        "userProfile": _PROFILE,
        "userMemories": ["偏好用生活情境导入新课", "每节课课堂活动不超过 2 个"],
    }
    orchestrator_prompt = build_orchestrator_prompt(classroom_payload)
    record(
        "classroom_orchestrator_injected",
        "虚拟课堂调度提示词注入教师画像与偏好",
        "教师画像与长期偏好" in orchestrator_prompt
        and "偏好用生活情境导入新课" in orchestrator_prompt
        and "小学五年级数学教师" in orchestrator_prompt,
    )
    student_payload = {
        **classroom_payload,
        "student": {
            "id": "s1",
            "name": "林小满",
            "type": "weak_student",
            "personality": "基础薄弱",
            "knowledgeFoundation": "前置知识不稳",
            "misconception": "容易混淆分子分母",
        },
    }
    student_prompt = build_student_prompt(student_payload)
    record(
        "classroom_student_isolated",
        "虚拟课堂学生提示词不暴露教师画像与记忆",
        "教师画像与长期偏好" not in student_prompt
        and "偏好用生活情境导入新课" not in student_prompt
        and "小学五年级数学教师" not in student_prompt,
    )

    passed = sum(1 for check in checks if check["passed"])
    return {"summary": {"passed": passed, "total": len(checks)}, "checks": checks}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print_summary(results: dict[str, Any]) -> None:
    remember = results.get("remember")
    if remember:
        s = remember["summary"]
        print(
            "[remember] "
            f"cases={s['cases']} exact={s['caseExactRate']:.1%} "
            f"part_recall={s['partRecall']:.1%} precision={s['partPrecision']:.1%} "
            f"false_trigger={s['falseTriggerRate']:.1%} kind_acc={s['kindAccuracy']:.1%} "
            f"failures={len(remember.get('failures') or [])}"
        )
    extract = results.get("extract")
    if extract:
        s = extract["summary"]
        print(
            "[extract] "
            f"dialogues={s['dialogues']} dialogue_recall={s['dialogueRecall']:.1%} "
            f"point_recall={s['pointRecall']:.1%} candidate_validity={s['candidateValidity']:.1%} "
            f"kind_acc={s['kindAccuracy']:.1%} noise_false={s['noiseFalseExtractRate']:.1%} "
            f"mean_conf={s['meanConfidence']} mean_latency={s['meanLatencySeconds']}s"
        )
    injection = results.get("injection")
    if injection:
        s = injection["summary"]
        print(f"[injection] {s['passed']}/{s['total']} checks passed")


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    output_path = Path(args.output) if args.output else DEFAULT_OUTPUT
    existing: dict[str, Any] = {}
    if output_path.exists():
        try:
            existing = json.loads(output_path.read_text(encoding="utf-8"))
        except ValueError:
            existing = {}
    results: dict[str, Any] = dict(existing)
    phases = list(args.phase or ["remember", "injection", "extract"])
    if args.skip_llm and "extract" in phases:
        phases.remove("extract")

    if "remember" in phases:
        results["remember"] = eval_remember(_load_json(REMEMBER_GOLDEN))
    if "injection" in phases:
        results["injection"] = eval_injection()
    if "extract" in phases:
        settings = get_settings()
        model = args.model or settings.ollama_model
        base_url = args.base_url or settings.ollama_base_url
        llm = OllamaChatClient(base_url, model, timeout_s=settings.agent_lesson_llm_timeout_s)
        results["extract"] = await eval_extract(
            _load_json(EXTRACT_GOLDEN), llm, limit=args.extract_limit
        )
        results["extract"]["summary"]["baseUrl"] = base_url

    results["updatedAt"] = datetime.now(timezone.utc).isoformat()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    _print_summary(results)
    try:
        shown = output_path.resolve().relative_to(REPO_ROOT)
    except ValueError:
        shown = output_path
    print(f"written: {shown}")
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="用户长期记忆可复现评测")
    parser.add_argument(
        "--phase",
        action="append",
        choices=["remember", "extract", "injection"],
        help="只跑指定阶段（可重复）；默认全部",
    )
    parser.add_argument("--model", default="", help="抽取模型（默认 settings.ollama_model）")
    parser.add_argument("--base-url", default="", help="Ollama 地址（默认 settings.ollama_base_url）")
    parser.add_argument("--extract-limit", type=int, default=None, help="只跑前 N 段抽取对话")
    parser.add_argument("--skip-llm", action="store_true", help="跳过需要 LLM 的 extract 阶段")
    parser.add_argument("--output", default="", help="结果 JSON 路径（默认 docs/experiments/data/user-memory-eval.json）")
    args = parser.parse_args()
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
