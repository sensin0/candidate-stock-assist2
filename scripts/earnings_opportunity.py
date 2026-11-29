"""Experimental earnings and price confirmation shared by live and historical checks."""

import pandas as pd


def earnings_eligible(event):
    return (
        event.get("quarter") in (1, 2, 3)
        and (event.get("opportunity_sales_growth") or 0) >= 0.10
        and (event.get("opportunity_operating_growth") or 0) > 0
        and (event.get("opportunity_net_income") or 0) > 0
        and (event.get("forecast_revision_pct") or 0) >= 0.10
        and (event.get("seasonal_pace") or 0) >= 1.20
    )


def confirmation_day(event, prices, market_sessions):
    """Use five full market sessions after disclosure and reject missing stock bars."""
    if not earnings_eligible(event):
        return None
    disclosure = pd.Timestamp(event["disclosure_date"])
    before = market_sessions[market_sessions < disclosure]
    after = market_sessions[market_sessions > disclosure][:5]
    if len(before) < 252 or len(after) != 5:
        return None
    window = prices["close"].reindex(before[-252:].append(after))
    if window.isna().any() or (window <= 0).any():
        return None
    history = window.iloc[:-5]
    pre_close = history.iloc[-1]
    first_close = window.iloc[-5]
    latest_close = window.iloc[-1]
    if (history / history.cummin()).max() >= 2 or latest_close / pre_close > 1.15:
        return None
    if latest_close < max(pre_close, first_close):
        return None
    return after[-1]
