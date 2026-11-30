"""
USEN TIMECARD スクレイパー（全メンバー版）
東天閣 001・002 店舗の全メンバー勤怠データを取得する

認証情報はすべて環境変数から取得（GitHub Actions Secrets）:
  USEN_COMPANY_CODE, USEN_USER_ID, USEN_PASSWORD
  FIREBASE_URL, FIREBASE_SECRET, GOOGLE_CLIENT_ID（ダッシュボード用）

データ書き込み先: Firebase /timecard-all/{YYYY-MM}（既存 /timecard/ とは別パス）
"""

import argparse
import asyncio
import calendar
import logging
import os
import re
from datetime import datetime, date, timedelta
from typing import Optional, Dict, List
from zoneinfo import ZoneInfo
from playwright.async_api import async_playwright

_JST = ZoneInfo("Asia/Tokyo")

def _now_jst() -> datetime:
    return datetime.now(_JST)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

BASE_URL      = "https://ureco.u-regi.com"
LOGIN_URL     = f"{BASE_URL}/time_management/c_login/init?resp_type=pc&company_code="
DASHBOARD_URL = f"{BASE_URL}/time_management/c_dashboard/init"
TIMERECORD_URL = f"{BASE_URL}/time_management/c_timerecord/init?mode=agree"

# ── 認証情報は環境変数から取得 ──
COMPANY_CODE = os.environ.get("USEN_COMPANY_CODE", "")
USER_ID      = os.environ.get("USEN_USER_ID", "")
PASSWORD     = os.environ.get("USEN_PASSWORD", "")

FIREBASE_URL    = os.environ.get("FIREBASE_URL", "")
FIREBASE_SECRET = os.environ.get("FIREBASE_SECRET", "")

STORES = {
    "001": "東天閣 神戸本店",
    "002": "東天閣 芦屋店",
}

STATUS_ORDER = {"出勤中": 0, "休憩中": 1, "退勤済": 2}

# 既知メンバーのチーム割り当て（未登録は店舗名をデフォルトとして使用）
TEAM_MAP: Dict[str, str] = {
    "黒目 健太郎":          "管理本部",
    "水上 博文":            "管理本部",
    "南 利明":              "本店調理",
    "下田 和輝":            "本店調理",
    "俵 翔太":              "本店調理",
    "胥 友紅":              "本店調理",
    "西谷 優眞":            "本店調理",
    "畑 耕治":              "本店営業部",
    "松下 明日香":          "本店営業部",
    "滝本 勇太":            "本店営業部",
    "水嶋 雅典":            "芦屋調理",
    "松葉 知季":            "芦屋調理",
    "小島 翼":              "芦屋調理",
    "園田 竜大":            "芦屋調理",
    "呉 有玉":              "芦屋調理",
    "NGO DU TRUONG KIM":    "芦屋調理",
    "金 俊烈":              "芦屋調理",
    "川後 美樹":            "芦屋営業部",
}

STORE_TEAM_OVERRIDE: Dict[str, Dict[str, str]] = {
    "002": {
        "滝本 勇太": "芦屋営業部",
    },
}

TEAM_ORDER = ["管理本部", "本店調理", "本店営業部", "芦屋調理", "芦屋営業部", "その他"]

_time_pat = re.compile(r'^\d{1,2}:\d{2}$')
_WEEKDAYS = set('月火水木金土日')
_WORK_TYPES    = frozenset({'通常出勤', '休日出勤', '有給休暇', '特別休暇', '代休', '欠勤'})
_HOLIDAY_TYPES = frozenset({'休日'})


def get_team(name: str, store_code: str) -> str:
    """チーム名を返す。未登録メンバーは店舗名をデフォルトとして返す。"""
    override = STORE_TEAM_OVERRIDE.get(store_code, {}).get(name)
    if override:
        return override
    return TEAM_MAP.get(name, STORES.get(store_code, "その他"))


def today_str() -> str:
    return date.today().strftime("%m/%d")


