"""Backtest / Track Record — the algorithm's own honest history (Sections 7.6, 10, 12).

Section 20 names this the page to lead with, and
Section 7.6 is specific about what makes it credible rather than promotional:
the strategy is compared against a benchmark, costs and a realistic rebalance
cadence are stated rather than assumed away, and the headline Sharpe/CAGR carry
bootstrap confidence intervals so a small-sample lucky streak can't masquerade
as an edge.

So this page leads with the caveats rather than burying them: every metric is
rendered next to its interval where one exists, and where an interval straddles
zero the page says so in words. A track record page that only shows the good
number is worse than no track record page.
"""

import pandas as pd
import streamlit as st
from streamlit.delta_generator import DeltaGenerator

# ruff: noqa: E402 -- the call below must run before the other lib imports
from lib.code_reload import refresh_changed_code

refresh_changed_code()

from lib import charts, data
from lib.brand import PAGE_ICON
from lib.format import format_percent, format_ratio
from lib.glossary import tip
from quantpulse.execution import record
from quantpulse.portfolio.optimization import kelly_position_fraction

st.set_page_config(page_title="QuantPulse — Track Record", page_icon=PAGE_ICON, layout="wide")


def interval_caption(low: float | None, high: float | None, level: float | None) -> str:
    """ "90% CI [0.30, 1.30]" — or an honest note that the run was too short."""
    if low is None or high is None or pd.isna(low) or pd.isna(high):
        return "no confidence interval — the run was too short to bootstrap honestly"
    confidence = f"{level:.0%}" if level and not pd.isna(level) else "CI"
    excludes_zero = low > 0 or high < 0
    verdict = (
        "excludes zero" if excludes_zero else "**straddles zero — not distinguishable from luck**"
    )
    return f"{confidence} CI [{low:.2f}, {high:.2f}] — {verdict}"


def render_position_sizing(latest: pd.Series) -> None:
    """Section 27's fractional-Kelly sizing, derived from this run's own record.

    The rest of this page answers "did the strategy work?". This answers "how
    much would it have been rational to bet on it?", which is the question a
    track record is actually *for*.

    **Sized on return above the benchmark, not on raw return.** Kelly maximizes
    the growth rate of whatever is being bet, and for an active strategy the
    thing being bet is the tilt away from the benchmark -- you could have held
    the benchmark for free. Fed absolute returns instead, this block sized a
    confident position for a run whose CAGR trailed its own buy-and-hold
    benchmark (20.8% against 28.6%): it was measuring the market's return and
    reporting it as the strategy's edge. On excess returns the same arithmetic
    reaches the honest answer by itself, because a strategy with no edge
    produces a non-positive fraction and `kelly_position_fraction` already
    reports that as "do not take this bet at all".

    Shown only when the run supports it: a run with no losing periods has an
    undefined payoff ratio, and a run stored before this was measured carries
    nulls rather than a back-filled guess.
    """
    hit_rate = latest.get("excess_win_rate")
    payoff = latest.get("excess_payoff_ratio")
    if hit_rate is None or payoff is None or pd.isna(hit_rate) or pd.isna(payoff):
        st.divider()
        st.subheader("How much to bet", help=tip("Kelly fraction"))
        st.caption(
            "Not shown for this run. A position size is only meaningful against the "
            "alternative of holding the benchmark, so it needs this strategy's win rate "
            "and payoff **relative to the benchmark** — which runs stored before that was "
            "measured do not carry, and which a run with no losing periods cannot define."
        )
        return

    fraction = kelly_position_fraction(float(hit_rate), float(payoff))
    if fraction is None:
        return

    st.divider()
    st.subheader("How much to bet", help=tip("Kelly fraction"))
    columns = st.columns(3)
    columns[0].metric("Suggested position", format_percent(fraction))
    columns[1].metric("Periods beating benchmark", format_percent(float(hit_rate)))
    columns[2].metric("Excess payoff ratio", format_ratio(float(payoff)))

    if fraction <= 0:
        st.info(
            "The Kelly criterion says **do not take this bet at all** — over this run "
            "the strategy had no edge on the benchmark, so tilting away from simply "
            "holding the benchmark is a losing proposition on average. That is a real "
            "result, not a missing number."
        )
    else:
        st.caption(
            f"A **quarter-Kelly** size: the growth-optimal tilt away from the benchmark "
            f"given that this run beat it in {format_percent(float(hit_rate))} of periods "
            f"at a {format_ratio(float(payoff))} excess payoff ratio, then cut to a "
            "quarter because full Kelly is famously too volatile to live with and is "
            "exquisitely sensitive to an over-estimated edge. Treat it as an upper "
            "bound, not a recommendation — it assumes the future resembles this "
            "backtest, which is exactly the assumption the confidence intervals above "
            "tell you to doubt."
        )


