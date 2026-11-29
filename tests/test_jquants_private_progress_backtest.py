import unittest

from scripts.jquants_private_progress_backtest import build_progress_events, current_signal_counts, latest_operating_guidance_cut, latest_operating_guidance_revision, pace_bucket, summarize


class JQuantsProgressBacktestTests(unittest.TestCase):
    def test_repeated_forecast_does_not_clear_latest_guidance_cut(self):
        records = [
            dict(DiscDate="2026-05-08", NxtFYEn="2027-03-31", NxFOP=900),
            dict(DiscDate="2026-11-06", CurFYEn="2027-03-31", FOP=700),
            dict(DiscDate="2026-12-01", CurFYEn="2027-03-31", FOP=700),
        ]
        self.assertTrue(latest_operating_guidance_cut(records))
        self.assertFalse(latest_operating_guidance_cut(records + [
            dict(DiscDate="2027-02-01", CurFYEn="2027-03-31", FOP=750),
        ]))

    def test_revision_does_not_compare_different_fiscal_years_or_refresh_on_repeat(self):
        records = [
            dict(DiscDate="2026-05-08", NxtFYEn="2027-03-31", NxFOP=900),
            dict(DiscDate="2026-11-06", CurFYEn="2027-03-31", FOP=1000),
            dict(DiscDate="2027-02-01", CurFYEn="2027-03-31", FOP=1000),
        ]
        self.assertEqual(latest_operating_guidance_revision(records), ("up", "2026-11-06"))
        self.assertEqual(latest_operating_guidance_revision(records + [
            dict(DiscDate="2027-05-01", NxtFYEn="2028-03-31", NxFOP=1200),
        ]), ("unchanged", None))

    def test_annual_next_forecast_is_carried_into_following_quarter(self):
        rows = [
            {
                "DiscDate": "2022-05-10", "DiscTime": "15:00", "DiscNo": "1", "Code": "12340",
                "CurPerType": "FY", "CurFYSt": "2021-04-01", "CurFYEn": "2022-03-31",
                "NxtFYSt": "2022-04-01", "NxtFYEn": "2023-03-31", "NxFOP": "1000", "OP": "800",
            },
            {
                "DiscDate": "2022-08-10", "DiscTime": "15:00", "DiscNo": "2", "Code": "12340",
                "CurPerType": "1Q", "CurFYSt": "2022-04-01", "CurFYEn": "2023-03-31",
                "FOP": "", "OP": "400",
            },
        ]
        events = build_progress_events(rows)
        self.assertEqual(len(events), 1)
        self.assertAlmostEqual(events[0]["progress"], 0.4)
        self.assertAlmostEqual(events[0]["raw_pace"], 1.6)

    def test_only_prior_same_quarter_history_sets_seasonal_pace(self):
        rows = []
        for year, op in ((2021, 200), (2022, 250), (2023, 450)):
            rows.append({
                "DiscDate": f"{year}-08-10", "DiscTime": "15:00", "DiscNo": str(year), "Code": "12340",
                "CurPerType": "1Q", "CurFYSt": f"{year}-04-01", "CurFYEn": f"{year + 1}-03-31",
                "FOP": "1000", "OP": str(op),
            })
        events = build_progress_events(rows)
        self.assertIsNone(events[1]["seasonal_pace"])
        self.assertAlmostEqual(events[2]["seasonal_pace"], 2.0)
        self.assertEqual(pace_bucket(events[2]), "過去同四半期比150%以上")

    def test_forecast_revision_uses_only_forecast_known_before_disclosure(self):
        rows = [
            {
                "DiscDate": "2022-05-10", "DiscTime": "15:00", "DiscNo": "1", "Code": "12340",
                "CurPerType": "FY", "CurFYSt": "2021-04-01", "CurFYEn": "2022-03-31",
                "NxtFYSt": "2022-04-01", "NxtFYEn": "2023-03-31", "NxFOP": "1000", "OP": "800",
            },
            {
                "DiscDate": "2022-08-10", "DiscTime": "15:00", "DiscNo": "2", "Code": "12340",
                "CurPerType": "1Q", "CurFYSt": "2022-04-01", "CurFYEn": "2023-03-31",
                "FOP": "1200", "OP": "400",
            },
        ]
        event = build_progress_events(rows)[0]
        self.assertAlmostEqual(event["forecast_revision_pct"], 0.2)
        self.assertAlmostEqual(event["forecast_growth"], 0.5)

    def test_v_recovery_uses_two_disclosed_annual_results_and_current_forecast(self):
        rows = [
            {
                "DiscDate": "2021-05-10", "DiscTime": "15:00", "DiscNo": "1", "Code": "12340",
                "CurPerType": "FY", "CurFYSt": "2020-04-01", "CurFYEn": "2021-03-31", "OP": "1200",
            },
            {
                "DiscDate": "2022-05-10", "DiscTime": "15:00", "DiscNo": "2", "Code": "12340",
                "CurPerType": "FY", "CurFYSt": "2021-04-01", "CurFYEn": "2022-03-31",
                "NxtFYSt": "2022-04-01", "NxtFYEn": "2023-03-31", "NxFOP": "1100", "OP": "800",
            },
            {
                "DiscDate": "2022-08-10", "DiscTime": "15:00", "DiscNo": "3", "Code": "12340",
                "CurPerType": "1Q", "CurFYSt": "2022-04-01", "CurFYEn": "2023-03-31", "OP": "400",
            },
        ]
        event = build_progress_events(rows)[0]
        self.assertTrue(event["forecast_v_recovery"])

    def test_summary_reports_double_rate_from_completed_windows(self):
        rows = []
        for value in (120.0, 80.0, -10.0, None):
            row = {"code": "1234", "max_6m": value, "max_12m": value}
            for months in (1, 3, 6, 12):
                row[f"return_{months}m"] = 1.0
                row[f"alpha_{months}m"] = 0.5
            rows.append(row)
        result = summarize(rows)
        self.assertEqual(result["n_max_12m"], 3)
        self.assertEqual(result["double_rate_12m"], 33.3)

    def test_current_counts_use_only_latest_recent_event_per_company(self):
        events = [
            {"code": "1234", "disclosure_date": "2026-05-01", "seasonal_pace": 2.0, "forecast_revision_pct": 0.2, "quarter": 1},
            {"code": "1234", "disclosure_date": "2026-11-01", "seasonal_pace": 1.6, "forecast_revision_pct": 0.1, "quarter": 2},
            {"code": "5678", "disclosure_date": "2025-12-01", "seasonal_pace": 2.0, "forecast_revision_pct": 0.2, "quarter": 1},
        ]
        result = current_signal_counts(events, "2026-11-16")
        self.assertEqual(result["recent_latest_quarterly_companies"], 1)
        counts = {row["condition"]: row["companies"] for row in result["counts"]}
        self.assertEqual(counts["進捗150%以上＋上方修正＋1Q/2Q"], 1)


if __name__ == "__main__":
    unittest.main()