def elapsed_since(hhmm: str) -> Optional[str]:
    if not hhmm or ":" not in hhmm:
        return None
    try:
        h, m = map(int, hhmm.strip().split(":"))
        d = date.today()
        dt_in = datetime(d.year, d.month, d.day, h, m)
        delta = datetime.now() - dt_in
        if delta.total_seconds() < 0:
            delta += timedelta(hours=24)
        total_min = int(delta.total_seconds() // 60)
        hh, mm = divmod(total_min, 60)
        return f"{hh}:{mm:02d}"
    except Exception:
        return None


async def login(page):
    await page.goto(LOGIN_URL, wait_until="networkidle")
    await page.fill("#company_code", COMPANY_CODE)
    await page.fill("#user_id",      USER_ID)
    await page.fill("#password",     PASSWORD)
    await page.click("#login")
    await page.wait_for_load_state("networkidle", timeout=20000)
    if "dashboard" not in page.url:
        raise RuntimeError(f"ログイン失敗: URL={page.url}")
    log.info("ログイン成功")


async def set_month_on_page(page, target: date) -> None:
    year_str  = f"{target.year}"
    month_str = f"{target.month:02d}"
    ym_str    = f"{target.year}/{target.month:02d}"
    _, last_day = calendar.monthrange(target.year, target.month)
    start_str = f"{target.year}{target.month:02d}01"
    end_str   = f"{target.year}{target.month:02d}{last_day:02d}"

    await page.evaluate(f"""
        (() => {{
            const f = (id, v) => {{
                const e = document.getElementById(id);
                if (e) e.value = v;
            }};
            f('search_year',          '{year_str}');
            f('search_month',         '{month_str}');
            f('search_ym',            '{ym_str}');
            f('diligence_start_date', '{start_str}');
            f('diligence_end_date',   '{end_str}');
        }})()
    """)
    log.info(f"月選択フォーム設定: {ym_str}")


async def get_dashboard_status(page, store_code: str) -> Dict[str, dict]:
    await page.goto(DASHBOARD_URL, wait_until="networkidle")
    await page.select_option("#search_store_code", store_code)
    await asyncio.sleep(1.5)
    try:
        await page.wait_for_load_state("networkidle", timeout=8000)
    except Exception:
        pass

    rows = await page.eval_on_selector_all(
        "table.htCore tbody tr",
        """rows => rows
            .map(r => Array.from(r.querySelectorAll('td')).map(c => c.textContent.trim()))
            .filter(r => r.length >= 2 && r[0] && !['名前','状態','時間'].includes(r[0]))
        """
    )
    result = {}
    for row in rows:
        name   = row[0]
        status = row[1] if len(row) > 1 else ""
        time_  = row[2] if len(row) > 2 else ""
        result[name] = {"status": status, "dash_time": time_}
    log.info(f"ダッシュボード {store_code}: {len(result)}名")
    return result


async def _scrape_hours_table(page) -> Dict[str, dict]:
    await asyncio.sleep(1.5)
    rows = await page.eval_on_selector_all(
        "tr",
        """rows => rows
            .map(r => Array.from(r.querySelectorAll('td')).map(c => c.innerText.trim()))
            .filter(r => r.length >= 8 && r[0] && /^r\\d+/.test(r[0]) && r[7].match(/^\\d+:\\d{2}$/))
        """
    )
    result = {}
    for row in rows:
        name = row[2]
        if name:
            result[name] = {
                "total": row[7],
                "days":  int(row[8]) if len(row) > 8 and row[8].isdigit() else 0,
            }
    return result


async def get_total_hours_all(page, target: Optional[date] = None,
                               store_filter: Optional[str] = None) -> Dict[str, dict]:
    await page.goto(f"{BASE_URL}/time_management/c_timerecord/init?mode=agree", wait_until="networkidle")
    await asyncio.sleep(1.5)

    store_data: Dict[str, Dict[str, dict]] = {}
    for store_code in STORES:
        try:
            async with page.expect_response(
                lambda r: "ajax_get_user_list" in r.url,
                timeout=12000
            ) as resp_info:
                await page.select_option("#search_store_code", store_code)
            await resp_info.value
            await asyncio.sleep(0.5)

            if target is not None:
                await set_month_on_page(page, target)

            await page.select_option("#search_user_id_with_date", "")
            async with page.expect_navigation(wait_until="networkidle", timeout=15000):
                await page.click("#btn_search")
            await asyncio.sleep(1.5)
            sd = await _scrape_hours_table(page)
            store_data[store_code] = sd
            log.info(f"従業員別勤怠 {store_code}: {len(sd)}名取得")
            await page.goto(f"{BASE_URL}/time_management/c_timerecord/init?mode=agree", wait_until="networkidle")
            await asyncio.sleep(1)
        except Exception as e:
            log.warning(f"店舗{store_code}テーブル取得失敗: {e}")
            store_data[store_code] = {}

    # 兼務者（複数店舗に登録）を検出して合算
    from collections import Counter
    name_store_count: Counter = Counter()
    for sd in store_data.values():
        name_store_count.update(sd.keys())
    dual = {name for name, cnt in name_store_count.items() if cnt > 1}

    result: Dict[str, dict] = {}
    all_names: set = set()
    for sd in store_data.values():
        all_names.update(sd.keys())

    for name in all_names:
        stores_found = {sc: sd[name] for sc, sd in store_data.items() if name in sd}

        if name in dual and len(stores_found) > 1:
            total_min = 0
            total_days = 0
            for h in stores_found.values():
                t = h.get("total", "")
                if t and ":" in t:
                    hh, mm = map(int, t.split(":"))
                    total_min += hh * 60 + mm
                total_days += h.get("days", 0)
            chh, cmm = divmod(total_min, 60)
            result[name] = {
                "total":  f"{chh}:{cmm:02d}",
                "days":   total_days,
                "stores": stores_found,
            }
        else:
            result[name] = next(iter(stores_found.values()), {})

    log.info(f"従業員別勤怠（合計）: {len(result)}名 / 兼務: {len(dual)}名")
    return result


def build_records_all(dash: Dict[str, dict], hours: Dict[str, dict],
                      store_code: str) -> List[dict]:
    """全メンバー対応の build_records。STORE_MEMBERS に依存しない。"""
    today = today_str()
    records = []

    # ダッシュボードと時間テーブルに登場する全メンバーを対象
    all_names = set(dash.keys()) | set(hours.keys())

    for name in all_names:
        team = get_team(name, store_code)

        d = dash.get(name, {})
        status    = d.get("status", "")
        dash_time = d.get("dash_time", "")

        dash_date, dash_hhmm = "", ""
        if dash_time and " " in dash_time:
            parts = dash_time.split(" ", 1)
            dash_date, dash_hhmm = parts[0], parts[1]

        h = hours.get(name, {})
        confirmed_total = h.get("total", "") if isinstance(h, dict) else h
        work_days       = h.get("days", 0)  if isinstance(h, dict) else 0
        store_breakdown = h.get("stores", {}) if isinstance(h, dict) else {}

        today_elapsed = None
        if status in ("出勤中", "休憩中") and dash_date == today and dash_hhmm:
            today_elapsed = elapsed_since(dash_hhmm)

        records.append({
            "name":            name,
            "status":          status,
            "team":            team,
            "store_code":      store_code,
            "store_name":      STORES.get(store_code, store_code),
            "clock_in":        dash_hhmm if dash_date == today and status in ("出勤中","休憩中") else "",
            "confirmed_total": confirmed_total,
            "work_days":       work_days,
            "today_elapsed":   today_elapsed,
            "store_breakdown": store_breakdown,
        })

    records.sort(key=lambda r: (
        TEAM_ORDER.index(r["team"]) if r["team"] in TEAM_ORDER else 99,
        r["name"]
    ))
    return records


def summarize(records: List[dict]) -> dict:
    return {
        "total":   len(records),
        "working": sum(1 for r in records if r["status"] == "出勤中"),
        "break":   sum(1 for r in records if r["status"] == "休憩中"),
        "left":    sum(1 for r in records if r["status"] == "退勤済"),
    }


def _hhmm_to_min(t: str) -> int:
    h, m = map(int, t.split(':'))
    return h * 60 + m


def _parse_view_list_html(html: str) -> List[dict]:
    """view_list AJAXレスポンスの HTML から日別勤怠データを抽出"""
    result: List[dict] = []
    all_rows: List[List[str]] = []

    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, "html.parser")
        for row in soup.find_all("tr"):
            cells = [td.get_text(separator=" ", strip=True) for td in row.find_all("td")]
            all_rows.append(cells)
    except ImportError:
        td_pat = re.compile(r'<td[^>]*>(.*?)</td>', re.DOTALL | re.IGNORECASE)
        tr_pat = re.compile(r'<tr[^>]*>(.*?)</tr>', re.DOTALL | re.IGNORECASE)
        for m in tr_pat.finditer(html):
            cells = [re.sub(r'<[^>]+>', ' ', td.group(1)).strip()
                     for td in td_pat.finditer(m.group(1))]
            all_rows.append(cells)

    current_month: Optional[str] = None

    for cells in all_rows:
        if len(cells) < 3:
            continue

        c0 = cells[0].strip()
        c1 = cells[1].strip() if len(cells) > 1 else ""
        c2 = cells[2].strip() if len(cells) > 2 else ""

        if re.match(r'^\d{2}$', c0) and 1 <= int(c0) <= 12:
            current_month = c0

        if not re.match(r'^\d{1,2}$', c1):
            continue
        if not c2 or c2[0] not in _WEEKDAYS:
            continue

        day      = c1.zfill(2)
        month    = current_month or date.today().strftime("%m")
        date_str = f"{month}/{day}"

        store_name_raw = cells[4].strip().replace('　', ' ') if len(cells) > 4 else ""

        work_type = ""
        for ci in range(5, min(9, len(cells))):
            v = cells[ci].strip()
            if v in _WORK_TYPES or v in _HOLIDAY_TYPES:
                work_type = v
                break

        if work_type in _HOLIDAY_TYPES:
            continue

        def _gc(idx: int) -> str:
            return cells[idx].strip() if len(cells) > idx else ""

        conf_in  = _gc(11)
        conf_out = _gc(12)
        break_t  = _gc(13)
        work_h   = _gc(15)
        raw_in   = _gc(7)
        raw_out  = _gc(8)

        def _vt(t: str) -> bool:
            if not t or not _time_pat.match(t):
                return False
            h, m = map(int, t.split(':'))
            return not (h == 0 and m == 0)

        actual_in  = conf_in  if _vt(conf_in)  else (raw_in  if _vt(raw_in)  else "")
        actual_out = conf_out if _vt(conf_out) else (raw_out if _vt(raw_out) else "")

        if not actual_in and not actual_out and not work_h:
            continue

        result.append({
            "date":            date_str,
            "clock_in":        actual_in,
            "clock_out":       actual_out,
            "break_time":      break_t,
            "work_hours":      work_h,
            "work_store_name": store_name_raw,
        })

    return result