#: What each stored `signal_name` ranked, in the reader's terms. Deliberately
#: free of markdown: it is interpolated inside an already-bold sentence, and a
#: nested `**` renders as literal asterisks. Kept in step with `SIGNAL_LABELS`
#: in `frontend/src/pages/TrackRecord.tsx` -- two front ends describing one
#: limitation differently is how a limitation stops being one.
_SIGNAL_LABELS: dict[str, str] = {
    "momentum_category": "the momentum category of the composite score",
}


def render_what_was_ranked(latest: pd.Series) -> None:
    """Name the signal, and say what it is not.

    This is the correction the page most needed. It described itself as a
    "followed the algorithm's ratings" track record while every stored run was
    ranked by a hand-rolled trailing return, and nothing on screen said
    otherwise — the single most load-bearing page in the project quietly
    testing something other than the thing the project publishes.

    So the signal is named, the gap to the full rating is stated, and the reason
    for the gap is a measured number rather than a principle: the count of days
    of stored composite history, next to the years the window needs.
    """
    signal = latest.get("signal_name")
    label = _SIGNAL_LABELS.get(str(signal), None)
    stored_days = data.composite_history_days()

    if label is None:
        st.warning(
            "**This run does not record what it ranked.** It was stored before the "
            "signal was written down with the result, so treat its numbers as "
            "uninterpretable rather than as a track record of anything in particular. "
            "The next weekly run replaces it with one that says."
        )
        return

    st.info(
        f"**What was ranked: {label}** — `scoring.score_momentum`, the same function "
        "the composite score calls, over the prices available at each rebalance.\n\n"
        "**This is not the full Buy/Sell rating**, and it cannot honestly be yet. Five "
        "of the seven categories — fundamental, analyst, sentiment, industry/macro and "
        "smart money — have only months of stored history, so ranking a 2023 rebalance "
        "by them would mean using 2026 data to pick 2023 stocks. Technical is left out "
        "for a narrower reason: it reads OHLC, and only the closing price is "
        "split-adjusted, so over a multi-year window a stock split would read to every "
        "indicator as a crash.\n\n"
        f"The rating itself becomes testable once the stored composite history spans "
        f"the window. It holds **{stored_days} day(s)** so far, growing by one per "
        "refresh, against the years this backtest covers."
    )


def _render_interval(
    column: DeltaGenerator,
    point: float | None,
    low: float | None,
    high: float | None,
    level: float | None,
) -> None:
    """The interval, drawn and then spelled out.

    Both, on purpose. The sentence is the one that has to be right — a reader
    who cannot see the drawing loses nothing. What the drawing buys is that a
    reader who is skimming cannot skim past the interval, which is the failure
    this page exists to prevent.
    """
    whisker = charts.interval_whisker(point, low, high)
    if whisker is not None:
        column.plotly_chart(whisker, width="stretch", config={"displayModeBar": False})
    column.caption(interval_caption(low, high, level))


