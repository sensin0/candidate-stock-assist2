import unittest

import pandas as pd

from scripts.earnings_opportunity import confirmation_day


class EarningsOpportunityTests(unittest.TestCase):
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