async def _load_timerecord_page(page, store_code: str,
                                 target: Optional[date] = None) -> bool:
    try:
        await page.goto(TIMERECORD_URL, wait_until="networkidle", timeout=20000)
        await asyncio.sleep(1)
        if target is not None:
            await set_month_on_page(page, target)
        async with page.expect_response(
            lambda r: "ajax_get_user_list" in r.url,
            timeout=10000
        ) as resp_info:
            await page.select_option("#search_store_code", store_code)
        await resp_info.value
        await asyncio.sleep(0.5)
        return True
    except Exception as e:
        log.warning(f"勤怠ページロード失敗 {store_code}: {e}")
        return False


async def get_daily_records_all(page, target: Optional[date] = None,
                                 store_filter: Optional[str] = None) -> Dict[str, List[dict]]:
    """全メンバーの日別打刻データを取得（STORE_MEMBERS フィルターなし）"""
    result: Dict[str, List[dict]] = {}
    stores_to_process = [store_filter] if store_filter else list(STORES.keys())

    for store_code in stores_to_process:
        try:
            ok = await _load_timerecord_page(page, store_code, target)
            if not ok:
                continue

            options = await page.eval_on_selector_all(
                "#search_user_id_with_date option",
                "opts => opts.filter(o => o.value).map(o => ({v: o.value, t: o.textContent.trim()}))"
            )
            log.info(f"日別スクレイプ: 店舗{store_code} {len(options)}名")
        except Exception as e:
            log.warning(f"店舗{store_code}社員リスト取得失敗: {e}")
            continue

        # ── STORE_MEMBERS フィルターなし：ドロップダウン全員を処理 ──
        for opt in options:
            uid  = opt.get("v", "")
            name = opt.get("t", "")
            if not uid or not name:
                continue

            try:
                ok = await _load_timerecord_page(page, store_code, target)
                if not ok:
                    continue

                async with page.expect_response(
                    lambda r: "view_list" in r.url and "c_timerecord" in r.url,
                    timeout=10000
                ) as resp_info:
                    await page.evaluate(
                        f"showDailyList('{store_code}', '{uid}', '{store_code}')"
                    )
                resp  = await resp_info.value
                html  = await resp.text()
                daily = _parse_view_list_html(html)

                _store_name_to_code = {v: k for k, v in STORES.items()}
                for d in daily:
                    actual_sc = _store_name_to_code.get(
                        d.get("work_store_name", ""), store_code
                    )
                    d["store_code"] = actual_sc

                if daily:
                    if name in result:
                        existing = {(d["date"], d.get("store_code", "")) for d in result[name]}
                        result[name].extend(d for d in daily if (d["date"], d.get("store_code", "")) not in existing)
                        result[name].sort(key=lambda d: (d["date"], d.get("store_code", "")))
                    else:
                        result[name] = sorted(daily, key=lambda d: (d["date"], d.get("store_code", "")))
                await asyncio.sleep(0.3)
            except Exception as e:
                log.warning(f"  日別 {store_code}: {e}")

    log.info(f"日別スクレイプ完了: {len(result)}名")
    return result


