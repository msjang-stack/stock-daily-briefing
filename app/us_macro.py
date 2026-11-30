# app/us_macro.py
# 미국 탭의 '거시지표 카드'와 '주요 경제 일정'을 만듭니다.
#
#   거시지표(2x2 카드)  단기국채(3M, ^IRX) · 장기국채(10Y, ^TNX) · 비트코인(BTC-USD) · 국제유가(WTI, CL=F)
#     - 값과 등락에 더해 6개월 일별 흐름(series/dates)까지 담아, 카드를 누르면 바로 큰 차트로 봅니다.
#
#   주요 경제 일정      FOMC 금리 결정(연준 공식 일정) + 비농업고용·소비자물가·생산자물가(BLS 발표 일정)
#     - 지난 일정에는 실제 발표 결과를 붙입니다. 결과는 발표 기관 데이터에서만 가져오고,
#       아직 안 나온 값은 비워 둡니다(화면은 '발표 대기'로 표시). 숫자를 지어내지 않습니다.
#       · CPI·PPI: BLS 공개 API의 지수(CUUR0000SA0, WPUFD4)로 전년동월비를 계산
#       · 비농업고용: BLS 공개 API의 비농업 취업자 수(CES0000000001) 전월차
#       · FOMC: 연준 FOMC 성명서의 'target range for the federal funds rate'
#
# 모든 수집은 실패해도 빌드 전체를 멈추지 않습니다 — 실패한 카드/일정만 빠집니다.

import json
import re
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from zoneinfo import ZoneInfo

import requests

from . import config, yahoo

KST = timezone(timedelta(hours=9))
NY = ZoneInfo("America/New_York")

# BLS는 브라우저형 User-Agent를 403으로 막습니다. 연락처가 들어간 봇 UA를 씁니다.
BLS_UA = ("Mozilla/5.0 (compatible; stock-briefing/1.0; "
          "+https://stock-daily-briefing.pages.dev)")
FED_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")

FOMC_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
BLS_SCHED_URL = "https://www.bls.gov/schedule/{year}/{month:02d}_sched.htm"
BLS_API_URL = "https://api.bls.gov/publicAPI/v2/timeseries/data/"
FED_STATEMENT_URL = ("https://www.federalreserve.gov/newsevents/pressreleases/"
                     "monetary{ymd}a.htm")

# 카드 4개. unit/kind는 화면 표기용입니다.
#   yield: 값 '%', 등락 '%p'(퍼센트포인트)   price: 값 '$', 등락 '%'
MACROS = [
    {"key": "irx", "name": "단기국채(3M)", "sym": "^IRX", "unit": "%", "kind": "yield"},
    {"key": "tnx", "name": "장기국채(10Y)", "sym": "^TNX", "unit": "%", "kind": "yield"},
    {"key": "btc", "name": "비트코인", "sym": "BTC-USD", "unit": "$", "kind": "price"},
    {"key": "wti", "name": "국제유가(WTI)", "sym": "CL=F", "unit": "$", "kind": "price"},
]

MACRO_DAYS = 130  # 큰 차트에 쓸 거래일 수(약 6개월)

_MONTHS = ["January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December"]

# 발표 항목 → 화면 제목, 결과 계산 방식
_BLS_KINDS = {
    "Employment Situation": ("미 비농업고용(NFP)", "nfp"),
    "Consumer Price Index": ("미 소비자물가(CPI)", "cpi"),
    "Producer Price Index": ("미 생산자물가(PPI)", "ppi"),
}

S = requests.Session()
S.headers.update({"User-Agent": FED_UA})


# ---------------------------------------------------------------- 공통

def _get(url, headers=None, timeout=25, tries=2):
    last = None
    for i in range(tries):
        try:
            r = S.get(url, headers=headers or {}, timeout=timeout)
            if r.status_code == 200:
                return r.text
            last = f"HTTP {r.status_code}"
        except Exception as e:  # noqa: BLE001 — 어떤 실패든 다음 시도/건너뛰기
            last = f"{type(e).__name__}: {e}"
        time.sleep(1 + i)
    raise RuntimeError(f"{url} → {last}")


def _kst(dt):
    return dt.astimezone(KST)


# ---------------------------------------------------------------- 거시지표 카드

