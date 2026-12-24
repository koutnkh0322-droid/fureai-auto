"""ふれあいネット（川崎市公共施設利用予約システム）の空き確認と通知。

予約はしません。ログインもしません。誰でも見られる「施設空き状況」の画面だけを、
スマートフォン画面 (https://www.fureai-net.city.kawasaki.jp/sp/) で人と同じ順番にたどり、
希望の時間帯が空いていたら ntfy（スマホのプッシュ通知）とメールで知らせます。

このサイトはURLを直接開くと「不正な画面遷移」エラーになるため、毎回トップから画面を進めます。

使い方:
    python fureai.py             # config.yml の設定で実行
    python fureai.py --test      # 通知が届くかだけ試す
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import smtplib
import sys
import time
import unicodedata
import urllib.request
from email.mime.text import MIMEText
from pathlib import Path

import yaml
from playwright.sync_api import Page, TimeoutError as PWTimeout, sync_playwright

BASE = "https://www.fureai-net.city.kawasaki.jp/sp/"
JST = dt.timezone(dt.timedelta(hours=9))
ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "state" / "notified.json"
WATCH_FILE = ROOT / "watch.json"  # 設定画面が書き込む「調べる予定」
ARTIFACTS = ROOT / "artifacts"

# サーバーに負担をかけないよう、画面を進めるたびに少し待つ（秒）
STEP_WAIT = 1.5


class FlowError(Exception):
    """画面が想定どおりでなかったとき。"""


def norm(s: str) -> str:
    """全角→半角、空白・コロン除去。'１４００ ○' -> '1400○'"""
    s = unicodedata.normalize("NFKC", s or "")
    return re.sub(r"[\s:：]", "", s)


def log(msg: str) -> None:
    print(f"[{dt.datetime.now(JST):%H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------- 画面操作の部品

def pause() -> None:
    time.sleep(STEP_WAIT)


def snap(page: Page, label: str) -> None:
    """失敗時の調査用に画面を保存（Actions の Artifacts から見られる）。"""
    ARTIFACTS.mkdir(exist_ok=True)
    stamp = dt.datetime.now(JST).strftime("%m%d-%H%M%S")
    base = ARTIFACTS / f"{stamp}-{label}"
    try:
        page.screenshot(path=str(base) + ".png", full_page=True)
        Path(str(base) + ".html").write_text(page.content(), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        log(f"  (画面保存に失敗: {e})")


def check_error_page(page: Page) -> None:
    if "エラー" in page.title():
        body = norm(page.inner_text("body"))
        raise FlowError(f"エラー画面: {body[:120]}")


def click_text(page: Page, text: str) -> None:
    """リンクかボタンを表示文字で押して、次の画面を待つ。"""
    loc = page.get_by_role("link", name=text, exact=True)
    if loc.count() == 0:
        loc = page.get_by_role("button", name=text, exact=True)
    if loc.count() == 0:
        raise FlowError(f"「{text}」が見つかりません（{page.title()}）")
    with page.expect_navigation(wait_until="domcontentloaded"):
        loc.first.click()
    pause()
    check_error_page(page)


def _move(page: Page, name: str) -> bool:
    loc = page.get_by_role("link", name=name, exact=True)
    if loc.count() == 0:
        return False
    with page.expect_navigation(wait_until="domcontentloaded"):
        loc.first.click()
    pause()
    return True


def click_list_item(page: Page, wanted: str) -> None:
    """館・施設の一覧から名前で選ぶ。10件ずつなので、先頭まで戻ってから「次へ」をたどる。"""
    target = norm(wanted)
    for _ in range(5):
        if not _move(page, "前へ"):
            break
    for _ in range(10):
        for link in page.locator("main a").all():
            if norm(link.inner_text()) == target:
                with page.expect_navigation(wait_until="domcontentloaded"):
                    link.click()
                pause()
                check_error_page(page)
                return
        if not _move(page, "次へ"):
            break
    names = [norm(a.inner_text()) for a in page.locator("main a").all()]
    raise FlowError(f"一覧に「{wanted}」がありません。見つかったもの: {names}")


# ---------------------------------------------------------------- 各ステップ

def at_date_page(page: Page) -> bool:
    return "期間設定" in page.title()


def open_building(page: Page, t: dict) -> None:
    """トップ → 施設空き状況 → 施設から → 館。施設が1つだけの館は、ここで日付画面になる。"""
    page.goto(BASE, wait_until="domcontentloaded")
    pause()
    if "メニュー" not in page.title():
        snap(page, "top")
        raise FlowError(f"トップ画面が開けません（タイトル: {page.title()}）")
    click_text(page, "施設空き状況")
    click_text(page, "施設から")
    keyword = (t.get("keyword") or t["building"])[:5]
    page.locator("main input[type=text], main input:not([type])").first.fill(keyword)
    click_text(page, "検索")
    click_list_item(page, t["building"])


def open_facility(page: Page, t: dict, facility: str, from_list: bool) -> None:
    """施設を選んで日付画面まで進む。from_list=True なら今いる施設一覧から選ぶ。"""
    if not from_list:
        open_building(page, t)
        if at_date_page(page):  # 施設が1つだけの館
            return
    click_list_item(page, facility)
    if not at_date_page(page):
        snap(page, "facility")
        raise FlowError(f"日付の画面になりません（タイトル: {page.title()}）")


def search_date(page: Page, day: dt.date) -> None:
    """日付画面で日付を入れて検索し、空き状況の画面にする。"""
    sels = page.locator("main select")
    if sels.count() < 3:
        snap(page, "date")
        raise FlowError("日付の選択欄が見つかりません")
    sels.nth(0).select_option(str(day.year))
    sels.nth(1).select_option(f"{day.month:02d}")
    sels.nth(2).select_option(f"{day.day:02d}")
    click_text(page, "検索開始")
    if "空き" not in page.title():
        snap(page, "vacant")
        raise FlowError(f"空き状況の画面になりません（タイトル: {page.title()}）")
    if f"{day.year}年{day.month}月{day.day}日" not in norm(page.inner_text("main")):
        snap(page, "date-mismatch")
        raise FlowError(f"表示された日付が {day} ではありません（受付期間外の可能性）")


def read_slots(page: Page) -> list[tuple[str, bool]]:
    """空き情報の各行を (時間帯ラベル, 空きか) で返す。"""
    rows = []
    for li in page.locator("main li").all():
        text = norm(li.inner_text())
        if "○" in text or "×" in text:
            label = re.sub(r"[○×△]", "", text)
            if label and len(label) <= 12:
                rows.append((label, "○" in text))
    return rows


def wanted_free(rows: list[tuple[str, bool]], wanted: list[str]) -> list[str]:
    """希望の時間帯のうち空いているもの。希望が空なら空いている全部。"""
    # 0900 を引用符なしで書くと 900 になるので4桁にそろえる
    wanted_n = [norm(w).zfill(4) if norm(w).isdigit() else norm(w) for w in wanted]
    free = [label for label, ok in rows if ok]
    if not wanted_n:
        return free
    return [label for label in free if any(label.startswith(w) for w in wanted_n)]


def pretty_slot(label: str) -> str:
    """'1400' -> '14:00'。午前などはそのまま。"""
    return f"{int(label[:2])}:{label[2:]}" if re.fullmatch(r"\d{4}", label) else label


# ---------------------------------------------------------------- 通知

def notify_ntfy(subject: str, body: str, urgent: bool) -> bool:
    """ntfy（スマホのプッシュ通知アプリ）へ送る。NTFY_TOPIC が未設定なら何もしない。"""
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        log("（NTFY_TOPIC が未設定なので、ntfy には送りません）")
        return False
    server = (os.environ.get("NTFY_SERVER") or "https://ntfy.sh").rstrip("/")
    payload = {
        "topic": topic,
        "title": subject,
        "message": body,
        "tags": ["bell"] if urgent else ["warning"],
        "priority": 4 if urgent else 3,
        "click": BASE,
    }
    req = urllib.request.Request(
        server + "/",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()
    log(f"ntfy に通知しました: {subject}")
    return True


def notify_mail(subject: str, body: str) -> bool:
    """Gmail で送る。MAIL_USERNAME / MAIL_APP_PASSWORD が未設定なら何もしない。"""
    user = os.environ.get("MAIL_USERNAME", "").strip()
    pw = os.environ.get("MAIL_APP_PASSWORD", "").strip()
    to = os.environ.get("MAIL_TO", "").strip() or user
    if not user or not pw:
        log("（メールの Secrets が未設定なので、メールは送りません）")
        return False
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = to
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(user, pw)
        s.send_message(msg)
    log(f"通知メールを送りました: {subject}")
    return True


def notify(subject: str, body: str, urgent: bool = True) -> bool:
    """設定されている通知先すべてに送る。1つでも届けば True。"""
    sent = False
    for fn in (lambda: notify_ntfy(subject, body, urgent), lambda: notify_mail(subject, body)):
        try:
            sent = fn() or sent
        except Exception as e:  # noqa: BLE001  片方が失敗しても、もう片方は送る
            log(f"  通知に失敗: {e}")
    if not sent:
        log("どこにも通知できませんでした（Secrets の NTFY_TOPIC を確認してください）")
    return sent


# ---------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(ROOT / "config.yml"))
    ap.add_argument("--test", action="store_true")
    args = ap.parse_args()

    if args.test or os.environ.get("TEST_NOTIFY") == "true":
        ok = notify("ふれあいネット: 通知のテスト", "これが届けば、空きの通知も届きます。")
        return 0 if ok else 1

    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8")) or {}
    notify_repeat = bool(cfg.get("notify_every_time", False))
    state = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}
    today = dt.datetime.now(JST).date()
    found, errors = [], []

    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(
            locale="ja-JP",
            timezone_id="Asia/Tokyo",
            viewport={"width": 390, "height": 844},
            user_agent=(
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
                "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
            ),
        )
        page = ctx.new_page()
        page.set_default_timeout(30_000)

        fails = 0  # 続けて失敗した回数。サイトに届かないときに何十回も試さないため
        targets = list(cfg.get("targets") or [])
        if WATCH_FILE.exists():
            targets += json.loads(WATCH_FILE.read_text(encoding="utf-8")).get("targets") or []
        for t in targets:
            if fails >= 3:
                break
            facilities = t.get("facilities") or ([t["facility"]] if t.get("facility") else [])
            days = sorted(
                {d if isinstance(d, dt.date) else dt.date.fromisoformat(str(d)) for d in t.get("dates") or []}
            )
            days = [d for d in days if d >= today]
            wanted = [str(s) for s in t.get("slots") or []]
            if not facilities or not days:
                continue
            log(f"■ {t.get('name', '')} {t['building']}（{len(facilities)}施設 × {len(days)}日）")
            at_list = False  # 施設一覧の画面にいるか
            for fac in facilities:
                if fails >= 3:
                    break
                ready = False  # この施設の日付画面にいるか
                for day in days:
                    if fails >= 3:
                        errors.append("続けて3回失敗したので、残りは調べずに終えました")
                        break
                    key = f"{t['building']}|{fac}|{day.isoformat()}"
                    try:
                        if not ready:
                            open_facility(page, t, fac, from_list=at_list)
                            ready, at_list = True, False
                        search_date(page, day)
                        rows = read_slots(page)
                        log(f"  {norm(fac)} {day}: " + ", ".join(f"{l}{'○' if ok else '×'}" for l, ok in rows))
                        free = wanted_free(rows, wanted)
                        before = set(state.get(key, []))
                        new = free if notify_repeat else [x for x in free if x not in before]
                        for slot in new:
                            found.append((t["building"], day, slot, norm(fac)))
                        state[key] = free  # 今空いている枠（埋まれば消え、また空けば知らせる）
                        click_text(page, "もどる")  # 日付画面へ
                        fails = 0
                    except (FlowError, PWTimeout) as e:
                        snap(page, "error")
                        log(f"  失敗: {norm(fac)} {day}: {e}")
                        errors.append(f"{t['building']} {norm(fac)} {day}: {e}")
                        ready = at_list = False
                        fails += 1
                        ctx.clear_cookies()
                if ready:
                    try:
                        click_text(page, "もどる")  # 施設一覧へ（施設が1つの館では館一覧へ）
                        at_list = "施設選択" in page.title()
                    except (FlowError, PWTimeout):
                        at_list = False
            ctx.clear_cookies()
        browser.close()

    # 過ぎた日の記録は消す
    state = {k: v for k, v in state.items() if k.rsplit("|", 1)[-1] >= today.isoformat()}
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if found:
        body = "希望の時間帯に空きがあります。予約はふれあいネットでご自身でどうぞ。\n"
        groups: dict[tuple, dict[str, list[str]]] = {}
        for b, day, slot, fac in found:
            groups.setdefault((b, day), {}).setdefault(slot, []).append(fac)
        for (b, day), slots in sorted(groups.items(), key=lambda x: (x[0][1], x[0][0])):
            wd = "月火水木金土日"[day.weekday()]
            body += f"\n{b} {day.month}/{day.day}({wd})\n"
            for slot, facs in slots.items():
                body += f"  {pretty_slot(slot)} → {'、'.join(facs)}\n"
        body += "\nふれあいネット（スマホ画面）: " + BASE
        if errors:
            body += "\n\n調べられなかったもの:\n" + "\n".join(errors)
        notify("ふれあいネット: 空きがあります", body)
    elif errors:
        notify("ふれあいネット: 空きを調べられませんでした", "\n".join(errors), urgent=False)
    log(f"おわり（新しい空き {len(found)} 件、エラー {len(errors)} 件）")
    return 1 if errors and not found else 0


if __name__ == "__main__":
    sys.exit(main())
