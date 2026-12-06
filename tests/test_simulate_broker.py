"""Offline regression tests for the paper-trading engine.

Every test builds a fixed OHLC DataFrame, so nothing here calls Yahoo Finance.

The bug being guarded against: on ``interval=1d`` (period "max", decades of
bars) a 1x-collateralised short could be held while the price more than
doubled. Nothing stopped it out, so covering produced a loss larger than the
account and ``net_equity`` went negative (MSFT: -3094.89 from 10,000).
"""

import jwt
import numpy as np
import pandas as pd
import pytest

import main

CAPITAL = 10_000.0
COST = 1 + main.SLIPPAGE_PCT + main.SPREAD_PCT  # equity fills: ask = close * COST


def make_bars(closes, signals=None, opens=None, highs=None, lows=None, start="1989-06-01"):
    """Daily OHLC bars with an explicit SMC_Signal column (+1 buy, -1 sell/short).

    By default each bar opens at the previous close (no gaps).
    """
    n = len(closes)
    closes = np.asarray(closes, dtype=float)
    opens = np.concatenate([closes[:1], closes[:-1]]) if opens is None else np.asarray(opens, dtype=float)
    highs = np.maximum(opens, closes) if highs is None else np.asarray(highs, dtype=float)
    lows = np.minimum(opens, closes) if lows is None else np.asarray(lows, dtype=float)
    return pd.DataFrame({
        "Date": pd.bdate_range(start, periods=n),
        "Open": opens, "High": highs, "Low": lows, "Close": closes,
        "Volume": 1_000_000,
        "SMC_Signal": signals if signals is not None else [0] * n,
    })


def random_walk_bars(seed, n=1500, drift=0.0015, vol=0.02, p0=1.0):
    """Deterministic uptrending daily series (np.random.RandomState's stream is frozen)."""
    rs = np.random.RandomState(seed)
    close = p0 * np.exp(np.cumsum(drift + vol * rs.standard_normal(n)))
    open_ = np.concatenate([[p0], close[:-1]])
    wick = np.abs(vol * rs.standard_normal(n)) * close
    return pd.DataFrame({
        "Date": pd.bdate_range("1986-03-13", periods=n),
        "Open": open_,
        "High": np.maximum(open_, close) + wick,
        "Low": np.maximum(np.minimum(open_, close) - wick, 1e-6),
        "Close": close,
        "Volume": 1_000_000,
    })


def run_pipeline(df, capital=CAPITAL, **kwargs):
    """Same chain as get_backtest_payload_cached, minus the network fetch."""
    df = main.compute_sma_only(df, 10, 30)
    df, _ = main.compute_smc_signals(df, 10)
    return main.simulate_broker(df, capital, "stocks", "MSFT", **kwargs)


def assert_solvent(result):
    acct = result["account_state"]
    curve = [p["equity"] for p in result["equity_curve"]]
    assert acct["net_equity"] >= 0, acct
    assert acct["buying_power"] >= 0, acct
    assert acct["total_return_pct"] >= -100, acct
    assert min(curve) >= 0, f"equity curve dips to {min(curve)}"


def short_then_rally(peak=30.0, days=60):
    """Short at $10 on bar 1, then a steady rally to `peak` with no further signals."""
    closes = [10.0, 10.0] + list(np.linspace(10.2, peak, days))
    signals = [0, -1] + [0] * days
    return make_bars(closes, signals)


# ── Short side: margin call / negative balance protection ────────────────────

def test_short_squeeze_is_stopped_out_at_zero_equity():
    result = main.simulate_broker(short_then_rally(), CAPITAL)

    assert_solvent(result)
    assert result["account_state"]["net_equity"] == 0.0
    assert result["account_state"]["total_return_pct"] == -100.0

    types = [t["type"] for t in result["trades"]]
    assert types == ["SHORT", "COVER (MARGIN CALL)"]
    collateral = CAPITAL - main.COMMISSION_PER_ORDER
    assert result["trades"][1]["pnl"] == pytest.approx(-collateral, abs=0.01)


def test_margin_call_fires_on_first_bar_whose_high_reaches_stop_out():
    df = short_then_rally()
    entry = 10.0 * (1 - main.SLIPPAGE_PCT - main.SPREAD_PCT)  # short fills at the bid
    shares = int((CAPITAL - main.COMMISSION_PER_ORDER) / entry)
    stop_out = main._short_stop_out_price(entry, shares, CAPITAL - main.COMMISSION_PER_ORDER,
                                          main.COMMISSION_PER_ORDER, False, 0.0, 0.0)
    first_hit = int(np.argmax(df["High"].to_numpy() >= stop_out))

    result = main.simulate_broker(df, CAPITAL)
    mc = result["trades"][1]
    assert mc["date"] == str(df["Date"].iloc[first_hit])
    assert mc["price"] == round(stop_out * COST, 4)
    # Every bar before the stop-out still had positive equity.
    assert all(p["equity"] > 0 for p in result["equity_curve"][:first_hit])


def test_stop_out_price_leaves_exactly_zero_cash():
    entry, shares, collateral, fee = 9.997, 1000, 9999.0, 1.0
    stop_out = main._short_stop_out_price(entry, shares, collateral, fee, False, 0.0, 0.0)
    cash_after_cover = collateral + (entry - stop_out * COST) * shares - fee
    assert cash_after_cover == pytest.approx(0.0, abs=1e-6)

    # Forex (pip-based) variant.
    slip, spread = 0.5 * 0.0001, 2.0 * 0.0001
    fx_stop = main._short_stop_out_price(1.1, 9000, 9999.5, 0.5, True, slip, spread)
    assert 9999.5 + (1.1 - (fx_stop + slip + spread)) * 9000 - 0.5 == pytest.approx(0.0, abs=1e-6)


