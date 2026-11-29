import unittest

import pandas as pd

from scripts.earnings_opportunity import confirmation_day, pbr_reclaim_day
from scripts.backtest_current_ranking_timing import entry_timing_outcomes, summarize_entry_timing


class EarningsOpportunityTests(unittest.TestCase):
    def test_pbr_floor_requires_recovery_and_cancels_at_new_disclosure(self):
        self.prices["raw_close"] = 100.0
        self.prices["factor"] = 1.0
        self.prices.loc[self.sessions[253], "raw_close"] = 98.0
        self.prices.loc[self.sessions[254], "raw_close"] = 102.0
        bps = pd.Series([100.0, 200.0], index=self.sessions[[0, 256]])
        self.assertEqual(pbr_reclaim_day(self.event, self.prices, bps, None, self.sessions),
                         (True, self.sessions[254]))
        self.assertEqual(pbr_reclaim_day(self.event, self.prices, bps, self.sessions[254], self.sessions),
                         (True, None))

    def test_no_entry_is_cash_and_buy_day_low_is_not_counted(self):
        sessions = pd.bdate_range("2025-01-01", periods=64)
        prices = pd.DataFrame({"close": 100.0, "low": 99.0}, index=sessions)
        prices.loc[sessions[1], "low"] = 80
        outcome = entry_timing_outcomes(prices, sessions, sessions[0], None, None)
        result = summarize_entry_timing([outcome])["later"]
        self.assertEqual(result["pbr_reclaim"]["entry_rate_pct"], 0)
        self.assertEqual(result["pbr_reclaim"]["mean_63_session_return_including_cash"], 0)
        self.assertEqual(result["earnings_only"]["first_5_session_loss_5pct_rate"], 0)

    def setUp(self):
        self.sessions = pd.bdate_range("2024-01-01", periods=260)
        self.prices = pd.DataFrame({"close": 100.0}, index=self.sessions)
        self.event = dict(disclosure_date=self.sessions[252], quarter=2,
                          opportunity_sales_growth=0.12, opportunity_operating_growth=10,
                          opportunity_net_income=5, forecast_revision_pct=0.15, seasonal_pace=1.3)

    def test_confirmation_uses_fifth_session_and_not_future_prices(self):
        self.prices.loc[self.sessions[258]:, "close"] = 200
        self.assertEqual(confirmation_day(self.event, self.prices, self.sessions), self.sessions[257])
        self.assertIsNone(confirmation_day(self.event, self.prices, self.sessions[:257]))

    def test_rejects_missing_data_weak_earnings_and_chasing(self):
        self.assertIsNone(confirmation_day(dict(self.event, opportunity_sales_growth=None),
                                           self.prices, self.sessions))
        self.assertIsNone(confirmation_day(self.event, self.prices.drop(self.sessions[254]), self.sessions))
        for close in (95, 116):
            self.prices.loc[self.sessions[257], "close"] = close
            self.assertIsNone(confirmation_day(self.event, self.prices, self.sessions))