def build_macro():
    """거시지표 4종. [{key,name,sym,unit,kind,val,chg,pct,dates,series,asOf}]"""
    out = []
    for spec in MACROS:
        try:
            # 금리는 0.01%p 안쪽 변동도 보이도록 소수 3자리까지 받습니다.
            dp = 3 if spec["kind"] == "yield" else 2
            s = yahoo.fetch_daily(spec["sym"], days=MACRO_DAYS, round_to=dp)
        except Exception as e:  # noqa: BLE001
            print(f"[거시] {spec['name']} 실패: {type(e).__name__}: {e}")
            s = None
        if not s or len(s["c"]) < 2:
            print(f"[거시] {spec['name']} 값 없음 — 카드에서 제외")
            continue
        val, prev = s["c"][-1], s["c"][-2]
        out.append({
            "key": spec["key"], "name": spec["name"], "sym": spec["sym"],
            "unit": spec["unit"], "kind": spec["kind"],
            "val": val,
            "chg": round(val - prev, 3),
            "pct": round((val / prev - 1) * 100, 2) if prev else 0.0,
            "dates": s["d"], "series": s["c"], "asOf": s["d"][-1],
        })
    print(f"[거시] 카드 {len(out)}개")
    return out


# ---------------------------------------------------------------- 발표 일정

def _month_pages(lo, hi):
    y, m = lo.year, lo.month
    while (y, m) <= (hi.year, hi.month):
        yield y, m
        m += 1
        if m > 12:
            y, m = y + 1, 1


def _bls_events(lo, hi):
    """BLS 월별 일정표에서 비농업고용·CPI·PPI 발표 일시를 뽑습니다. 시각은 미국 동부시간 기준."""
    out = []
    for y, m in _month_pages(lo, hi):
        url = BLS_SCHED_URL.format(year=y, month=m)
        try:
            html = _get(url, headers={"User-Agent": BLS_UA, "Accept": "text/html"})
        except Exception as e:  # noqa: BLE001
            print(f"[일정] BLS {y}-{m:02d} 실패: {e}")
            continue
        for cell in re.finditer(r'<td id="d(\d{4})">(.*?)</td>', html, re.S):
            mmdd, body = cell.group(1), cell.group(2)
            day = int(mmdd[2:])
            for ev in re.finditer(
                r"<strong>(.*?)<br\s*/?></strong>(.*?)<br\s*/?>\s*(\d{1,2}:\d{2}\s*[AP]M)",
                body, re.S,
            ):
                title = re.sub(r"<[^>]+>", "", ev.group(1)).strip()
                info = _BLS_KINDS.get(title)
                if not info:
                    continue
                name, kind = info
                ref = re.sub(r"<[^>]+>", "", ev.group(2)).strip()
                hm = ev.group(3).strip()
                try:
                    t = datetime.strptime(hm, "%I:%M %p")
                except ValueError:
                    continue
                try:
                    dt = datetime(y, m, day, t.hour, t.minute, tzinfo=NY)
                except ValueError:
                    continue
                kst = _kst(dt)
                if not (lo <= kst.date() <= hi):
                    continue
                out.append({
                    "t": name, "src": "BLS", "type": kind,
                    "dt": kst, "ref": _ref_label(ref),
                })
    return out


def _ref_label(ref):
    """'October 2026' → (2026, 10). 못 읽으면 None."""
    m = re.match(r"([A-Za-z]+)\s+(\d{4})", ref or "")
    if not m:
        return None
    name = m.group(1).capitalize()
    if name not in _MONTHS:
        return None
    return (int(m.group(2)), _MONTHS.index(name) + 1)


