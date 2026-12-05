import datetime as dt
import unittest
from unittest import mock

import pandas as pd

from ema_monitor import data

KST = dt.timezone(dt.timedelta(hours=9))


def _stock(code, cap_eok, name="종목", end="stock", traded="2026-12-04T20:20:23+09:00"):
    return {
        "itemCode": code, "stockName": name, "stockEndType": end,
        "closePrice": "1,000", "fluctuationsRatio": "-1.50",
        "accumulatedTradingValue": "2,500", "marketValue": f"{cap_eok:,}",
        "localTradedAt": traded,
    }


def _page(stocks, status="CLOSE"):
    resp = mock.Mock()
    resp.json.return_value = {"marketStatus": status, "stocks": stocks}
    resp.raise_for_status.return_value = None
    return resp


class NaverParsingTests(unittest.TestCase):
    def test_units_and_etf_excluded(self):
        rows = data._naver_rows([_stock("5930", 11_160_546), _stock("069500", 50_000, end="etf")], "KOSPI")
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["code"], "005930")
        self.assertEqual(r["close"], 1000.0)
        self.assertEqual(r["change_pct"], -1.5)
        self.assertEqual(r["amount"], 2_500_000_000)          # 백만원 → 원
        self.assertEqual(r["marketcap"], 11_160_546 * 1e8)    # 억원 → 원

    def test_missing_price_is_nan(self):
        s = _stock("000001", 2000)
        s["closePrice"] = "-"
        self.assertTrue(pd.isna(data._naver_rows([s], "KOSPI")[0]["close"]))

    def test_paging_stops_below_min_cap(self):
        page1 = [_stock(f"{i:06d}", 5000 - i) for i in range(100)]
        page2 = [_stock(f"{100 + i:06d}", 900) for i in range(100)]
        with mock.patch.object(data.requests, "get", side_effect=[_page(page1), _page(page2)]) as get:
            df, statuses = data._fetch_naver(["KOSPI"], 100_000_000_000)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(len(df), 200)
        self.assertEqual(statuses, {"CLOSE"})


class SettleTests(unittest.TestCase):
    def setUp(self):
        self.df = pd.DataFrame({"close": [1.0, 2.0],
                                "traded_at": ["2026-12-04T15:30:00+09:00", "2026-12-04T20:20:00+09:00"]})

    def test_same_day_before_settle_time(self):
        reason, day = data._unsettled_reason(self.df, {"CLOSE"}, dt.datetime(2026, 12, 4, 15, 40, tzinfo=KST))
        self.assertIn("확정 전", reason)
        self.assertEqual(day, dt.date(2026, 12, 4))

    def test_same_day_after_settle_time(self):
        reason, day = data._unsettled_reason(self.df, {"CLOSE"}, dt.datetime(2026, 12, 4, 20, 40, tzinfo=KST))
        self.assertIsNone(reason)
        self.assertEqual(day, dt.date(2026, 12, 4))

    def test_holiday_uses_previous_close(self):
        reason, day = data._unsettled_reason(self.df, {"CLOSE"}, dt.datetime(2026, 12, 5, 10, 0, tzinfo=KST))
        self.assertIsNone(reason)
        self.assertEqual(day, dt.date(2026, 12, 4))

    def test_market_open(self):
        reason, _ = data._unsettled_reason(self.df, {"OPEN"}, dt.datetime(2026, 12, 5, 10, 0, tzinfo=KST))
        self.assertIn("시장 상태", reason)


class GetListingTests(unittest.TestCase):
    def test_not_ready_does_not_fall_back(self):
        with mock.patch.object(data, "_naver_listing", side_effect=data.ListingNotReady("x")), \
             mock.patch.object(data, "_fdr_listing") as fdr_listing:
            with self.assertRaises(data.ListingNotReady):
                data.get_listing()
        fdr_listing.assert_not_called()

    def test_network_error_falls_back_to_fdr(self):
        fallback = pd.DataFrame(
            {"name": ["삼성전자", "삼성전자우", "테스트스팩"], "market": ["KOSPI"] * 3,
             "close": [1.0] * 3, "change_pct": [0.0] * 3, "amount": [0.0] * 3,
             "marketcap": [1e15, 1e14, 1e12]},
            index=pd.Index(["005930", "005935", "123450"], name="code"))
        with mock.patch.object(data, "_naver_listing", side_effect=ConnectionError("down")), \
             mock.patch.object(data, "_fdr_listing", return_value=fallback):
            out = data.get_listing()
        self.assertEqual(list(out.index), ["005930"])
        self.assertNotIn("as_of", out.attrs)

    def test_fdr_premarket_file_is_not_ready(self):
        raw = pd.DataFrame({"Code": ["005930"], "Name": ["삼성전자"], "Market": ["KOSPI"],
                            "Close": ["-"], "ChagesRatio": [None], "Amount": [None], "Marcap": [None]})
        with mock.patch.object(data.fdr, "StockListing", return_value=raw):
            with self.assertRaises(data.ListingNotReady):
                data._fdr_listing()


if __name__ == "__main__":
    unittest.main()
