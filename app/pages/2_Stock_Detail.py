"""Stock Detail — the per-ticker deep dive (Sections 8, 12 page 3).

Section 8 specifies the contents: price chart with indicators and detected
patterns, a radar of the sub-scores, the forecast fan chart, the
analyst-vs-algorithm comparison, the "what's driving this" news feed, and an
optional LLM narrative. Section 10's chatbot ("answer questions like 'why is
NVDA rated Buy?'") lands here too, for the same reason its own example is
phrased per-stock: the question is about one company, and this is the page
where that company's computed numbers are already on screen.

Three deliberate choices:

* **Every forecast is shown next to its own track record.** Section 7.6:
  "Show the model's own historical hit-rate/accuracy stat *alongside every
  individual forecast* in the UI, not just on a separate backtest page — a
  forecast without its own track record next to it invites more confidence
  than it's earned." So `historical_hit_rate` is a column of the forecast
  table, not a footnote elsewhere.
* **The LLM narrative is strictly optional and visibly so.** With no provider
  configured the section simply doesn't render; nothing else on the page
  changes, which is Section 11's "the core engine has zero dependency on it"
  made visible rather than merely claimed. The chat box below it follows the
  same rule.
* **The summary and the chat box share one grounding.** Both are built from
  the `RatingNarrative` this page assembles once (plus the selected model's
  forecasts for the chat), so the paragraph and the answers cannot cite
  different numbers for the same stock on the same screen.
"""

from typing import Any

import pandas as pd
import streamlit as st

# ruff: noqa: E402 -- the call below must run before the other lib imports
from lib.code_reload import refresh_changed_code

refresh_changed_code()

from lib import charts, data
from lib.brand import PAGE_ICON
from lib.format import (
    confidence_label,
    format_edge_cell,
    format_percent,
    format_price,
    format_ratio,
    format_score,
    format_signed_percent,
    freshness_label,
    humanize,
    rating_label,
)
from lib.glossary import tip
from lib.search import format_choice, search_symbols
from quantpulse.analysis import backtest, forecasting, macro, risk, scoring, smart_money, technical
from quantpulse.analysis.investor_profiles import CATEGORIES
from quantpulse.llm import chatbot
from quantpulse.llm import narrative as llm_narrative
from quantpulse.llm.providers import get_provider

st.set_page_config(page_title="QuantPulse — Stock Detail", page_icon=PAGE_ICON, layout="wide")

# `SCORE_COLUMNS` now lives in `scoring`, beside the `_raw` map it mirrors.
SCORE_COLUMNS = scoring.CATEGORY_SCORE_COLUMNS

# Monte Carlo settings. A quarter ahead is long enough for the fan to visibly
# widen without running past the point the calibration means anything; the path
# count is `forecasting`'s own default, kept explicit so the caption can state it.
_MONTE_CARLO_HORIZON = 63
_MONTE_CARLO_PATHS = 10_000


def render_analyst_comparison(symbol: str, row: pd.Series) -> None:
    """Section 7.4's quantitative rating versus Wall Street consensus panel."""
    st.subheader("Algorithm vs Wall Street")
    consensus = data.analyst_consensus(symbol)
    left, right = st.columns(2)
    left.metric("QuantPulse rating", rating_label(row["rating"]), help=tip("Rating"))
    left.caption(
        f"Composite {format_score(row['composite_score'])} · "
        f"{confidence_label(row['data_confidence'])}"
    )
    if consensus is None:
        right.metric("Analyst consensus", "—")
        right.caption(
            "No analyst estimates stored. They are gathered on the weekly refresh — "
            "the Settings page lists when each dataset last ran."
        )
        return

    counts = {
        "Strong Buy": consensus["strong_buy"],
        "Buy": consensus["buy"],
        "Hold": consensus["hold"],
        "Sell": consensus["sell"],
        "Strong Sell": consensus["strong_sell"],
    }
    total = sum(counts.values())
    leading = max(counts, key=lambda k: counts[k]) if total else "—"
    right.metric("Analyst consensus", leading)
    target = consensus["mean_price_target"]
    right.caption(
        f"{total} analysts · mean target {format_price(target)} · as of {consensus['as_of_date']}"
    )
    st.plotly_chart(charts.sector_bar(counts, title="Analyst rating counts"), width="stretch")


def render_short_interest(symbol: str) -> None:
    """Section 24's short-interest panel — deliberately two readings, not one.

    Section 24 is explicit and emphatic that this signal must not be collapsed
    into a single directional verdict: heavy shorting can mean sophisticated
    money is betting against the company, *or* it can set up a squeeze if
    sentiment turns. `smart_money.py` honours that by keeping short interest out
    of its blended score entirely and returning both readings intact — which
    only means anything if a page shows them, and until now none did.
    """
    reading_row = data.short_interest(symbol)
    reading = None if reading_row is None else smart_money.read_short_interest(reading_row)
    if reading is None or (reading.pct_float_short is None and reading.days_to_cover is None):
        # Say so rather than vanish. Section 24 requires *both* readings be
        # shown, and a section that silently disappears when its source is
        # unconfigured reads as "this stock has no short interest" -- which is
        # a claim, and a false one. The panel and its explanation were built;
        # the data behind them needs a free Finnhub key, and a reader deserves
        # to know that is the reason rather than guessing at one.
        st.subheader("Short interest", help=tip("Short interest"))
        st.caption(
            "No short-interest reading is stored for this symbol. The figures come from "
            "Finnhub, which needs an API key the deployment may not have configured — "
            "**⚙️ Settings** lists which sources are set up. This is an absent source, "
            "not a low short interest."
        )
        return

    st.subheader("Short interest", help=tip("Short interest"))
    left, right = st.columns(2)
    left.metric(
        "% of float short",
        format_percent(reading.pct_float_short / 100.0)
        if reading.pct_float_short is not None
        else "—",
        help=tip("Short interest"),
    )
    right.metric(
        "Days to cover",
        format_ratio(reading.days_to_cover) if reading.days_to_cover is not None else "—",
        help=tip("Days to cover"),
    )
    if reading.elevated:
        st.warning(
            "**Elevated short interest — and that cuts both ways.** It can mean "
            "informed investors are betting against this company. It can equally "
            "set up a **short squeeze**: a crowded short position that has to buy "
            "back quickly if the story improves, which pushes the price *up*. "
            "QuantPulse does not score this as bullish or bearish, because the same "
            "number genuinely supports both readings."
        )
    else:
        st.caption(
            "Short interest is not elevated. Shown as context only — it is "
            "deliberately excluded from the Smart Money score, since the same "
            "figure can be read as bearish conviction or as squeeze potential."
        )


