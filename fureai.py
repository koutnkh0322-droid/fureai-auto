"""ふれあいネット（川崎市公共施設利用予約システム）の空き確認と通知。

予約はしません。ログインもしません。誰でも見られる空き状況だけを、
パソコン用画面 (https://www.fureai-net.city.kawasaki.jp/web/) の「予約 → 複合検索」でたどり、
希望の時間帯が空いていたら ntfy（スマホのプッシュ通知）とメールで知らせます。

複合検索の結果は「1施設 × 1週間」の表なので、1画面で7日分が見られます。
「次の施設」「次の週」「前の週」で表を切り替え、ジグザグにたどって画面の数を減らします。
このサイトはURLを直接開くとエラーになるため、毎回トップから画面を進めます。

調べる日付は毎回の実行日から決めます（1日3回: 7:13・15:13・21:13）（既定は5日後〜1か月後）。

使い方:
    python fureai.py             # config.yml の設定で実行
    python fureai.py --test      # 通知が届くかだけ試す
"""

from __future__ import annotations

import argparse
import calendar
import datetime as dt
import json
import math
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

TOP = "https://www.fureai-net.city.kawasaki.jp/web/"
BASE = "https://www.fureai-net.city.kawasaki.jp/sp/"  # 通知を押したとき開くスマホ画面
JST = dt.timezone(dt.timedelta(hours=9))
ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "state" / "notified.json"
LAST_RUN_FILE = ROOT / "state" / "last_run.txt"
ARTIFACTS = ROOT / "artifacts"

# サーバーに負担をかけないよう、画面を進めるたびに少し待つ（秒）
STEP_WAIT = 1.5

# 祝日（内閣府の発表どおり。振替休日を含む）。新システムに変わる2027年3月以降も一応入れておく。
HOLIDAYS = {
    "2026-11-03", "2026-11-23",
    "2027-01-01", "2027-01-11", "2027-02-11", "2027-02-23", "2027-03-21", "2027-03-22",
    "2027-04-29", "2027-05-03", "2027-05-04", "2027-05-05", "2027-07-19", "2027-08-11",
    "2027-09-20", "2027-09-23", "2027-10-11", "2027-11-03", "2027-11-23",
}
HOLIDAYS_KNOWN_UNTIL = dt.date(2027, 12, 31)

class FlowError(Exception):
    """画面が想定どおりでなかったとき。"""


def norm(s: str) -> str:
    """全角→半角、空白・コロン除去。'１８３０' -> '1830'"""
    s = unicodedata.normalize("NFKC", s or "")
    return re.sub(r"[\s:：]", "", s)


STATUSES = ("空き", "予約あり", "休館日", "保守日・主催事業", "一般開放", "雨天",
            "受付期間外", "時間外", "取消処理中", "開放予定")
# 例: "1月9日土曜日１８３０空き"  "1月8日金曜日夜間一般開放"
ALT_RE = re.compile(
    r"^(\d{1,2})月(\d{1,2})日(.)曜日(.+?)(" + "|".join(re.escape(norm(x)) for x in STATUSES) + r")$"
)
FREE = norm("空き")



