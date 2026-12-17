"""课堂 A/B 盲评：把课堂两种运行时的学生回应逐轮匿名对比。

支持多主题 × 多重复的新格式（runs 数组），也兼容旧的单场景格式（turns 数组）。
默认使用独立评委模型（JUDGE_MODEL，默认 qwen2.5:14b，非生成模型 qwen2.5:7b），消除同模型自评偏好。

用法（仓库根目录，先跑完 scripts/experiments/classroom_ab.ts 两种模式）：
    uv run --directory agent-service python scripts/classroom_judge.py \
        --node docs/experiments/data/classroom-v2-node.json \
        --python docs/experiments/data/classroom-v2-python.json \
        --out docs/experiments/data/classroom-v2-judge.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import get_settings  # noqa: E402
from app.llm.ollama_chat import LlmError, OllamaChatClient  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "docs" / "experiments" / "data"

JUDGE_SYSTEM = """你是师范生教学训练的课堂观察专家。下面给出同一堂虚拟课堂中，教师同一句提问之后两组学生的回应（A 与 B）。
请从三个角度盲评哪一组更好：
1. 回应是否自然、像真实学生，且贴合各自身份画像；
2. 是否真正回应了教师的问题（不跑题、不空泛）；
3. 对师范生训练是否有价值（能暴露真实学情、便于教师追问）。
要求：只依据回应文本本身判断，不因条数多自动给高分；如果两组质量接近可以判 tie。
只输出 JSON：{"winner":"A|B|tie","reason":"不超过 60 字的中文理由"}，禁止 Markdown 和额外解释。"""


def format_side(turn: dict[str, Any]) -> str:
    reactions = turn.get("reactions") or []
    if not reactions:
        return "（本轮无学生回应）"
    return "\n".join(
        f"- {item.get('studentName')}（{item.get('studentType')}，质量={item.get('answerQuality')}）："
        f"{str(item.get('content') or '')[:160]}"
        for item in reactions
    )


def flatten(data: dict[str, Any]) -> list[dict[str, Any]]:
    """把两种数据格式统一成 [{key, scenario, turn}] 列表。"""
    if "runs" in data:
        items: list[dict[str, Any]] = []
        for run in data["runs"]:
            scenario = run.get("scenario") or {}
            config = scenario.get("config") or {}
            for turn in run.get("turns") or []:
                items.append(
                    {
                        "key": f"{run.get('scenarioId')}-r{run.get('repeat')}-t{turn.get('index')}",
                        "scenarioId": run.get("scenarioId"),
                        "repeat": run.get("repeat"),
                        "config": config,
                        "turn": turn,
                    }
                )
        return items
    config = (data.get("scenario") or {}).get("config") or {}
    return [
        {
            "key": f"t{turn.get('index')}",
            "scenarioId": "default",
            "repeat": 1,
            "config": config,
            "turn": turn,
        }
        for turn in data.get("turns") or []
    ]


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--node", default=str(DATA_DIR / "classroom-node.json"))
    parser.add_argument("--python", default=str(DATA_DIR / "classroom-python.json"))
    parser.add_argument("--out", default=str(DATA_DIR / "classroom-judge.json"))
    parser.add_argument("--judge-model", default="qwen2.5:14b")
    args = parser.parse_args()

    node_data = json.loads(Path(args.node).read_text(encoding="utf-8"))
    python_data = json.loads(Path(args.python).read_text(encoding="utf-8"))
    node_items = flatten(node_data)
    python_items = flatten(python_data)
    by_key = {item["key"]: item for item in python_items}
    paired = [(node_item, by_key[node_item["key"]]) for node_item in node_items if node_item["key"] in by_key]
    if not paired:
        raise SystemExit("没有可配对的双边轮次，请检查输入文件格式")

    settings = get_settings()
    judge_llm = OllamaChatClient(
        base_url=settings.ollama_root,
        model=args.judge_model,
        timeout_s=180.0,
    )

    turns: list[dict[str, Any]] = []
    for index, (node_item, python_item) in enumerate(paired):
        swapped = index % 2 == 1  # 奇数轮交换 A/B，消除位置偏好
        node_text, python_text = format_side(node_item["turn"]), format_side(python_item["turn"])
        text_a, text_b = (python_text, node_text) if swapped else (node_text, python_text)
        config = node_item["config"]
        prompt = (
            f"课堂：{config.get('subject', '')}／{config.get('grade', '')}／"
            f"《{config.get('topic', '')}》\n"
            f"教师提问：「{node_item['turn']['teacherText']}」\n\n"
            f"回应组 A：\n{text_a}\n\n回应组 B：\n{text_b}\n\n请输出盲评 JSON。"
        )
        try:
            raw = await judge_llm.chat_json(JUDGE_SYSTEM, prompt, max_tokens=300, temperature=0.1)
            winner_raw = str(raw.get("winner") or "").strip()
            node_label, python_label = ("B", "A") if swapped else ("A", "B")
            if winner_raw == "tie":
                winner = "tie"
            elif winner_raw == node_label:
                winner = "node"
            elif winner_raw == python_label:
                winner = "python"
            else:
                winner = "unknown"
            judged = {
                "winner": winner,
                "reason": str(raw.get("reason") or "")[:160],
                "swapped": swapped,
            }
        except LlmError as exc:
            judged = {"winner": "error", "reason": str(exc)[:160], "swapped": swapped}
        turns.append(
            {
                "key": node_item["key"],
                "scenarioId": node_item["scenarioId"],
                "repeat": node_item["repeat"],
                "turn": node_item["turn"]["index"],
                "teacherText": node_item["turn"]["teacherText"],
                "judge": judged,
            }
        )
        print(
            f"[classroom-judge] {node_item['key']}: {judged['winner']} ({judged.get('reason')})"
        )

    wins = {"node": 0, "python": 0, "tie": 0, "unknown": 0, "error": 0}
    for item in turns:
        wins[item["judge"]["winner"]] = wins.get(item["judge"]["winner"], 0) + 1
    by_scenario: dict[str, dict[str, int]] = {}
    for item in turns:
        bucket = by_scenario.setdefault(item["scenarioId"] or "default", {})
        bucket[item["judge"]["winner"]] = bucket.get(item["judge"]["winner"], 0) + 1
    payload = {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "generatorModel": node_data.get("model") or settings.ollama_model,
        "judgeModel": args.judge_model,
        "judgeNote": "独立评委模型（大于生成模型 qwen2.5:7b）盲评，仍与生成模型同属 Qwen2.5 家族，存在家族偏好可能",
        "turns": turns,
        "summary": {"turns": len(turns), "wins": wins, "byScenario": by_scenario},
    }
    out_path = Path(args.out)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[classroom-judge] summary={json.dumps(payload['summary'], ensure_ascii=False)}")
    print(f"[classroom-judge] written to {out_path}")


if __name__ == "__main__":
    asyncio.run(main())