#: Columns of the forecast table, in the order both front ends render them.
_FORECAST_COLUMNS = [
    "horizon_days",
    "Return",
    "point_price",
    "lower_price",
    "upper_price",
    "Hit rate",
    "vs naive",
    "Edge vs naive",
    "Windows",
]
_FORECAST_RENAMES = {
    "horizon_days": "Horizon (days)",
    "point_price": "Target",
    "lower_price": "Low",
    "upper_price": "High",
}


def _forecast_frame(rows: pd.DataFrame) -> Any:
    """The shared Styler for a forecast table.

    These three are dollar prices and must be printed like every other price in
    either front end -- `format_price` here, `formatPrice` in React. Without
    this they render as raw float64 (282.7719 beside 287.08, since Streamlit
    drops trailing zeros): four decimals of precision a forecast does not have,
    ragged column alignment, no currency marker, and a visible disagreement with
    the React page showing "$282.77" for the very same stored row.
    """
    return (
        rows[_FORECAST_COLUMNS]
        .rename(columns=_FORECAST_RENAMES)
        .style.format({"Target": "${:,.2f}", "Low": "${:,.2f}", "High": "${:,.2f}"}, na_rep="—")
    )


_FORECAST_COLUMN_CONFIG = {
    "Hit rate": st.column_config.TextColumn("Hit rate", help=tip("Hit rate")),
    "Low": st.column_config.NumberColumn(
        "Low", help="Lower bound of the forecast range, not a floor."
    ),
    "High": st.column_config.NumberColumn(
        "High", help="Upper bound of the forecast range, not a target."
    ),
    "Edge vs naive": st.column_config.TextColumn(
        "Edge vs naive",
        help="The hit rate minus the naive column's over exactly the same periods, "
        "with its 90% interval in brackets. An interval that includes zero has not "
        "shown any skill. The unit of evidence is the window, not the stock.",
    ),
    "Windows": st.column_config.TextColumn(
        "Windows",
        help="How many distinct out-of-sample periods the two hit rates were "
        "measured over. More is better; a rate from a handful of windows is "
        "an anecdote, not a track record.",
    ),
}


def render_forecast_table(rows: pd.DataFrame) -> None:
    """The horizons that carry a measured accuracy — the default view."""
    if rows.empty:
        st.caption(
            "No horizon for this model has been graded yet, so nothing here has a "
            "measured accuracy. The ungraded forecasts are below."
        )
        return
    st.dataframe(
        _forecast_frame(rows),
        hide_index=True,
        width="stretch",
        column_config=_FORECAST_COLUMN_CONFIG,
    )


def render_forecast_notes(symbol: str, rows: pd.DataFrame) -> None:
    """Render two context sentences per forecast row, matching the React page.

    Both come from `forecasting.describe_edge` / `describe_history_position`,
    which the API also calls, so the two front ends cannot word them apart.
    """

    def value(row: Any, name: str) -> Any:
        v = getattr(row, name, None)
        return None if v is None or (isinstance(v, float) and pd.isna(v)) else v

    lines = []
    for r in rows.itertuples():
        outside = value(r, "outside_own_history")
        notes = [
            forecasting.describe_edge(
                value(r, "edge_vs_naive"), value(r, "edge_ci_low"), value(r, "edge_ci_high")
            ),
            forecasting.describe_history_position(
                symbol,
                int(r.horizon_days),
                value(r, "own_history_percentile"),
                None if outside is None else bool(outside),
            ),
        ]
        text = " ".join(n for n in notes if n)
        if text:
            lines.append(f"- **{int(r.horizon_days)}-day:** {text}")
    if lines:
        st.markdown("\n".join(lines))


def render_ungraded_forecasts(rows: pd.DataFrame) -> None:
    """The horizons with no measured accuracy, deliberately behind a disclosure.

    They were previously in the same table as the graded ones, differing only by
    three dashes -- and they are precisely the rows carrying the largest numbers.
    When this was written every 63- and 252-day forecast was ungraded, the 252-day
    ones averaged +16% and reached +231%, and a reader skimming the table saw
    "+82.2%, target $379.77" set exactly like a figure standing on 154 measured
    windows. The page's own rule (Section 7.6: "a forecast without its own track
    record next to it invites more confidence than it's earned") was satisfied to
    the letter by the dashes and defeated by the typography.

    They are disclosed rather than deleted: the forecast is real, it is the
    model's honest output, and hiding a one-year number a reader came looking for
    would be its own kind of dishonesty. What changes is that it no longer
    borrows the credibility of the rows above it. (Because the 63- and 252-day
    horizons are not published, this appears only when a model is short of
    graded windows at 5 or 20 days.)
    """
    horizons = ", ".join(f"{int(h)}-day" for h in sorted(rows["horizon_days"]))
    with st.expander(f"Show {len(rows)} ungraded horizon(s) — {horizons}", expanded=False):
        st.warning(
            "**These horizons have no measured accuracy at all.** Not a low hit rate — "
            "no hit rate: the model has never been graded over enough independent "
            f"periods at these horizons for a number to mean anything ("
            f"{backtest.MIN_GRADED_WINDOWS} distinct windows are required). Treat what "
            "follows as the model talking, not as a track record."
        )
        st.dataframe(
            _forecast_frame(rows),
            hide_index=True,
            width="stretch",
            column_config=_FORECAST_COLUMN_CONFIG,
        )