def main() -> None:
    st.title("What this would have returned")
    runs = data.backtest_history(limit=20)
    if runs.empty:
        st.info(
            "No backtest has been stored yet. `scripts/refresh_data.py` runs the "
            "cost-aware strategy backtest on its weekly cadence."
        )
        st.markdown(
            """
            When it does run, this page shows:

            - A ranked strategy vs an equal-weight benchmark, with the ranking
              signal named
            - Sharpe, CAGR and max drawdown **with bootstrap confidence intervals**
            - The assumed transaction cost and rebalance cadence, stated explicitly
            """
        )
        return

    latest = runs.iloc[0]
    st.caption(
        f"Most recent run **{latest['run_date']}** covering "
        f"{latest['period_start']} → {latest['period_end']} · "
        f"{latest['cadence']} rebalancing · {int(latest['n_periods'])} periods"
    )
    render_what_was_ranked(latest)

    # `st.header`, not another subheader: the estimate and its interval are the
    # page, and everything below is supporting material for reading them.
    st.header("The estimate, and how sure it is")

    columns = st.columns(4)
    columns[0].metric("Sharpe", format_ratio(latest["sharpe"]), help=tip("Sharpe ratio"))
    _render_interval(
        columns[0],
        latest["sharpe"],
        latest["sharpe_ci_low"],
        latest["sharpe_ci_high"],
        latest["ci_confidence_level"],
    )
    columns[1].metric("CAGR", format_percent(latest["cagr"]), help=tip("CAGR"))
    _render_interval(
        columns[1],
        latest["cagr"],
        latest["cagr_ci_low"],
        latest["cagr_ci_high"],
        latest["ci_confidence_level"],
    )
    columns[2].metric(
        "Max drawdown", format_percent(latest["max_drawdown"]), help=tip("Max drawdown")
    )
    columns[2].caption(
        "deliberately not bootstrapped — a path-dependent extremum has no meaningful "
        "resampled interval"
    )
    columns[3].metric(
        "Win rate",
        format_percent(latest["win_rate"]),
        help=tip("Turnover", "Win rate is the share of rebalance periods that ended positive."),
    )
    columns[3].caption(f"average turnover {format_percent(latest['avg_turnover'])} per rebalance")

    st.caption(
        "The bar under Sharpe and CAGR is that bootstrap interval, and the hairline "
        "crossing it is zero. A bar that overlaps the hairline is a result the data has "
        "not separated from luck; it is drawn grey rather than in the accent to say so."
    )

    st.divider()
    st.subheader("Versus benchmark")
    benchmark_columns = st.columns(2)
    benchmark_columns[0].metric(
        "Strategy CAGR",
        format_percent(latest["cagr"]),
        delta=(
            None
            if pd.isna(latest["benchmark_cagr"]) or pd.isna(latest["cagr"])
            else format_percent(latest["cagr"] - latest["benchmark_cagr"])
        ),
    )
    benchmark_columns[1].metric(
        "Benchmark CAGR", format_percent(latest["benchmark_cagr"]), help=tip("Benchmark")
    )
    st.caption(
        f"Transaction cost assumed: **{format_percent(latest['assumed_txn_cost'], digits=2)}** "
        "per unit of turnover — a conservative bid-ask stand-in. The benchmark is the "
        "**equal-weight** universe, rebalanced daily, which is the comparison that isolates "
        "the signal: this strategy equal-weights the names it picks, so measuring it against "
        "an equal-weight version of the whole universe asks *did ranking help*, with the "
        "weighting scheme held fixed. Against the cap-weighted index it would instead be "
        "measuring the ranking and the equal-weight tilt together, as one number."
    )

    render_position_sizing(latest)

    st.warning(
        "**Read this honestly.** These are backtested, hypothetical results with assumed "
        "costs — not realized returns, and not a prediction. The published snapshot leans "
        "toward survivors: most companies that left the S&P 500 before August 2026 are "
        "missing from it, which flatters the result by an unknown amount. "
        "A confidence interval that straddles zero means the result has not been "
        "distinguished from luck."
    )

    st.divider()
    st.subheader("Run history")
    display = runs.copy()
    st.dataframe(
        display[
            [
                "run_date",
                "period_start",
                "period_end",
                "n_periods",
                "sharpe",
                "cagr",
                "max_drawdown",
                "benchmark_cagr",
                "assumed_txn_cost",
            ]
        ]
        .rename(
            columns={
                "run_date": "Run",
                "period_start": "From",
                "period_end": "To",
                "n_periods": "Periods",
                "sharpe": "Sharpe",
                "cagr": "CAGR",
                "max_drawdown": "Max DD",
                "benchmark_cagr": "Bench CAGR",
                "assumed_txn_cost": "Cost",
            }
        )
        .style.format(
            {
                "Sharpe": "{:.2f}",
                "CAGR": "{:.1%}",
                "Max DD": "{:.1%}",
                "Bench CAGR": "{:.1%}",
                "Cost": "{:.2%}",
            },
            na_rep="—",
        ),
        hide_index=True,
        width="stretch",
    )
    st.download_button(
        "Download run history as CSV",
        runs.to_csv(index=False).encode("utf-8"),
        file_name="quantpulse_backtest_history.csv",
        mime="text/csv",
    )

    render_forward_test()


