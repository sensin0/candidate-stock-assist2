import argparse
import json
import math
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf

try:
    from ranking_policy import first_known, revenue_growth_score
except ModuleNotFoundError:
    from scripts.ranking_policy import first_known, revenue_growth_score

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TICKERS = ROOT / "japan_tickers.csv"
DEFAULT_OUTPUT = ROOT / "weekly_ranking_report.json"
DEFAULT_STATE = ROOT / ".github" / "ranking-state.json"
DEFAULT_HISTORY = ROOT / "data" / "ranking_signal_history.json"
DEFAULT_REPORT_URL = "https://sensin0.github.io/candidate-stock-assist2/"
SAFETY_VERSION = 16
CURRENT_TARGET_SECTORS = {
    "鉄鋼",
    "非鉄金属",
    "鉱業",
    "石油・石炭製品",
    "ガラス・土石製品",
    "ゴム製品",
    "化学",
    "パルプ・紙",
    "繊維製品",
    "海運業",
    "輸送用機器",
}


def danger_blocks(sector, psr, price_location, revenue_growth, net_risk):
    blocks = []
    notes = []
    if sector == "サービス業":
        blocks.append("サービス業除外")
        notes.append("サービス業は反転狙い対象外")
    if psr is not None:
        if psr >= 10:
            blocks.append("PSR高すぎ")
            notes.append("PSR10倍超は下落実例あり")
        elif psr >= 5:
            blocks.append("PSR高め")
            notes.append("PSR5倍超は買い見送り")
    if price_location is not None and price_location > 0.5:
        blocks.append("中高値圏")
        notes.append("株価位置50%超は掴み回避")
    if revenue_growth is not None and revenue_growth <= -10:
        blocks.append("売上急減")
        notes.append("売上成長率-10%以下")
    if revenue_growth is not None and revenue_growth >= 30:
        blocks.append("売上30%超過熱")
        notes.append("売上30%超は一過性・過熱確認")
    if net_risk == "profit_to_loss":
        blocks.append("黒字から赤字転落")
        notes.append("純利益悪化")
    elif net_risk == "deeper_loss":
        blocks.append("純損失拡大")
        notes.append("純損失拡大")
    return blocks, notes


def buy_priority_bonus(revenue_growth, price_location, psr, loss_improving, net_risk):
    if revenue_growth is None or not (15 <= revenue_growth < 20):
        return 0, None
    if price_location is not None and price_location > 0.5:
        return 0, None
    if psr is not None and psr >= 5:
        return 0, None
    if loss_improving is not True:
        return 0, None
    if net_risk in {"profit_to_loss", "deeper_loss"}:
        return 0, None
    return 35, "買い優先条件: 売上15%台+赤字縮小+危険条件なし"


def decision_scores(sector, psr, price_location, revenue_growth, loss_improving, net_risk, two_year_loss):
    danger, danger_notes = danger_blocks(sector, psr, price_location, revenue_growth, net_risk)
    safety = 50
    two_bagger = 0
    labels = []

    if price_location is not None:
        if price_location < 0.15:
            safety += 20
            two_bagger += 25
            labels.append("底値圏")
        elif price_location < 0.3:
            safety += 12
            two_bagger += 15
            labels.append("低位置")
        elif price_location > 0.5:
            safety -= 35
            two_bagger -= 35

    if psr is not None:
        if psr < 0.5:
            safety += 18
            two_bagger += 12
            labels.append("PSR低位")
        elif psr < 1:
            safety += 10
            two_bagger += 8
        elif psr >= 5:
            safety -= 40
            two_bagger -= 40

    if revenue_growth is not None:
        if 20 <= revenue_growth < 30:
            safety -= 25
            two_bagger += 45
            labels.append("売上20%台")
        elif 15 <= revenue_growth < 20:
            safety += 25
            two_bagger += 40
            labels.append("売上15%台")
        elif 10 <= revenue_growth < 15:
            safety += 0
            two_bagger += 12
        elif 0 <= revenue_growth < 10:
            safety += 10
        elif revenue_growth >= 30:
            safety -= 35
            two_bagger -= 25
        elif revenue_growth < 0:
            safety -= 15

    if loss_improving is True:
        safety += 18
        two_bagger += 20
        labels.append("赤字縮小")
    elif loss_improving is False:
        safety -= 35
        two_bagger -= 35

    if net_risk in {"profit_to_loss", "deeper_loss"}:
        safety -= 45
        two_bagger -= 35
    elif net_risk == "profit_decline":
        safety -= 20
        two_bagger -= 15

    if two_year_loss:
        two_bagger += 15

    if danger:
        safety -= 50
        two_bagger -= 50

    safety = max(0, min(100, safety))
    two_bagger = max(0, min(100, two_bagger))
    if danger:
        tier = "避ける"
    elif revenue_growth is not None and revenue_growth >= 20 and two_bagger >= 60:
        tier = "長期監視"
    elif (
        two_year_loss
        and revenue_growth is not None
        and 15 <= revenue_growth < 20
        and safety >= 75
        and two_bagger >= 65
    ):
        tier = "買い優先"
    elif safety >= 70 and two_bagger >= 40:
        tier = "監視上位"
    elif safety >= 60:
        tier = "安全監視"
    else:
        tier = "見送り"

    composite = safety * 0.7 + two_bagger * 0.3
    return {
        "Safety Score": round(safety, 1),
        "Two Bagger Score": round(two_bagger, 1),
        "Composite Score": round(composite, 1),
        "Decision Tier": tier,
        "Decision Labels": labels,
        "Danger Notes": danger_notes,
    }


def historical_growth_pattern(latest_net, previous_net, annual_revenue_growth, price_location):
    if any(value is None for value in (latest_net, previous_net, annual_revenue_growth, price_location)):
        return None, 0
    if latest_net > 0 and previous_net > 0:
        if 10 <= annual_revenue_growth < 15 and 0.3 <= price_location < 0.5:
            return "検証A: 黒字継続+年商10-14.9%+株価位置30-49.9%", 100
        if 15 <= annual_revenue_growth < 20:
            return "検証B: 黒字継続+年商15-19.9%", 60
    if previous_net < 0 <= latest_net and price_location >= 0.5:
        return "検証C: 黒字転換+株価位置50%以上", 45
    return None, 0


def forecast_risk(item):
    if item.get("Operating Guidance Cut"):
        return ["営業利益予想を下方修正"], ["同じ事業年度の前回会社予想を下回るため買い保留"]
    status = item.get("Forecast Status")
    forecast_operating = clean_number(first_known(item.get("Next Fiscal Operating Income"), item.get("Forecast Operating Income")))
    previous_operating = clean_number(first_known(item.get("Current Fiscal Operating Income"), item.get("Previous Annual Operating Income")))
    if status == "unavailable":
        return ["会社予想未確認"], ["営業利益予想を取得できないため買い保留"]
    if status != "ok" or forecast_operating is None or previous_operating is None:
        return [], []
    if previous_operating >= 0 and forecast_operating < 0:
        return ["来期営業利益予想が赤字転落"], ["今期黒字から来期赤字へ悪化"]
    if previous_operating < 0 and forecast_operating < previous_operating:
        return ["来期営業赤字予想拡大"], ["今期より来期の営業赤字が拡大"]
    if forecast_operating < previous_operating:
        return ["来期営業減益予想"], ["今期より来期の営業利益予想が減少"]
    if forecast_operating > previous_operating:
        return [], ["今期から来期へ営業損益改善"]
    return [], []


def annual_operating_in_forecast_unit(value, current_operating=None):
    """Convert yfinance annual yen values to the forecast table's JPY millions."""
    number = clean_number(value)
    reference = clean_number(current_operating)
    if number is None:
        return None
    if abs(number) >= 1_000_000 and (reference is None or abs(number) > max(abs(reference), 1) * 1_000):
        return number / 1_000_000
    return number


def operating_profit_outlook(item):
    current = clean_number(first_known(item.get("Current Fiscal Operating Income"), item.get("Previous Annual Operating Income")))
    next_value = clean_number(first_known(item.get("Next Fiscal Operating Income"), item.get("Forecast Operating Income")))
    history = item.get("Annual Operating Income History") or []
    prior_raw = history[1] if len(history) >= 2 else None
    prior = annual_operating_in_forecast_unit(prior_raw, current)
    if item.get("Forecast Status") != "ok" or prior is None or current is None or next_value is None:
        return {"kind": "unknown", "score": 0, "notes": [], "prior": prior}

    if next_value < current:
        return {"kind": "next_decline", "score": -120, "notes": ["来期営業減益予想・買い除外"], "prior": prior}
    if current < 0 < next_value:
        if prior >= 0:
            return {
                "kind": "one_loss_turnaround",
                "score": 170,
                "notes": ["最優先: 1期営業赤字から来期黒字転換"],
                "prior": prior,
            }
        return {
            "kind": "persistent_loss_turnaround",
            "score": -40,
            "notes": ["2期以上の営業赤字から黒字予想・過去検証では慎重"],
            "prior": prior,
        }
    if current < 0 and current < next_value < 0:
        return {
            "kind": "loss_narrowing",
            "score": -30,
            "notes": ["営業赤字縮小は長期成績が弱く監視止まり"],
            "prior": prior,
        }
    if 0 <= current < prior and next_value > current:
        score = 90
        notes = ["次点: 黒字内の営業V字回復"]
        if next_value >= prior:
            score += 20
            notes.append("来期予想が前期営業利益水準を回復")
        return {"kind": "v_recovery", "score": score, "notes": notes, "prior": prior}
    if current >= prior and next_value > current:
        return {"kind": "continuous_growth", "score": -10, "notes": ["営業利益は連続増益・期待織込みを軽く警戒"], "prior": prior}
    return {"kind": "flat", "score": -20, "notes": ["来期営業利益の上振れ余地が小さい"], "prior": prior}


HISTORICAL_12M_MEDIAN_RETURN = {
    "one_loss_turnaround": 41.7,
    "v_recovery": 34.9,
    "continuous_growth": 33.8,
    "persistent_loss_turnaround": -6.7,
    "loss_narrowing": -10.3,
    "flat": -10.0,
    "unknown": -15.0,
    "next_decline": -50.0,
}


def expected_upside_values(item, blocks=None):
    """Build a relative upside index; it is not a promised future return."""
    outlook = operating_profit_outlook(item)
    historical_median = HISTORICAL_12M_MEDIAN_RETURN.get(outlook["kind"], -15.0)
    score = 50.0 + historical_median
    notes = [f"同型の過去12か月中央値 {historical_median:+.1f}%"]

    current = clean_number(first_known(item.get("Current Fiscal Operating Income"), item.get("Previous Annual Operating Income")))
    next_value = clean_number(first_known(item.get("Next Fiscal Operating Income"), item.get("Forecast Operating Income")))
    prior = clean_number(outlook.get("prior"))
    recovery_rate = None
    if current is not None and next_value is not None:
        denominator = max(abs(current), abs(prior or 0), 1.0)
        recovery_rate = (next_value - current) / denominator * 100
        recovery_points = max(-12.0, min(12.0, recovery_rate * 0.08))
        score += recovery_points
        notes.append(f"来期営業利益の回復幅 {recovery_rate:+.1f}%")

    revenue_growth = clean_number(item.get("Revenue Growth"))
    if revenue_growth is not None:
        if revenue_growth < 0:
            score += max(-15.0, revenue_growth * 0.75)
        elif revenue_growth < 5:
            score += 0
        elif revenue_growth < 20:
            score += min(10.0, (revenue_growth - 5) * (2 / 3))
        elif revenue_growth < 30:
            score += 6.0
        else:
            score -= 10.0

    price_location = clean_number(item.get("Price Location"))
    if price_location is not None:
        if price_location < 0.15:
            score += 10.0
        elif price_location < 0.30:
            score += 6.0
        elif price_location <= 0.50:
            score += 2.0
        else:
            score -= 8.0

    if item.get("Operating Loss Improving") is True:
        score += 5.0
    elif item.get("Operating Loss Improving") is False:
        score -= 18.0

    psr = clean_number(item.get("PSR"))
    if psr is not None:
        if psr < 1:
            score += 4.0
        elif psr >= 5:
            score -= 12.0

    if blocks:
        score -= 40.0
        notes.append("安全除外条件あり")

    return {
        "Expected Upside Score": round(max(0.0, score), 1),
        "Historical 12M Median Return": historical_median,
        "Operating Recovery Rate": round(recovery_rate, 1) if recovery_rate is not None else None,
        "Expected Upside Notes": notes,
    }