def render_monte_carlo(symbol: str, bars: pd.DataFrame) -> None:
    """Section 7.6's Monte Carlo fan chart — simulated paths, not a point forecast.

    Deliberately separate from the stored-forecast fan above, and labelled as a
    different *kind* of answer. The models above each commit to one number per
    horizon; this simulates thousands of random-walk paths calibrated to this
    stock's own history and reports the range they spread into. It is the same
    random-walk-with-drift model `baseline_forecast` uses, executed by
    simulation instead of closed form, which is exactly why it is NOT entered as
    a fourth competing model in the table above — it would be grading the
    baseline against itself under simulation noise.
    """
    if bars.empty or len(bars) < 60:
        return

    prices = bars.rename(columns=str.lower)
    fan = forecasting.monte_carlo_fan_chart(prices, _MONTE_CARLO_HORIZON)
    if fan is None:
        return

    st.subheader("Simulated price paths", help=tip("Monte Carlo fan chart"))
    st.caption(
        f"{_MONTE_CARLO_PATHS:,} random-walk paths over the next "
        f"{_MONTE_CARLO_HORIZON} trading days, calibrated to this stock's own "
        "historical drift and volatility. The shaded band is the middle 90% of "
        "simulated outcomes; it widens with time because uncertainty compounds — "
        "that widening is the message. This is a range of possibilities, not a "
        "prediction, and it assumes the future resembles the past."
    )
    st.plotly_chart(charts.monte_carlo_fan_chart(bars, fan), width="stretch")
    st.caption(
        f"Calibrated on {fan.n_train:,} daily returns "
        f"(drift {fan.mu * 100:.3f}%/day, volatility {fan.sigma * 100:.2f}%/day)."
    )


def render_risk_profile(symbol: str, bars: pd.DataFrame) -> None:
    """Section 7.7's per-name risk block -- volatility, beta, Sortino, VaR.

    `risk.stock_risk_profile` computes all of it in one call and had no caller:
    the Portfolio page shows portfolio-level risk, so a single stock's risk
    numbers existed and were displayed nowhere. Each estimator declines
    independently when its own data floor isn't met, so a short-history name
    yields a partly-filled block rather than fabricated numbers.
    """
    if bars.empty:
        return
    closes = bars.set_index(pd.DatetimeIndex(pd.to_datetime(bars["date"])))["close"]
    returns = risk.to_returns(closes)
    if returns.empty:
        return

    # `universe_panel()`'s 150-day default exists for the Dashboard's
    # one-month sector-rotation read (its own docstring says so) and was never
    # meant to size a beta regression. Borrowing it here meant this page
    # regressed AIZ over 103 shared bars and reported beta 0.46 (R² 0.06),
    # while the React page -- reading the same database through the API's
    # 420-day window -- reported 0.57 (R² 0.07) for the same stock on the same
    # day. Two front ends must not publish different betas, so both now use the
    # longer window, which is also the one the Portfolio page already used.
    #
    # `data.market_series` is the second half of that same rule: it resolves
    # *which* market — the stored S&P 500 index, or the equal-weight proxy when
    # the index has not been backfilled — in one place shared with the Portfolio
    # page, and hands back the label this page prints below, so the number and
    # the sentence describing it cannot disagree.
    market_series = data.market_series()
    market = market_series.returns
    stored_iv = data.options_signals(symbol)
    profile = risk.stock_risk_profile(
        returns,
        market_returns=market if not market.empty else None,
        implied_volatility=None if stored_iv is None else stored_iv.get("atm_implied_volatility"),
    )

    st.subheader("Risk profile", help=tip("Volatility"))
    # Sharpe sits beside Sortino here for the same reason it does on the
    # Portfolio page: `stock_risk_profile` computes both, gated by the identical
    # one-year floor, and showing only one of a matched pair left the more
    # widely recognised ratio computed, served over the API, and displayed
    # nowhere -- while the React page's own caption told the reader it was being
    # withheld for sample-size reasons.
    columns = st.columns(6)
    columns[0].metric(
        "Volatility (ann.)", format_percent(profile.volatility.historical), help=tip("Volatility")
    )
    columns[1].metric(
        "Implied vol",
        format_percent(profile.volatility.implied),
        help=tip("Implied volatility"),
    )
    columns[2].metric(
        "Beta",
        format_ratio(profile.beta.beta) if profile.beta else "—",
        help=tip("Beta"),
    )
    columns[3].metric("Sharpe", format_ratio(profile.sharpe), help=tip("Sharpe ratio"))
    columns[4].metric("Sortino", format_ratio(profile.sortino), help=tip("Sortino ratio"))
    columns[5].metric(
        "Daily VaR 95%",
        format_percent(profile.value_at_risk.var) if profile.value_at_risk else "—",
        help=tip("Value at Risk"),
    )
    notes = [f"Measured on {profile.n_observations} daily returns."]
    # Two absent ratios need the same plain explanation VaR already gets, or a
    # pair of dashes reads as a glitch rather than as "the sample cannot support
    # this". They share one floor, so they appear and vanish together.
    ratio_floor = risk.min_ratio_observations(risk.TRADING_DAYS_PER_YEAR)
    if profile.sortino is None and profile.n_observations < ratio_floor:
        notes.append(
            f"Sharpe and Sortino need about a year of history ({ratio_floor} daily returns) "
            "before they mean anything — a ratio of average return to risk is far noisier "
            "than either number on its own, so they are left blank rather than shown as noise."
        )
    if profile.beta is not None and profile.beta.r_squared is not None:
        notes.append(
            f"Beta is measured against {market_series.label}, R² = {profile.beta.r_squared:.2f}."
        )
    if profile.volatility.implied_premium is not None:
        direction = "more" if profile.volatility.implied_premium > 0 else "less"
        notes.append(
            f"Options are pricing **{direction}** movement than this stock has recently "
            f"delivered ({format_signed_percent(profile.volatility.implied_premium)} spread) — "
            "a spread between two volatilities, not a direction."
        )
    st.caption(" ".join(notes))


