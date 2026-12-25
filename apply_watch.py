"""設定画面から送られた Issue の本文を読み、watch.json を書き換える。

GitHub Actions（.github/workflows/watch-update.yml）から呼ばれる。
本文の ```json ... ``` の中身だけを読み、catalog.py にある施設・時間帯だけを受け付ける。
結果は summary.md に書き、ワークフローが Issue へのコメントに使う。
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
from pathlib import Path

from catalog import CATALOG

ROOT = Path(__file__).resolve().parent
WATCH_FILE = ROOT / "watch.json"
SUMMARY = ROOT / "summary.md"
JST = dt.timezone(dt.timedelta(hours=9))
WD = "月火水木金土日"


class Bad(Exception):
    pass


def parse(body: str) -> list[dict]:
    m = re.search(r"```json\s*(\{.*?\})\s*```", body or "", re.S)
    if not m:
        raise Bad("本文に設定（```json ... ```）が見つかりません")
    if len(m.group(1)) > 20000:
        raise Bad("設定が長すぎます")
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError:
        raise Bad("設定を読めませんでした（JSON の形が崩れています）") from None
    if not isinstance(data, dict) or data.get("v") != 1 or not isinstance(data.get("t"), list):
        raise Bad("設定の形が想定と違います")
    items = data["t"]
    if len(items) > 30:
        raise Bad("予定が多すぎます（30件まで）")

    today = dt.datetime.now(JST).date()
    targets = []
    for i, it in enumerate(items, 1):
        if not isinstance(it, dict):
            raise Bad(f"{i}件目の形が想定と違います")
        c = CATALOG.get(it.get("b"))
        if not c:
            raise Bad(f"{i}件目: 知らない施設です")
        nf = len(c["facilities"])
        f = it.get("f")
        if not isinstance(f, list) or not f or not all(isinstance(x, int) and 1 <= x <= nf for x in f):
            raise Bad(f"{i}件目: コート・部屋の指定がおかしいです")
        d = it.get("d")
        if not isinstance(d, list) or not d or len(d) > 60:
            raise Bad(f"{i}件目: 日付の指定がおかしいです")
        days = []
        for x in d:
            if not isinstance(x, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", x):
                raise Bad(f"{i}件目: 日付の形がおかしいです")
            try:
                day = dt.date.fromisoformat(x)
            except ValueError:
                raise Bad(f"{i}件目: ありえない日付です（{x}）") from None
            if today <= day <= today + dt.timedelta(days=400):
                days.append(day.isoformat())
        s = it.get("s")
        if not isinstance(s, list) or not s or not all(isinstance(x, str) and x in c["slots"] for x in s):
            raise Bad(f"{i}件目: 時間帯の指定がおかしいです")
        if not days:
            continue  # 全部過ぎた日付なら飛ばす
        targets.append(
            {
                "name": c["name"],
                "building": c["building"],
                "keyword": c["keyword"],
                "facilities": [c["facilities"][x - 1] for x in sorted(set(f))],
                "dates": sorted(set(days)),
                "slots": [x for x in c["slots"] if x in s],
            }
        )
    return targets


def pretty(slot: str) -> str:
    return f"{int(slot[:2])}:{slot[2:]}" if re.fullmatch(r"\d{4}", slot) else slot


def describe(targets: list[dict]) -> str:
    if not targets:
        return "調べる予定は **なし** になりました。"
    lines = ["調べる予定を次の内容にしました。", ""]
    for t in targets:
        c = next(c for c in CATALOG.values() if c["building"] == t["building"])
        fac = (
            f"{len(t['facilities'])}面すべて"
            if len(t["facilities"]) == len(c["facilities"]) and len(c["facilities"]) > 2
            else "、".join(t["facilities"])
        )
        days = "・".join(
            f"{int(x[5:7])}/{int(x[8:])}({WD[dt.date.fromisoformat(x).weekday()]})" for x in t["dates"]
        )
        lines.append(f"- **{t['building']}** {fac} / {days} / {'・'.join(pretty(s) for s in t['slots'])}")
    return "\n".join(lines)


def main() -> int:
    body = os.environ.get("ISSUE_BODY", "")
    try:
        targets = parse(body)
    except Bad as e:
        SUMMARY.write_text(f"反映できませんでした: {e}\n\n設定画面からもう一度送ってください。\n", encoding="utf-8")
        print(f"NG: {e}")
        return 0
    WATCH_FILE.write_text(json.dumps({"targets": targets}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    SUMMARY.write_text(describe(targets) + "\n\n次の定時実行（毎朝7:05）から、この内容で空きを調べます。\n", encoding="utf-8")
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
