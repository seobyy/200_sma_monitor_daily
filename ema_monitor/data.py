"""KRX 데이터 수집 + 캐싱 (FinanceDataReader 기반).

설계
----
* 유니버스/스냅샷 : 네이버 증권 시가총액 순위 API(시장별 수 페이지)로 전 종목의
  코드·종목명·시장·당일종가·등락률·거래대금·시가총액을 확보.
  실패 시 fdr.StockListing("KRX") 로 대체.
* 가격 이력(이동평균용) : 종목별 fdr.DataReader 로 종가 시계열 수집.
  - 최초 1회만 전 종목 백필(수분 소요) → parquet 캐시.
  - 이후 매 영업일은 스냅샷의 '당일 종가' 한 줄만 추가(빠름).
  - 신규 상장 종목만 추가 백필.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import FinanceDataReader as fdr
import pandas as pd
import requests
from tqdm import tqdm

from config import CACHE_FILE, CONFIG

log = logging.getLogger("ema_monitor")

_REF_TICKER = "005930"  # 삼성전자: 거래일 캘린더 기준


def _get_env_int(key: str, default: int) -> int:
    try:
        return int(os.getenv(key, default))
    except (TypeError, ValueError):
        return default


# ── 유니버스 / 스냅샷 ────────────────────────────────────────
# 1순위: 네이버 증권 시가총액 순위 API (장 마감·NXT 애프터마켓 종료 후 확정).
#        과거 이력(fdr.DataReader = 네이버 일봉)과 같은 종가 기준이다.
# 예비 : fdr.StockListing("KRX") — GitHub 캐시라 당일 장 마감 값이 밤늦게 채워진다.
_NAVER_URL = "https://m.stock.naver.com/api/stocks/marketValue/{market}"
_NAVER_PAGE_SIZE = 100
_KST = dt.timezone(dt.timedelta(hours=9))
# NXT 애프터마켓(~20:00) 종료 후 네이버 종가가 확정되는 시각(여유 포함).
SETTLE_TIME_KST = dt.time(20, 30)
_MIN_LISTING_ROWS = 100
_WAIT_RETRY_SEC = 120


class ListingNotReady(RuntimeError):
    """당일 장 마감 데이터가 아직 확정되지 않음."""


def _num(value) -> float:
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return float("nan")


def _naver_rows(stocks: list[dict], market: str) -> list[dict]:
    """네이버 API stocks 항목 → listing 행 (ETF/ETN 등 제외)."""
    rows = []
    for s in stocks:
        if s.get("stockEndType") != "stock":
            continue
        rows.append({
            "code": str(s["itemCode"]).zfill(6),
            "name": s.get("stockName", ""),
            "market": market,
            "close": _num(s.get("closePrice")),
            "change_pct": _num(s.get("fluctuationsRatio")),
            "amount": _num(s.get("accumulatedTradingValue")) * 1e6,  # 백만원 → 원
            "marketcap": _num(s.get("marketValue")) * 1e8,            # 억원 → 원
            "traded_at": s.get("localTradedAt"),
        })
    return rows


def _fetch_naver(markets: list[str], min_cap: int) -> tuple[pd.DataFrame, set[str]]:
    """시장별 시가총액 내림차순 페이지를 min_cap 아래로 내려갈 때까지 수집."""
    rows: list[dict] = []
    statuses: set[str] = set()
    headers = {"User-Agent": "Mozilla/5.0"}
    for market in markets:
        for page in range(1, 200):
            r = requests.get(
                _NAVER_URL.format(market=market),
                params={"page": page, "pageSize": _NAVER_PAGE_SIZE},
                headers=headers, timeout=15,
            )
            r.raise_for_status()
            j = r.json()
            statuses.add(str(j.get("marketStatus")))
            stocks = j.get("stocks") or []
            rows.extend(_naver_rows(stocks, market))
            if len(stocks) < _NAVER_PAGE_SIZE:
                break
            if min_cap and _num(stocks[-1].get("marketValue")) * 1e8 < min_cap:
                break
    df = pd.DataFrame(rows)
    if df.empty:
        return df, statuses
    return df.drop_duplicates("code").set_index("code"), statuses


def _unsettled_reason(df: pd.DataFrame, statuses: set[str],
                      now: dt.datetime) -> tuple[str | None, dt.date | None]:
    """(미확정 사유 또는 None, 스냅샷 거래일)."""
    traded = pd.to_datetime(df["traded_at"], errors="coerce", utc=True).dropna()
    if traded.empty:
        return "체결 시각 정보 없음", None
    snap_date = traded.max().tz_convert(_KST).date()
    if statuses != {"CLOSE"}:
        return f"시장 상태 {sorted(statuses)}", snap_date
    if snap_date == now.date() and now.time() < SETTLE_TIME_KST:
        return (f"오늘({snap_date}) 종가 확정 전 "
                f"(현재 {now:%H:%M} KST, 확정 {SETTLE_TIME_KST:%H:%M} 이후)"), snap_date
    if df["close"].notna().mean() < 0.95:
        return "종가 결측 다수", snap_date
    return None, snap_date


def _naver_listing(wait_minutes: int) -> pd.DataFrame:
    """확정된 네이버 스냅샷. 미확정이면 wait_minutes 동안 재시도 후 ListingNotReady."""
    deadline = time.monotonic() + max(0, wait_minutes) * 60
    while True:
        df, statuses = _fetch_naver(CONFIG.markets, CONFIG.min_market_cap)
        if len(df) < _MIN_LISTING_ROWS:
            raise ValueError(f"네이버 종목 수 비정상: {len(df)}")
        reason, snap_date = _unsettled_reason(df, statuses, dt.datetime.now(_KST))
        if reason is None:
            df = df.drop(columns="traded_at")
            df.attrs["as_of"] = snap_date
            return df
        if time.monotonic() + _WAIT_RETRY_SEC > deadline:
            raise ListingNotReady(f"장 마감 데이터 미확정: {reason}")
        log.info("장 마감 데이터 대기 중: %s → %d초 후 재시도", reason, _WAIT_RETRY_SEC)
        time.sleep(_WAIT_RETRY_SEC)


def _fdr_listing() -> pd.DataFrame:
    raw = fdr.StockListing("KRX")
    df = raw.rename(
        columns={
            "Code": "code",
            "Name": "name",
            "Market": "market",
            "Close": "close",
            "ChagesRatio": "change_pct",  # FDR 철자(오타) 그대로
            "Amount": "amount",
            "Marcap": "marketcap",        # 시가총액(원)
        }
    )
    # 네이버와 같게: 코스닥 글로벌 세그먼트는 KOSDAQ 으로 취급
    df["market"] = df["market"].replace({"KOSDAQ GLOBAL": "KOSDAQ"})
    df = df[df["market"].isin(CONFIG.markets)].copy()
    # 장 시작 전에 올라온 파일은 종가/시총이 비어 있다.
    if pd.to_numeric(df["marketcap"], errors="coerce").notna().mean() < 0.5:
        raise ListingNotReady("장 마감 데이터 미확정: FDR 목록의 시가총액이 비어 있음")
    df["code"] = df["code"].astype(str).str.zfill(6)
    return df.set_index("code")


def _filter_listing(df: pd.DataFrame) -> pd.DataFrame:
    df = df[df["market"].isin(CONFIG.markets)]

    # 스팩 / 우선주 제외
    if CONFIG.exclude_spac:
        df = df[~df["name"].str.contains("스팩", na=False)]
    if CONFIG.exclude_preferred:
        df = df[df.index.str.endswith("0")]

    # 시가총액 필터
    if CONFIG.min_market_cap and "marketcap" in df.columns:
        mc = pd.to_numeric(df["marketcap"], errors="coerce")
        df = df[mc >= CONFIG.min_market_cap]

    keep = ["name", "market", "close", "change_pct", "amount", "marketcap"]
    return df[[c for c in keep if c in df.columns]].copy()


def get_listing() -> pd.DataFrame:
    """필터링된 전 종목 스냅샷.

    Returns DataFrame  index=code(str)
        columns = name, market, close, change_pct, amount, marketcap
        attrs["as_of"] = 스냅샷 거래일(date) — 알 수 없으면 없음
    """
    try:
        df = _naver_listing(CONFIG.listing_wait_minutes)
    except ListingNotReady:
        raise
    except Exception as exc:  # noqa: BLE001 — 네트워크/형식 변경 → 예비 소스
        log.warning("네이버 종목 목록 실패 (%s) → FDR StockListing 으로 대체", exc)
        df = _fdr_listing()
    as_of = df.attrs.get("as_of")
    out = _filter_listing(df)
    if as_of is not None:
        out.attrs["as_of"] = as_of
    return out


# ── 거래일 캘린더 ────────────────────────────────────────────
def _trading_days(n: int) -> pd.DatetimeIndex:
    """최근 n 거래일 (오름차순 DatetimeIndex).

    삼성전자 일봉의 거래일 인덱스를 KRX 영업일 캘린더로 사용한다.
    """
    today = dt.date.today()
    start = today - dt.timedelta(days=int(n * 1.9) + 30)
    df = fdr.DataReader(_REF_TICKER, start.strftime("%Y-%m-%d"))
    idx = pd.to_datetime(df.index)
    return idx[-n:]


# ── 캐시 ─────────────────────────────────────────────────────
def _load_cache() -> pd.DataFrame:
    if CACHE_FILE.exists():
        df = pd.read_parquet(CACHE_FILE)
        df.index = pd.to_datetime(df.index)
        return df.sort_index()
    return pd.DataFrame()


def _save_cache(df: pd.DataFrame) -> None:
    df.sort_index().to_parquet(CACHE_FILE)


def _fetch_one(code: str, start: str, retries: int = 3):
    """단일 종목 종가 시계열 (실패 시 재시도)."""
    for attempt in range(retries):
        try:
            px = fdr.DataReader(code, start)
            if px is not None and not px.empty and "Close" in px.columns:
                return code, px["Close"]
            return code, None
        except Exception:
            time.sleep(0.4 * (attempt + 1))  # throttle 대비 백오프
    return code, None


def _merge(cache: pd.DataFrame, filled: dict[str, pd.Series]) -> pd.DataFrame:
    if not filled:
        return cache
    new = pd.DataFrame(filled)
    new.index = pd.to_datetime(new.index)
    # 새로 받은 실데이터(수정주가)가 기존 값(스냅샷 보강치)보다 우선
    return new if cache.empty else new.combine_first(cache)


def _backfill_into_cache(
    cache: pd.DataFrame, codes: list[str], start: dt.date
) -> pd.DataFrame:
    """종목별 종가를 병렬 수집하고, 중간중간 캐시에 저장한다.

    중간 저장 덕분에 도중에 끊겨도 다음 실행에서 받은 만큼 이어받는다.
    """
    start_str = start.strftime("%Y-%m-%d")
    workers = max(1, _get_env_int("BACKFILL_WORKERS", 8))
    save_every = max(50, _get_env_int("BACKFILL_SAVE_EVERY", 300))

    buffer: dict[str, pd.Series] = {}
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(_fetch_one, c, start_str): c for c in codes}
        for fut in tqdm(as_completed(futures), total=len(futures),
                        desc="가격 이력 백필", unit="종목"):
            code, s = fut.result()
            if s is not None:
                buffer[code] = s
            done += 1
            if done % save_every == 0 and buffer:
                cache = _merge(cache, buffer)
                _save_cache(cache)
                buffer = {}

    if buffer:
        cache = _merge(cache, buffer)
        _save_cache(cache)
    return cache


# ── 종가 매트릭스 ────────────────────────────────────────────
def get_close_matrix(
    listing: pd.DataFrame, force_refresh: bool = False
) -> pd.DataFrame:
    """(거래일 × 종목) 종가 매트릭스. index=Timestamp, columns=code."""
    needed = _trading_days(CONFIG.lookback_trading_days)
    latest = needed[-1]
    start_date = needed[0].date()
    codes = list(listing.index)

    cache = pd.DataFrame() if force_refresh else _load_cache()

    # 1) 백필이 필요한 종목 판별
    if cache.empty:
        to_backfill = codes
    else:
        # 캐시에 아예 없는 날뿐 아니라 값이 거의 비어 있는 날도 결손으로 본다.
        # (신규상장 종목만 백필된 날은 그 종목 외 전부 NaN 인 '구멍' 행이 남아
        #  rolling MA 전체를 NaN 으로 만든다 → 전 종목 재수집으로 복구)
        row_fill = cache.reindex(needed).notna().mean(axis=1)
        missing_days = [d for d in needed if row_fill.loc[d] < 0.5]
        # 최신일 1개만 빠진 정상적인 일일 갱신이면 백필 불필요
        only_latest_missing = missing_days in ([], [latest])
        new_codes = [c for c in codes if c not in cache.columns]
        to_backfill = new_codes if only_latest_missing else codes

    # 2) 백필 수행 (병렬 + 중간 저장)
    if to_backfill:
        cache = _backfill_into_cache(cache, to_backfill, start_date)

    # 3) 당일 종가를 스냅샷에서 빠르게 보강 (백필이 못 채운 최신일).
    #    신규상장 백필 직후엔 최신일 행이 그 종목만 채워진 채 존재할 수 있으므로
    #    행 유무가 아니라 셀 단위로 NaN 만 스냅샷 종가로 메운다.
    #    스냅샷 거래일이 최신 거래일과 다르면(예: 휴장일 실행) 보강하지 않는다.
    snap_date = listing.attrs.get("as_of")
    snap_close = pd.to_numeric(listing["close"], errors="coerce").astype("float64")
    if snap_date is not None and pd.Timestamp(snap_date) != latest:
        log.info("스냅샷 거래일(%s) ≠ 최신 거래일(%s) → 당일 종가 보강 생략",
                 snap_date, latest.date())
    elif latest not in cache.index:
        cache.loc[latest] = snap_close
    else:
        cache.loc[latest] = cache.loc[latest].fillna(snap_close)

    cache = cache.sort_index()
    _save_cache(cache)

    # 4) 필요한 구간만 반환
    matrix = cache.reindex(needed)
    matrix = matrix.dropna(axis=1, how="all")
    return matrix
