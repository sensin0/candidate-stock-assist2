"""Point-in-time earnings forecasts and monthly PBR entry/exit research."""

from statistics import mean, median

import pandas as pd


def forecast_events(records, number):
    guidance = {}
    annual_sales = {}
    annual_events = {}
    revisions = {}
    for row in sorted(records, key=lambda r: (r.get("DiscDate") or "", r.get("DiscTime") or "", r.get("DiscNo") or "")):
        date = row.get("DiscDate")
        if not date:
            continue
        for start, end, field in (("CurFYSt", "CurFYEn", "FOP"), ("NxtFYSt", "NxtFYEn", "NxFOP")):
            fiscal = (row.get(start), row.get(end))
            value = number(row.get(field))
            if not all(fiscal) or value is None:
                continue
            previous = guidance.get(fiscal)
            if previous is not None and previous != value:
                revisions[(date, fiscal)] = "up" if value > previous else "down"
            guidance[fiscal] = value
        if row.get("CurPerType") != "FY" or not row.get("CurFYEn"):
            continue
        end = pd.Timestamp(row["CurFYEn"])
        actual = number(row.get("Sales"))
        if actual is None or actual <= 0:
            continue
        previous_end = end - pd.DateOffset(years=1)
        prior = annual_sales.get(previous_end)
        if prior is None and end.is_month_end:
            prior = annual_sales.get(previous_end + pd.offsets.MonthEnd(0))
        annual_sales[end] = actual
        forecast = number(row.get("NxFSales"))
        if forecast is not None and end not in annual_events:
            growth = forecast / actual - 1
            annual_events[end] = (date, growth, prior is not None and actual <= prior and growth > 0)
    daily = {}
    for (date, _), direction in revisions.items():
        daily.setdefault(date, set()).add(direction)
    return list(annual_events.values()), [(date, next(iter(values))) for date, values in sorted(daily.items())
                                          if len(values) == 1]


def disclosed_ttm_eps(records, number):
    """Approximate trailing EPS with cumulative profit and disclosed period-end shares."""
    periods = {}
    values = {}
    order = {"1Q": 1, "2Q": 2, "3Q": 3, "FY": 4}
    for row in sorted(records, key=lambda r: (r.get("DiscDate") or "", r.get("DiscTime") or "", r.get("DiscNo") or "")):
        day, end, kind = row.get("DiscDate"), row.get("CurFYEn"), row.get("CurPerType")
        profit = number(row.get("NP"))
        if not day or not end or kind not in order or profit is None:
            continue
        issued, treasury = number(row.get("ShOutFY")), number(row.get("TrShFY"))
        shares = issued - treasury if issued is not None and treasury is not None and issued > treasury >= 0 else None
        periods[(pd.Timestamp(end), kind)] = (profit, shares)
        fiscal, period = max(periods, key=lambda key: (key[0], order[key[1]]))
        ytd, shares = periods[(fiscal, period)]
        ttm = ytd if period == "FY" else None
        if period != "FY":
            previous = fiscal - pd.DateOffset(years=1)
            if fiscal.is_month_end:
                previous += pd.offsets.MonthEnd(0)
            prior_year = periods.get((previous, "FY"))
            prior_ytd = periods.get((previous, period))
            if prior_year is not None and prior_ytd is not None:
                ttm = prior_year[0] + ytd - prior_ytd[0]
        values[pd.Timestamp(day)] = ttm / shares if shares is not None and ttm is not None else float("nan")
    return pd.Series(values, dtype=float).sort_index()


def monthly_valuation_band(prices, fundamental, date):
    start_month = date.to_period("M")
    history = prices.loc[prices.index < start_month.start_time]
    history = history.loc[history.index >= (start_month - 36).start_time]
    if fundamental.empty or history.empty or not history["factor"].eq(1).all():
        return None
    month_end = history.groupby(history.index.to_period("M")).tail(1)["raw_close"]
    available = fundamental.loc[fundamental.index <= date]
    if available.empty or not available.iloc[-1] > 0 or (date - available.index[-1]).days > 400:
        return None
    anchors = fundamental.loc[fundamental.index < date]
    known = anchors.reindex(month_end.index, method="ffill")
    ratios = (month_end.where(month_end > 0) / known.where(known > 0)).dropna()
    if len(ratios) < 24:
        return None
    return tuple(float(ratios.quantile(q) * available.iloc[-1]) for q in (0.10, 0.90))


def monthly_pbr_band(prices, bps, date):
    return monthly_valuation_band(prices, bps, date)


def simulate_band(prices, sessions, date, band, reclaim=False, horizon=252, next_disclosure=None):
    low, high = band
    if not 0 < low < high:
        return None
    after = sessions[sessions > date]
    # A common observation deadline from disclosure avoids giving late entries extra time.
    if len(after) <= horizon:
        return None
    touched = False
    entry = None
    for i, day in enumerate(after[:20]):
        if (next_disclosure is not None and day >= next_disclosure) or day not in prices.index:
            break
        bar = prices.loc[day]
        raw = bar["raw_close"]
        if not bar["factor"] == 1 or not raw > 0:
            break
        trigger = (touched and low < raw <= low * 1.05) if reclaim else raw <= low
        touched = touched or raw <= low
        if trigger:
            buy_day = after[i + 1]
            if (buy_day in prices.index and (next_disclosure is None or buy_day < next_disclosure)
                and prices.at[buy_day, "factor"] == 1 and prices.at[buy_day, "volume"] > 0
                and 0 < prices.at[buy_day, "raw_close"] <= low * 1.05):
                entry = i + 1
                break
    if entry is None:
        return {"status": "cash", "return_pct": 0.0}
    buy_day = after[entry]
    buy = prices.at[buy_day, "close"]
    target = high * buy / prices.at[buy_day, "raw_close"]
    for i in range(entry + 1, horizon):
        close = prices["close"].get(after[i])
        if close is None:
            continue
        status = "stop" if close <= buy * 0.75 else "upper" if close >= target else None
        if status:
            execution = prices["close"].get(after[i + 1]) if prices["volume"].get(after[i + 1], 0) > 0 else None
            return {"status": status, "return_pct": None if execution is None else (execution / buy - 1) * 100,
                    "sessions_to_trigger": i - entry}
    final = prices["close"].get(after[horizon - 1])
    return {"status": "timeout" if final is not None else "unresolved",
            "return_pct": None if final is None else (final / buy - 1) * 100}


def summarize_band(rows):
    valid = [r for r in rows if r is not None]
    entered = [r for r in valid if r["status"] != "cash"]
    upper = [r for r in entered if r["status"] == "upper"]
    returns = [r["return_pct"] for r in valid if r["return_pct"] is not None]
    return {
        "matured": len(valid), "entries": len(entered), "upper_hits": len(upper),
        "stop_first": sum(r["status"] == "stop" for r in entered),
        "upper_hit_pct_of_entries": round(100 * len(upper) / len(entered), 1) if entered else None,
        "upper_hit_pct_of_all": round(100 * len(upper) / len(valid), 1) if valid else None,
        "median_sessions_to_upper": median([r["sessions_to_trigger"] for r in upper]) if upper else None,
        "known_execution_returns": len(returns),
        "mean_return_including_cash": round(mean(returns), 2) if returns else None,
    }
