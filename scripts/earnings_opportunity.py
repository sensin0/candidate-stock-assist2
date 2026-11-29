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


def disclosed_bps(records):
    values = {}
    for row in sorted(records, key=lambda r: (r.get("DiscDate", ""), r.get("DiscTime", ""), r.get("DiscNo", ""))):
        if row.get("DiscDate") and row.get("BPS") not in (None, ""):
            values[pd.Timestamp(row["DiscDate"])] = pd.to_numeric(row["BPS"], errors="coerce")
    return pd.Series(values, dtype=float).sort_index()


def pbr_reclaim_day(event, prices, bps, later_disclosures, market_sessions):
    """Freeze the past PBR band before the announcement; stop at a new disclosure."""
    day = pd.Timestamp(event["disclosure_date"])
    trail = prices.loc[prices.index < day].tail(252)
    if len(trail) < 252 or bps.empty or not {"raw_close", "factor"} <= set(prices):
        return False, None
    anchors = bps.loc[bps.index < day]
    if not (anchors > 0).any() or not trail["factor"].eq(1).all():
        return False, None
    known = anchors.reindex(anchors.index.union(trail.index)).ffill().reindex(trail.index)
    ratios = (trail["raw_close"] / known.where(known > 0)).dropna()
    available = bps.loc[bps.index <= day]
    if len(ratios) < 126 or available.empty or not available.iloc[-1] > 0:
        return False, None
    floor = ratios.quantile(0.20) * available.iloc[-1]
    touched = False
    following = market_sessions[market_sessions > day][:20]
    for date, bar in prices.reindex(following).iterrows():
        if (later_disclosures is not None and date >= later_disclosures) or bar["factor"] != 1:
            break
        close = bar["raw_close"]
        if pd.isna(close) or close <= 0:
            break
        if close <= floor:
            touched = True
        elif touched and close <= floor * 1.05:
            return True, date
    return True, None
