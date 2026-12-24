"""ふれあいネット（川崎市公共施設利用予約システム）の空き確認と自動予約。

スマートフォン画面 (https://www.fureai-net.city.kawasaki.jp/sp/) を、人と同じ順番でたどります。
このサイトはURLを直接開くと「不正な画面遷移」エラーになるため、毎回トップから画面を進めます。

使い方:
    python fureai.py               # config.yml の設定で実行
    python fureai.py --dry-run     # 予約を確定せずに確認だけ
    python fureai.py --check-only  # ログインせずに空きだけ確認

ログイン情報は環境変数から読みます（GitHub Secrets に入れておく）:
    FUREAI_ID, FUREAI_PASSWORD, FUREAI_SECURITY_NO(任意)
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
from email.mime.text import MIMEText
from pathlib import Path

import yaml
from playwright.sync_api import Page, TimeoutError as PWTimeout, sync_playwright

BASE = "https://www.fureai-net.city.kawasaki.jp/sp/"
JST = dt.timezone(dt.timedelta(hours=9))
ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "state" / "booked.json"
ARTIFACTS = ROOT / "artifacts"

# サーバーに負担をかけないよう、画面を進めるたびに少し待つ（秒）
STEP_WAIT = 2.0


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
    title = page.title()
    if "エラー" in title:
        body = norm(page.inner_text("main") if page.locator("main").count() else page.inner_text("body"))
        raise FlowError(f"エラー画面: {body[:120]}")


def click_text(page: Page, text: str, exact: bool = True) -> None:
    """リンクかボタンを表示文字で押して、次の画面を待つ。"""
    loc = page.get_by_role("link", name=text, exact=exact)
    if loc.count() == 0:
        loc = page.get_by_role("button", name=text, exact=exact)
    if loc.count() == 0:
        raise FlowError(f"「{text}」が見つかりません（{page.title()}）")
    with page.expect_navigation(wait_until="domcontentloaded"):
        loc.first.click()
    pause()
    check_error_page(page)


def click_first(page: Page, names: list[str]) -> str:
    for n in names:
        if page.get_by_role("button", name=n, exact=True).count() or page.get_by_role(
            "link", name=n, exact=True
        ).count():
            click_text(page, n)
            return n
    raise FlowError(f"{names} のどれも見つかりません（{page.title()}）")


def click_list_item(page: Page, wanted: str) -> None:
    """館・施設の一覧から名前で選ぶ。10件ずつなので「次へ」をたどる。"""
    target = norm(wanted)
    for _ in range(10):
        for link in page.locator("main a").all():
            if norm(link.inner_text()) == target:
                with page.expect_navigation(wait_until="domcontentloaded"):
                    link.click()
                pause()
                check_error_page(page)
                return
        nxt = page.get_by_role("link", name="次へ", exact=True)
        if nxt.count() == 0:
            break
        with page.expect_navigation(wait_until="domcontentloaded"):
            nxt.first.click()
        pause()
    names = [norm(a.inner_text()) for a in page.locator("main a").all()]
    raise FlowError(f"一覧に「{wanted}」がありません。見つかったもの: {names}")


# ---------------------------------------------------------------- 各ステップ

def open_top(page: Page) -> None:
    page.goto(BASE, wait_until="domcontentloaded")
    pause()
    if "認証前メニュー" not in page.title() and "メニュー" not in page.title():
        snap(page, "top")
        raise FlowError(f"トップ画面が開けません（タイトル: {page.title()}）")


def login(page: Page) -> None:
    uid = os.environ.get("FUREAI_ID", "").strip()
    pw = os.environ.get("FUREAI_PASSWORD", "").strip()
    sec = os.environ.get("FUREAI_SECURITY_NO", "").strip()
    if not uid or not pw:
        raise FlowError("Secrets の FUREAI_ID / FUREAI_PASSWORD が設定されていません")
    page.get_by_placeholder("半角数字で入力").first.fill(uid)
    boxes = page.get_by_placeholder("半角英数字で入力")
    boxes.nth(0).fill(pw)
    if sec and boxes.count() > 1:
        boxes.nth(1).fill(sec)
    click_text(page, "認証")
    # 「利用者名が表示されるので次へ」
    if page.get_by_role("button", name="次へ", exact=True).count() or page.get_by_role(
        "link", name="次へ", exact=True
    ).count():
        click_text(page, "次へ")
    if "認証後" not in page.title() and "メニュー" not in page.title():
        snap(page, "login")
        raise FlowError(f"ログイン後のメニューが出ません（タイトル: {page.title()}）")
    log("ログインしました")


def go_to_facility(page: Page, t: dict, logged_in: bool) -> None:
    """メニュー → 施設から → 館 → 施設 まで進む。"""
    if logged_in:
        click_first(page, ["予約申込み", "予約申込"])
    else:
        click_text(page, "施設空き状況")
    click_text(page, "施設から")
    keyword = (t.get("keyword") or t["building"])[:5]
    page.locator("main input[type=text], main input:not([type])").first.fill(keyword)
    click_text(page, "検索")
    click_list_item(page, t["building"])
    click_list_item(page, t["facility"])


def set_date_and_search(page: Page, day: dt.date) -> None:
    sels = page.locator("main select")
    if sels.count() < 3:
        snap(page, "date")
        raise FlowError("日付の選択欄が見つかりません")
    sels.nth(0).select_option(str(day.year))
    sels.nth(1).select_option(f"{day.month:02d}")
    sels.nth(2).select_option(f"{day.day:02d}")
    click_first(page, ["検索開始", "次へ"])
    # 「目的・日時から」系の流れでは利用時間設定画面が挟まることがある
    if "空き" not in page.title() and page.get_by_role("button", name="検索開始").count():
        click_text(page, "検索開始")
    if "空き" not in page.title():
        snap(page, "vacant")
        raise FlowError(f"空き状況の画面になりません（タイトル: {page.title()}）")


def read_slots(page: Page) -> list[tuple[str, bool, object]]:
    """空き情報の各行を (時間帯ラベル, 空きか, 行の要素) で返す。"""
    rows = []
    for li in page.locator("main li").all():
        text = norm(li.inner_text())
        if text.endswith("○") or text.endswith("×") or "○" in text or "×" in text:
            label = text.replace("○", "").replace("×", "").replace("△", "")
            if not label or len(label) > 12:
                continue
            rows.append((label, "○" in text, li))
    return rows


def shown_date_ok(page: Page, day: dt.date) -> bool:
    want = f"{day.year}年{day.month}月{day.day}日"
    return want in norm(page.inner_text("main"))


def pick_slots(rows, wanted: list[str], limit: int):
    # 0900 を引用符なしで書くと 900 になるので4桁にそろえる
    wanted_n = [norm(w).zfill(4) if norm(w).isdigit() else norm(w) for w in wanted]
    picked = []
    for w in wanted_n:
        for label, free, li in rows:
            if free and label.startswith(w) and (label, li) not in picked:
                picked.append((label, li))
                break
        if len(picked) >= limit:
            break
    return picked


def tick(page: Page, li) -> None:
    box = li.locator("input[type=checkbox]")
    if box.count():
        box.first.check(force=True)
        if not box.first.is_checked():
            li.locator("label").first.click()
    else:
        li.click()
    time.sleep(0.5)


def fill_confirm(page: Page, t: dict) -> None:
    """予約確認画面: 利用人数と利用目的。"""
    main = page.locator("main")
    # 利用人数（数字の入力欄のうち最初のもの）
    num = main.locator("input[type=tel], input[type=number]")
    if num.count() == 0:
        num = main.locator("input[type=text]")
    if num.count():
        num.first.fill(str(t.get("people", 1)))
    # 利用目的（選択肢に purpose を含むもの）
    purpose = norm(str(t.get("purpose", "")))
    for sel in main.locator("select").all():
        opts = [norm(o) for o in sel.locator("option").all_inner_texts()]
        hit = next((i for i, o in enumerate(opts) if purpose and purpose in o), None)
        if hit is not None:
            sel.select_option(index=hit)
            break
    pause()


# ---------------------------------------------------------------- 1件の処理

def run_target(page: Page, t: dict, day: dt.date, mode: str, state: dict) -> str | None:
    key = f"{t['building']}|{t['facility']}|{day.isoformat()}"
    already = state.get(key, [])
    limit = int(t.get("max_slots", 1)) - len(already)
    if limit <= 0:
        log(f"  {day} はもう予約済み（{already}）なので飛ばします")
        return None

    logged_in = mode != "check"
    open_top(page)
    if logged_in:
        login(page)
    go_to_facility(page, t, logged_in)
    set_date_and_search(page, day)
    if not shown_date_ok(page, day):
        snap(page, "date-mismatch")
        raise FlowError(f"表示された日付が {day} ではありません（受付期間外の可能性）")

    rows = read_slots(page)
    log("  空き: " + ", ".join(f"{l}{'○' if f else '×'}" for l, f, _ in rows))
    picked = pick_slots(rows, [str(s) for s in t.get("slots", [])], limit)
    if not picked:
        return None
    labels = [p[0] for p in picked]
    if mode == "check":
        return f"空きあり: {t['building']} {t['facility']} {day} {labels}"

    for _, li in picked:
        tick(page, li)
    click_first(page, ["決定"])
    fill_confirm(page, t)
    snap(page, "confirm")

    if mode == "dry":
        log("  dry_run なので予約確認画面で止めました")
        return f"[試し] 予約できそう: {t['building']} {t['facility']} {day} {labels}"

    click_first(page, ["決定"])
    body = page.inner_text("main")
    m = re.search(r"予約番号\D{0,6}(\d+)", norm(body))
    if "予約結果" not in page.title() and not m:
        snap(page, "result")
        raise FlowError(f"予約結果の画面になりません（タイトル: {page.title()}）")
    number = m.group(1) if m else "（画面で確認してください）"
    snap(page, "result")
    if page.get_by_role("button", name="予約完了").count() or page.get_by_role("link", name="予約完了").count():
        click_text(page, "予約完了")
    state[key] = already + labels
    return f"予約しました: {t['building']} {t['facility']} {day} {labels} 予約番号 {number}"


# ---------------------------------------------------------------- 通知

def notify(subject: str, body: str) -> None:
    user = os.environ.get("MAIL_USERNAME")
    pw = os.environ.get("MAIL_APP_PASSWORD")
    to = os.environ.get("MAIL_TO") or user
    if not user or not pw:
        log("（メール設定がないので通知は送りません）")
        return
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = to
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(user, pw)
        s.send_message(msg)
    log(f"通知メールを送りました: {subject}")


# ---------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(ROOT / "config.yml"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--check-only", action="store_true")
    args = ap.parse_args()

    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8")) or {}
    env_mode = os.environ.get("RUN_MODE", "").strip()  # workflow_dispatch から
    if args.check_only or env_mode == "check":
        mode = "check"
    elif args.dry_run or env_mode == "dry" or (env_mode != "reserve" and cfg.get("dry_run", True)):
        mode = "dry"
    else:
        mode = "reserve"
    log(f"モード: {dict(check='空き確認のみ', dry='試し（確定しない）', reserve='予約まで')[mode]}")

    state = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}
    today = dt.datetime.now(JST).date()
    results, errors = [], []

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

        for t in cfg.get("targets") or []:
            for d in t.get("dates") or []:
                day = d if isinstance(d, dt.date) else dt.date.fromisoformat(str(d))
                if day < today:
                    continue
                log(f"▶ {t.get('name', '')} {t['building']} {t['facility']} {day}")
                try:
                    r = run_target(page, t, day, mode, state)
                    if r:
                        log("  " + r)
                        results.append(r)
                    else:
                        log("  希望の時間帯に空きなし")
                except (FlowError, PWTimeout) as e:
                    snap(page, "error")
                    log(f"  失敗: {e}")
                    errors.append(f"{t['building']} {t['facility']} {day}: {e}")
                finally:
                    # 1件ごとにセッションを切り、次は最初から
                    ctx.clear_cookies()
                    pause()
        browser.close()

    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if results:
        notify("ふれあいネット: " + ("予約しました" if mode == "reserve" else "空きがあります"),
               "\n".join(results + ([""] + ["エラー:"] + errors if errors else [])))
    elif errors:
        notify("ふれあいネット: 自動予約でエラー", "\n".join(errors))
    log(f"おわり（結果 {len(results)} 件、エラー {len(errors)} 件）")
    return 1 if errors and not results else 0


if __name__ == "__main__":
    sys.exit(main())
