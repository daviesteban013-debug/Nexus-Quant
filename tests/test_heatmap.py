"""Offline tests for the ``heatmap`` block of ``simulate_broker``.

Every test builds a fixed DataFrame with an explicit ``SMC_Signal`` column
(+1 buy/cover, -1 sell/short), so nothing here calls Yahoo Finance.

The bug being guarded against: heatmap columns were keyed by the ISO week
number alone ("W24"), so on a multi-year backtest (``interval=1d`` uses
``period="max"``) trades from week 24 of 2018 and week 24 of 2019 were summed
into one cell.
"""

import pandas as pd
import pytest

import main

CAPITAL = 10_000.0
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri"]


def make_bars(rows):
    """rows: [(date, close, SMC_Signal), ...] -> one OHLC bar per row."""
    dates, closes, signals = zip(*rows)
    return pd.DataFrame({
        "Date": pd.to_datetime(list(dates)),
        "Open": closes, "High": closes, "Low": closes, "Close": closes,
        "Volume": 1_000_000,
        "SMC_Signal": signals,
    })


def heatmap_grid(result):
    """{day: {week: pnl}} plus the column order, checking every row shares it."""
    heatmap = result["heatmap"]
    assert [series["name"] for series in heatmap] == DAYS
    weeks = [cell["x"] for cell in heatmap[0]["data"]]
    for series in heatmap:
        assert [cell["x"] for cell in series["data"]] == weeks
    grid = {series["name"]: {cell["x"]: cell["y"] for cell in series["data"]} for series in heatmap}
    return weeks, grid


def closing_trades(result):
    return [t for t in result["trades"] if t["pnl"] != 0]


def test_same_iso_week_in_different_years_gets_separate_columns():
    df = make_bars([
        ("2018-06-11", 10.0, 1),   # Mon 2018-W24: BUY
        ("2018-06-12", 11.0, -1),  # Tue 2018-W24: SELL (closes long), opens SHORT
        ("2019-06-10", 10.0, 1),   # Mon 2019-W24: COVER (closes short), opens BUY
        ("2019-06-11", 12.0, 0),   # Tue 2019-W24: SELL (CLOSE) at end of data
    ])
    result = main.simulate_broker(df, CAPITAL)

    closes = closing_trades(result)
    assert [(t["type"], t["date"][:10]) for t in closes] == [
        ("SELL", "2018-06-12"),
        ("COVER", "2019-06-10"),
        ("SELL (CLOSE)", "2019-06-11"),
    ]
    sell_2018, cover_2019, sell_2019 = (t["pnl"] for t in closes)

    weeks, grid = heatmap_grid(result)
    # Both trades land in ISO week 24, but of different ISO years -> two columns.
    assert weeks == ["2018-W24", "2019-W24"]
    assert grid["Tue"]["2018-W24"] == pytest.approx(sell_2018)
    assert grid["Tue"]["2019-W24"] == pytest.approx(sell_2019)
    assert grid["Mon"]["2019-W24"] == pytest.approx(cover_2019)
    # The two Tuesday trades were not summed into one cell.
    assert grid["Tue"]["2018-W24"] != pytest.approx(sell_2018 + sell_2019)

    filled = {("Tue", "2018-W24"), ("Tue", "2019-W24"), ("Mon", "2019-W24")}
    for day in DAYS:
        for week in weeks:
            if (day, week) not in filled:
                assert grid[day][week] == 0.0, (day, week)


def test_week_label_uses_iso_year_not_calendar_year():
    df = make_bars([
        ("2019-12-27", 10.0, 1),   # Fri, ISO 2019-W52: BUY
        ("2019-12-30", 11.0, -1),  # Mon, calendar 2019 but ISO 2020-W01: SELL, opens SHORT
        ("2021-01-01", 10.0, 0),   # Fri, calendar 2021 but ISO 2020-W53: COVER (CLOSE)
    ])
    result = main.simulate_broker(df, CAPITAL)

    sell, cover = closing_trades(result)
    weeks, grid = heatmap_grid(result)
    assert weeks == ["2020-W01", "2020-W53"]
    assert grid["Mon"]["2020-W01"] == pytest.approx(sell["pnl"])
    assert grid["Fri"]["2020-W53"] == pytest.approx(cover["pnl"])


def test_heatmap_keeps_most_recent_weeks_in_order():
    # One reversal every Monday: each bar after the first closes a trade, so
    # there are more weeks with closing trades than the heatmap keeps.
    n_bars = main.HEATMAP_MAX_WEEKS + 8
    dates = pd.date_range("2020-01-06", periods=n_bars, freq="W-MON")
    rows = [(d, 10.0 if i % 2 == 0 else 11.0, 1 if i % 2 == 0 else -1) for i, d in enumerate(dates)]
    result = main.simulate_broker(make_bars(rows), CAPITAL)

    def label(ts):
        iso_year, iso_week, _ = ts.isocalendar()
        return f"{iso_year}-W{iso_week:02d}"

    weeks, grid = heatmap_grid(result)
    assert weeks == [label(d) for d in dates[-main.HEATMAP_MAX_WEEKS:]]

    # Each kept week holds that week's Monday P&L (the last week also holds the
    # end-of-data close). Older weeks are dropped from the heatmap only.
    closes = closing_trades(result)
    for week in weeks:
        expected = sum(t["pnl"] for t in closes if label(pd.Timestamp(t["date"])) == week)
        assert grid["Mon"][week] == pytest.approx(expected, abs=0.01)
    assert result["account_state"]["total_trades"] == len(closes) == n_bars