def render_forward_test() -> None:
    """The other half of the answer to "you fitted that" (Sections 10, 32).

    Everything above this line is a claim about a past that has already
    happened, ranked by one of the composite's seven categories because the
    other five have weeks of stored history rather than years. This section is
    the same question asked forward: a paper account that trades the *published*
    rating, whose every position was chosen before its outcome was known.

    It is written to be honest while it is still short, because it will be short
    for months. The day count is stated before any return, nothing is
    annualised, and a record that has not started says so rather than showing a
    flat line at zero.
    """
    st.divider()
    st.header("Forward test — the same question, asked forward")

    history = data.forward_test_history()
    summary = record.summarise(history)

    if summary.n_snapshots == 0:
        st.info(
            "**Not started.** The forward test paper-trades the published Buy/Sell "
            "rating on Alpaca's paper endpoint (simulated money, real market data and "
            "real fills), and records what the account was worth each day. It runs "
            "only when `ALPACA_API_KEY_ID` and `ALPACA_API_SECRET_KEY` are set — "
            "unset, this section stays empty rather than showing a curve nobody "
            "traded.\n\n"
            "**Why it exists:** the backtest above ranks "
            f"{_SIGNAL_LABELS.get('momentum_category', 'one category')}, not the full "
            "rating, and it cannot rank the full rating until the stored composite "
            f"history spans its window — **{data.composite_history_days()} day(s)** so "
            "far. Forward testing accumulates that history instead of waiting for it."
        )
        return

    age = st.columns(3)
    age[0].metric("Trading days recorded", f"{summary.n_snapshots}")
    age[1].metric("Rebalances", f"{summary.rebalances}")
    age[2].metric("Signal", "the published rating")

    if not summary.is_meaningful:
        st.warning(
            f"**{summary.n_snapshots} of {record.MIN_FORWARD_TEST_DAYS} trading days.** "
            "The numbers below are what actually happened, but this is a start rather "
            "than a track record — treat it as such until the record is longer. "
            "Nothing here is annualised: a good first week, annualised, is a headline "
            "that describes nothing."
        )

    left, right = st.columns(2)
    left.metric(
        "Strategy, total return",
        format_percent(summary.total_return) if summary.total_return is not None else "—",
        help="Total, not annualised, over the window named above.",
    )
    right.metric(
        "S&P 500 over the same window",
        (
            format_percent(summary.benchmark_total_return)
            if summary.benchmark_total_return is not None
            else "—"
        ),
        help="Measured between the first and last days that have a stored index close.",
    )

    curve = history[["run_date", "equity"]].set_index("run_date")
    st.line_chart(curve, height=220)
    st.caption(
        f"Paper account equity, {summary.first_date} to {summary.last_date}. "
        "Equity is read before each run's orders, and orders placed after the close "
        "fill at the next open — so a rebalance day's point is the book being left, "
        "not the one being bought."
    )


main()