async def fetch_all_records(target: Optional[date] = None,
                             store_filter: Optional[str] = None) -> dict:
    _today_jst = _now_jst().date()
    if target is None:
        target = _today_jst

    today = _today_jst
    is_current_month = (target.year == today.year and target.month == today.month)
    target_month_str = target.strftime("%Y-%m")

    stores_to_process = [store_filter] if store_filter else list(STORES.keys())

    result = {
        "fetched_at":    _now_jst().isoformat(),
        "date":          today.isoformat(),
        "target_month":  target_month_str,
        "stores":        {},
        "error":         None,
    }

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        )
        page = await context.new_page()

        try:
            await login(page)
        except Exception as e:
            result["error"] = str(e)
            await browser.close()
            return result

        all_hours = await get_total_hours_all(
            page,
            None if is_current_month else target,
            store_filter,
        )

        for store_code in stores_to_process:
            try:
                if is_current_month:
                    dash = await get_dashboard_status(page, store_code)
                else:
                    dash = {}

                recs = build_records_all(dash, all_hours, store_code)

                result["stores"][store_code] = {
                    "store_name": STORES[store_code],
                    "records":    recs,
                    "summary":    summarize(recs),
                    "error":      None,
                }
            except Exception as e:
                log.error(f"店舗{store_code}エラー: {e}")
                result["stores"][store_code] = {
                    "store_name": STORES[store_code],
                    "records":    [],
                    "summary":    {"total": 0, "working": 0, "break": 0, "left": 0},
                    "error":      str(e),
                }

        try:
            daily_data = await get_daily_records_all(
                page,
                None if is_current_month else target,
                store_filter,
            )
            result["daily"] = daily_data
        except Exception as e:
            log.warning(f"日別データ取得失敗: {e}")
            daily_data = {}
            result["daily"] = {}

        # work_days を日別実績日数で上書き
        for store_code, store_info in result["stores"].items():
            for rec in store_info["records"]:
                name = rec["name"]
                if name in daily_data:
                    rec["work_days"] = len(daily_data[name])

        # confirmed_total が空なら日別実績から補完
        for store_code, store_info in result["stores"].items():
            for rec in store_info["records"]:
                name = rec["name"]
                if not rec.get("confirmed_total") and name in daily_data:
                    total_min = 0
                    for day_rec in daily_data[name]:
                        wh = day_rec.get("work_hours", "")
                        if wh and ":" in wh:
                            try:
                                hh, mm = map(int, wh.split(":"))
                                total_min += hh * 60 + mm
                            except ValueError:
                                pass
                    if total_min > 0:
                        chh, cmm = divmod(total_min, 60)
                        rec["confirmed_total"] = f"{chh}:{cmm:02d}"
                        rec["work_days"] = len(daily_data[name])

        await browser.close()
    return result