STRATEGY_DEFINITIONS = {
    "validated_a": {
        "label": "検証A",
        "description": "黒字継続・年商10〜14.9%・株価位置30〜49.9%",
    },
    "profitable_growth": {
        "label": "黒字成長",
        "description": "黒字継続・年商15〜19.9%",
    },
    "operating_turnaround": {
        "label": "営業黒字転換",
        "description": "今期営業赤字から来期会社予想で黒字転換",
    },
    "operating_v_recovery": {
        "label": "営業V字回復",
        "description": "前期から今期に落ち込み、来期会社予想で反発",
    },
    "operating_loss_narrowing": {
        "label": "営業赤字縮小",
        "description": "今期営業赤字が来期会社予想で縮小",
    },
    "quarterly_momentum": {
        "label": "四半期モメンタム",
        "description": "営業損益が前年同期比改善・売上も増加",
    },
    "value_growth": {
        "label": "低評価成長",
        "description": "黒字・年商成長5〜19.9%・PSR1倍未満・株価位置50%未満",
    },
}


def strategy_candidate(item, strategy_key):
    if item.get("Safety Version") != SAFETY_VERSION or item.get("Quarterly Comparison") != "year_over_year":
        return None
    annual_net = item.get("Net Income History") or []
    annual_operating = item.get("Annual Operating Income History") or []
    current_operating = clean_number(first_known(item.get("Current Fiscal Operating Income"), item.get("Previous Annual Operating Income")))
    next_operating = clean_number(first_known(item.get("Next Fiscal Operating Income"), item.get("Forecast Operating Income")))
    annual_growth = clean_number(item.get("Annual Revenue Growth"))
    quarterly_growth = clean_number(item.get("Revenue Growth"))
    price_location = clean_number(item.get("Price Location"))
    psr = clean_number(item.get("PSR"))
    score = 40.0
    reasons = []
    matched = False

    if quarterly_growth is None or item.get("Forecast Status") != "ok":
        return None

    if strategy_key == "validated_a":
        matched = str(item.get("Historical Pattern") or "").startswith("検証A")
        score = 90
        reasons.append("前半・後半で再現した検証A")
    elif strategy_key == "profitable_growth":
        matched = len(annual_net) >= 2 and annual_net[0] is not None and annual_net[1] is not None and annual_net[0] > 0 and annual_net[1] > 0 and annual_growth is not None and 15 <= annual_growth < 20
        score = 72
        reasons.append("黒字継続・年商15〜19.9%")
    elif strategy_key == "operating_turnaround":
        matched = current_operating is not None and next_operating is not None and next_operating > 0 > current_operating
        prior_operating = annual_operating_in_forecast_unit(
            annual_operating[1] if len(annual_operating) >= 2 else None,
            current_operating,
        )
        if prior_operating is not None and prior_operating >= 0:
            score = 95
            reasons.append("1期営業赤字から来期黒字転換・検証最優先")
        else:
            score = 55
            reasons.append("2期以上の営業赤字から黒字予想・慎重評価")
    elif strategy_key == "operating_v_recovery":
        prior_operating = annual_operating_in_forecast_unit(
            annual_operating[1] if len(annual_operating) >= 2 else None,
            current_operating,
        )
        matched = (
            prior_operating is not None
            and current_operating is not None
            and next_operating is not None
            and current_operating >= 0
            and current_operating < prior_operating
            and next_operating > current_operating
        )
        score = 85
        reasons.append("黒字内で前期→今期減益、来期にV字反発")
        if matched and next_operating >= prior_operating:
            score += 5
            reasons.append("来期予想が前期水準以上")
    elif strategy_key == "operating_loss_narrowing":
        matched = current_operating is not None and next_operating is not None and current_operating < next_operating < 0
        score = 62
        reasons.append("今期から来期へ営業赤字縮小")
    elif strategy_key == "quarterly_momentum":
        matched = item.get("Operating Loss Improving") is True and quarterly_growth is not None and 0 < quarterly_growth < 30
        score = 65
        reasons.append("営業損益と売上が前年同期比改善")
    elif strategy_key == "value_growth":
        matched = len(annual_net) >= 1 and annual_net[0] is not None and annual_net[0] > 0 and annual_growth is not None and 5 <= annual_growth < 20 and psr is not None and psr < 1 and price_location is not None and price_location < 0.5
        score = 75
        reasons.append("低PSR・黒字・年商成長")

    if not matched:
        return None
    forecast_blocks, forecast_notes = forecast_risk(item)
    if forecast_blocks:
        return None
    if psr is not None:
        if psr >= 5:
            return None
        if psr < 1:
            score += 10
            reasons.append("PSR1倍未満")
    if price_location is not None:
        if price_location < 0.3:
            score += 6
            reasons.append("株価位置30%未満")
        elif price_location > 0.7:
            score -= 10
            reasons.append("株価位置70%超")
    if quarterly_growth is not None:
        if quarterly_growth <= -10:
            return None
        if 5 <= quarterly_growth < 20:
            score += 8
            reasons.append("四半期売上も増加")
        elif quarterly_growth >= 30:
            score -= 8
            reasons.append("四半期売上30%超・過熱注意")
    if item.get("Operating Loss Improving") is False and strategy_key != "operating_v_recovery":
        return None
    if item.get("Operating Loss Improving") is False:
        score -= 15
        reasons.append("直近四半期の営業損益は悪化")
    reasons.extend(forecast_notes)
    return round(max(0, min(100, score)), 1), list(dict.fromkeys(reasons))


def build_strategy_rankings(rankings, limit=30):
    result = {}
    for strategy_key in STRATEGY_DEFINITIONS:
        rows = []
        for item in rankings:
            if item.get("Sector") not in CURRENT_TARGET_SECTORS:
                continue
            candidate = strategy_candidate(item, strategy_key)
            if candidate is None:
                continue
            score, reasons = candidate
            row = dict(item)
            row.update(
                {
                    "Strategy Key": strategy_key,
                    "Strategy Score": score,
                    "Strategy Reasons": reasons,
                    "Action": "候補",
                }
            )
            row.update(expected_upside_values(row))
            rows.append(row)
        rows.sort(
            key=lambda row: (
                row.get("Expected Upside Score", 0),
                row.get("Strategy Score", 0),
                row.get("Composite Score", 0),
            ),
            reverse=True,
        )
        for index, row in enumerate(rows[:limit], start=1):
            row["Rank"] = index
        result[strategy_key] = rows[:limit]
    return result


def build_strategy_competition(strategy_rankings):
    historical = {
        "validated_a": {"status": "backtested", "median_1yr": 34.2, "win_rate": 91.7, "market_beat": 75.0, "stop_25": 33.3, "sample": 12},
        "profitable_growth": {"status": "backtested", "median_1yr": 12.9, "win_rate": 65.0, "market_beat": 60.0, "stop_25": 40.0, "sample": 40},
        "operating_turnaround": {"status": "proxy", "median_1yr": 10.2, "win_rate": 68.8, "market_beat": 71.9, "stop_25": 28.1, "sample": 32},
    }
    rows = []
    for key, definition in STRATEGY_DEFINITIONS.items():
        metrics = historical.get(key, {"status": "forward_testing"})
        candidates = strategy_rankings.get(key, [])
        league_score = None
        if metrics.get("median_1yr") is not None:
            league_score = round(
                metrics["median_1yr"] * 0.35
                + metrics["win_rate"] * 0.20
                + metrics["market_beat"] * 0.30
                - metrics["stop_25"] * 0.25,
                1,
            )
        rows.append(
            {
                "key": key,
                "label": definition["label"],
                "description": definition["description"],
                "current_candidates": len(candidates),
                "current_top": candidates[0].get("Ticker") if candidates else None,
                "league_score": league_score,
                **metrics,
            }
        )
    status_order = {"backtested": 0, "proxy": 1, "forward_testing": 2}
    rows.sort(
        key=lambda row: (
            status_order.get(row["status"], 9),
            -(row["league_score"] if row["league_score"] is not None else -999),
        )
    )
    for index, row in enumerate(rows, start=1):
        row["league_rank"] = index if row["league_score"] is not None else None
    return rows


def clean_number(value):
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except TypeError:
        pass
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def parse_company_forecast_tables(tables):
    if not tables:
        return None
    table = tables[0]
    if table.shape[0] < 2:
        return None
    columns = {str(col).split()[0]: col for col in table.columns if str(col).split()}
    if "営業利益" not in columns or "売上高" not in columns:
        return None
    forecast = table.iloc[0]
    previous = table.iloc[1]
    if "会社予想" not in str(forecast.iloc[0]) or "会社予想" in str(previous.iloc[0]):
        return None
    def value(row, label):
        return clean_number(row.get(columns.get(label)))
    return {
        "Next Fiscal Label": str(forecast.iloc[0]),
        "Current Fiscal Label": str(previous.iloc[0]),
        "Next Fiscal Operating Income": value(forecast, "営業利益"),
        "Current Fiscal Operating Income": value(previous, "営業利益"),
        "Forecast Revenue": value(forecast, "売上高"),
        "Forecast Operating Income": value(forecast, "営業利益"),
        "Forecast Pretax Income": value(forecast, "経常利益"),
        "Forecast Net Income": value(forecast, "純利益"),
        "Previous Annual Revenue": value(previous, "売上高"),
        "Previous Annual Operating Income": value(previous, "営業利益"),
        "Previous Annual Pretax Income": value(previous, "経常利益"),
        "Previous Annual Net Income": value(previous, "純利益"),
    }


def fetch_company_forecast(ticker, checked_at_jst):
    url = f"https://finance.yahoo.co.jp/quote/{ticker}/performance"
    try:
        response = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        response.raise_for_status()
        values = parse_company_forecast_tables(pd.read_html(StringIO(response.text)))
        if not values or values.get("Forecast Operating Income") is None:
            raise ValueError("operating income forecast unavailable")
        return {
            "Ticker": ticker,
            "Forecast Status": "ok",
            "Forecast Table Schema": 2,
            "Forecast Source": url,
            "Forecast Checked At JST": checked_at_jst,
            **values,
        }
    except Exception as error:
        return {
            "Ticker": ticker,
            "Forecast Status": "unavailable",
            "Forecast Source": url,
            "Forecast Checked At JST": checked_at_jst,
            "Forecast Error": str(error),
        }


def enrich_company_forecasts(rankings, candidates, checked_at_jst, workers=6):
    by_ticker = {item.get("Ticker"): item for item in rankings if item.get("Ticker")}
    tickers = []
    seen = set()
    for item in candidates:
        ticker = item.get("Ticker")
        stored = by_ticker.get(ticker, {})
        needs_refresh = stored.get("Forecast Checked At JST") != checked_at_jst
        if ticker and ticker not in seen and needs_refresh:
            tickers.append(ticker)
            seen.add(ticker)
    if tickers:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
            futures = [executor.submit(fetch_company_forecast, ticker, checked_at_jst) for ticker in tickers]
            for future in as_completed(futures):
                result = future.result()
                target = by_ticker.get(result.get("Ticker"))
                if target is not None:
                    target.update(result)
    for item in candidates:
        target = by_ticker.get(item.get("Ticker"))
        if target is not None:
            target.update(operating_forecast_progress(target))


def operating_dip_candidates(rankings, limit=100):
    candidates = []
    for item in rankings:
        if item.get("Sector") not in CURRENT_TARGET_SECTORS:
            continue
        history = item.get("Annual Operating Income History") or []
        if len(history) < 2:
            continue
        current = clean_number(history[0])
        prior = clean_number(history[1])
        if current is None or prior is None or current >= prior:
            continue
        drop_rate = (prior - current) / max(abs(prior), 1)
        candidates.append((drop_rate, item))
    candidates.sort(key=lambda row: row[0], reverse=True)
    return [item for _, item in candidates[:limit]]


def find_statement_value(statement, names):
    if statement is None or statement.empty:
        return []
    normalized = {str(index).lower(): index for index in statement.index}
    for name in names:
        key = name.lower()
        if key in normalized:
            return [clean_number(value) for value in statement.loc[normalized[key]].tolist()]
    for name in names:
        key = name.lower()
        for normalized_name, original_name in normalized.items():
            if key in normalized_name:
                return [clean_number(value) for value in statement.loc[original_name].tolist()]
    return []


def fiscal_ytd_statement_values(quarterly_statement, annual_statement, names):
    if quarterly_statement is None or quarterly_statement.empty or annual_statement is None or annual_statement.empty:
        return {"quarters": 0, "value": None, "periods": []}
    normalized = {str(index).lower(): index for index in quarterly_statement.index}
    row_name = None
    for name in names:
        key = name.lower()
        if key in normalized:
            row_name = normalized[key]
            break
        row_name = next((original for normalized_name, original in normalized.items() if key in normalized_name), None)
        if row_name is not None:
            break
    if row_name is None:
        return {"quarters": 0, "value": None, "periods": []}
    annual_periods = [pd.Timestamp(column) for column in annual_statement.columns if not pd.isna(pd.Timestamp(column))]
    if not annual_periods:
        return {"quarters": 0, "value": None, "periods": []}
    latest_annual = max(annual_periods)
    values = []
    for column in quarterly_statement.columns:
        period = pd.Timestamp(column)
        value = clean_number(quarterly_statement.loc[row_name].get(column))
        if latest_annual < period <= latest_annual + pd.DateOffset(years=1) and value is not None:
            values.append((period, value))
    values.sort(key=lambda pair: pair[0])
    return {
        "quarters": len(values),
        "value": sum(value for _, value in values) if values else None,
        "periods": [period.date().isoformat() for period, _ in values],
    }