def test_gap_through_stop_out_is_filled_at_open_and_loss_capped():
    # Short at $10, then the next bar opens at $25: far beyond the ~$20 stop-out.
    df = make_bars([10.0, 10.0, 25.0, 26.0], [0, -1, 0, 0],
                   opens=[10.0, 10.0, 25.0, 25.0], highs=[10.0, 10.0, 26.0, 27.0])
    result = main.simulate_broker(df, CAPITAL)

    assert_solvent(result)
    assert result["account_state"]["net_equity"] == 0.0
    mc = result["trades"][1]
    assert mc["type"] == "COVER (MARGIN CALL)"
    assert mc["price"] == round(25.0 * COST, 4)
    assert "WRITTEN OFF" in mc["reason"]
    assert mc["pnl"] == pytest.approx(-(CAPITAL - main.COMMISSION_PER_ORDER), abs=0.01)


def test_short_that_stays_below_stop_out_is_not_liquidated():
    # +60% intrabar against the short (well under the ~+100% stop-out), then it pays off.
    closes = [10.0, 10.0, 14.0, 15.0, 12.0, 8.0]
    highs = [10.0, 10.0, 15.0, 16.0, 15.0, 12.0]
    df = make_bars(closes, [0, -1, 0, 0, 0, 1], highs=highs)
    result = main.simulate_broker(df, CAPITAL)

    assert_solvent(result)
    assert [t["type"] for t in result["trades"]][:2] == ["SHORT", "COVER"]
    assert result["trades"][1]["pnl"] > 0


def test_wiped_out_account_opens_no_new_positions():
    df = short_then_rally()
    df.loc[len(df) - 5, "SMC_Signal"] = 1   # later buy signal
    df.loc[len(df) - 2, "SMC_Signal"] = -1  # later short signal
    result = main.simulate_broker(df, CAPITAL)
    assert_solvent(result)
    assert [t["type"] for t in result["trades"]] == ["SHORT", "COVER (MARGIN CALL)"]


# ── Long side ────────────────────────────────────────────────────────────────

def test_long_equity_curve_includes_position_value():
    # Before the fix, a long's mark-to-market dropped the shares' cost basis, so the
    # curve read ~$1k on a ~$11k account (and went negative on any losing long).
    df = make_bars([10.0, 10.0, 11.0, 12.0, 11.5], [0, 1, 0, 0, 0])
    result = main.simulate_broker(df, CAPITAL)

    assert_solvent(result)
    curve = [p["equity"] for p in result["equity_curve"]]
    assert curve[2] == pytest.approx(11_000, rel=0.01)
    assert curve[3] == pytest.approx(12_000, rel=0.01)
    assert result["account_state"]["max_drawdown_pct"] < 5


def test_long_into_worthless_stock_cannot_go_negative():
    # Leftover cash after the buy is fractions of a cent; the $1 exit commission
    # would have pushed the account below zero.
    df = make_bars([1.0, 1.0, 0.5, 0.00001], [0, 1, 0, 0])
    result = main.simulate_broker(df, CAPITAL)
    assert_solvent(result)
    assert result["trades"][-1]["type"] == "SELL (CLOSE)"


def test_short_stop_out_also_applies_to_forex():
    closes = [1.10, 1.10] + list(np.linspace(1.12, 2.6, 40))
    df = make_bars(closes, [0, -1] + [0] * 40)
    result = main.simulate_broker(df, CAPITAL, asset_class="forex", ticker="EURUSD=X")
    assert_solvent(result)
    assert "COVER (MARGIN CALL)" in [t["type"] for t in result["trades"]]


# ── Full pipeline: compute_sma_only -> compute_smc_signals -> simulate_broker ─

def test_pipeline_reproduction_daily_uptrend():
    # Seed 0: SMC signals short into a multi-year uptrend. The old engine ended
    # at net_equity -4594.29 after 6 trades.
    result = run_pipeline(random_walk_bars(seed=0))
    assert_solvent(result)
    assert "COVER (MARGIN CALL)" in [t["type"] for t in result["trades"]]


@pytest.mark.parametrize("seed", range(20))
@pytest.mark.parametrize("sl_tp", [(0, 0), (5, 10)])
def test_pipeline_equity_never_negative(seed, sl_tp):
    stop_loss_pct, take_profit_pct = sl_tp
    result = run_pipeline(random_walk_bars(seed), stop_loss_pct=stop_loss_pct,
                          take_profit_pct=take_profit_pct)
    assert_solvent(result)


# ── API: the reported request, served from a fixed DataFrame ────────────────

def test_backtest_endpoint_msft_1d_offline(monkeypatch):
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    fixed = random_walk_bars(seed=0)
    monkeypatch.setattr(main, "fetch_market_data", lambda ticker, interval: fixed.copy())
    monkeypatch.setattr(main, "SUPABASE_JWT_SECRET", "test-secret")
    token = jwt.encode({"sub": "test-user"}, "any-key", algorithm="HS256")

    with TestClient(main.app) as client:
        resp = client.get(
            "/api/backtest",
            params={"ticker": "MSFT", "interval": "1d", "asset_class": "stocks"},
            headers={"Authorization": f"Bearer {token}"},
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert_solvent(body)
    assert body["account_state"]["starting_capital"] == CAPITAL