CACHE_FILE = "/tmp/timecard_all_data.json"

# Firebase 書き込み先は /timecard-all/（既存 /timecard/ とは別）
FIREBASE_PATH_PREFIX = "timecard-all"


def write_firebase(data: dict, target: Optional[date] = None,
                   store_filter: Optional[str] = None):
    import json as _json
    import urllib.request, urllib.error

    month_key = (target or date.today()).strftime("%Y-%m")
    url = f"{FIREBASE_URL}/{FIREBASE_PATH_PREFIX}/{month_key}.json?auth={FIREBASE_SECRET}"

    if store_filter is None:
        payload = _json.dumps(data, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=payload, method="PUT")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                log.info(f"Firebase 書き込み完了 ({FIREBASE_PATH_PREFIX}/{month_key}, status={resp.status})")
        except urllib.error.URLError as e:
            log.warning(f"Firebase 書き込み失敗: {e}")
        return

    # 特定店舗のみ: 既存データとマージ
    log.info(f"Firebase 読み取り中 ({month_key}) …")
    existing: dict = {}
    try:
        req_get = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req_get, timeout=15) as resp:
            body = resp.read().decode("utf-8")
            existing = _json.loads(body) if body.strip() not in ("null", "") else {}
    except Exception as e:
        log.warning(f"Firebase 読み取り失敗（新規作成扱い）: {e}")
        existing = {}

    if not isinstance(existing, dict):
        existing = {}

    existing["fetched_at"]   = data.get("fetched_at", existing.get("fetched_at", ""))
    existing["date"]         = data.get("date",        existing.get("date", ""))
    existing["target_month"] = data.get("target_month", month_key)
    existing.setdefault("error", None)
    existing.setdefault("stores", {})

    store_payload = data.get("stores", {}).get(store_filter)
    if store_payload is not None:
        existing["stores"][store_filter] = store_payload

    existing.setdefault("daily", {})
    for name, new_records in data.get("daily", {}).items():
        if name in existing["daily"]:
            existing_keys = {(r["date"], r.get("store_code", "")) for r in existing["daily"][name]}
            to_add = [r for r in new_records if (r["date"], r.get("store_code", "")) not in existing_keys]
            if to_add:
                merged = existing["daily"][name] + to_add
                existing["daily"][name] = sorted(merged, key=lambda r: (r["date"], r.get("store_code", "")))
        else:
            existing["daily"][name] = new_records

    payload = _json.dumps(existing, ensure_ascii=False).encode("utf-8")
    req_put = urllib.request.Request(url, data=payload, method="PUT")
    req_put.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req_put, timeout=30) as resp:
            log.info(f"Firebase マージ書き込み完了 ({FIREBASE_PATH_PREFIX}/{month_key}, status={resp.status})")
    except urllib.error.URLError as e:
        log.warning(f"Firebase 書き込み失敗: {e}")


