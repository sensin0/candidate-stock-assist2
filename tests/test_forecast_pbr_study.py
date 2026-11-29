import unittest

import pandas as pd

from scripts.forecast_pbr_study import disclosed_ttm_eps, forecast_events, monthly_pbr_band, simulate_band, summarize_band


class ForecastPbrStudyTests(unittest.TestCase):
    def test_trailing_eps_uses_cumulative_profit_without_looking_ahead(self):
        base = dict(ShOutFY=100, TrShFY=10)
        records = [
            dict(base, DiscDate="2024-11-01", CurFYEn="2025-03-31", CurPerType="2Q", NP=90),
            dict(base, DiscDate="2025-05-01", CurFYEn="2025-03-31", CurPerType="FY", NP=180),
            dict(base, DiscDate="2025-11-01", CurFYEn="2026-03-31", CurPerType="2Q", NP=-180),
            dict(base, DiscDate="2026-05-01", CurFYEn="2026-03-31", CurPerType="FY", NP=270),
        ]
        eps = disclosed_ttm_eps(records, lambda x: x)
        self.assertTrue(pd.isna(eps.loc["2024-11-01"]))
        self.assertEqual(eps.loc["2025-05-01"], 2)
        self.assertEqual(eps.loc["2025-11-01"], -1)
        self.assertEqual(eps.loc["2026-05-01"], 3)

    def test_sales_turnaround_and_same_fiscal_revision_are_separate(self):
        records = [
            dict(DiscDate="2024-05-01", CurPerType="FY", CurFYEn="2024-03-31", Sales=100),
            dict(DiscDate="2025-05-01", CurPerType="FY", CurFYEn="2025-03-31", Sales=90, NxFSales=110,
                 NxtFYSt="2025-04-01", NxtFYEn="2026-03-31", NxFOP=10),
            dict(DiscDate="2025-08-01", CurFYSt="2025-04-01", CurFYEn="2026-03-31", FOP=15),
            dict(DiscDate="2025-11-01", CurFYSt="2025-04-01", CurFYEn="2026-03-31", FOP=15),
        ]
        annual, revisions = forecast_events(records, lambda x: x)
        self.assertTrue(annual[0][2])
        self.assertEqual(revisions, [("2025-08-01", "up")])

    def test_band_ignores_incomplete_month_and_uses_disclosed_bps(self):
        dates = pd.date_range("2021-01-01", "2024-01-10", freq="B")
        prices = pd.DataFrame(dict(raw_close=100.0, factor=1.0), index=dates)
        prices.loc["2024-01":, "raw_close"] = 300
        bps = pd.Series([100.0, 120.0, 5.0], index=pd.to_datetime(["2021-01-01", "2024-01-03", "2024-02-01"]))
        self.assertEqual(monthly_pbr_band(prices, bps, pd.Timestamp("2024-01-10")), (120, 120))

    def test_upper_signal_uses_next_close_and_no_entry_remains_cash(self):
        dates = pd.bdate_range("2025-01-01", periods=30)
        prices = pd.DataFrame(dict(raw_close=100., close=100., factor=1., volume=100.), index=dates)
        prices.loc[dates[4], ["close", "raw_close"]] = 152
        prices.loc[dates[5], ["close", "raw_close"]] = 144
        touch = simulate_band(prices, dates, dates[0], (105, 150), horizon=25)
        self.assertEqual(touch["status"], "upper")
        self.assertAlmostEqual(touch["return_pct"], 44)
        missed = simulate_band(prices, dates, dates[0], (90, 150), horizon=25)
        self.assertEqual(summarize_band([touch, missed])["upper_hit_pct_of_all"], 50)
        self.assertEqual(summarize_band([touch, missed])["mean_return_including_cash"], 22)
        prices.loc[dates[5], "volume"] = 0
        self.assertIsNone(simulate_band(prices, dates, dates[0], (105, 150), horizon=25)["return_pct"])