def log(msg: str) -> None:
    print(f"[{dt.datetime.now(JST):%H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------- 日付の決まり

def add_months(d: dt.date, n: int) -> dt.date:
    """1か月後 = 来月の同じ日（ない日は月末）。12/25 -> 1/25、1/31 -> 2/28"""
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    return dt.date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def date_range(today: dt.date, cfg: dict) -> tuple[dt.date, dt.date]:
    r = cfg.get("range") or {}
    start = today + dt.timedelta(days=int(r.get("from_days", 5)))
    if "to_days" in r:
        end = today + dt.timedelta(days=int(r["to_days"]))
    else:
        end = add_months(today, int(r.get("to_months", 1)))
    return start, end


def is_holiday(d: dt.date) -> bool:
    return d.isoformat() in HOLIDAYS


def day_kind(d: dt.date, holiday_as: str) -> str:
    """'weekend'（土日）か 'weekday'（平日）。祝日はターゲットの holiday_as に従う。"""
    if d.weekday() >= 5:
        return "weekend"
    if is_holiday(d):
        return "weekend" if holiday_as == "weekend" else "weekday"
    return "weekday"


def slot_list(v) -> list[str] | None:
    """設定の時間帯。'all' なら None（全部）、書いていなければ []（その日は見ない）。"""
    if v is None:
        return []
    if isinstance(v, str):
        if v.strip() in ("all", "全部"):
            return None
        v = [v]
    out = []
    for s in v:
        s = norm(str(s))
        out.append(s.zfill(4) if s.isdigit() else s)  # 0900 を引用符なしで書くと 900 になる
    return out


def wanted_slots(t: dict, d: dt.date) -> list[str] | None:
    kind = day_kind(d, t.get("holiday_as", "weekend"))
    key = "weekend_slots" if kind == "weekend" else "weekday_slots"
    return slot_list(t.get(key))


def slot_matches(label: str, wanted: list[str] | None) -> bool:
    if wanted is None:
        return True
    return any(label.startswith(w) for w in wanted)


def pretty_slot(label: str) -> str:
    """'1400' -> '14:00'。午前などはそのまま。"""
    return f"{int(label[:2])}:{label[2:]}" if re.fullmatch(r"\d{4}", label) else label


def guess_date(month: int, day: int, start: dt.date, end: dt.date) -> dt.date | None:
    """表の「1月9日」に年を補う。調べる期間のいちばん近い年にする。"""
    best = None
    for y in (start.year - 1, start.year, start.year + 1):
        try:
            d = dt.date(y, month, day)
        except ValueError:
            continue
        dist = 0 if start <= d <= end else min(abs((d - start).days), abs((d - end).days))
        if best is None or dist < best[0]:
            best = (dist, d)
    return best[1] if best and best[0] <= 14 else None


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


def click(page: Page, text: str, role: str | None = None, exact: bool = True) -> None:
    """リンクかボタンを表示文字で押して、次の画面を待つ。"""
    loc = None
    for r in ([role] if role else ["link", "button"]):
        cand = page.get_by_role(r, name=text, exact=exact)
        if cand.count():
            loc = cand
            break
    if loc is None:
        raise FlowError(f"「{text}」が見つかりません（{page.title()}）")
    with page.expect_navigation(wait_until="domcontentloaded"):
        loc.first.click()
    try:
        page.wait_for_load_state("load", timeout=20_000)
    except PWTimeout:
        pass
    pause()
    check_error_page(page)


def has_button(page: Page, text: str) -> bool:
    return page.get_by_role("button", name=text, exact=True).count() > 0


def at_conditions(page: Page) -> bool:
    return "複合検索条件" in page.title()


def open_conditions(page: Page) -> None:
    """トップ → 予約 → 複合検索。"""
    page.goto(TOP, wait_until="domcontentloaded")
    pause()
    if "ふれあいネット" not in page.title():
        snap(page, "top")
        raise FlowError(f"トップ画面が開けません（タイトル: {page.title()}）")
    click(page, "予約", role="link")
    click(page, "複合検索", role="button")
    if not at_conditions(page):
        snap(page, "conditions")
        raise FlowError(f"複合検索の画面になりません（タイトル: {page.title()}）")


def choose_building(page: Page, building: str) -> None:
    click(page, "館", role="button")
    click(page, building, role="link")
    if not at_conditions(page):
        raise FlowError(f"館「{building}」を選べませんでした")


def choose_facility(page: Page, facility: str | None) -> None:
    """施設を1つ選ぶ。None なら「すべて」。"""
    click(page, "施設", role="button")
    if facility is None:
        click(page, "すべて", role="link")
    else:
        target = norm(facility)
        links = [a for a in page.get_by_role("link").all() if norm(a.inner_text()).endswith(target)]
        if not links:
            names = [norm(a.inner_text()) for a in page.locator("main a, #contents a").all()]
            raise FlowError(f"施設「{facility}」が一覧にありません: {names[:20]}")
        with page.expect_navigation(wait_until="domcontentloaded"):
            links[0].click()
        pause()
        check_error_page(page)
    if not at_conditions(page):
        raise FlowError("施設を選んだあと、条件の画面に戻りません")


def search_week(page: Page, start: dt.date) -> None:
    """起点日を入れて検索し、1週間の表を出す。"""
    page.get_by_role("combobox", name="年", exact=True).select_option(label=str(start.year))
    page.get_by_role("combobox", name="月", exact=True).select_option(label=str(start.month))
    page.get_by_role("combobox", name="日から", exact=True).select_option(label=str(start.day))
    click(page, "検索開始", role="button")
    wait_table(page)


def availability_table(page: Page):
    return page.locator("table").filter(has=page.locator("caption", has_text="空き状況"))


def wait_table(page: Page) -> None:
    """「Now Loading」のあと表が出るまで待つ。"""
    try:
        availability_table(page).first.wait_for(timeout=30_000)
    except PWTimeout:
        snap(page, "no-table")
        raise FlowError(f"空き状況の表が出ません（タイトル: {page.title()}）") from None


def read_table(page: Page, building: str, start: dt.date, end: dt.date):
    """今の表を読む。(施設名, [(日付, 時間帯, 状態), ...]) を返す。"""
    table = availability_table(page).first
    caption = norm(table.locator("caption").inner_text())
    facility = caption.replace(norm(building), "", 1).replace("空き状況", "")
    cells = []
    for alt in table.locator("img[alt]").evaluate_all("els => els.map(e => e.alt)"):
        m = ALT_RE.match(norm(alt))
        if not m:
            continue
        d = guess_date(int(m.group(1)), int(m.group(2)), start, end)
        if d:
            cells.append((d, norm(m.group(4)), m.group(5)))
    return facility, cells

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


# ---------------------------------------------------------------- 1つの館を調べる

def scan_target(page: Page, t: dict, start: dt.date, end: dt.date, weeks: int,
                seen_cells: dict) -> list[str]:
    """館を選んで表をたどり、seen_cells[(館, 施設, 日付)] = {時間帯: 状態} に入れる。
    見つからなかった施設名のリストを返す。"""
    building = t["building"]
    facs = t.get("facilities", "all")
    wanted = None if isinstance(facs, str) else [norm(f) for f in facs]
    match = norm(t.get("facility_match", ""))

    if not at_conditions(page):
        open_conditions(page)
    choose_building(page, building)
    choose_facility(page, t["facilities"][0] if wanted else None)
    search_week(page, start)

    week = 0  # 今見ている週（0 = 起点日の週）
    visited: list[str] = []
    done: set[str] = set()
    pages = 1
    for _ in range(40):
        fac, cells = read_table(page, building, start, end)
        if not fac or fac in visited:  # 一周した
            break
        visited.append(fac)
        want = (fac in wanted) if wanted else (match in fac)
        if want:
            step = "次の週" if week == 0 else "前の週"
            for i in range(weeks):
                if i:
                    click(page, step, role="button")
                    wait_table(page)
                    pages += 1
                    week += 1 if step == "次の週" else -1
                    _, cells = read_table(page, building, start, end)
                for d, slot, status in cells:
                    if start <= d <= end:
                        seen_cells.setdefault((building, fac, d), {})[slot] = status
            done.add(fac)
            log(f"  {fac}: {weeks}週ぶん読みました")
        if wanted and set(wanted) <= done:
            break
        if not has_button(page, "次の施設"):
            break
        click(page, "次の施設", role="button")
        wait_table(page)
        pages += 1
    log(f"  （この館で表を {pages} 画面見ました）")
    click(page, "もどる", role="button")
    missing = [f for f in (wanted or []) if f not in done]
    if not wanted and not done:
        missing = [f"「{t.get('facility_match', '')}」を含む施設"]
    return missing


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
    # 予備の定時実行が二重に調べないよう、確認を始めた時刻を残す
    LAST_RUN_FILE.parent.mkdir(exist_ok=True)
    LAST_RUN_FILE.write_text(dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds") + "\n")
    notify_repeat = bool(cfg.get("notify_every_time", False))
    state = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}
    today = dt.datetime.now(JST).date()
    start, end = date_range(today, cfg)
    weeks = math.ceil(((end - start).days + 1) / 7)
    log(f"調べる期間: {start} 〜 {end}（{weeks}週）")
    found, errors = [], []
    if end > HOLIDAYS_KNOWN_UNTIL:
        errors.append(f"{HOLIDAYS_KNOWN_UNTIL} より先の祝日が fureai.py に入っていません")

    targets = [t for t in (cfg.get("targets") or []) if t.get("building")]
    seen_cells: dict = {}
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(locale="ja-JP", timezone_id="Asia/Tokyo",
                                  viewport={"width": 1280, "height": 900})
        page = ctx.new_page()
        page.set_default_timeout(30_000)
        fails = 0  # 続けて失敗した回数。サイトに届かないときに何十回も試さないため
        for t in targets:
            if fails >= 3:
                errors.append("続けて3回失敗したので、残りは調べずに終えました")
                break
            log(f"■ {t.get('name', '')} {t['building']}")
            try:
                missing = scan_target(page, t, start, end, weeks, seen_cells)
                for m in missing:
                    errors.append(f"{t['building']}: {m} が見つかりませんでした")
                fails = 0
            except (FlowError, PWTimeout) as e:
                snap(page, "error")
                log(f"  失敗: {e}")
                errors.append(f"{t['building']}: {e}")
                fails += 1
                ctx.clear_cookies()
                try:
                    page.goto("about:blank")
                except Exception:  # noqa: BLE001
                    pass
        browser.close()

    # 希望の時間帯の空きを拾う
    by_building = {t["building"]: t for t in targets}
    checked = 0
    for (building, fac, d), slots in sorted(seen_cells.items(), key=lambda x: (x[0][2], x[0][0], x[0][1])):
        t = by_building[building]
        wanted = wanted_slots(t, d)
        if wanted == []:
            continue
        checked += 1
        free = [s for s, st in slots.items() if st == FREE and slot_matches(s, wanted)]
        key = f"{building}|{fac}|{d.isoformat()}"
        before = set(state.get(key, []))
        for slot in (free if notify_repeat else [x for x in free if x not in before]):
            found.append((building, d, slot, fac))
        if free:
            state[key] = free  # 今空いている枠（埋まれば消え、また空けば知らせる）
        else:
            state.pop(key, None)
    log(f"希望に合う日・施設を {checked} 件見ました")

    # 過ぎた日の記録は消す
    state = {k: v for k, v in state.items() if k.rsplit("|", 1)[-1] >= today.isoformat()}
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                          encoding="utf-8")

    if found:
        lines = ["希望の時間帯に空きがあります。予約はふれあいネットでご自身でどうぞ。"]
        groups: dict[tuple, dict[str, list[str]]] = {}
        for b, day, slot, fac in found:
            groups.setdefault((day, b), {}).setdefault(slot, []).append(fac)
        for (day, b), slots in sorted(groups.items()):
            wd = "月火水木金土日"[day.weekday()] + ("・祝" if is_holiday(day) else "")
            lines.append(f"\n{day.month}/{day.day}({wd}) {b}")
            for slot in sorted(slots, key=lambda s: (not s[:1].isdigit(), s)):
                facs = [f.replace(norm(b)[:3], "", 1) if f.startswith(norm(b)[:3]) else f
                        for f in slots[slot]]
                lines.append(f"  {pretty_slot(slot)} → {'、'.join(facs)}")
        body = ""
        for n, line in enumerate(lines):  # ntfy は4KBまでなので長すぎたら切る
            if len((body + line).encode("utf-8")) > 3500:
                body += f"\n…ほかにもあります（{len(lines) - n} 行ぶん省略）"
                break
            body += line + "\n"
        body += "\nふれあいネット: " + BASE
        if errors:
            body += "\n\n調べられなかったもの:\n" + "\n".join(errors)
        notify(f"ふれあいネット: 空きがあります（{len(found)}件）", body)
    elif errors:
        notify("ふれあいネット: 空きを調べられませんでした", "\n".join(errors), urgent=False)
    log(f"おわり（新しい空き {len(found)} 件、エラー {len(errors)} 件）")
    return 1 if errors and not found and not seen_cells else 0


if __name__ == "__main__":
    sys.exit(main())