def render_macro_overlay(sector: str | None) -> None:
    """Section 28's targeted commodity/currency overlay for this stock's sector.

    Oil for Energy, gold for Materials, the dollar for the sectors dominated by
    multinationals earning abroad -- and a flat zero for every other sector, on
    purpose ("a small biotech doesn't care about oil prices"). The series were
    ingested nightly from the start and `commodity_overlay_adjustment` was
    called by nothing, so the overlay existed only as a function.
    """
    sensitivities = macro.SECTOR_COMMODITY_SENSITIVITY.get(sector or "")
    if not sensitivities:
        return

    moves = {
        series: change
        for series in sensitivities
        if (change := macro.pct_change(data.macro_series(series))) is not None
    }
    if not moves:
        return
    adjustment = macro.commodity_overlay_adjustment(sector, moves)

    st.subheader("Macro overlay", help=tip("Sector macro overlay"))
    tone = "tailwind" if adjustment > 0 else "headwind" if adjustment < 0 else "neutral"
    st.markdown(
        f"**{sector}** is exposed to "
        + ", ".join(f"{humanize(series)} ({change:+.1f}%)" for series, change in moves.items())
        + f" over the last ~3 months — a **{tone}** of {adjustment:+.2f} on a -1 to +1 scale."
    )
    st.caption(
        "Applied only to the sectors these series genuinely move: oil for "
        "Energy, metals for Materials, the dollar for sectors dominated by multinationals "
        "earning abroad. Every other sector gets exactly zero rather than a small "
        "meaningless nudge. This is context, not part of the composite score."
    )


def _none_if_nan(value: object) -> float | None:
    return None if pd.isna(value) else float(value)  # type: ignore[arg-type]


def rating_narrative(symbol: str, row: pd.Series) -> llm_narrative.RatingNarrative:
    """The rating context both the summary paragraph and the chat box are grounded in.

    Built once and shared deliberately: if the chat could see a different set of
    numbers than the paragraph above it, the two could contradict each other on
    the same screen.
    """
    return llm_narrative.RatingNarrative(
        symbol=symbol,
        rating=row["rating"],
        composite_score=float(row["composite_score"]),
        sub_scores={
            category: _none_if_nan(row[SCORE_COLUMNS[category]]) for category in CATEGORIES
        },
        percentile_rank=_none_if_nan(row["percentile_rank"]),
        data_confidence=_none_if_nan(row["data_confidence"]),
        as_of=row["date"],
    )


def render_why_this_rating(sub_scores: dict[str, float | None], row: pd.Series) -> None:
    """Which categories moved this rating, and which worked against it (Section 10).

    The radar shows seven numbers and leaves the reader to work out which of
    them mattered. This says it, and it is an attribution rather than a guess:
    the composite is a weighted mean, so it decomposes exactly, and the
    contributions printed here sum to `composite - 50`.

    The sentence is built by `scoring.describe_composite` rather than here, so
    this page and the React one cannot word the same explanation differently.
    """
    explained = scoring.explain_composite(sub_scores, profile=row.get("profile"))
    if explained is None:
        return
    rating = str(row["rating"])
    if rating not in scoring.RATINGS:
        return
    # Only explain the number actually on screen. A stored composite that
    # disagrees with its own sub-scores would otherwise get a confident sentence
    # accounting for a different figure than the one printed above it.
    stored = _none_if_nan(row["composite_score"])
    if stored is not None and abs(stored - explained.composite) > 1e-6:
        return

    st.markdown(f"**Why this rating?** {scoring.describe_composite(explained, rating=rating)}")
    with st.expander("Every category's contribution"):
        st.caption(
            "Weight × (sub-score − 50), in composite points. The weights are "
            "renormalized over the categories that had data, so these add up to "
            f"the composite of {explained.composite:.1f} minus 50."
        )
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Category": scoring.CATEGORY_WORDS.get(c.category, c.category),
                        "Sub-score": c.sub_score,
                        "Weight used": c.effective_weight,
                        "Contribution": c.contribution,
                    }
                    for c in explained.contributions
                ]
            ).style.format(
                {"Sub-score": "{:.1f}", "Weight used": "{:.0%}", "Contribution": "{:+.2f}"}
            ),
            hide_index=True,
            width="stretch",
        )


