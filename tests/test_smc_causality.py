"""compute_smc_signals must not look ahead.

Swing points come from a centred rolling window, which reads ``window // 2``
bars past the swing bar. A swing may only feed BOS/CHoCH, order blocks and
SMC_Signal once those bars have closed. Otherwise a backtest (which fills at
the signal bar's close) trades on prices it could not have seen yet.

Causality check: the value at bar t must be the same whether the frame ends
at t or carries on past it.
"""

import numpy as np
import pandas as pd
import pytest

import main

SMA_FAST = 10

# Every column that feeds, or reports, the trading decision at bar t.
# SMC_SwingHigh / SMC_SwingLow are deliberately absent: they label the swing
# bar itself and are only known `window // 2` bars later.
CAUSAL_COLUMNS = ["SMC_Signal", "Execution_Reason", "SMC_BOS_Bull", "SMC_BOS_Bear", "SMC_CHoCH"]


def swinging_bars(seed=0, n=300, period=60, amp=5.0, vol=0.8):
    """Deterministic oscillating OHLC series: regular swings, breaks and retests.

    These parameters give both buy and sell signals. Under the old
    shift(1) swing logic, 6 of the 300 bars change signal when the frame is
    truncated after them.
    """
    rs = np.random.RandomState(seed)
    i = np.arange(n)
    close = 100 + amp * np.sin(2 * np.pi * i / period) + np.cumsum(vol * rs.standard_normal(n))
    open_ = np.concatenate([[close[0]], close[:-1]]) + 0.5 * vol * rs.standard_normal(n)
    wick = np.abs(vol * rs.standard_normal(n))
    return pd.DataFrame({
        "Date": pd.bdate_range("2020-01-01", periods=n),
        "Open": open_,
        "High": np.maximum(open_, close) + wick,
        "Low": np.minimum(open_, close) - wick,
        "Close": close,
        "Volume": 1_000_000,
    })


def _row(frame, t):
    return {c: frame[c].iloc[t] for c in CAUSAL_COLUMNS}


@pytest.fixture(scope="module")
def bars():
    return swinging_bars()


@pytest.fixture(scope="module")
def full(bars):
    out, _ = main.compute_smc_signals(bars, SMA_FAST)
    return out


def test_fixture_produces_buy_and_sell_signals(full):
    # Guard against a vacuous causality test: all-zero signals are trivially causal.
    counts = full["SMC_Signal"].value_counts()
    assert counts.get(1, 0) >= 3, counts.to_dict()
    assert counts.get(-1, 0) >= 3, counts.to_dict()


def test_signal_at_t_ignores_bars_after_t(bars, full):
    mismatches = []
    for t in range(len(bars)):
        truncated, _ = main.compute_smc_signals(bars.iloc[: t + 1], SMA_FAST)
        got, want = _row(truncated, -1), _row(full, t)
        if got != want:
            mismatches.append((t, got, want))

    assert not mismatches, (
        f"{len(mismatches)} bars change when later bars are removed, first: "
        f"bar {mismatches[0][0]} truncated={mismatches[0][1]} full={mismatches[0][2]}"
    )


def test_rewriting_the_future_leaves_the_past_unchanged(bars, full):
    # For every cut, replace the bars after it with alternating +50% / -40%
    # shocks, which creates and destroys swing points near the cut.
    # Bars 0..cut must not move.
    changed = []
    for cut in range(len(bars) - 1):
        altered = bars.copy()
        future = altered.index > cut
        shock = np.where(np.arange(future.sum()) % 2 == 0, 1.5, 0.6)
        for col in ("Open", "High", "Low", "Close"):
            altered.loc[future, col] = altered.loc[future, col].to_numpy() * shock

        out, _ = main.compute_smc_signals(altered, SMA_FAST)
        if not out.loc[:cut, CAUSAL_COLUMNS].equals(full.loc[:cut, CAUSAL_COLUMNS]):
            changed.append(cut)

    assert not changed, f"rewriting bars after these cuts changed earlier bars: {changed[:10]}"