def write_cache(data: dict):
    import json as _json
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        _json.dump(data, f, ensure_ascii=False, indent=2)
    log.info(f"キャッシュ書き込み: {CACHE_FILE}")


def read_cache() -> dict:
    import json as _json
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            return _json.load(f)
    except Exception:
        return {}


if __name__ == "__main__":
    import sys as _sys

    # 引数なし = launchd / GitHub Actions の定期実行
    _is_scheduled = len(_sys.argv) == 1
    if _is_scheduled:
        _hour = _now_jst().hour
        if _hour < 9 or _hour >= 23:
            log.info(f"時間外スキップ (JST {_hour}時)")
            raise SystemExit(0)

    if not COMPANY_CODE or not USER_ID or not PASSWORD:
        log.error("環境変数 USEN_COMPANY_CODE / USEN_USER_ID / USEN_PASSWORD が未設定です")
        raise SystemExit(1)

    if not FIREBASE_URL or not FIREBASE_SECRET:
        log.error("環境変数 FIREBASE_URL / FIREBASE_SECRET が未設定です")
        raise SystemExit(1)

    parser = argparse.ArgumentParser(description="東天閣 勤怠スクレイパー（全メンバー版）")
    parser.add_argument("--month",  metavar="YYYY-MM", default=None)
    parser.add_argument("--store",  metavar="001|002",  default=None)
    args = parser.parse_args()

    target: Optional[date] = None
    if args.month:
        try:
            target = datetime.strptime(args.month, "%Y-%m").date()
        except ValueError:
            log.error(f"--month の形式が不正: {args.month}")
            raise SystemExit(1)

    store_filter: Optional[str] = None
    if args.store:
        if args.store not in STORES:
            log.error(f"--store の値が不正: {args.store}")
            raise SystemExit(1)
        store_filter = args.store

    data = asyncio.run(fetch_all_records(target, store_filter))
    write_cache(data)

    has_records = any(
        len(s.get("records", [])) > 0
        for s in data.get("stores", {}).values()
    )
    has_daily = bool(data.get("daily"))

    if has_records or has_daily:
        write_firebase(data, target, store_filter)
    else:
        log.warning("全店舗データなし → Firebase 書き込みスキップ")

    # 件数・成否のサマリーのみ出力（個人情報を含まない）
    import json as _json_out
    summary = {
        "fetched_at":    data.get("fetched_at"),
        "target_month":  data.get("target_month"),
        "error":         data.get("error"),
        "stores": {
            sc: {
                "store_name": sv.get("store_name"),
                "total":      sv.get("summary", {}).get("total", 0),
                "working":    sv.get("summary", {}).get("working", 0),
                "break":      sv.get("summary", {}).get("break", 0),
                "left":       sv.get("summary", {}).get("left", 0),
                "error":      sv.get("error"),
            }
            for sc, sv in data.get("stores", {}).items()
        },
        "daily_members": len(data.get("daily", {})),
        "daily_records": sum(len(v) for v in data.get("daily", {}).values()),
    }
    print(_json_out.dumps(summary, ensure_ascii=False, indent=2))