def forecast_narrative(
    symbol: str, forecast_rows: pd.DataFrame, model_name: str, last_close: float | None
) -> llm_narrative.ForecastNarrative:
    """The forecast context for `model_name` — the same rows the table above renders."""
    selected = forecast_rows[forecast_rows["model_name"] == model_name]
    return llm_narrative.ForecastNarrative(
        symbol=symbol,
        model_name=model_name,
        last_close=last_close,
        horizons=tuple(
            llm_narrative.ForecastHorizon(
                horizon_days=int(item.horizon_days),
                point_return=float(item.point_return),
                point_price=_none_if_nan(item.point_price),
                lower_price=_none_if_nan(item.lower_price),
                upper_price=_none_if_nan(item.upper_price),
                historical_hit_rate=_none_if_nan(item.historical_hit_rate),
            )
            for item in selected.sort_values("horizon_days").itertuples()
        ),
    )


def render_narrative(context: llm_narrative.RatingNarrative) -> None:
    """Section 11's optional "why this rating" paragraph — absent when no LLM is set up."""
    if get_provider() is None:
        return
    st.subheader("Plain-English summary")
    st.caption(
        "Generated by the optional LLM layer from the numbers above — it narrates "
        "them, it does not compute or add any."
    )
    with st.spinner("Narrating…"):
        text = llm_narrative.explain_rating(context)
    if text:
        st.info(text)
    else:
        st.caption("The LLM layer is configured but did not return a summary this time.")


def render_sentiment_narrative(symbol: str, row: pd.Series, news: pd.DataFrame) -> None:
    """Section 11 use 2 -- plain English on what moved this stock's sentiment score.

    `narrative.explain_sentiment_move` was built and called by nothing. It sits
    directly under the headline feed it summarizes, so a reader can check the
    summary against the same articles rather than taking it on trust, and it
    reports the polarities FinBERT already assigned -- Section 11 forbids the
    model re-scoring them, and the prompt says so as well as the grounding
    instruction enforcing it.
    """
    if get_provider() is None or news.empty:
        return
    history = data.sentiment_history(symbol)
    current = _none_if_nan(row.get("sentiment_raw"))
    if current is None and history:
        current = history[0][1]
    if current is None:
        return

    context = llm_narrative.SentimentNarrative(
        symbol=symbol,
        current_score=float(current),
        previous_score=history[1][1] if len(history) > 1 else None,
        mention_volume=history[0][2] if history else int(len(news)),
        as_of=history[0][0] if history else None,
        drivers=tuple(
            llm_narrative.SentimentDriver(
                title=str(item.title or ""),
                event_type=item.event_type,
                sentiment_score=_none_if_nan(item.sentiment_score),
                published_at=item.published_at,
                source=item.source,
            )
            for item in news.itertuples()
            if item.title
        ),
    )
    with st.spinner("Summarizing the coverage…"):
        text = llm_narrative.explain_sentiment_move(context)
    if text:
        st.info(text)
        st.caption(
            "Summarizes the headlines above and the polarity already assigned to each — "
            "the model never scores them itself."
        )


def render_filing_summary(symbol: str) -> None:
    """Section 11 use 4 -- a plain-English read of the latest 10-K/10-Q.

    `narrative.summarize_filing_excerpt` existed with nothing to summarize: no
    part of the pipeline stored filing prose. The document is fetched on demand
    rather than nightly, because a 10-K is several megabytes and a reader opens
    one company at a time.

    The excerpt is the only free-text payload anywhere in the LLM layer, so it
    is the only place source material could contain instruction-like text; the
    context builder frames it as quoted material and the prompt tells the model
    to ignore anything inside it that reads like an instruction.
    """
    if get_provider() is None:
        return
    st.subheader("Latest SEC filing", help=tip("10-K / 10-Q"))
    if not st.button("Summarize the latest 10-K/10-Q", key=f"filing_{symbol}"):
        st.caption(
            "Fetches the most recent annual or quarterly report from SEC EDGAR and "
            "summarizes its Management's Discussion section. Not fetched until asked — "
            "these documents are several megabytes each."
        )
        return

    with st.spinner("Fetching the filing…"):
        excerpt = data.filing_excerpt(symbol)
    if excerpt is None:
        st.caption("No 10-K or 10-Q found for this symbol in the last year.")
        return

    with st.spinner("Summarizing…"):
        text = llm_narrative.summarize_filing_excerpt(llm_narrative.FilingExcerpt(**excerpt))
    if not text:
        st.caption("The LLM layer is configured but did not return a summary this time.")
        return
    st.info(text)
    section = excerpt["section"] or "the opening pages"
    st.caption(
        f"From {symbol}'s **{excerpt['form_type']}** filed {excerpt['filed_date']}, "
        f"{section}. A summary of an excerpt, not of the whole filing — "
        f"[read the original]({excerpt['source_url']})."
    )


