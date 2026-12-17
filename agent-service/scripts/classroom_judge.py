"""课堂 A/B 盲评：把 classroom-node.json 与 classroom-python.json 的每轮学生回应匿名对比。

用法（仓库根目录，先跑完 scripts/experiments/classroom_ab.ts 两种模式）：
    uv run --directory agent-service python scripts/classroom_judge.py
"""

from __future__ import annotations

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
OUT_PATH = DATA_DIR / "classroom-judge.json"

JUDGE_SYSTEM = """你是师范生教学训练的课堂观察专家。下面给出同一堂虚拟课堂中，教师同一句提问之后两组学生的回应（A 与 B）。
请从三个角度盲评哪一组更好：
1. 回应是否自然、像真实学生，且贴合各自身份画像；
2. 是否真正回应了教师的问题（不跑题、不空泛）；
3. 对师范生训练是否有价值（能暴露真实学情、便于教师追问）。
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


async def main() -> None:
    node_data = json.loads((DATA_DIR / "classroom-node.json").read_text(encoding="utf-8"))
    python_data = json.loads((DATA_DIR / "classroom-python.json").read_text(encoding="utf-8"))
    settings = get_settings()
    llm = OllamaChatClient(
        base_url=settings.ollama_root,
        model=settings.ollama_model,
        timeout_s=120.0,
    )

    turns: list[dict[str, Any]] = []
    for index, (node_turn, python_turn) in enumerate(
        zip(node_data["turns"], python_data["turns"])
    ):
        swapped = index % 2 == 1  # 奇数轮交换 A/B，消除位置偏好
        node_text, python_text = format_side(node_turn), format_side(python_turn)
        text_a, text_b = (python_text, node_text) if swapped else (node_text, python_text)
        prompt = (
            f"课堂：{node_data['scenario']['config']['subject']}／{node_data['scenario']['config']['grade']}／"
            f"《{node_data['scenario']['config']['topic']}》\n"
            f"教师提问：「{node_turn['teacherText']}」\n\n"
            f"回应组 A：\n{text_a}\n\n回应组 B：\n{text_b}\n\n请输出盲评 JSON。"
        )
        try:
            raw = await llm.chat_json(JUDGE_SYSTEM, prompt, max_tokens=300, temperature=0.1)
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
        turns.append({"turn": node_turn["index"], "teacherText": node_turn["teacherText"], "judge": judged})
        print(f"[classroom-judge] turn {node_turn['index']}: {judged['winner']} ({judged.get('reason')})")

    wins = {"node": 0, "python": 0, "tie": 0, "unknown": 0, "error": 0}
    for item in turns:
        wins[item["judge"]["winner"]] = wins.get(item["judge"]["winner"], 0) + 1
    payload = {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "model": settings.ollama_model,
        "judgeNote": "同一本地模型盲评，存在自评偏好，仅作参考信号",
        "turns": turns,
        "summary": {"turns": len(turns), "wins": wins},
    }
    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[classroom-judge] summary={json.dumps(payload['summary'], ensure_ascii=False)}")
    print(f"[classroom-judge] written to {OUT_PATH}")


if __name__ == "__main__":
    asyncio.run(main())