def operating_forecast_progress(item):
    quarters = int(item.get("Fiscal Quarters Reported") or 0)
    ytd = annual_operating_in_forecast_unit(item.get("Fiscal YTD Operating Income"), item.get("Next Fiscal Operating Income"))
    forecast = clean_number(first_known(item.get("Next Fiscal Operating Income"), item.get("Forecast Operating Income")))
    if not 1 <= quarters <= 3 or ytd is None or forecast is None or forecast <= 0:
        return {
            "Operating Forecast Progress": None,
            "Operating Pace Index": None,
            "Operating Pace Status": "判定対象外",
        }
    progress = ytd / forecast * 100
    expected = quarters * 25
    pace_index = progress / expected * 100
    if pace_index >= 130:
        status = "会社予想より速い"
    elif pace_index >= 100:
        status = "会社予想ペース以上"
    elif pace_index >= 75:
        status = "おおむね会社予想ペース"
    else:
        status = "会社予想より遅い"
    return {
        "Operating Forecast Progress": round(progress, 1),
        "Operating Pace Index": round(pace_index, 1),
        "Operating Pace Status": status,
    }


def pct_change(latest, previous):
    if latest is None or previous in (None, 0):
        return None
    return (latest - previous) / abs(previous) * 100


def financial_comparison_index(using_quarterly, values):
    return 4 if using_quarterly and len(values) > 4 else 1


def growth_label(growth):
    if growth is None:
        return None
    if growth >= 20:
        return "爆発"
    if growth >= 10:
        return "確信"
    if growth >= 5:
        return "兆し"
    if growth < -10:
        return "悪化"
    return "横ばい"


def loss_improving(latest_loss, previous_loss, latest_revenue, previous_revenue):
    if latest_loss is None or previous_loss is None:
        return None
    if latest_revenue in (None, 0) or previous_revenue in (None, 0):
        return None
    # This flag describes loss direction, not ordinary profit growth. A
    # profitable quarter must never become "operating loss expansion" merely
    # because its margin declined year over year.
    if latest_loss >= 0 and previous_loss >= 0:
        return None
    if previous_loss < 0 <= latest_loss:
        return True
    if latest_loss < 0 <= previous_loss:
        return False
    latest_margin = latest_loss / abs(latest_revenue)
    previous_margin = previous_loss / abs(previous_revenue)
    return latest_margin > previous_margin


def price_cycle_values(prices, sessions=252):
    """Describe whether a stock has already completed its large move."""
    if prices is None or prices.empty or "Close" not in prices:
        return {
            "Max Gain From Prior Low": None,
            "Drawdown From 1Y High": None,
            "Price Cycle Status": "判定不能",
        }
    window = prices.tail(sessions).copy()
    close = pd.to_numeric(window["Close"], errors="coerce").dropna()
    if close.empty:
        return {
            "Max Gain From Prior Low": None,
            "Drawdown From 1Y High": None,
            "Price Cycle Status": "判定不能",
        }
    high_source = pd.to_numeric(window.get("High", window["Close"]), errors="coerce").reindex(close.index)
    running_low = close.cummin()
    gains = (high_source / running_low - 1) * 100
    max_gain = clean_number(gains.max())
    trailing_high = clean_number(high_source.max())
    current = clean_number(close.iloc[-1])
    drawdown = None if trailing_high in (None, 0) or current is None else (current / trailing_high - 1) * 100
    if max_gain is None:
        status = "判定不能"
    elif max_gain >= 100 and drawdown is not None and drawdown <= -35:
        status = "2倍後の往復済み"
    elif max_gain >= 100:
        status = "2倍到達済み"
    elif max_gain >= 60:
        status = "上昇進行中"
    else:
        status = "上昇前"
    return {
        "Max Gain From Prior Low": round(max_gain, 1) if max_gain is not None else None,
        "Drawdown From 1Y High": round(drawdown, 1) if drawdown is not None else None,
        "Price Cycle Status": status,
    }


def net_income_risk(latest_net_income, previous_net_income):
    if latest_net_income is None or previous_net_income is None:
        return None
    if previous_net_income >= 0 and latest_net_income < 0:
        return "profit_to_loss"
    if previous_net_income < 0 and latest_net_income < previous_net_income:
        return "deeper_loss"
    if latest_net_income < previous_net_income:
        return "profit_decline"
    return None


def exit_plan_values(current_price, price_location, revenue_growth, blocks=None, net_risk=None):
    target_50 = current_price * 1.5 if current_price else None
    target_100 = current_price * 2 if current_price else None
    target_200 = current_price * 3 if current_price else None
    stop_loss = current_price * 0.75 if current_price else None
    score = 0
    notes = []

    if price_location is not None:
        if price_location < 0.15:
            score += 20
            notes.append("利確余地大")
        elif price_location < 0.3:
            score += 8
            notes.append("利確余地あり")
        elif price_location > 0.7:
            score -= 40
            notes.append("高値圏で利確余地小")
        elif price_location > 0.5:
            score -= 20

    if revenue_growth is not None:
        if 15 <= revenue_growth < 30:
            score += 12
            notes.append("過去検証で売買成績良好")
        elif revenue_growth >= 30:
            score -= 5
            notes.append("高成長すぎるため過熱注意")
        elif 10 <= revenue_growth < 15:
            score += 5
        elif revenue_growth < 0:
            score -= 10

    if blocks or net_risk in {"profit_to_loss", "deeper_loss"}:
        score -= 20

    if score >= 25:
        plan = "+50%で一部利確、+100%で主力利確。急騰時は欲張らず段階的に回収。"
    elif score >= 5:
        plan = "+50%で一部利確、+100%は決算継続確認後。"
    elif score < 0:
        plan = "利確余地は弱め。買うなら小さく、-25%または悪材料で撤退確認。"
    else:
        plan = "+50%を最初の利確目安、+100%は伸びた場合の上限目安。"

    return {
        "Target Price 1": round(target_50, 2) if target_50 is not None else None,
        "Target Price 2": round(target_100, 2) if target_100 is not None else None,
        "Target Price 3": round(target_200, 2) if target_200 is not None else None,
        "Stop Loss": round(stop_loss, 2) if stop_loss is not None else None,
        "Exit Score": round(score, 1),
        "Sell Plan": plan,
        "Sell Notes": notes,
    }


def local_current_version_score(item):
    sector = item.get("Sector")
    price_location = item.get("Price Location")
    revenue_growth = item.get("Revenue Growth")
    operating_loss_improving = item.get("Operating Loss Improving")
    pretax_loss_improving = item.get("Pretax Loss Improving")
    loss_margin_improving = first_known(
        operating_loss_improving,
        pretax_loss_improving,
        item.get("Loss Margin Improving"),
        item.get("Net Loss Improving"),
    )
    loss_margin = item.get("Loss Margin")
    psr_rank = item.get("PSR Rank")
    psr = item.get("PSR")
    sector_status = item.get("Sector Status")
    net_history = item.get("Net Income History") or []
    latest_net_income = net_history[0] if len(net_history) >= 1 else item.get("Net Income")
    previous_net_income = net_history[1] if len(net_history) >= 2 else item.get("Prev Net Income")
    is_aggressive = item.get("Is Aggressive") is True
    risk = net_income_risk(latest_net_income, previous_net_income)

    score = 0
    notes = []
    blocks = []
    forecast_blocks, forecast_notes = forecast_risk(item)
    blocks.extend(forecast_blocks)
    notes.extend(forecast_notes)
    operating_outlook = operating_profit_outlook(item)
    score += operating_outlook["score"]
    notes.extend(operating_outlook["notes"])

    two_year_loss = (
        latest_net_income is not None
        and previous_net_income is not None
        and latest_net_income < 0
        and previous_net_income < 0
    )
    if two_year_loss:
        score += 100
        notes.append("2期連続赤字")

        if operating_loss_improving is False:
            score -= 120
            blocks.append("営業赤字拡大")
            notes.append("本業の損失悪化を最優先")
        elif operating_loss_improving is True:
            notes.append("営業赤字縮小")

        if pretax_loss_improving is False:
            score -= 40
            blocks.append("経常・税前赤字拡大")
        elif pretax_loss_improving is True:
            notes.append("経常・税前赤字縮小")

        if price_location is not None:
            if price_location < 0.1:
                score += 25
                notes.append("Price at Bottom 10%")
            elif price_location < 0.2:
                score += 10
                notes.append("Price at Bottom")
            elif price_location > 0.7:
                score -= 30
                notes.append("高値圏・押し目待ち (>70%)")
            elif price_location > 0.5:
                score -= 15
                notes.append("中高値圏 (>50%)")

        if psr_rank is not None and psr_rank < 0.2:
            score += 10
            notes.append("PSR Historic Low")

        if sector_status == "Downturn":
            score += 20
            notes.append("Sector Sync")

        if is_aggressive:
            score += 15
            reason = item.get("Aggressive Reason") or ""
            notes.append(f"AGGRESSIVE ({reason})")

        if revenue_growth is not None:
            growth_points, growth_note = revenue_growth_score(
                revenue_growth,
                price_location=price_location,
                loss_improving=loss_margin_improving,
                high=70,
                mid=75,
                base=30,
                early=5,
                flat=0,
            )
            score += growth_points
            if growth_note:
                notes.append(growth_note)

        priority_points, priority_note = buy_priority_bonus(
            revenue_growth,
            price_location,
            psr,
            loss_margin_improving,
            risk,
        )
        score += priority_points
        if priority_note:
            notes.append(priority_note)

        if loss_margin is not None and loss_margin > -3:
            score += 30
            notes.append("赤字率軽微 (>-3%)")
        elif loss_margin is not None and loss_margin > -5:
            score += 10
            notes.append("赤字率小 (>-5%)")

        if loss_margin_improving is True:
            score += 50
            notes.append("赤字率改善中")
        elif loss_margin_improving is False:
            score -= 50
            notes.append("赤字率悪化中")

        if sector_status == "Boom":
            score -= 40
            notes.append("セクター好調なのに赤字")

        if loss_margin_improving is False:
            blocks.append("赤字率悪化")
        if revenue_growth is not None and revenue_growth < -10:
            blocks.append("売上悪化")

        danger = danger_blocks(sector, psr, price_location, revenue_growth, risk)[0]
        if danger:
            score -= 120

        decision = decision_scores(sector, psr, price_location, revenue_growth, loss_margin_improving, risk, two_year_loss)
        blocks.extend(block for block in danger if block not in blocks)
        notes.extend(note for note in (decision.get("Danger Notes") or []) if note not in notes)
        if blocks:
            decision["Decision Tier"] = "避ける"
            decision["Danger Notes"] = list(dict.fromkeys((decision.get("Danger Notes") or []) + blocks))
        if decision.get("Decision Tier") == "買い優先" and "買い優先" not in notes:
            notes.append("買い優先")

        if blocks:
            action = "監視（除外条件あり: " + "/".join(blocks) + ")"
        elif price_location is not None and price_location > 0.7 and score >= 110:
            action = "押し目待ち"
        elif decision.get("Decision Tier") == "長期監視":
            action = "長期監視"
        elif decision.get("Decision Tier") == "買い優先" and score >= 130:
            action = "買い候補 強"
        elif decision.get("Decision Tier") == "買い優先" and score >= 100:
            action = "買い候補"
        elif decision.get("Decision Tier") == "監視上位":
            action = "監視上位"
        elif score >= 80:
            action = "監視（黒字化待ち）"
        else:
            action = "監視（価格・出来高待ち）"
        status = "**2-YR LOSS**"
    elif latest_net_income is not None and latest_net_income < 0:
        score += 50
        status = "Red Ink (1yr)"
        action = "監視（2期目待ち）"
        notes.append("単年度赤字・2期連続赤字待ち")
    elif previous_net_income is not None and previous_net_income < 0:
        score += 30
        status = "Recovering"
        action = "確認（回復継続）"
        notes.append("前期赤字から回復確認")
    else:
        status = "Profitable"
        action = "パス"
        notes.append("黒字または赤字反転条件外")

    if not two_year_loss:
        decision = decision_scores(sector, psr, price_location, revenue_growth, loss_margin_improving, risk, two_year_loss)
        if action != "パス":
            danger = danger_blocks(sector, psr, price_location, revenue_growth, risk)[0]
            blocks.extend(block for block in danger if block not in blocks)
            notes.extend(note for note in (decision.get("Danger Notes") or []) if note not in notes)
            if blocks:
                decision["Decision Tier"] = "避ける"
                decision["Danger Notes"] = list(dict.fromkeys((decision.get("Danger Notes") or []) + blocks))
            if blocks:
                action = "監視（除外条件あり: " + "/".join(blocks) + ")"
            elif decision.get("Decision Tier") == "長期監視":
                action = "長期監視"
            elif decision.get("Decision Tier") == "監視上位":
                action = "監視上位"
            elif decision.get("Decision Tier") == "安全監視":
                action = "安全監視"

    pattern = item.get("Historical Pattern")
    pattern_score = clean_number(item.get("Historical Pattern Score")) or 0
    if pattern:
        score += pattern_score
        notes.append(pattern)
        danger, danger_notes = danger_blocks(sector, psr, price_location, revenue_growth, risk)
        blocks.extend(block for block in danger if block not in blocks)
        notes.extend(note for note in danger_notes if note not in notes)
        if blocks:
            action = "監視（除外条件あり: " + "/".join(blocks) + ")"
            decision["Decision Tier"] = "避ける"
            decision["Danger Notes"] = list(dict.fromkeys((decision.get("Danger Notes") or []) + blocks))
        elif pattern.startswith("検証A"):
            action = "買い候補 検証A"
            decision["Decision Tier"] = "買い優先"
            decision["Safety Score"] = max(decision.get("Safety Score", 0), 85)
            decision["Two Bagger Score"] = max(decision.get("Two Bagger Score", 0), 70)
            decision["Composite Score"] = max(decision.get("Composite Score", 0), 90)
        elif pattern.startswith("検証B"):
            action = "監視上位（検証B）"
            decision["Decision Tier"] = "監視上位"
            decision["Composite Score"] = max(decision.get("Composite Score", 0), 80)
        elif pattern.startswith("検証C"):
            action = "監視上位（検証C）"
            decision["Decision Tier"] = "監視上位"
            decision["Composite Score"] = max(decision.get("Composite Score", 0), 75)

    if blocks:
        action = "監視（除外条件あり: " + "/".join(dict.fromkeys(blocks)) + "）"
        decision["Decision Tier"] = "避ける"
        decision["Danger Notes"] = list(dict.fromkeys((decision.get("Danger Notes") or []) + blocks))
    elif operating_outlook["kind"] == "one_loss_turnaround" and item.get("Operating Loss Improving") is not False:
        action = "買い候補 1期赤字→営業黒字転換"
        decision["Decision Tier"] = "買い優先"
        decision["Safety Score"] = max(decision.get("Safety Score", 0), 85)
        decision["Composite Score"] = max(decision.get("Composite Score", 0), 99)
    elif operating_outlook["kind"] == "one_loss_turnaround":
        score -= 60
        action = "監視 営業黒字転換予想（直近四半期悪化）"
        decision["Decision Tier"] = "監視上位"
        decision["Composite Score"] = 84
    elif operating_outlook["kind"] == "persistent_loss_turnaround":
        action = "監視 2期以上赤字から黒字予想"
        decision["Decision Tier"] = "監視上位"
        decision["Composite Score"] = 70
    elif operating_outlook["kind"] == "loss_narrowing":
        action = "監視 営業赤字縮小"
        decision["Decision Tier"] = "安全監視"
        decision["Composite Score"] = 65
    elif operating_outlook["kind"] == "v_recovery" and item.get("Operating Loss Improving") is False:
        score -= 60
        action = "監視 営業V字予想（直近四半期悪化）"
        notes.append("V字予想と直近実績が逆行・決算確認待ち")
        decision["Decision Tier"] = "監視上位"
        decision["Composite Score"] = 84
    elif operating_outlook["kind"] == "v_recovery":
        action = "買い候補 黒字内営業V字回復"
        decision["Decision Tier"] = "買い優先"
        decision["Safety Score"] = max(decision.get("Safety Score", 0), 85)
        decision["Composite Score"] = max(decision.get("Composite Score", 0), 92)
    elif operating_outlook["kind"] == "continuous_growth" and "買い候補" in action:
        action = "監視（連続増益・期待織込み注意）"
        decision["Decision Tier"] = "監視上位"
        decision["Composite Score"] = min(decision.get("Composite Score", 0), 82)

    if action == "パス":
        exit_plan = {
            "Target Price 1": None,
            "Target Price 2": None,
            "Target Price 3": None,
            "Stop Loss": None,
            "Exit Score": 0,
            "Sell Plan": None,
            "Sell Notes": [],
        }
    else:
        exit_plan = exit_plan_values(
            item.get("Current Price"), price_location, revenue_growth, blocks, risk
        )
        score += exit_plan["Exit Score"]
    return round(score, 1), action, notes, blocks, status, exit_plan, decision