def render_chat(symbol: str, context_blocks: list[str]) -> None:
    """Section 10's grounded chat box — absent entirely when no LLM is configured.

    Two things worth knowing about the wiring:

    * **The transcript is keyed per symbol.** `context_blocks` describe exactly
      one company, so carrying an AAPL conversation into NVDA's context is how
      you get a model confidently answering about the wrong stock. Switching the
      symbol picker starts a fresh thread rather than silently re-grounding an
      existing one.
    * **What the box can see is stated, not implied.** `chatbot.answer` is
      instructed to say the app doesn't show something rather than guess, so a
      question about, say, this stock's dividend history will honestly come back
      unanswered — the caption sets that expectation up front instead of leaving
      the user to discover the edges by hitting them.
    """
    if get_provider() is None:
        return
    st.subheader("Ask about this stock", help=tip("Composite score"))
    st.caption(
        f"Grounded strictly in {symbol}'s rating breakdown and stored forecasts above — "
        "it reports those numbers, it never computes new ones, and it will say so rather "
        "than guess when you ask for something the app doesn't hold."
    )

    history_key = f"chat_history_{symbol}"
    conversation: chatbot.Conversation = st.session_state.get(history_key, chatbot.Conversation())

    for turn in conversation.turns:
        with st.chat_message(turn.role):
            st.markdown(turn.content)

    question = st.chat_input(
        f"Ask about {symbol}…",
        key=f"chat_input_{symbol}",
        max_chars=chatbot.MAX_QUESTION_CHARS,
    )
    if question:
        with st.chat_message("user"):
            st.markdown(question)
        with st.chat_message("assistant"):
            with st.spinner("Thinking…"):
                # `conversation` here is the history *before* this question --
                # `answer` takes the new question separately from the transcript.
                reply = chatbot.answer(question, context_blocks, history=conversation)
            answered = reply or (
                "The LLM layer is configured but did not return an answer this time."
            )
            st.markdown(answered)
        st.session_state[history_key] = conversation.with_turn("user", question).with_turn(
            "assistant", answered
        )

    st.caption(chatbot.ADVICE_DISCLAIMER)


def select_symbol(rows: pd.DataFrame) -> str | None:
    """One search box over every listed symbol, not just the scored ones.

    The picker used to offer only the few hundred names the nightly job scores,
    so a company outside them was not merely unranked -- it was unreachable, and
    the page gave no hint that it existed. The catalogue holds about 13,000, and
    searching it costs nothing until someone picks a row.
    """
    # The scored rows are the authority on what is ranked, and the catalogue only
    # adds names it does not already carry. Reading "is this ranked?" from the
    # catalogue instead would make routing depend on two sources agreeing: when
    # they drift -- a stale cache, a database written before the last sync -- a
    # scored stock gets sent down the live path and loses the entire nightly
    # analysis, showing a thin live estimate where a full one exists.
    ranked = rows.reindex(columns=["symbol", "name", "sector"]).assign(coverage="ranked")
    extra = data.catalogue()
    if not extra.empty:
        extra = extra[~extra["symbol"].isin(set(ranked["symbol"]))]
    catalogue = pd.concat([ranked, extra], ignore_index=True) if not extra.empty else ranked

    query = st.text_input(
        "Search any listed company or ticker",
        placeholder="e.g. AAPL, Rocket Lab, RKLB, ASML",
        help="Searches all US-listed symbols, not only the ones in the ranking.",
    )
    matches = search_symbols(catalogue, query, limit=12)
    if not matches:
        st.warning(f"Nothing listed matches “{query}”.")
        return None

    coverage = dict(zip(catalogue["symbol"], catalogue["coverage"], strict=False))
    preselected = st.session_state.get("detail_symbol")
    if not query and preselected in set(catalogue["symbol"]):
        matches = [preselected] + [m for m in matches if m != preselected]

    def label(candidate: str) -> str:
        base = format_choice(catalogue, candidate)
        # Say which are ranked *in the picker*, so the difference is visible
        # before clicking rather than explained afterwards.
        return base if coverage.get(candidate) == "ranked" else f"{base}  ·  not ranked"

    symbol = st.selectbox("Symbol", matches, index=0, format_func=label)
    st.session_state["detail_symbol"] = symbol
    return str(symbol)


def render_on_demand(symbol: str, catalogue: pd.DataFrame) -> None:
    """A symbol outside the ranking, analysed live.

    Everything here is labelled for what it is. The rating is absolute, because
    this stock has no peer group to be in the top decile of; the percentile is a
    *placement* against the stored ranking rather than a rank within it; and the
    categories that cannot be computed from a few seconds of fetching are listed
    as missing rather than quietly scored zero.
    """
    match = catalogue[catalogue["symbol"] == symbol]
    name = str(match["name"].iloc[0]) if not match.empty else None
    sector = (
        str(match["sector"].iloc[0]) if not match.empty and match["sector"].notna().all() else None
    )

    with st.spinner(f"Fetching and analysing {symbol} now…"):
        result = data.on_demand_analysis(symbol, sector)

    if result is None:
        st.error(
            f"**{symbol}** is listed, but no price history came back for it just now. "
            "That usually means it is newly listed, suspended, or the data source is "
            "rate-limiting. Nothing is wrong with your search."
        )
        return

    st.markdown(f"### {symbol} — {name or ''}")
    st.info(
        f"**Computed just now, not part of the ranking.** {symbol} is one of "
        f"{len(catalogue):,} listed symbols the app knows about but does not score "
        "on each refresh, so this was fetched and analysed on the spot. It is not in the "
        "Screener and has no track record here."
    )

    header = st.columns(4)
    header[0].metric(
        "Rating (absolute)",
        rating_label(result.absolute_rating),
        help="Measured against fixed bars, not against peers — this stock is not in a "
        "scored universe, so it has no decile to be in the top of.",
    )
    header[1].metric("Composite", format_score(result.composite_score), help=tip("Composite score"))
    header[2].metric(
        "Would place above",
        "—" if result.percentile_vs_ranked is None else f"{result.percentile_vs_ranked:.0f}%",
        help="Where this score would sit among the ranked universe. A placement, not a "
        "rank: this was scored from a few seconds of fetching, they were scored by a "
        "full refresh pipeline.",
    )
    header[3].metric(
        "Coverage", confidence_label(result.data_confidence), help=tip("Data coverage")
    )
    st.caption(
        f"Prices through {result.as_of} · analysed {result.computed_at:%H:%M} · "
        f"{len(result.prices)} bars · categories used: "
        f"{', '.join(humanize(c) for c in result.covered_categories) or 'none'}"
    )

    bars = result.prices.set_index(pd.DatetimeIndex(pd.to_datetime(result.prices["date"])))
    overlays: dict[str, pd.Series] = {}
    if len(bars) >= 50:
        overlays["SMA 50"] = bars["close"].rolling(50).mean()
    if len(bars) >= 200:
        overlays["SMA 200"] = bars["close"].rolling(200).mean()
    st.plotly_chart(charts.price_chart(bars, overlays=overlays), width="stretch")

    if result.forecasts:
        st.subheader("Forecast")
        st.caption(
            "Horizons are limited to what two years of history can support. There is no "
            "hit rate: grading a forecast needs a stored track record, and this symbol has "
            "none — treat these as unproven."
        )
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Model": f.model_name,
                        "Horizon (days)": f.horizon_days,
                        "Return": format_percent(f.point_return),
                        "Target": format_price(f.point_price),
                        "Low": format_price(f.lower_price),
                        "High": format_price(f.upper_price),
                    }
                    for f in result.forecasts
                ]
            ),
            hide_index=True,
            width="stretch",
        )

    detected = result.patterns_frame()
    if not detected.empty:
        st.subheader("Detected patterns")
        st.dataframe(detected.head(15), hide_index=True, width="stretch")

    if result.notes:
        st.subheader("What is missing, and why")
        for note in result.notes:
            st.markdown(f"- {note}")

    st.caption(
        "Educational/research tool. Not financial advice. Not a registered investment "
        "advisor. Past backtested performance does not guarantee future results."
    )


