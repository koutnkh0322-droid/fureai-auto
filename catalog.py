"""設定画面で選べる施設の一覧。画面（picker/index.html）の CATALOG と同じ内容にしておく。

ふれあいネットの公開の空き状況画面で 2026-12-24 に確認した館名・施設名・時間帯。
"""

ZEN = str.maketrans("0123456789", "０１２３４５６７８９")


def _z(n: int) -> str:
    return str(n).translate(ZEN)


TENNIS_TODOROKI = ["0900", "1200", "1400", "1600", "1830"]
TENNIS_FUJIMI = ["0900", "1100", "1300", "1500", "1700", "1830"]
GYM = ["午前", "午後１", "午後２", "夜間"]

CATALOG = {
    "todoroki_tennis": {
        "name": "テニス",
        "building": "等々力テニスコート",
        "keyword": "等々力テニ",
        "facilities": [f"等々力テニス場{_z(n)}" for n in range(1, 11)],
        "slots": TENNIS_TODOROKI,
    },
    "fujimi_tennis": {
        "name": "テニス",
        "building": "富士見テニスコート",
        "keyword": "富士見テニ",
        "facilities": [f"富士見テニス場{_z(n)}" for n in range(1, 13)],
        "slots": TENNIS_FUJIMI,
    },
    "takatsu": {
        "name": "体育室（半面）",
        "building": "高津スポーツセンター",
        "keyword": "高津スポー",
        "facilities": ["大体育室半面Ａ", "大体育室半面Ｂ"],
        "slots": GYM,
    },
    "todoroki_arena": {
        "name": "サブアリーナ（半面）",
        "building": "とどろきアリーナ",
        "keyword": "とどろきア",
        "facilities": ["サブアリーナ半面Ａ", "サブアリーナ半面Ｂ"],
        "slots": GYM,
    },
    "kaluzz": {
        "name": "大体育室（半面）",
        "building": "カルッツかわさき",
        "keyword": "カルッツか",
        "facilities": ["大体育室（半面Ａ）", "大体育室（半面Ｂ）"],
        "slots": GYM,
    },
}