def load_private_signal_payload(path):
    if not path:
        return {}
    signal_path = Path(path)
    if not signal_path.exists():
        return {}
    try:
        payload = json.loads(signal_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if payload.get("methodology") != "private-jquants-jump-v1":
        return {}
    return payload


def load_private_guidance_cuts(path):
    return {ticker: cut for ticker, cut in (load_private_signal_payload(path).get("guidance_cuts") or {}).items()
            if isinstance(cut, bool)}


def load_private_jump_signals(path):
    payload = load_private_signal_payload(path)
    allowed_tiers = {"大化け優先", "大化け監視", "安全寄り2倍候補"}
    signals = {}
    for ticker, signal in (payload.get("signals") or {}).items():
        if not isinstance(signal, dict) or signal.get("tier") not in allowed_tiers:
            continue
        signals[str(ticker)] = {
            "tier": signal["tier"],
            "priority": max(0, min(100, int(signal.get("priority") or 0))),
        }
    return signals


def two_bagger_confirmation_values(row):
    """Score how much of the two-bagger thesis is confirmed by reported results."""
    quarters = int(clean_number(row.get("Fiscal Quarters Reported")) or 0)
    progress = clean_number(row.get("Operating Forecast Progress"))
    pace = clean_number(row.get("Operating Pace Index"))
    revenue_growth = clean_number(row.get("Revenue Growth"))
    market_cap = clean_number(row.get("Market Cap"))
    price_location = clean_number(row.get("Price Location"))
    recovery_rate = clean_number(row.get("Operating Recovery Rate"))
    two_bagger_score = clean_number(row.get("Two Bagger Score")) or 0
    jump_tier = row.get("Two Bagger Candidate")
    notes = [str(note) for note in row.get("Current Version Notes", [])]
    dangers = [str(note) for note in row.get("Danger Notes", [])]

    score = 22 if quarters == 2 else 10 if quarters == 1 else 8 if quarters >= 3 else -12
    if pace is None:
        score -= 8
    elif pace >= 150:
        score += 32
    elif pace >= 130:
        score += 24
    elif pace >= 110:
        score += 16
    elif pace >= 100:
        score += 8
    elif pace < 80:
        score -= 32

    if revenue_growth is None or revenue_growth < 10:
        score += -15 if revenue_growth is not None and revenue_growth < 0 else -5
    elif revenue_growth >= 20:
        score += 22
    elif revenue_growth >= 15:
        score += 12
    else:
        score += 5

    if market_cap is not None:
        if market_cap <= 5_000_000_000:
            score += 18
        elif market_cap <= 20_000_000_000:
            score += 12
        elif market_cap <= 100_000_000_000:
            score += 5
        else:
            score -= 25

    if price_location is not None:
        if price_location <= 0.3:
            score += 12
        elif price_location <= 0.5:
            score += 6
        elif price_location >= 0.8:
            score -= 30

    score += {"大化け優先": 40, "大化け監視": 12, "安全寄り2倍候補": 8}.get(jump_tier, 0)
    score += min(18, two_bagger_score * 0.2)
    score -= min(16, len(dangers) * 8)
    if any("2期連続赤字" in note for note in notes):
        score -= 20
    if any("連続増益" in note for note in notes):
        score -= 10
    if recovery_rate is not None and recovery_rate < 20:
        score -= 8

    score = round(score, 1)
    excluded = (
        bool(row.get("Blocks"))
        or "パス" in str(row.get("Action") or "")
        or "Pass" in str(row.get("Action") or "")
        or row.get("Decision Tier") in {"避ける", "見送り"}
    )
    if excluded:
        grade = "対象外"
    elif score >= 85 and ((pace is not None and pace >= 130) or jump_tier == "大化け優先"):
        grade = "S"
    elif score >= 65:
        grade = "A"
    elif score >= 45:
        grade = "B"
    elif score >= 25:
        grade = "C"
    else:
        grade = "D"

    stage = f"{quarters}Q確認済み" if quarters else "会社予想段階"
    facts = []
    if row.get("Operating Guidance Raise"):
        facts.append("営業利益予想を上方修正")
    if progress is not None and quarters:
        facts.append(f"{quarters}Q進捗{progress:.1f}%")
    if pace is not None:
        facts.append(f"時間比{pace:.1f}%")
    if revenue_growth is not None:
        facts.append(f"売上{revenue_growth:+.1f}%")
    if market_cap is not None and market_cap <= 5_000_000_000:
        facts.append("小型")
    if jump_tier:
        facts.append(jump_tier)
    if price_location is not None and price_location >= 0.8:
        facts.append("高値圏")
    if not facts:
        facts.append("確認材料不足")

    if excluded:
        next_check = "危険条件が解消するまで買い対象外"
    elif price_location is not None and price_location >= 0.8:
        next_check = "高値追いを避け、押し目か次回上方修正を待つ"
    elif pace is not None and pace < 100:
        next_check = "次回決算で時間比100%以上へ回復するか確認"
    elif quarters == 0:
        next_check = "第1四半期で進捗25%以上と前年同期比の改善を確認"
    elif jump_tier == "大化け優先":
        next_check = "上方修正の継続と進捗失速がないか確認"
    elif pace is not None and pace >= 130:
        next_check = "上方修正が出れば大化け優先へ昇格"
    else:
        next_check = "次回決算で進捗加速と上方修正を確認"

    return {
        "Two Bagger Confirmation Score": score,
        "Two Bagger Grade": grade,
        "Confirmation Stage": stage,
        "Two Bagger Evaluation": f"注目度{grade}。" + "、".join(facts) + "。",
        "Next Confirmation": next_check,
    }


def buy_timing_values(row):
    """Separate an actionable early signal from confirmation and a completed move."""
    cycle = str(row.get("Price Cycle Status") or "判定不能")
    quarters = int(clean_number(row.get("Fiscal Quarters Reported")) or 0)
    pace = clean_number(row.get("Operating Pace Index"))
    revenue_growth = clean_number(row.get("Revenue Growth"))
    confirmation = clean_number(row.get("Two Bagger Confirmation Score")) or 0
    jump_tier = row.get("Two Bagger Candidate")
    current_operating = clean_number(row.get("Current Fiscal Operating Income"))
    next_operating = clean_number(row.get("Next Fiscal Operating Income"))
    market_cap = clean_number(row.get("Market Cap"))
    max_gain = clean_number(row.get("Max Gain From Prior Low"))
    price_location = clean_number(row.get("Price Location"))
    safety = clean_number(row.get("Safety Score")) or 0
    net_risk = row.get("Net Income Risk")
    days_since_quarter = clean_number(row.get("Days Since Latest Quarter"))

    def timing_result(status, priority, score, evaluation):
        if status == "上昇一巡":
            grade = "一巡"
        elif status == "対象外":
            grade = "対象外"
        elif score >= 80:
            grade = "S"
        elif score >= 65:
            grade = "A"
        elif score >= 50:
            grade = "B"
        elif score >= 35:
            grade = "C"
        else:
            grade = "D"
        return {
            "Buy Timing Status": status,
            "Buy Timing Priority": priority,
            "Buy Timing Score": round(score, 1),
            "Buy Timing Grade": grade,
            "Buy Timing Evaluation": evaluation,
        }

    excluded = (
        bool(row.get("Blocks"))
        or "パス" in str(row.get("Action") or "")
        or "Pass" in str(row.get("Action") or "")
        or row.get("Decision Tier") in {"避ける", "見送り"}
    )
    if excluded:
        return timing_result("対象外", 0, -100, "危険条件が解消するまで買い対象外")
    if cycle in {"2倍到達済み", "2倍後の往復済み"}:
        wording = "一度2倍へ到達後に下落。再上昇の決算材料が出るまで新規買い待ち" if cycle == "2倍後の往復済み" else "すでに2倍へ到達。新規買いより利確・押し目確認"
        return timing_result("上昇一巡", 5, 0, wording)
    if quarters == 0 and "Days Since Latest Quarter" in row and (
        days_since_quarter is None or days_since_quarter > 180
    ):
        age = "取得不能" if days_since_quarter is None else f"{int(days_since_quarter)}日前"
        return timing_result(
            "データ確認待ち",
            10,
            -50,
            f"最新四半期が{age}のため仕込み判定を停止。新しい決算取得後に再評価",
        )

    forecast_recovery = None
    if current_operating is not None and next_operating is not None:
        if current_operating <= 0 < next_operating:
            forecast_recovery = 999.0
        elif current_operating > 0:
            forecast_recovery = (next_operating / current_operating - 1) * 100

    early_score = 10 if safety >= 80 else 2 if safety >= 60 else -15
    if market_cap is not None:
        if market_cap <= 5_000_000_000:
            early_score += 20
        elif market_cap <= 20_000_000_000:
            early_score += 15
        elif market_cap <= 100_000_000_000:
            early_score += 5
        elif market_cap <= 300_000_000_000:
            early_score -= 10
        else:
            early_score -= 20
    if max_gain is None:
        early_score -= 5
    elif max_gain <= 30:
        early_score += 20
    elif max_gain <= 50:
        early_score += 10
    elif max_gain >= 90:
        early_score -= 25
    elif max_gain >= 60:
        early_score -= 10
    if price_location is not None:
        if price_location < 0.4:
            early_score += 5
        elif price_location > 0.8:
            early_score -= 15
        elif price_location > 0.65:
            early_score -= 5
    if revenue_growth is not None:
        if revenue_growth >= 15:
            early_score += 10
        elif revenue_growth < 0:
            early_score -= 10
    if net_risk in {"profit_to_loss", "deeper_loss"}:
        early_score -= 25
    elif net_risk == "profit_decline":
        early_score -= 15

    if quarters >= 3 and (
        jump_tier == "大化け監視"
        or ((pace or 0) >= 120 and (revenue_growth or 0) >= 10)
    ):
        early_score += 30 if (pace or 0) >= 150 else 22 if (pace or 0) >= 130 else 15
        if jump_tier == "大化け監視":
            early_score += 20
        if early_score >= 50:
            priority = 100 if cycle == "上昇前" else 75
            return timing_result("3Q先回り", priority, early_score, "3Q急進捗・上方修正を先回り。次の本決算まで予想維持を確認")
        return timing_result("先回り監視", 45, early_score, "3Q材料はあるが、小型性・株価位置・安全性が不足")
    if quarters == 0 and forecast_recovery is not None and forecast_recovery >= 20:
        if current_operating is not None and current_operating <= 0 < (next_operating or 0):
            early_score += 40
        elif forecast_recovery >= 200:
            early_score += 35
        elif forecast_recovery >= 100:
            early_score += 30
        elif forecast_recovery >= 50:
            early_score += 20
        else:
            early_score += 10
        if early_score >= 50:
            priority = 95 if cycle == "上昇前" else 70
            return timing_result("会社予想先回り", priority, early_score, f"来期営業利益{forecast_recovery:+.1f}%予想を先回り。1Qまで小さく追跡")
        return timing_result("先回り監視", 45, early_score, "来期回復予想はあるが、小型性・株価位置・安全性が不足")
    if quarters in (1, 2) and confirmation >= 65:
        return timing_result("業績確認済み", 60, confirmation, "1Q・2Qで業績を確認済み。初動後なら追いかけず押し目を確認")
    return timing_result("監視", 35, confirmation, "先回り条件が不足。次の上方修正か進捗加速を待つ")


def build_current_rankings(rankings, jump_signals=None):
    jump_signals = jump_signals or {}
    current_rankings = []
    for item in rankings:
        if item.get("Sector") not in CURRENT_TARGET_SECTORS:
            continue
        if item.get("Safety Version") != SAFETY_VERSION or item.get("Quarterly Comparison") != "year_over_year":
            row = dict(item)
            row.update(
                {
                    "Action": "データ再取得待ち",
                    "Decision Tier": "見送り",
                    "Composite Score": 0,
                    "Expected Upside Score": 0,
                    "Safety Score": 0,
                    "Two Bagger Score": 0,
                    "Blocks": ["旧計算データ"],
                    "Danger Notes": ["前年同期比・年次赤字判定で再取得が必要"],
                }
            )
            current_rankings.append(row)
            continue
        score, action, notes, blocks, status, exit_plan, decision = local_current_version_score(item)
        row = dict(item)
        row["Score"] = score
        row["Entry Score"] = score
        row["Action"] = action
        row["Current Version Notes"] = notes
        row["Blocks"] = blocks
        row["Status"] = status
        row.update(exit_plan)
        row.update(decision)
        row.update(expected_upside_values(row, blocks))
        jump_signal = jump_signals.get(str(row.get("Ticker") or ""))
        jump_eligible = (
            bool(jump_signal)
            and not blocks
            and row.get("Decision Tier") == "買い優先"
            and "パス" not in str(action or "")
            and "Pass" not in str(action or "")
        )
        row["Two Bagger Candidate"] = jump_signal.get("tier") if jump_eligible else None
        row["Jump Ranking Priority"] = jump_signal.get("priority", 0) if jump_eligible else 0
        if jump_eligible and jump_signal.get("tier") == "大化け優先":
            row["Action"] = "買い候補 大化け優先"
        row.update(two_bagger_confirmation_values(row))
        row.update(buy_timing_values(row))
        row["Guidance Ranking Bonus"] = 8 if (
            row.get("Operating Guidance Raise") and not blocks
            and row["Buy Timing Status"] in {"3Q先回り", "会社予想先回り", "業績確認済み"}
        ) else 0
        current_rankings.append(row)
    current_rankings.sort(
        key=lambda row: (
            0
            if "パス" in str(row.get("Action") or "")
            or "Pass" in str(row.get("Action") or "")
            or row.get("Decision Tier") in {"避ける", "見送り"}
            else 1,
            row.get("Buy Timing Priority", 0) or 0,
            row.get("Jump Ranking Priority", 0) or 0,
            (row.get("Buy Timing Score", -999) or 0) + row.get("Guidance Ranking Bonus", 0),
            row.get("Two Bagger Confirmation Score", -999) or 0,
            row.get("Expected Upside Score", 0) or 0,
            row.get("Composite Score", row.get("Score", 0)) or 0,
            row.get("Score", 0) or 0,
        ),
        reverse=True,
    )
    for index, item in enumerate(current_rankings, start=1):
        item["Rank"] = index
    return current_rankings


def apply_stored_safety_guard(item):
    if item.get("Quarterly Comparison") != "year_over_year":
        return item
    if item.get("Safety Version") == SAFETY_VERSION:
        return item

    score = 0
    status = str(item.get("Status") or "")
    blocks = list(item.get("Blocks") or [])
    notes = list(item.get("Notes") or [])
    if "2-YR LOSS" in status:
        score += 60
    elif item.get("Net Income") is not None and item.get("Net Income") < 0:
        score += 10

    if item.get("Operating Loss Improving") is True:
        score += 55
    elif item.get("Operating Loss Improving") is False:
        score -= 80

    if item.get("Pretax Loss Improving") is True:
        score += 25
    elif item.get("Pretax Loss Improving") is False:
        score -= 35

    revenue_growth = item.get("Revenue Growth")
    stored_loss_improving = first_known(item.get("Operating Loss Improving"), item.get("Net Loss Improving"))
    psr = item.get("PSR")
    price_location = item.get("Price Location")
    history = item.get("Net Income History") or []
    latest = history[0] if len(history) > 0 else item.get("Net Income")
    previous = history[1] if len(history) > 1 else None
    risk = net_income_risk(latest, previous)
    two_year_loss = latest is not None and previous is not None and latest < 0 and previous < 0
    if revenue_growth is not None:
        growth_points, growth_note = revenue_growth_score(
            revenue_growth,
            price_location=price_location,
            loss_improving=stored_loss_improving,
            high=70,
            mid=75,
            base=30,
            early=5,
            flat=0,
        )
        score += growth_points
        if growth_note and growth_note not in notes:
            notes.append(growth_note)

    priority_points, priority_note = buy_priority_bonus(
        revenue_growth,
        price_location,
        psr,
        stored_loss_improving,
        risk,
    )
    score += priority_points
    if priority_note and priority_note not in notes:
        notes.append(priority_note)

    if psr is not None:
        if psr < 0.5:
            score += 25
        elif psr < 1:
            score += 10

    if price_location is not None:
        if price_location < 0.15:
            score += 75
        elif price_location < 0.3:
            score += 20
        elif price_location > 0.7:
            score -= 100
        elif price_location > 0.5:
            score -= 45

    if item.get("Net Loss Improving") is True:
        score += 35
    elif item.get("Net Loss Improving") is False:
        score -= 90

    if risk == "profit_to_loss":
        score -= 160
        if "黒字から赤字転落" not in blocks:
            blocks.append("黒字から赤字転落")
        if "純利益悪化" not in notes:
            notes.append("純利益悪化")
    elif risk == "deeper_loss":
        score -= 120
        if "純損失拡大" not in blocks:
            blocks.append("純損失拡大")
        if "純損失拡大" not in notes:
            notes.append("純損失拡大")
    elif risk == "profit_decline":
        score -= 60
        if "純利益減少" not in notes:
            notes.append("純利益減少")

    if revenue_growth is not None and revenue_growth < -10 and "売上悪化" not in blocks:
        blocks.append("売上悪化")
    if price_location is not None and price_location > 0.7 and "高値圏" not in blocks:
        blocks.append("高値圏")
    danger, danger_notes = danger_blocks(item.get("Sector"), psr, price_location, revenue_growth, risk)
    for block in danger:
        if block not in blocks:
            blocks.append(block)
    for note in danger_notes:
        if note not in notes:
            notes.append(note)

    if blocks:
        score -= 120

    exit_plan = exit_plan_values(item.get("Current Price"), price_location, revenue_growth, blocks, risk)
    score += exit_plan["Exit Score"]
    decision = decision_scores(item.get("Sector"), psr, price_location, revenue_growth, stored_loss_improving, risk, two_year_loss)
    if blocks:
        decision["Decision Tier"] = "避ける"
        decision["Danger Notes"] = list(dict.fromkeys((decision.get("Danger Notes") or []) + blocks))

    if blocks:
        action = "監視（除外条件あり）"
    elif price_location is not None and price_location > 0.7 and score >= 110:
        action = "押し目待ち"
    elif decision.get("Decision Tier") == "長期監視":
        action = "長期監視"
    elif decision.get("Decision Tier") == "買い優先" and score >= 130:
        action = "買い候補 強"
    elif decision.get("Decision Tier") == "買い優先" and score >= 100:
        action = "買い候補"
    elif decision.get("Decision Tier") in {"監視上位", "安全監視"}:
        action = decision.get("Decision Tier")
    elif score >= 80:
        action = "監視"
    else:
        action = "パス"

    item["Score"] = round(score, 1)
    item["Entry Score"] = round(score, 1)
    item["Action"] = action
    item["Blocks"] = blocks
    item["Notes"] = notes
    item["Net Income Risk"] = risk
    item["Safety Version"] = SAFETY_VERSION
    item.update(exit_plan)
    item.update(decision)
    return item


def latest_statement_period(statement):
    if statement is None or statement.empty:
        return None
    try:
        columns = list(statement.columns)
    except Exception:
        return None
    if not columns:
        return None
    latest = columns[0]
    try:
        if hasattr(latest, "to_pydatetime"):
            return latest.to_pydatetime().date().isoformat()
        parsed = pd.to_datetime(latest, errors="coerce")
        if pd.isna(parsed):
            return None
        return parsed.date().isoformat()
    except Exception:
        return None


def days_since(date_text, now_jst):
    if not date_text:
        return None
    try:
        target = datetime.fromisoformat(date_text).date()
    except ValueError:
        return None
    return (now_jst.date() - target).days


def score_stock(row):
    ticker = f"{str(row['code']).strip()}.T"
    name = str(row.get("name", "")).strip()
    sector = str(row.get("sector", "")).strip()

    stock = yf.Ticker(ticker)
    try:
        income = stock.financials
        quarterly_income = stock.quarterly_financials
        cashflow = stock.cashflow
        balance = stock.balance_sheet
        prices = stock.history(period="2y", auto_adjust=False)
    except Exception as error:
        return {"Ticker": ticker, "Name": name, "Sector": sector, "Error": str(error)}

    if prices.empty or "Close" not in prices:
        return {"Ticker": ticker, "Name": name, "Sector": sector, "Error": "price data unavailable"}

    latest_quarter_period = latest_statement_period(quarterly_income)
    using_quarterly = quarterly_income is not None and not quarterly_income.empty
    source_income = quarterly_income if using_quarterly else income

    revenues = find_statement_value(source_income, ["Total Revenue", "Operating Revenue"])
    net_incomes = find_statement_value(source_income, ["Net Income", "Net Income Common Stockholders"])
    operating_incomes = find_statement_value(source_income, ["Operating Income", "Operating Income Loss"])
    pretax_incomes = find_statement_value(source_income, ["Pretax Income", "Income Before Tax"])
    annual_revenues = find_statement_value(income, ["Total Revenue", "Operating Revenue"])
    annual_net_incomes = find_statement_value(income, ["Net Income", "Net Income Common Stockholders"])
    annual_operating_incomes = find_statement_value(income, ["Operating Income", "Operating Income Loss"])
    annual_pretax_incomes = find_statement_value(income, ["Pretax Income", "Income Before Tax"])
    fiscal_ytd_operating = fiscal_ytd_statement_values(
        quarterly_income,
        income,
        ["Operating Income", "Operating Income Loss"],
    )
    capex = find_statement_value(cashflow, ["Capital Expenditure", "Capital Expenditures"])
    total_assets = find_statement_value(balance, ["Total Assets"])

    comparison_index = financial_comparison_index(using_quarterly, revenues)
    latest_revenue = revenues[0] if len(revenues) > 0 else None
    previous_revenue = revenues[comparison_index] if len(revenues) > comparison_index else None
    latest_net_income = net_incomes[0] if len(net_incomes) > 0 else None
    previous_net_income = net_incomes[comparison_index] if len(net_incomes) > comparison_index else None
    latest_operating = operating_incomes[0] if len(operating_incomes) > 0 else None
    previous_operating = operating_incomes[comparison_index] if len(operating_incomes) > comparison_index else None
    latest_pretax = pretax_incomes[0] if len(pretax_incomes) > 0 else None
    previous_pretax = pretax_incomes[comparison_index] if len(pretax_incomes) > comparison_index else None
    latest_annual_net_income = annual_net_incomes[0] if len(annual_net_incomes) > 0 else None
    previous_annual_net_income = annual_net_incomes[1] if len(annual_net_incomes) > 1 else None
    latest_annual_revenue = annual_revenues[0] if len(annual_revenues) > 0 else None
    previous_annual_revenue = annual_revenues[1] if len(annual_revenues) > 1 else None

    current_price = clean_number(prices["Close"].iloc[-1])
    min_price = clean_number(prices["Close"].min())
    max_price = clean_number(prices["Close"].max())
    price_location = None
    if current_price is not None and min_price is not None and max_price not in (None, min_price):
        price_location = (current_price - min_price) / (max_price - min_price)
    price_cycle = price_cycle_values(prices)

    market_cap = None
    try:
        market_cap = clean_number(stock.fast_info.get("marketCap"))
    except Exception:
        market_cap = None
    psr_revenue = latest_annual_revenue if latest_annual_revenue and latest_annual_revenue > 0 else latest_revenue
    psr = market_cap / psr_revenue if market_cap and psr_revenue and psr_revenue > 0 else None

    revenue_growth = pct_change(latest_revenue, previous_revenue)
    annual_revenue_growth = pct_change(latest_annual_revenue, previous_annual_revenue)
    growth_pattern, growth_pattern_score = historical_growth_pattern(
        latest_annual_net_income,
        previous_annual_net_income,
        annual_revenue_growth,
        price_location,
    )
    net_loss_improving = loss_improving(latest_net_income, previous_net_income, latest_revenue, previous_revenue)
    operating_loss_improving = loss_improving(latest_operating, previous_operating, latest_revenue, previous_revenue)
    pretax_loss_improving = loss_improving(latest_pretax, previous_pretax, latest_revenue, previous_revenue)
    net_risk = net_income_risk(latest_net_income, previous_net_income)
    loss_margin = None
    if latest_net_income is not None and latest_revenue not in (None, 0):
        loss_margin = latest_net_income / abs(latest_revenue) * 100

    aggressive_reasons = []
    if len(capex) >= 2 and capex[0] is not None and capex[1] is not None:
        if abs(capex[0]) > abs(capex[1]) * 1.05:
            aggressive_reasons.append("CapEx Up")
    if len(total_assets) >= 2 and total_assets[0] is not None and total_assets[1] is not None:
        if total_assets[0] > total_assets[1] * 1.02:
            aggressive_reasons.append("Assets Up")

    score = 0
    notes = []
    blocks = []

    two_year_net_loss = (
        latest_annual_net_income is not None
        and previous_annual_net_income is not None
        and latest_annual_net_income < 0
        and previous_annual_net_income < 0
    )
    if two_year_net_loss:
        score += 60
        notes.append("2期連続赤字")

    if latest_operating is not None and latest_operating < 0:
        score += 10
        notes.append("営業赤字")
    if operating_loss_improving is True:
        score += 55
        notes.append("営業赤字縮小")
    elif operating_loss_improving is False:
        score -= 80
        blocks.append("営業赤字拡大")

    if pretax_loss_improving is True:
        score += 25
        notes.append("経常/税前赤字縮小")
    elif pretax_loss_improving is False:
        score -= 35

    if revenue_growth is not None:
        growth_points, growth_note = revenue_growth_score(
            revenue_growth,
            price_location=price_location,
            loss_improving=first_known(operating_loss_improving, net_loss_improving),
            high=70,
            mid=75,
            base=30,
            early=5,
            flat=0,
        )
        score += growth_points
        if growth_note:
            notes.append(growth_note)
        if revenue_growth < -10:
            blocks.append("売上悪化")

    priority_points, priority_note = buy_priority_bonus(
        revenue_growth,
        price_location,
        psr,
        first_known(operating_loss_improving, net_loss_improving),
        net_risk,
    )
    score += priority_points
    if priority_note:
        notes.append(priority_note)

    if psr is not None:
        if psr < 0.5:
            score += 25
            notes.append("PSR低位")
        elif psr < 1:
            score += 10

    if price_location is not None:
        if price_location < 0.15:
            score += 75
            notes.append("底値圏")
        elif price_location < 0.3:
            score += 20
        elif price_location > 0.7:
            score -= 100
            blocks.append("高値圏")
            notes.append("高値圏・押し目待ち")
        elif price_location > 0.5:
            score -= 45

    if net_loss_improving is True:
        score += 35
        notes.append("純損失縮小")
    elif net_loss_improving is False:
        score -= 90

    if net_risk == "profit_to_loss":
        score -= 160
        blocks.append("黒字から赤字転落")
        notes.append("純利益悪化")
    elif net_risk == "deeper_loss":
        score -= 120
        blocks.append("純損失拡大")
        notes.append("純損失拡大")
    elif net_risk == "profit_decline":
        score -= 60
        notes.append("純利益減少")

    if "CapEx Up" in aggressive_reasons:
        score += 10
        notes.append("赤字下の投資")
    if "Assets Up" in aggressive_reasons:
        score += 5
        notes.append("資産増")

    danger, danger_notes = danger_blocks(sector, psr, price_location, revenue_growth, net_risk)
    blocks.extend(block for block in danger if block not in blocks)
    notes.extend(note for note in danger_notes if note not in notes)

    if blocks:
        score -= 120

    exit_plan = exit_plan_values(current_price, price_location, revenue_growth, blocks, net_risk)
    score += exit_plan["Exit Score"]
    decision = decision_scores(
        sector,
        psr,
        price_location,
        revenue_growth,
        first_known(operating_loss_improving, net_loss_improving),
        net_risk,
        two_year_net_loss,
    )
    if blocks:
        decision["Decision Tier"] = "避ける"
        decision["Danger Notes"] = list(dict.fromkeys((decision.get("Danger Notes") or []) + blocks))

    if blocks:
        action = "監視（除外条件あり）"
    elif price_location is not None and price_location > 0.7 and score >= 110:
        action = "押し目待ち"
    elif decision.get("Decision Tier") == "長期監視":
        action = "長期監視"
    elif decision.get("Decision Tier") == "買い優先" and score >= 130:
        action = "買い候補 強"
    elif decision.get("Decision Tier") == "買い優先" and score >= 100:
        action = "買い候補"
    elif decision.get("Decision Tier") in {"監視上位", "安全監視"}:
        action = decision.get("Decision Tier")
    elif score >= 80:
        action = "監視"
    else:
        action = "パス"

    if two_year_net_loss:
        status = "**2-YR LOSS**"
    elif latest_net_income is not None and latest_net_income < 0:
        status = "Red Ink (1yr)"
    elif latest_net_income is not None and latest_net_income >= 0:
        status = "Profitable"
    else:
        status = "-"

    return {
        "Ticker": ticker,
        "Name": name,
        "Sector": sector,
        "Current Price": current_price,
        "Market Cap": market_cap,
        "Score": round(score, 1),
        "Entry Score": round(score, 1),
        "Action": action,
        "Status": status,
        "Sector Status": "-",
        "Price Location": round(price_location, 3) if price_location is not None else None,
        **price_cycle,
        "Revenue Growth": round(revenue_growth, 1) if revenue_growth is not None else None,
        "Revenue Growth Label": growth_label(revenue_growth),
        "Annual Revenue Growth": round(annual_revenue_growth, 1) if annual_revenue_growth is not None else None,
        "Historical Pattern": growth_pattern,
        "Historical Pattern Score": growth_pattern_score,
        "Loss Margin Improving": first_known(operating_loss_improving, net_loss_improving),
        "Loss Margin": round(loss_margin, 1) if loss_margin is not None else None,
        "Is Aggressive": bool(aggressive_reasons),
        "Aggressive Reason": "/".join(aggressive_reasons),
        "PSR Rank": None,
        "PSR": round(psr, 3) if psr is not None else None,
        "Net Income": latest_annual_net_income,
        "Net Income History": annual_net_incomes[:5],
        "Quarterly Net Income": latest_net_income,
        "RSI": None,
        "Operating Income": latest_operating,
        "Fiscal YTD Operating Income": fiscal_ytd_operating["value"],
        "Fiscal Quarters Reported": fiscal_ytd_operating["quarters"],
        "Fiscal YTD Periods": fiscal_ytd_operating["periods"],
        "Annual Operating Income History": annual_operating_incomes[:5],
        "Pretax Income": latest_pretax,
        "Annual Pretax Income History": annual_pretax_incomes[:5],
        "Operating Loss Improving": operating_loss_improving,
        "Pretax Loss Improving": pretax_loss_improving,
        "Net Loss Improving": net_loss_improving,
        "Net Income Risk": net_risk,
        "Latest Quarter Period": latest_quarter_period,
        "Notes": notes,
        "Blocks": blocks,
        "Safety Version": SAFETY_VERSION,
        "Quarterly Comparison": "year_over_year",
        "Annual Loss Test": True,
        **exit_plan,
        **decision,
    }


def dashboard_url():
    return os.getenv("DASHBOARD_URL") or DEFAULT_REPORT_URL


def append_dashboard_link(lines):
    url = dashboard_url()
    if url:
        lines.extend(["", f"ランキングサイト: {url}"])


def build_weekly_message(report, top_n, earnings_window_days):
    generated_at = report["generated_at_jst"]
    current_rankings = report.get("current_rankings", [])
    active_rows = [item for item in current_rankings if "パス" not in str(item.get("Action") or "") and "Pass" not in str(item.get("Action") or "")]
    buy_rows = [item for item in active_rows if "買い候補" in str(item.get("Action") or "") or "BUY" in str(item.get("Action") or "")]
    current_rows = (active_rows or current_rankings)[:top_n]
    lines = [f"隔週ランキング確認 ({generated_at})", ""]
    if not current_rows:
        lines.append("ランキングを作成できませんでした。Actionsのログを確認してください。")
        append_dashboard_link(lines)
        return "\n".join(lines)
    if not buy_rows:
        lines.extend(["買い候補: 0件", "今日は無理に買う候補はありません。監視候補と参考銘柄だけ確認してください。", ""])

    def append_rows(title, rows):
        lines.extend([title])
        for item in rows[:5]:
            price_location = item.get("Price Location")
            price_text = "-" if price_location is None else f"{price_location * 100:.0f}%"
            growth = item.get("Revenue Growth")
            growth_text = "-" if growth is None else f"{growth:+.1f}%"
            notes = " / ".join((item.get("Current Version Notes") or item.get("Notes") or [])[:3]) or "-"
            target = item.get("Target Price 1")
            target_text = "-" if target is None else f"{target:.0f}円"
            safety = item.get("Safety Score")
            safety_text = "-" if safety is None else f"{safety:.0f}"
            two_bagger = item.get("Two Bagger Score")
            two_bagger_text = "-" if two_bagger is None else f"{two_bagger:.0f}"
            upside = item.get("Expected Upside Score")
            upside_text = "-" if upside is None else f"{upside:.1f}"
            tier = item.get("Decision Tier") or "-"
            confirmation = item.get("Two Bagger Confirmation Score")
            confirmation_text = "-" if confirmation is None else f"{confirmation:.1f}"
            grade = item.get("Two Bagger Grade") or "-"
            evaluation = item.get("Two Bagger Evaluation") or "-"
            timing = item.get("Buy Timing Status") or "-"
            timing_evaluation = item.get("Buy Timing Evaluation") or "-"
            lines.append(
                f"{item['Rank']}. {item['Ticker']} {item['Name']} | {item['Action']} | "
                f"{tier} | {timing} | 2倍注目 {grade}({confirmation_text}) | 上昇期待 {upside_text} | 安全 {safety_text} | "
                f"位置 {price_text} | 売上 {growth_text} | +50% {target_text} | {timing_evaluation} {evaluation} {notes}"
            )
        lines.append("")

    append_rows("現行版 Top5", current_rows)
    earnings_rows = [item for item in current_rows if item.get("Recent Earnings Data") is True]
    if earnings_rows:
        lines.extend(["", f"決算チェック優先（上位{top_n}位以内・直近{earnings_window_days}日以内の四半期データ）"])
        for item in earnings_rows:
            period = item.get("Latest Quarter Period") or "-"
            safety = item.get("Safety Score")
            safety_text = "-" if safety is None else f"{safety:.0f}"
            two_bagger = item.get("Two Bagger Score")
            two_bagger_text = "-" if two_bagger is None else f"{two_bagger:.0f}"
            lines.append(
                f"・#{item['Rank']} {item['Ticker']} {item['Name']} | {item['Action']} | "
                f"安全 {safety_text} | 2倍 {two_bagger_text} | Score {item['Score']} | 最新期 {period}"
            )
    append_dashboard_link(lines)
    return "\n".join(lines)


def build_earnings_message(report, earnings_rows):
    generated_at = report["generated_at_jst"]
    lines = [f"決算チェック通知 ({generated_at})", ""]
    if not earnings_rows:
        lines.append("上位10位以内で新しく決算データが更新された銘柄はありません。")
        append_dashboard_link(lines)
        return "\n".join(lines)

    lines.append("ランキング上位10位以内で、前回チェック時から決算データが更新された銘柄です。")
    for item in earnings_rows:
        period = item.get("Latest Quarter Period") or "-"
        price_location = item.get("Price Location")
        price_text = "-" if price_location is None else f"{price_location * 100:.0f}%"
        growth = item.get("Revenue Growth")
        growth_text = "-" if growth is None else f"{growth:+.1f}%"
        notes = " / ".join(item.get("Notes", [])[:3]) or "-"
        safety = item.get("Safety Score")
        safety_text = "-" if safety is None else f"{safety:.0f}"
        two_bagger = item.get("Two Bagger Score")
        two_bagger_text = "-" if two_bagger is None else f"{two_bagger:.0f}"
        tier = item.get("Decision Tier") or "-"
        grade = item.get("Two Bagger Grade") or "-"
        evaluation = item.get("Two Bagger Evaluation") or "-"
        timing = item.get("Buy Timing Status") or "-"
        lines.append(
            f"・#{item['Rank']} {item['Ticker']} {item['Name']} | {item['Action']} | "
            f"{tier} | {timing} | 2倍注目 {grade} | 安全 {safety_text} | 最新期 {period} | "
            f"位置 {price_text} | 売上 {growth_text} | {evaluation} {notes}"
        )
    if report.get("current_rankings"):
        current_top = report["current_rankings"][0]
        lines.extend(["", f"現行版トップ: #{current_top['Rank']} {current_top['Ticker']} {current_top['Name']} | Score {current_top['Score']}"])
    append_dashboard_link(lines)
    return "\n".join(lines)


def load_state(path):
    state_path = Path(path)
    if not state_path.exists():
        return {"tickers": {}}
    try:
        return json.loads(state_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"tickers": {}}


def load_existing_report(path):
    report_path = Path(path)
    if not report_path.exists():
        return {}
    try:
        return json.loads(report_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def ticker_from_row(row):
    code = str(row.get("code", "")).strip()
    if not code:
        return ""
    return code if code.endswith(".T") else f"{code}.T"


def select_refresh_rows(rows, state, chunk_size):
    if chunk_size <= 0 or chunk_size >= len(rows):
        return rows, 0, len(rows), 0

    start = int(state.get("refresh_cursor", 0) or 0) % len(rows)
    selected = []
    for offset in range(chunk_size):
        selected.append(rows[(start + offset) % len(rows)])
    next_cursor = (start + chunk_size) % len(rows)
    return selected, start, len(selected), next_cursor


def add_priority_refresh_rows(selected, all_rows, existing_report, limit=50):
    selected_tickers = {ticker_from_row(row) for row in selected}
    priority = {
        item.get("Ticker")
        for item in existing_report.get("current_rankings", [])[:limit]
        if item.get("Ticker")
    }
    combined = []
    seen = set()
    for row in list(selected) + list(all_rows):
        ticker = ticker_from_row(row)
        if not ticker or ticker in seen:
            continue
        if ticker in selected_tickers or ticker in priority:
            combined.append(row)
            seen.add(ticker)
    return combined


def merge_rankings(existing_report, fetched_rankings, now_utc, now_jst):
    merged = {}
    for item in existing_report.get("rankings", []):
        ticker = item.get("Ticker")
        if ticker:
            merged[ticker] = item

    refreshed_utc = now_utc.isoformat()
    refreshed_jst = now_jst.strftime("%Y-%m-%d %H:%M:%S %Z")
    for item in fetched_rankings:
        item["Last Successful Refresh UTC"] = refreshed_utc
        item["Last Successful Refresh JST"] = refreshed_jst
        merged[item["Ticker"]] = item

    rankings = [apply_stored_safety_guard(item) for item in merged.values()]
    rankings.sort(key=lambda item: item.get("Score", 0), reverse=True)
    for index, item in enumerate(rankings, start=1):
        item["Rank"] = index
    return rankings


def detect_top_earnings_updates(rankings, top_n, state, state_key="tickers"):
    previous = state.get(state_key, {}) if isinstance(state, dict) else {}
    if not previous:
        return []

    updates = []
    for item in rankings[:top_n]:
        ticker = item.get("Ticker")
        latest_period = item.get("Latest Quarter Period")
        previous_period = previous.get(ticker, {}).get("Latest Quarter Period")
        if ticker and latest_period and previous_period and latest_period != previous_period:
            updates.append(
                {
                    **item,
                    "Previous Quarter Period": previous_period,
                }
            )
    return updates


def detect_top_rank_changes(rankings, top_n, state, state_key="tickers"):
    previous = state.get(state_key, {}) if isinstance(state, dict) else {}
    if not previous:
        return {"entered": [], "exited": []}

    previous_top = {
        ticker: data
        for ticker, data in previous.items()
        if data.get("Rank") is not None and data.get("Rank") <= top_n
    }
    current_top = {
        item.get("Ticker"): item
        for item in rankings[:top_n]
        if item.get("Ticker")
    }
    entered = []
    for item in rankings[:top_n]:
        ticker = item.get("Ticker")
        if not ticker:
            continue
        previous_rank = previous.get(ticker, {}).get("Rank")
        if previous_rank is None or previous_rank > top_n:
            entered.append({**item, "Previous Rank": previous_rank})
    exited = [
        {
            "Ticker": ticker,
            "Previous Rank": data.get("Rank"),
            "Previous Score": data.get("Score"),
        }
        for ticker, data in previous_top.items()
        if ticker not in current_top
    ]
    exited.sort(key=lambda item: item.get("Previous Rank") or 999)
    return {"entered": entered, "exited": exited}


def build_top_rank_change_message(report, changes, top_n):
    generated_at = report["generated_at_jst"]
    lines = [f"現行版ランキング上位{top_n}の顔ぶれが変わりました ({generated_at})", ""]
    entered = changes.get("entered", [])
    exited = changes.get("exited", [])
    if entered:
        lines.append("入ってきた銘柄")
    for item in entered:
        previous_rank = item.get("Previous Rank")
        previous_text = "圏外" if previous_rank is None else f"#{previous_rank}"
        price_location = item.get("Price Location")
        price_text = "-" if price_location is None else f"{price_location * 100:.0f}%"
        growth = item.get("Revenue Growth")
        growth_text = "-" if growth is None else f"{growth:+.1f}%"
        target = item.get("Target Price 1")
        target_text = "-" if target is None else f"{target:.0f}円"
        notes = " / ".join(item.get("Notes", [])[:3]) or "-"
        safety = item.get("Safety Score")
        safety_text = "-" if safety is None else f"{safety:.0f}"
        two_bagger = item.get("Two Bagger Score")
        two_bagger_text = "-" if two_bagger is None else f"{two_bagger:.0f}"
        upside = item.get("Expected Upside Score")
        upside_text = "-" if upside is None else f"{upside:.1f}"
        tier = item.get("Decision Tier") or "-"
        grade = item.get("Two Bagger Grade") or "-"
        evaluation = item.get("Two Bagger Evaluation") or "-"
        timing = item.get("Buy Timing Status") or "-"
        lines.append(
            f"・{previous_text} -> #{item['Rank']} {item['Ticker']} {item['Name']} | {item['Action']} | "
            f"{tier} | {timing} | 2倍注目 {grade} | 上昇期待 {upside_text} | 安全 {safety_text} | "
            f"位置 {price_text} | 売上 {growth_text} | +50% {target_text} | {evaluation} {notes}"
        )
    if exited:
        lines.extend(["", "外れた銘柄"])
        for item in exited:
            score = item.get("Previous Score")
            score_text = "-" if score is None else score
            lines.append(f"・#{item['Previous Rank']} {item['Ticker']} | 前回Score {score_text}")
    append_dashboard_link(lines)
    return "\n".join(lines)


def build_state(rankings, now_utc, existing_state=None, refresh_cursor=None, universe_count=None, current_rankings=None):
    state = {
        "updated_at_utc": now_utc.isoformat(),
        "tickers": {
            item["Ticker"]: {
                "Rank": item.get("Rank"),
                "Score": item.get("Score"),
                "Safety Score": item.get("Safety Score"),
                "Two Bagger Score": item.get("Two Bagger Score"),
                "Composite Score": item.get("Composite Score"),
                "Expected Upside Score": item.get("Expected Upside Score"),
                "Two Bagger Confirmation Score": item.get("Two Bagger Confirmation Score"),
                "Two Bagger Grade": item.get("Two Bagger Grade"),
                "Buy Timing Status": item.get("Buy Timing Status"),
                "Buy Timing Priority": item.get("Buy Timing Priority"),
                "Buy Timing Score": item.get("Buy Timing Score"),
                "Buy Timing Grade": item.get("Buy Timing Grade"),
                "Decision Tier": item.get("Decision Tier"),
                "Latest Quarter Period": item.get("Latest Quarter Period"),
            }
            for item in rankings
            if item.get("Ticker")
        },
        "current_tickers": {
            item["Ticker"]: {
                "Rank": item.get("Rank"),
                "Score": item.get("Score"),
                "Safety Score": item.get("Safety Score"),
                "Two Bagger Score": item.get("Two Bagger Score"),
                "Composite Score": item.get("Composite Score"),
                "Expected Upside Score": item.get("Expected Upside Score"),
                "Two Bagger Confirmation Score": item.get("Two Bagger Confirmation Score"),
                "Two Bagger Grade": item.get("Two Bagger Grade"),
                "Buy Timing Status": item.get("Buy Timing Status"),
                "Buy Timing Priority": item.get("Buy Timing Priority"),
                "Buy Timing Score": item.get("Buy Timing Score"),
                "Buy Timing Grade": item.get("Buy Timing Grade"),
                "Decision Tier": item.get("Decision Tier"),
                "Latest Quarter Period": item.get("Latest Quarter Period"),
            }
            for item in (current_rankings or [])
            if item.get("Ticker")
        },
    }
    if isinstance(existing_state, dict):
        for key in ("refresh_cursor", "universe_count", "sent_earnings_opportunities"):
            if key in existing_state:
                state[key] = existing_state[key]
    if refresh_cursor is not None:
        state["refresh_cursor"] = refresh_cursor
    if universe_count is not None:
        state["universe_count"] = universe_count
    return state


def save_state(path, state):
    state_path = Path(path)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def save_signal_snapshot(path, report):
    history_path = Path(path)
    history_path.parent.mkdir(parents=True, exist_ok=True)
    history = []
    if history_path.exists():
        try:
            loaded = json.loads(history_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                history = loaded
        except (OSError, json.JSONDecodeError):
            history = []
    generated_at = report.get("generated_at_jst")
    snapshot = {
        "generated_at_jst": generated_at,
        "safety_version": report.get("source", {}).get("safety_version"),
        "signals": [
            {
                key: item.get(key)
                for key in (
                    "Rank",
                    "Ticker",
                    "Name",
                    "Sector",
                    "Action",
                    "Decision Tier",
                    "Current Price",
                    "Revenue Growth",
                    "Annual Revenue Growth",
                    "Historical Pattern",
                    "Historical Pattern Score",
                    "Price Location",
                    "PSR",
                    "Operating Income",
                    "Fiscal YTD Operating Income",
                    "Fiscal Quarters Reported",
                    "Fiscal YTD Periods",
                    "Operating Forecast Progress",
                    "Operating Pace Index",
                    "Operating Pace Status",
                    "Operating Loss Improving",
                    "Previous Annual Operating Income",
                    "Forecast Operating Income",
                    "Current Fiscal Label",
                    "Next Fiscal Label",
                    "Current Fiscal Operating Income",
                    "Next Fiscal Operating Income",
                    "Forecast Status",
                    "Safety Score",
                    "Two Bagger Score",
                    "Two Bagger Candidate",
                    "Jump Ranking Priority",
                    "Two Bagger Confirmation Score",
                    "Two Bagger Grade",
                    "Confirmation Stage",
                    "Two Bagger Evaluation",
                    "Next Confirmation",
                    "Buy Timing Status",
                    "Buy Timing Priority",
                    "Buy Timing Score",
                    "Buy Timing Grade",
                    "Buy Timing Evaluation",
                    "Max Gain From Prior Low",
                    "Drawdown From 1Y High",
                    "Price Cycle Status",
                    "Composite Score",
                    "Blocks",
                )
            }
            for item in report.get("current_rankings", [])[:50]
        ],
        "strategy_signals": {
            key: [
                {
                    "Rank": item.get("Rank"),
                    "Ticker": item.get("Ticker"),
                    "Name": item.get("Name"),
                    "Current Price": item.get("Current Price"),
                    "Strategy Score": item.get("Strategy Score"),
                    "Strategy Reasons": item.get("Strategy Reasons"),
                }
                for item in rows[:10]
            ]
            for key, rows in report.get("strategy_rankings", {}).items()
        },
    }
    day = str(generated_at or "")[:10]
    history = [entry for entry in history if str(entry.get("generated_at_jst") or "")[:10] != day]
    history.append(snapshot)
    history_path.write_text(json.dumps(history[-1826:], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def send_discord(message, webhook_url):
    max_len = 1900
    chunks = [message[i : i + max_len] for i in range(0, len(message), max_len)]
    for chunk in chunks:
        response = requests.post(webhook_url, json={"content": chunk}, timeout=20)
        response.raise_for_status()


def send_experimental_opportunities(path, now_jst, state, webhook_url):
    from hashlib import sha256

    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if payload.get("methodology") != "private-jquants-jump-v1":
        return
    sent = state.setdefault("sent_earnings_opportunities", [])
    for ticker, day in (payload.get("opportunities") or {}).items():
        if (payload.get("guidance_cuts") or {}).get(ticker) is not False:
            continue
        age = days_since(day, now_jst)
        if age is None or not 0 <= age <= 3:
            continue
        token = sha256(f"{ticker}:{day}".encode()).hexdigest()
        if token in sent:
            continue
        send_discord(f"【検証中・監視候補】{ticker}\n決算と発表後の株価の確認条件に一致。買い推奨ではありません。\n{dashboard_url()}", webhook_url)
        sent.append(token)
    del sent[:-250]


def main():
    parser = argparse.ArgumentParser(description="Cloud ranking data updater and notifier")
    parser.add_argument("--tickers", default=str(DEFAULT_TICKERS))
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--top", type=int, default=10)
    parser.add_argument("--earnings-window-days", type=int, default=120)
    parser.add_argument("--mode", choices=["refresh", "notify", "weekly", "earnings"], default="weekly")
    parser.add_argument("--state-file", default=str(DEFAULT_STATE))
    parser.add_argument("--history-file", default=str(DEFAULT_HISTORY))
    parser.add_argument("--update-state", action="store_true")
    parser.add_argument("--limit", type=int, default=0, help="Debug: limit number of tickers")
    parser.add_argument("--workers", type=int, default=2, help="Number of parallel ticker fetches")
    parser.add_argument("--chunk-size", type=int, default=450, help="Tickers to refresh per run. Use 0 for full refresh")
    parser.add_argument("--priority-only", action="store_true", help="Refresh only the saved current-version top 50")
    parser.add_argument("--notify-new-top", type=int, default=0, help="Notify if the current-version top N membership changes after refresh")
    parser.add_argument("--private-jump-signals", default="", help="Ephemeral derived jump-signal file under .local")
    args = parser.parse_args()

    now_utc = datetime.now(timezone.utc)
    now_jst = now_utc.astimezone(ZoneInfo("Asia/Tokyo"))
    generated_at_jst = now_jst.strftime("%Y-%m-%d %H:%M:%S %Z")
    state = load_state(args.state_file)
    existing_report = load_existing_report(args.output)

    if args.mode == "notify":
        if not existing_report.get("rankings"):
            raise RuntimeError("No saved ranking report found. Run refresh mode first.")
        rankings = existing_report.get("rankings", [])
        if not existing_report.get("current_rankings"):
            existing_report["current_rankings"] = build_current_rankings(rankings)[:200]
        for item in rankings:
            days = days_since(item.get("Latest Quarter Period"), now_jst)
            item["Days Since Latest Quarter"] = days
            item["Recent Earnings Data"] = days is not None and 0 <= days <= args.earnings_window_days
        existing_report["top_n"] = args.top
        existing_report["earnings_window_days"] = args.earnings_window_days
        discord_webhook = os.getenv("DISCORD_WEBHOOK_URL")
        if discord_webhook:
            send_discord(build_weekly_message(existing_report, args.top, args.earnings_window_days), discord_webhook)
        else:
            print("DISCORD_WEBHOOK_URL is not set. Notification skipped.")
        print("Weekly notification sent from saved ranking report. Data refresh skipped.")
        return

    df = pd.read_csv(args.tickers, names=["code", "name", "sector"], dtype={"code": str})
    if args.limit > 0:
        df = df.head(args.limit)

    fetched_rankings = []
    errors = []
    rows = [row for _, row in df.iterrows()]
    if args.priority_only:
        rows_to_fetch = add_priority_refresh_rows([], rows, existing_report, limit=50)
        refresh_start = -1
        refresh_count = len(rows_to_fetch)
        next_cursor = int(state.get("refresh_cursor", 0) or 0)
    else:
        rows_to_fetch, refresh_start, refresh_count, next_cursor = select_refresh_rows(rows, state, args.chunk_size)
        rows_to_fetch = add_priority_refresh_rows(rows_to_fetch, rows, existing_report, limit=50)
    workers = max(1, args.workers)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(score_stock, row): row for row in rows_to_fetch}
        for index, future in enumerate(as_completed(futures), start=1):
            try:
                item = future.result()
            except Exception as error:
                row = futures[future]
                code = str(row.get("code", "")).strip()
                item = {
                    "Ticker": f"{code}.T" if code and not code.endswith(".T") else code,
                    "Name": str(row.get("name", "")).strip(),
                    "Sector": str(row.get("sector", "")).strip(),
                    "Error": str(error),
                }
            if "Error" in item:
                errors.append(item)
            else:
                fetched_rankings.append(item)
            if index % 100 == 0:
                print(f"Fetched {index}/{len(rows_to_fetch)} tickers in this run...")

    rankings = merge_rankings(existing_report, fetched_rankings, now_utc, now_jst)
    jump_signals = load_private_jump_signals(args.private_jump_signals)
    guidance_cuts = load_private_guidance_cuts(args.private_jump_signals)
    guidance_raises = load_private_signal_payload(args.private_jump_signals).get("guidance_raises") or {}
    prior_cuts = {row["Ticker"] for row in existing_report.get("rankings", [])
                  if row.get("Ticker") and row.get("Operating Guidance Cut")}
    outdated_forecasts = []
    for item in rankings:
        ticker = item.get("Ticker")
        item["Operating Guidance Cut"] = guidance_cuts.get(ticker, ticker in prior_cuts)
        item["Operating Guidance Raise"] = (
            guidance_raises.get(ticker) is True and not item["Operating Guidance Cut"]
        )
        if item.get("Forecast Status") == "ok" and item.get("Forecast Table Schema") != 2:
            item["Forecast Status"] = "unavailable"
            outdated_forecasts.append(item)
        days = days_since(item.get("Latest Quarter Period"), now_jst)
        item["Days Since Latest Quarter"] = days
        item["Recent Earnings Data"] = days is not None and 0 <= days <= args.earnings_window_days

    preliminary_rankings = build_current_rankings(rankings, jump_signals)
    for _ in range(2):
        preliminary_strategies = build_strategy_rankings(rankings)
        forecast_candidates = list(preliminary_rankings[:50])
        forecast_candidates.extend(outdated_forecasts)
        forecast_candidates.extend(operating_dip_candidates(rankings, limit=100))
        for rows_for_strategy in preliminary_strategies.values():
            forecast_candidates.extend(rows_for_strategy[:10])
        enrich_company_forecasts(
            rankings,
            forecast_candidates,
            generated_at_jst,
            workers=min(6, workers),
        )
        preliminary_rankings = build_current_rankings(rankings, jump_signals)
    current_rankings = preliminary_rankings[:200]
    strategy_rankings = build_strategy_rankings(rankings)
    strategy_competition = build_strategy_competition(strategy_rankings)
    notification_rankings = [
        item
        for item in current_rankings
        if "パス" not in str(item.get("Action") or "")
        and "Pass" not in str(item.get("Action") or "")
        and "除外" not in str(item.get("Action") or "")
        and not item.get("Blocks")
        and item.get("Decision Tier") not in {"避ける", "見送り"}
    ]
    earnings_updates = detect_top_earnings_updates(
        notification_rankings,
        args.top,
        state,
        state_key="current_tickers",
    )
    top_rank_changes = (
        detect_top_rank_changes(notification_rankings, args.notify_new_top, state, state_key="current_tickers")
        if args.notify_new_top > 0
        else {"entered": [], "exited": []}
    )

    report = {
        "generated_at_utc": now_utc.isoformat(),
        "generated_at_jst": generated_at_jst,
        "source": {
            "tickers_file": str(Path(args.tickers).name),
            "requested_tickers": len(df),
            "stored_successful_tickers": len(rankings),
            "refreshed_this_run": len(fetched_rankings),
            "failed_this_run": len(errors),
            "refresh_start": refresh_start,
            "refresh_count": refresh_count,
            "next_refresh_cursor": next_cursor,
            "failed_tickers": len(errors),
            "provider": "yfinance",
            "safety_version": SAFETY_VERSION,
            "ranking_note": "3Q上方修正と本決算の来期回復予想を仕込み候補、1Q・2Q好進捗を確認済み、一度2倍へ到達した銘柄を上昇一巡に分離。買い時期優先の後に2倍確認点で表示する。将来リターンの保証値ではない。",
            "private_jump_signals_loaded": len(jump_signals),
        },
        "rankings": rankings,
        "current_rankings": current_rankings,
        "guidance_cut_rankings": [row for row in preliminary_rankings if row.get("Operating Guidance Cut")],
        "strategy_rankings": strategy_rankings,
        "strategy_competition": strategy_competition,
        "earnings_updates": earnings_updates,
        "new_top_entries": top_rank_changes.get("entered", []),
        "top_rank_changes": top_rank_changes,
        "top_n": args.top,
        "earnings_window_days": args.earnings_window_days,
        "errors": errors[:50],
    }

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    save_signal_snapshot(args.history_file, report)

    if args.update_state:
        if (args.mode == "refresh" and args.private_jump_signals
            and os.getenv("EXPERIMENTAL_OPPORTUNITY_ALERTS") == "true"
            and os.getenv("DISCORD_WEBHOOK_URL")):
            try:
                send_experimental_opportunities(
                    args.private_jump_signals, now_jst, state, os.environ["DISCORD_WEBHOOK_URL"]
                )
            except (OSError, ValueError, requests.RequestException):
                print("Experimental opportunity notification could not be delivered.")
        save_state(
            args.state_file,
            build_state(
                rankings,
                now_utc,
                existing_state=state,
                refresh_cursor=next_cursor,
                universe_count=len(df),
                current_rankings=notification_rankings,
            ),
        )

    if args.mode == "refresh":
        if top_rank_changes.get("entered") or top_rank_changes.get("exited"):
            message = build_top_rank_change_message(report, top_rank_changes, args.notify_new_top)
            print(message)
            discord_webhook = os.getenv("DISCORD_WEBHOOK_URL")
            if discord_webhook:
                send_discord(message, discord_webhook)
            else:
                print("\nNo notification secret configured. Set DISCORD_WEBHOOK_URL.")
        print(
            f"Ranking data refreshed: {len(fetched_rankings)}/{len(rows_to_fetch)} tickers this run, "
            f"{len(rankings)}/{len(df)} stored successful tickers at {generated_at_jst}. "
            f"Top {args.notify_new_top} changes: "
            f"+{len(top_rank_changes.get('entered', []))}/-{len(top_rank_changes.get('exited', []))}."
        )
        return

    if args.mode == "earnings":
        if not earnings_updates:
            print("No top-ranked earnings updates detected. Discord notification skipped.")
            return
        message = build_earnings_message(report, earnings_updates)
    else:
        message = build_weekly_message(report, args.top, args.earnings_window_days)

    print(message)

    discord_webhook = os.getenv("DISCORD_WEBHOOK_URL")
    if discord_webhook:
        send_discord(message, discord_webhook)
    else:
        print("\nNo notification secret configured. Set DISCORD_WEBHOOK_URL.")


if __name__ == "__main__":
    main()