def main() -> None:
    st.title("One company, every number behind its score")
    rows = data.screener_rows()
    if rows.empty:
        st.info("No scored symbols yet — run `scripts/refresh_data.py` first.")
        return

    symbol = select_symbol(rows)
    if symbol is None:
        return

    scored = rows[rows["symbol"] == symbol]
    if scored.empty:
        # Listed but never scored: everything below reads stored analysis that
        # does not exist for it, so this is a different page, not a degraded one.
        render_on_demand(symbol, data.catalogue())
        return

    row = scored.iloc[0]
    header = st.columns([2, 1, 1, 1])
    header[0].markdown(f"### {symbol} — {row['name'] or ''}")
    header[0].caption(row["sector"] or "Sector unknown")
    header[1].metric("Rating", rating_label(row["rating"]), help=tip("Rating"))
    header[2].metric("Composite", format_score(row["composite_score"]), help=tip("Composite score"))
    header[3].metric(
        "Percentile", format_score(row["percentile_rank"], digits=0), help=tip("Percentile rank")
    )
    st.caption(
        f"{confidence_label(row['data_confidence'])} · scored {freshness_label(row['date'])}"
    )
    # The percentage above says how much of the profile's weight had data behind
    # it. It never says *what* was missing, and between 10 Aug and 14 Sep 2026
    # every one of 503 names was scored with no news sentiment while the only
    # visible trace was that number falling from 90 to 80. Same function the API
    # sends React, so this page and that one cannot describe a score differently.
    st.caption(scoring.describe_composite_coverage(row))

    bars = data.ohlcv(symbol, lookback_days=400)
    overlays: dict[str, pd.Series] = {}
    if not bars.empty and len(bars) >= 50:
        overlays["SMA 50"] = bars["close"].rolling(50).mean()
    if not bars.empty and len(bars) >= 200:
        overlays["SMA 200"] = bars["close"].rolling(200).mean()
    # Section 8's "price chart with indicators": the support/resistance detector
    # was built and drawn nowhere, so the chart carried two moving averages and
    # nothing else. Only levels the market has actually turned at twice or more
    # are returned, so this stays sparse rather than striping the chart.
    levels = (
        technical.find_support_resistance_levels(bars)
        if not bars.empty and len(bars) >= 30
        else None
    )
    # `st.header`, and the only one on this page. Fifteen sections all introduced
    # by the same `st.subheader` is a stack with no first item -- and the price
    # history, which is what a reader opening a stock page came for, was the one
    # section with no heading at all. It matches the React page, where Price is
    # the single raised card and everything after it is a plain section.
    st.header("Price")
    st.plotly_chart(charts.price_chart(bars, overlays=overlays, levels=levels), width="stretch")
    if levels is not None and not levels.empty:
        st.caption(
            f"Dotted lines are **support/resistance** — {len(levels)} price level(s) this "
            "stock has repeatedly turned at, annotated with how many times. A level tested "
            "once is a data point, not a level, so those are not drawn."
        )

    left, right = st.columns(2)
    with left:
        st.subheader("Sub-scores", help=tip("Composite score"))
        sub_scores = {
            category: (
                None
                if pd.isna(row[SCORE_COLUMNS[category]])
                else float(row[SCORE_COLUMNS[category]])
            )
            for category in CATEGORIES
        }
        st.plotly_chart(charts.subscore_radar(sub_scores, name=symbol), width="stretch")
        st.caption(
            "Categories with no data are omitted rather than plotted at zero — "
            "a missing score is not a bad score."
        )
        render_why_this_rating(sub_scores, row)
    with right:
        st.subheader(
            "Detected patterns",
            help=tip(
                "Support and resistance",
                "Chart and candlestick patterns detected geometrically, each with a "
                "confidence score rather than a yes/no verdict.",
            ),
        )
        found = data.patterns(symbol)
        if found.empty:
            st.caption("No chart or candlestick patterns detected in the last 120 days.")
        else:
            display = found.copy()
            display["Pattern"] = display["pattern_type"].map(humanize)
            display["Direction"] = display["direction"].map(humanize)
            st.dataframe(
                display[["date", "Pattern", "Direction", "confidence"]]
                .rename(columns={"date": "Date", "confidence": "Confidence"})
                .style.format({"Confidence": "{:.2f}"}),
                hide_index=True,
                width="stretch",
            )

    st.divider()
    st.subheader("Forecast", help=tip("Monte Carlo simulation"))
    forecast_rows = data.forecasts(symbol)
    forecast_context: llm_narrative.ForecastNarrative | None = None
    if forecast_rows.empty:
        st.caption("No forecasts generated for this symbol yet.")
    else:
        models = sorted(forecast_rows["model_name"].unique())
        model = st.selectbox("Model", models, index=0)
        st.caption(
            "**Hit rate** is this model's own out-of-sample directional accuracy; "
            "**vs naive** is the same measure for a naive random-walk forecast over "
            "the same periods. Read them together — a model at or below the naive "
            "column has not demonstrated any skill. Note `arima` and `baseline` are "
            "near-duplicates by construction (a drifting ARIMA converges to the "
            "random-walk-with-drift null), so the two agreeing is not corroboration."
        )
        # Built from the model the user actually selected, so the chat box below
        # is grounded in the same forecasts the table and fan chart are showing.
        last_close = None if bars.empty else float(bars["close"].iloc[-1])
        generated = pd.Timestamp(forecast_rows["generated_date"].max()).date()
        st.caption(f"Made on **{generated}**, with the prices stored at the time.")
        forecast_context = forecast_narrative(symbol, forecast_rows, model, last_close)
        st.plotly_chart(
            charts.forecast_fan_chart(bars, forecast_rows, model_name=model), width="stretch"
        )
        table = forecast_rows[forecast_rows["model_name"] == model].copy()
        table["Return"] = table["point_return"].map(format_signed_percent)
        # A forecast beyond every move of that length this stock
        # made in the history the model saw is marked where the number is.
        if "outside_own_history" in table:
            beyond = table["outside_own_history"].map(lambda v: v is True or v == 1)
            table.loc[beyond, "Return"] = table.loc[beyond, "Return"] + " · beyond its history"
        # Always paired with the naive null's rate. A hit rate alone is not a
        # skill measure -- on real history the baseline's rate was exactly the
        # fraction of periods that happened to be up, so a bare "53%" reads as
        # modest skill when it is a coin flip, and can even hide a model doing
        # worse than the null it exists to beat (Section 7.6).
        table["Hit rate"] = table["historical_hit_rate"].map(
            lambda v: "—" if pd.isna(v) else format_percent(v, digits=0)
        )
        table["vs naive"] = table["baseline_hit_rate"].map(
            lambda v: "—" if pd.isna(v) else format_percent(v, digits=0)
        )
        # The sample size behind those two percentages. A rate over 40 distinct
        # out-of-sample windows and one over 3 are different claims, and without
        # this column they looked identical.
        table["Edge vs naive"] = [
            format_edge_cell(
                getattr(r, "edge_vs_naive", None),
                getattr(r, "edge_ci_low", None),
                getattr(r, "edge_ci_high", None),
            )
            for r in table.itertuples()
        ]
        table["Windows"] = table.get(
            "hit_rate_windows", pd.Series(index=table.index, dtype="float")
        ).map(lambda v: "—" if pd.isna(v) else f"{int(v)}")
        graded_mask = table["historical_hit_rate"].map(forecasting.is_graded)
        render_forecast_table(table[graded_mask])
        render_forecast_notes(symbol, table[graded_mask])
        ungraded = table[~graded_mask]
        if not ungraded.empty:
            render_ungraded_forecasts(ungraded)
        if graded_mask.any():
            st.caption(
                "**Hit rate** is this model's own out-of-sample directional accuracy at "
                "that horizon — shown next to the forecast, not hidden on another page. "
                "**vs naive** is the same measure for a naive random-walk forecast over "
                "the same periods; a model at or below it has demonstrated no skill. "
                "**Windows** is how many separate historical periods those rates were "
                "measured over."
            )
        st.caption(forecasting.HORIZON_SCOPE_NOTE)

    render_monte_carlo(symbol, bars)

    st.divider()
    render_risk_profile(symbol, bars)

    st.divider()
    render_analyst_comparison(symbol, row)
    render_short_interest(symbol)
    render_macro_overlay(row["sector"])

    st.divider()
    st.subheader("What's driving this", help=tip("Sentiment score"))
    news = data.symbol_news(symbol, limit=10)
    if news.empty:
        # Name which of the two this is. "No articles" reads as a broken feed,
        # and a reader who cannot tell an un-run pipeline from a failed one has
        # no way to judge anything else on the page either.
        st.caption(
            "No Tier-1 articles from the last three weeks mention this company. "
            "Company news is gathered on the weekly refresh — the Settings page lists "
            'when each dataset last ran, and says "never run" if it has not.'
        )
    else:
        for item in news.itertuples():
            title = item.title or "(untitled)"
            headline = f"[{title}]({item.source_url})" if item.source_url else title
            st.markdown(f"**{headline}**")
            event = humanize(item.event_type) if item.event_type else "unclassified"
            st.caption(
                f"{event} · sentiment {format_score(item.sentiment_score, digits=2)} · "
                f"{item.source or 'unknown source'}"
            )
        render_sentiment_narrative(symbol, row, news)

    st.divider()
    render_filing_summary(symbol)

    st.divider()
    rating_context = rating_narrative(symbol, row)
    render_narrative(rating_context)

    st.divider()
    blocks = [llm_narrative.build_rating_context(rating_context)]
    if forecast_context is not None:
        blocks.append(llm_narrative.build_forecast_context(forecast_context))
    render_chat(symbol, blocks)


main()