def _fomc_events(lo, hi):
    """연준 공식 FOMC 일정에서 '금리 결정 발표'(둘째 날 14:00 동부시간)를 뽑습니다."""
    try:
        html = _get(FOMC_URL, headers={"User-Agent": FED_UA, "Accept": "text/html",
                                       "Accept-Language": "en-US,en;q=0.9"})
    except Exception as e:  # noqa: BLE001
        print(f"[일정] FOMC 일정 실패: {e}")
        return []
    out = []
    parts = re.split(r'<a id="\d+">(\d{4}) FOMC Meetings</a>', html)
    # parts = [머리, 연도, 본문, 연도, 본문, ...]
    for i in range(1, len(parts) - 1, 2):
        year = int(parts[i])
        body = parts[i + 1]
        # 다음 연도 블록이 본문에 섞이지 않게 자릅니다.
        cut = re.search(r'<a id="\d+">\d{4} FOMC Meetings</a>', body)
        if cut:
            body = body[:cut.start()]
        pairs = re.findall(
            r'fomc-meeting__month[^>]*>\s*<strong>([A-Za-z]+)</strong>'
            r'.*?fomc-meeting__date[^>]*>\s*(\d{1,2})\s*(?:-\s*(\d{1,2}))?',
            body, re.S,
        )
        for mon, d1, d2 in pairs:
            if mon not in _MONTHS:
                continue
            month = _MONTHS.index(mon) + 1
            decision_day = int(d2 or d1)
            try:
                dt = datetime(year, month, decision_day, 14, 0, tzinfo=NY)
            except ValueError:
                continue
            kst = _kst(dt)
            if not (lo <= kst.date() <= hi):
                continue
            out.append({
                "t": "FOMC 금리 결정", "src": "Fed", "type": "fomc",
                "dt": kst, "ref": None,
                "ymd": f"{year}{month:02d}{decision_day:02d}",
            })
    return out


# ---------------------------------------------------------------- 발표 결과

def _bls_series(ids, start_year, end_year):
    """BLS 공개 API. {series_id: {(year, month): value}}"""
    body = json.dumps({
        "seriesid": list(ids),
        "startyear": str(start_year), "endyear": str(end_year),
    }).encode("utf-8")
    req = urllib.request.Request(
        BLS_API_URL, data=body,
        headers={"User-Agent": BLS_UA, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        payload = json.loads(r.read().decode("utf-8", "replace"))
    if payload.get("status") != "REQUEST_SUCCEEDED":
        raise RuntimeError(f"BLS API {payload.get('status')}: {payload.get('message')}")
    out = {}
    for s in (payload.get("Results") or {}).get("series") or []:
        vals = {}
        for row in s.get("data") or []:
            p = row.get("period") or ""
            if not p.startswith("M") or p == "M13":
                continue
            try:
                vals[(int(row["year"]), int(p[1:]))] = float(row["value"])
            except (KeyError, ValueError):
                continue
        out[s.get("seriesID")] = vals
    return out


def _yoy(vals, ym):
    cur = vals.get(ym)
    base = vals.get((ym[0] - 1, ym[1]))
    if not cur or not base:
        return None
    return (cur / base - 1) * 100


def _mom_k(vals, ym):
    prev_ym = (ym[0] - 1, 12) if ym[1] == 1 else (ym[0], ym[1] - 1)
    cur, prev = vals.get(ym), vals.get(prev_ym)
    if cur is None or prev is None:
        return None
    return cur - prev  # 천 명


def _rate(text):
    """'3-3/4' → 3.75, '4' → 4.0, '4.25' → 4.25"""
    t = text.strip().replace("–", "-").replace("—", "-")
    m = re.fullmatch(r"(\d+)-(\d+)/(\d+)", t)
    if m:
        return int(m.group(1)) + Fraction(int(m.group(2)), int(m.group(3)))
    m = re.fullmatch(r"(\d+)/(\d+)", t)
    if m:
        return Fraction(int(m.group(1)), int(m.group(2)))
    try:
        return Fraction(t)
    except ValueError:
        return None


def _fomc_result(ymd):
    """해당 회의 성명서에서 목표 범위를 읽습니다. 예: '3.75-4.00%'"""
    try:
        html = _get(FED_STATEMENT_URL.format(ymd=ymd),
                    headers={"User-Agent": FED_UA, "Accept": "text/html"})
    except Exception as e:  # noqa: BLE001
        print(f"[결과] FOMC {ymd} 성명서 실패: {e}")
        return None
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"\s+", " ", text)
    m = re.search(
        r"target range for the federal funds rate (?:at|to)\s+"
        r"([0-9][0-9./\- ]*?)\s+to\s+([0-9][0-9./\- ]*?)\s*percent",
        text,
    )
    if not m:
        return None
    lo, hi = _rate(m.group(1)), _rate(m.group(2))
    if lo is None or hi is None:
        return None
    return f"{float(lo):.2f}-{float(hi):.2f}%"


def _results(events, now):
    """지나간 일정마다 실제 발표 결과를 붙입니다. 없으면 None."""
    if not any(e["dt"] <= now for e in events):
        return
    years = sorted({e["dt"].year for e in events if e["dt"] <= now})
    start_year = (min(years) if years else now.year) - 1
    try:
        data = _bls_series(["CUUR0000SA0", "CES0000000001", "WPUFD4"],
                           start_year, now.year)
    except Exception as e:  # noqa: BLE001
        print(f"[결과] BLS API 실패: {e}")
        data = {}
    cpi = data.get("CUUR0000SA0") or {}
    ppi = data.get("WPUFD4") or {}
    nfp = data.get("CES0000000001") or {}
    for e in events:
        if e["dt"] > now:
            continue
        kind = e["type"]
        if kind == "fomc":
            e["result"] = _fomc_result(e.get("ymd", ""))
            continue
        ym = e.get("ref")
        if not ym:
            continue
        if kind == "cpi":
            v = _yoy(cpi, ym)
            e["result"] = f"{v:.1f}%" if v is not None else None
        elif kind == "ppi":
            v = _yoy(ppi, ym)
            e["result"] = f"{v:.1f}%" if v is not None else None
        elif kind == "nfp":
            v = _mom_k(nfp, ym)
            e["result"] = f"{v / 10:+.1f}만" if v is not None else None


# ---------------------------------------------------------------- 조립

def build_calendar(now=None, past_days=21, future_days=60,
                   limit_past=3, limit_future=6):
    """
    주요 경제 일정. 최근 지난 일정(결과 포함)과 앞으로의 일정을 시간순 1줄씩.
    """
    now = now or datetime.now(KST)
    lo = (now - timedelta(days=past_days)).date()
    hi = (now + timedelta(days=future_days)).date()

    events = []
    try:
        events += _bls_events(lo, hi)
    except Exception as e:  # noqa: BLE001
        print(f"[일정] BLS 일정 건너뜀: {e}")
    try:
        events += _fomc_events(lo, hi)
    except Exception as e:  # noqa: BLE001
        print(f"[일정] FOMC 일정 건너뜀: {e}")

    # 같은 날 같은 항목이 여러 월 페이지에 걸쳐 중복되지 않게
    uniq, seen = [], set()
    for e in sorted(events, key=lambda x: x["dt"]):
        key = (e["type"], e["dt"].strftime("%Y-%m-%dT%H:%M"))
        if key in seen:
            continue
        seen.add(key)
        uniq.append(e)
    events = uniq

    _results(events, now)

    # 화면은 1줄짜리 짧은 목록이라, 최근 지난 일정(최대 3건)과 앞으로의 일정(최대 6건)만
    # 남깁니다. 지난 일정은 결과를 보여주는 용도라 최신 것부터 남깁니다.
    past = [e for e in events if e["dt"] <= now][-limit_past:]
    future = [e for e in events if e["dt"] > now][:limit_future]
    events = past + future

    rows = []
    for e in events:
        dt = e["dt"]
        d = dt.date()
        rows.append({
            "t": e["t"],
            "src": e["src"],
            "type": e["type"],
            "dt": dt.strftime("%Y-%m-%dT%H:%M"),
            "date": d.isoformat(),
            "time": dt.strftime("%H:%M"),
            "dday": (d - now.date()).days,
            "status": "released" if dt <= now else "upcoming",
            "result": e.get("result"),
            "ref": _ref_text(e.get("ref")),
        })
    print(f"[일정] {len(rows)}건 (지난 {sum(1 for r in rows if r['status']=='released')}건 결과 포함)")
    return rows


def _ref_text(ym):
    if not ym:
        return None
    return f"{ym[1]}월분"


def run():
    """us_build가 부르는 진입점. 일부만 실패해도 있는 것만 돌려줍니다."""
    macro, calendar = [], []
    try:
        macro = build_macro()
    except Exception as e:  # noqa: BLE001
        print(f"[거시] 건너뜀: {type(e).__name__}: {e}")
    try:
        calendar = build_calendar()
    except Exception as e:  # noqa: BLE001
        print(f"[일정] 건너뜀: {type(e).__name__}: {e}")
    return {"macro": macro, "calendar": calendar}
