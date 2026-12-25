"""Tests for the Streamlit app's shared helpers (`app/lib`).

Importable because `pyproject.toml` puts `app` on pytest's `pythonpath`. Only
`format.py` and `charts.py` are covered here: they are pure (strings in/out,
data in/`go.Figure` out) and hold all the display logic worth pinning.
`lib/data.py` is deliberately not tested directly -- it is a set of one-line
`@st.cache_data` wrappers whose only real content is the `storage.persistence`
readers, and those are tested against a real database in `test_persistence.py`.
"""

import inspect
import re
from datetime import date
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import pytest

from lib import charts
from lib.format import (
    DEFAULT_STALE_AFTER_DAYS,
    NEUTRAL_COLOR,
    RATING_DISPLAY,
    RATING_ORDER,
    STALE_AFTER_DAYS,
    action_label,
    confidence_label,
    format_money,
    format_pct_already_scaled,
    format_percent,
    format_price,
    format_ratio,
    format_score,
    format_signed_percent,
    freshness_label,
    humanize,
    rating_color,
    rating_label,
)


class TestRatingDisplay:
    @pytest.mark.parametrize("rating", RATING_ORDER)
    def test_every_rating_pairs_an_icon_with_words(self, rating: str) -> None:
        # Section 12: never encode Buy/Sell with color alone -- roughly 1 in 12
        # men cannot distinguish the red/green that would otherwise carry it.
        label = rating_label(rating)
        icon, text, _ = RATING_DISPLAY[rating]
        assert icon and icon in label
        assert text in label

    def test_every_rating_has_a_distinct_icon_direction(self) -> None:
        icons = {RATING_DISPLAY[r][0] for r in RATING_ORDER}
        assert len(icons) == len(RATING_ORDER)  # legible without color

    def test_unknown_and_missing_ratings_degrade(self) -> None:
        assert rating_label(None) == "—"
        assert rating_label("") == "—"
        assert "Weird Thing" in rating_label("weird_thing")

    def test_color_is_decoration_with_a_neutral_fallback(self) -> None:
        assert rating_color("buy").startswith("#")
        assert rating_color(None) == NEUTRAL_COLOR
        assert rating_color("nonsense") == NEUTRAL_COLOR
        # The fallback must be distinguishable from every real verdict, or an
        # unrated row would silently read as one of them.
        assert NEUTRAL_COLOR not in {color for _, _, color in RATING_DISPLAY.values()}

    def test_action_labels_pair_icon_and_word(self) -> None:
        for action in ("add", "hold", "trim", "sell"):
            label = action_label(action)
            assert any(ch in label for ch in "▲■▼")
            assert label.split(" ", 1)[1]
        assert action_label(None) == "—"


class TestNumberFormatting:
    def test_none_is_always_an_em_dash_not_a_zero(self) -> None:
        # A missing number must never render as 0 -- that is a different claim.
        assert format_price(None) == "—"
        assert format_money(None) == "—"
        assert format_percent(None) == "—"
        assert format_signed_percent(None) == "—"
        assert format_score(None) == "—"
        assert format_ratio(None) == "—"
        assert format_pct_already_scaled(None) == "—"

    def test_price_and_money(self) -> None:
        assert format_price(1234.567) == "$1,234.57"
        assert format_money(1234.567) == "$1,235"

    def test_percent_and_signed_percent(self) -> None:
        assert format_percent(0.1534) == "15.3%"
        assert format_signed_percent(0.1534) == "+15.3%"
        assert format_signed_percent(-0.04) == "-4.0%"

    def test_pct_already_scaled_does_not_multiply_by_100(self) -> None:
        # The bug this guards against: compute_breadth's "share, 0-100" (e.g.
        # 62.0) fed through format_percent's *100 convention would render as
        # the nonsensical "6200.0%".
        assert format_pct_already_scaled(62.0) == "62.0%"
        assert format_pct_already_scaled(62.0421, digits=2) == "62.04%"

    def test_score_and_ratio_digits(self) -> None:
        assert format_score(87.34) == "87.3"
        assert format_score(87.34, digits=0) == "87"
        assert format_ratio(0.7812) == "0.78"

    def test_humanize(self) -> None:
        assert humanize("strong_buy") == "Strong Buy"
        assert humanize(None) == "—"


class TestMissingNumbersFromDataFrames:
    """A NaN out of a pandas frame must read as "—", exactly like a None.

    These formatters are handed cells out of frames built from database reads,
    and pandas decides how a SQL NULL arrives from the *whole column's* dtype:
    an all-NULL column stays `object` and yields None, but one real value makes
    it float64 and yields NaN. Every test above passes None directly, which is
    why "Macro tone: nan" sat on the live demo's Home page next to a correctly
    dashed "Breadth: —" -- the only difference between the two was that some
    other row happened to have a macro reading.
    """

    def test_a_partly_filled_column_yields_nan_not_none(self) -> None:
        # Pin the mechanism itself, so this stays a real scenario and not a
        # hand-written NaN that no production path actually produces.
        frame = pd.DataFrame({"all_null": [None, None], "partly_null": [0.5, None]})
        assert frame["all_null"].iloc[-1] is None
        assert pd.isna(frame["partly_null"].iloc[-1])
        assert frame["partly_null"].iloc[-1] is not None

    def test_every_formatter_renders_nan_as_an_em_dash(self) -> None:
        missing = pd.DataFrame({"v": [1.0, None]})["v"].iloc[-1]
        assert format_score(missing) == "—"
        assert format_percent(missing) == "—"
        assert format_pct_already_scaled(missing) == "—"
        assert format_signed_percent(missing) == "—"
        assert format_price(missing) == "—"
        assert format_money(missing) == "—"
        assert format_ratio(missing) == "—"

    def test_a_partly_filled_text_column_reaches_humanize_as_a_float(self) -> None:
        """The same dtype hazard, one column type over -- and it crashed a page.

        The numeric case above is "NaN renders as nan instead of an em dash".
        The text case is worse: a partly-filled *text* column carries its NULLs
        as `float("nan")`, which is truthy, so `.replace` on it raises and takes
        the whole page down.

        The trigger is the same asymmetry, and it is just as counter-intuitive
        here: an all-NULL column stays `object` and hands back a clean `None`,
        while one real value promotes the column and hands back NaN. So a news
        feed of only Tier-3 macro stories -- `matched_theme` NULL throughout --
        renders fine, and adding a single themed Tier-2 story to it is what
        breaks the Home page with "'float' object has no attribute 'replace'".

        Iterated with `itertuples`, because that is how the page reads it, and a
        hand-written `float("nan")` would not prove the path exists.
        """
        macro_only = pd.DataFrame({"title": ["Payrolls beat"], "matched_theme": [None]})
        mixed = pd.DataFrame(
            {"title": ["Payrolls beat", "Chips rally"], "matched_theme": [None, "semiconductors"]}
        )
        # Pin the mechanism itself, not just its symptom.
        assert next(macro_only.itertuples()).matched_theme is None
        promoted = next(mixed.itertuples()).matched_theme
        assert promoted is not None and pd.isna(promoted) and bool(promoted)

        assert humanize(next(macro_only.itertuples()).matched_theme) == "—"
        assert humanize(promoted) == "—"
        assert humanize(list(mixed.itertuples())[1].matched_theme) == "Semiconductors"

    def test_infinities_are_missing_too(self) -> None:
        # There is no honest way to print an infinite price or percentage.
        for value in (float("inf"), float("-inf")):
            assert format_price(value) == "—"
            assert format_percent(value) == "—"
            assert format_score(value) == "—"

    def test_nan_confidence_is_unknown_not_thin(self) -> None:
        # NaN compares False against every threshold, so an unguarded NaN falls
        # through to the most alarming band and renders "thin coverage (nan%)".
        missing = pd.DataFrame({"v": [90.0, None]})["v"].iloc[-1]
        assert confidence_label(missing) == "coverage unknown"


class TestFreshness:
    def test_never_run_is_distinct_from_stale(self) -> None:
        # Section 12: an empty pipeline and a day-old one must not look alike.
        assert freshness_label(None) == "never run"
        assert freshness_label(date(2026, 7, 20), today=date(2026, 7, 27)) == "7 days ago"

    def test_today_and_yesterday_read_naturally(self) -> None:
        today = date(2026, 7, 27)
        assert freshness_label(today, today=today) == "today"
        assert freshness_label(date(2026, 7, 26), today=today) == "yesterday"

    def test_future_date_is_shown_literally(self) -> None:
        assert freshness_label(date(2026, 8, 1), today=date(2026, 7, 27)) == "2026-08-01"


class TestConfidence:
    def test_bands_are_worded_not_bare_numbers(self) -> None:
        assert "good" in confidence_label(90)
        assert "partial" in confidence_label(60)
        assert "thin" in confidence_label(20)
        assert confidence_label(None) == "coverage unknown"

    def test_band_boundaries(self) -> None:
        assert "good" in confidence_label(80)
        assert "partial" in confidence_label(79.9)
        assert "partial" in confidence_label(50)
        assert "thin" in confidence_label(49.9)


class TestStalenessThresholdsAgreeAcrossFrontEnds:
    """The two front ends must call the same source behind at the same age.

    `STALE_AFTER_DAYS` is written twice -- once in `app/lib/format.py` for
    Streamlit and once in `frontend/src/lib/format.ts` for the SPA -- because
    neither language can import the other, and shipping presentation thresholds
    through the read API would couple its contract to one client's rendering.
    That is the same trade `RATING_DISPLAY` makes, and it carries the same risk:
    an edit to one table and not the other, which nothing else would catch. Both
    front ends render the same freshness strip over the same `/health` response,
    so the drift would show up as a source marked behind in one and not in the
    other.

    Parsed out of the TypeScript rather than restated here, so this compares the
    two shipped tables instead of pinning a third copy.
    """

    @staticmethod
    def _typescript_table() -> tuple[dict[str, int], int]:
        source = (
            Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "format.ts"
        ).read_text()
        body = source.split("export const STALE_AFTER_DAYS: Record<string, number> = {", 1)[1]
        body = body.split("};", 1)[0]
        table = {name: int(days) for name, days in re.findall(r"(\w+):\s*(\d+)\s*,", body)}
        fallback = re.search(r"DEFAULT_STALE_AFTER_DAYS\s*=\s*(\d+)", source)
        assert fallback is not None, "the TypeScript fallback threshold was renamed"
        return table, int(fallback.group(1))

    def test_the_two_tables_are_identical(self) -> None:
        typescript, fallback = self._typescript_table()
        assert typescript, "parsed nothing out of format.ts -- the table was restructured"
        assert typescript == STALE_AFTER_DAYS
        assert fallback == DEFAULT_STALE_AFTER_DAYS

    def test_every_source_the_health_endpoint_reports_has_a_threshold(self) -> None:
        # `read_data_freshness` decides what the strip shows. A source added
        # there and not here silently falls back to the weekly default, which
        # for a daily job means it is never marked behind.
        from quantpulse.storage.persistence import read_data_freshness

        reported = set(
            re.findall(r'"(\w+)":\s*session\.scalars', inspect.getsource(read_data_freshness))
        )
        assert reported, "could not read the freshness sources out of persistence"
        missing = reported - set(STALE_AFTER_DAYS)
        assert not missing, f"no staleness threshold for {sorted(missing)}"


class TestCharts:
    def _ohlcv(self, n: int = 30) -> pd.DataFrame:
        idx = pd.date_range("2026-01-01", periods=n, freq="B")
        close = pd.Series(range(100, 100 + n), dtype=float)
        return pd.DataFrame(
            {
                "date": idx,
                "open": close * 0.99,
                "high": close * 1.01,
                "low": close * 0.98,
                "close": close,
                "volume": 1_000_000,
            }
        )

    def test_empty_figure_carries_an_explanation(self) -> None:
        fig = charts.empty_figure("nothing here")
        assert fig.layout.annotations[0].text == "nothing here"

    def test_no_title_does_not_leave_an_undefined_title(self) -> None:
        # Plotly renders the literal string "undefined" if handed title=None.
        fig = charts.empty_figure()
        assert fig.layout.title.text is None

    def test_title_is_applied_when_given(self) -> None:
        fig = charts.allocation_pie({"Tech": 0.6, "Energy": 0.4}, title="By sector")
        assert fig.layout.title.text == "By sector"

    def test_interval_whisker_draws_the_bar_the_tick_and_zero(self) -> None:
        fig = charts.interval_whisker(1.40, 0.68, 2.35)
        assert fig is not None
        # Four line shapes: the drawn domain, the interval bar, the zero
        # hairline and the point tick. The zero hairline is the one that makes
        # the picture mean anything, so it must be there even when the interval
        # is nowhere near it.
        verticals = [s for s in fig.layout.shapes if s.y0 != s.y1]
        assert 0.0 in {shape.x0 for shape in verticals}, "no zero reference drawn"
        assert 1.40 in {shape.x0 for shape in verticals}, "no point estimate drawn"
        bar = [s for s in fig.layout.shapes if s.y0 == s.y1 and s.line.width > 1]
        assert (bar[0].x0, bar[0].x1) == (0.68, 2.35)

    def test_interval_whisker_domain_always_contains_zero(self) -> None:
        # An interval far from zero must still be drawn *against* zero, or the
        # bar floats with no reference and says nothing.
        fig = charts.interval_whisker(5.0, 4.0, 6.0)
        assert fig is not None
        low, high = fig.layout.xaxis.range
        assert low < 0.0 < high

    def test_interval_whisker_goes_quiet_when_it_straddles_zero(self) -> None:
        # The colour change is redundant with the caption beside it, never the
        # only cue -- but a result that has not been distinguished from luck
        # must not be drawn as confidently as one that has.
        confident = charts.interval_whisker(1.40, 0.68, 2.35)
        inconclusive = charts.interval_whisker(0.40, -0.60, 1.35)
        assert confident is not None and inconclusive is not None

        def tick_color(fig: go.Figure) -> str:
            ticks = [s for s in fig.layout.shapes if s.y0 != s.y1 and s.x0 != 0.0]
            return ticks[0].line.color

        assert tick_color(confident) != tick_color(inconclusive)

    @pytest.mark.parametrize(
        "point,low,high",
        [(1.0, None, 2.0), (1.0, 0.5, None), (None, 0.5, 2.0), (1.0, float("nan"), 2.0)],
    )
    def test_interval_whisker_declines_to_invent_endpoints(
        self, point: float | None, low: float | None, high: float | None
    ) -> None:
        # A run too short to bootstrap has no interval. Drawing a bar anyway
        # would be the one thing this whole page exists to prevent, so the
        # builder returns None and the caller shows the caption alone.
        assert charts.interval_whisker(point, low, high) is None

    def test_price_chart_has_candles_and_overlays(self) -> None:
        bars = self._ohlcv()
        fig = charts.price_chart(bars, overlays={"SMA 10": bars["close"].rolling(10).mean()})
        kinds = [trace.type for trace in fig.data]
        assert "candlestick" in kinds
        assert "scatter" in kinds

    def test_price_chart_draws_support_resistance_levels(self) -> None:
        # Section 8 asks for "price chart with indicators"; the chart drew two
        # moving averages while the support/resistance detector sat unused.
        levels = pd.DataFrame({"level": [95.0, 110.0], "touches": [3, 5]})
        fig = charts.price_chart(self._ohlcv(), levels=levels)
        drawn = [shape for shape in fig.layout.shapes if shape.type == "line"]
        assert len(drawn) == 2
        assert {round(shape.y0, 2) for shape in drawn} == {95.0, 110.0}
        # The touch count is what separates a real level from a coincidence, so
        # it has to be on screen rather than implied.
        annotations = " ".join(a.text for a in fig.layout.annotations)
        assert "3 touches" in annotations and "5 touches" in annotations

    def test_price_chart_without_levels_draws_none(self) -> None:
        fig = charts.price_chart(self._ohlcv())
        assert not [shape for shape in fig.layout.shapes if shape.type == "line"]

    def test_price_chart_without_data_explains_itself(self) -> None:
        fig = charts.price_chart(pd.DataFrame())
        assert "No price history" in fig.layout.annotations[0].text

    def test_radar_drops_missing_categories_rather_than_zeroing_them(self) -> None:
        # A missing sentiment score is not a *bad* sentiment score; plotting it
        # at the origin would say the opposite of what the data says.
        fig = charts.subscore_radar(
            {"technical": 80.0, "fundamental": 60.0, "sentiment": None, "momentum": 70.0}
        )
        assert "Sentiment" not in list(fig.data[0].theta)
        assert "Technical" in list(fig.data[0].theta)

    def test_radar_closes_the_polygon(self) -> None:
        fig = charts.subscore_radar({"a": 10.0, "b": 20.0, "c": 30.0})
        theta = list(fig.data[0].theta)
        assert theta[0] == theta[-1]

    def test_radar_needs_three_categories(self) -> None:
        fig = charts.subscore_radar({"a": 10.0, "b": 20.0})
        assert "Not enough scored categories" in fig.layout.annotations[0].text

    def test_horizon_offsets_are_trading_days_not_calendar_days(self) -> None:
        # Every horizon in the project counts trading sessions -- (5, 20, 63,
        # 252) is a week/month/quarter/year of *sessions*. Adding them as
        # calendar days (what this used to do) drew the one-year forecast at
        # roughly the eight-month mark: 114 days early, against real price
        # history on the same axis.
        anchor = pd.Timestamp("2026-08-04")  # a Tuesday, a real NYSE session
        five, twenty, quarter, year = charts.horizon_dates(anchor, [5, 20, 63, 252])

        assert five == pd.Timestamp("2026-08-11")
        assert twenty == pd.Timestamp("2026-09-01")
        # 252 sessions is a calendar year, not 252 calendar days.
        assert 360 <= (year - anchor).days <= 372
        assert (year - anchor).days - 252 > 100  # the size of the old error
        # Strictly increasing, strictly after the anchor, and every point is a
        # real trading day (no weekend/holiday markers on the axis).
        assert anchor < five < twenty < quarter < year
        for point in (five, twenty, quarter, year):
            assert point.weekday() < 5

    def test_forecast_fan_places_each_horizon_on_its_real_date(self) -> None:
        forecasts = pd.DataFrame(
            {
                "model_name": ["gbr"] * 2,
                "horizon_days": [5, 252],
                "point_price": [105.0, 130.0],
                "lower_price": [100.0, 90.0],
                "upper_price": [110.0, 180.0],
                "generated_date": [date(2026, 8, 4)] * 2,
            }
        )
        fig = charts.forecast_fan_chart(self._ohlcv(), forecasts, model_name="gbr")
        point_trace = next(t for t in fig.data if t.name == "Forecast")
        far = pd.Timestamp(list(point_trace.x)[-1])
        assert far == charts.horizon_dates(pd.Timestamp("2026-08-04"), [252])[0]
        assert (far - pd.Timestamp("2026-08-04")).days > 350

    def test_forecast_fan_draws_a_band(self) -> None:
        forecasts = pd.DataFrame(
            {
                "model_name": ["gbr"] * 3,
                "horizon_days": [5, 20, 63],
                "point_price": [105.0, 110.0, 120.0],
                "lower_price": [100.0, 101.0, 102.0],
                "upper_price": [110.0, 120.0, 140.0],
                "generated_date": [date(2026, 7, 27)] * 3,
            }
        )
        fig = charts.forecast_fan_chart(self._ohlcv(), forecasts, model_name="gbr")
        names = [t.name for t in fig.data]
        assert "Forecast range" in names
        assert "Forecast" in names

    def test_forecast_fan_without_bounds_omits_the_band(self) -> None:
        forecasts = pd.DataFrame(
            {
                "model_name": ["gbr"],
                "horizon_days": [5],
                "point_price": [105.0],
                "lower_price": [None],
                "upper_price": [None],
                "generated_date": [date(2026, 7, 27)],
            }
        )
        fig = charts.forecast_fan_chart(pd.DataFrame(), forecasts)
        assert "Forecast range" not in [t.name for t in fig.data]

    def test_forecast_fan_unknown_model_says_so(self) -> None:
        forecasts = pd.DataFrame(
            {
                "model_name": ["gbr"],
                "horizon_days": [5],
                "point_price": [105.0],
                "lower_price": [100.0],
                "upper_price": [110.0],
                "generated_date": [date(2026, 7, 27)],
            }
        )
        fig = charts.forecast_fan_chart(pd.DataFrame(), forecasts, model_name="arima")
        assert "arima" in fig.layout.annotations[0].text

    def test_allocation_pie_drops_non_positive_slices(self) -> None:
        fig = charts.allocation_pie({"Tech": 0.5, "Energy": 0.5, "Empty": 0.0})
        assert "Empty" not in list(fig.data[0].labels)

    def test_regime_gauge_none_explains_itself(self) -> None:
        fig = charts.regime_gauge(None)
        assert "Market Regime Index" in fig.layout.annotations[0].text

    def test_regime_gauge_shows_value_and_label(self) -> None:
        fig = charts.regime_gauge(72.5, "risk_on")
        assert fig.data[0].value == pytest.approx(72.5)
        assert fig.data[0].title.text == "Risk On"

    def test_regime_gauge_bands_sit_where_the_label_changes(self) -> None:
        # The green band started at a literal 65 while `market_regime` labels
        # risk-on from 60: on 2026-09-16 a 64.7 was titled "Risk On" with its
        # bar ending in the neutral band. The bands are the label's cutoffs.
        from quantpulse.news_intelligence import market_regime

        steps = charts.regime_gauge(62.0, "risk_on").data[0].gauge.steps
        edges = [tuple(step.range) for step in steps]
        assert edges == [
            (0, market_regime.RISK_OFF_AT),
            (market_regime.RISK_OFF_AT, market_regime.RISK_ON_AT),
            (market_regime.RISK_ON_AT, 100),
        ]

    def test_correlation_heatmap_bounds_the_scale(self) -> None:
        matrix = pd.DataFrame([[1.0, 0.3], [0.3, 1.0]], index=["A", "B"], columns=["A", "B"])
        fig = charts.correlation_heatmap(matrix)
        assert fig.data[0].zmin == -1 and fig.data[0].zmax == 1

    def test_correlation_heatmap_empty(self) -> None:
        fig = charts.correlation_heatmap(pd.DataFrame())
        assert "overlapping price history" in fig.layout.annotations[0].text

    def test_rating_distribution_is_labelled_not_color_only(self) -> None:
        fig = charts.rating_distribution({"buy": 3, "hold": 5})
        labels = list(fig.data[0].x)
        assert any("Buy" in label for label in labels)
        assert any("Strong Sell" in label for label in labels)  # zero-count still listed

    def test_rating_distribution_empty(self) -> None:
        fig = charts.rating_distribution({})
        assert "No ratings" in fig.layout.annotations[0].text

    def test_equity_curve_with_benchmark(self) -> None:
        idx = pd.date_range("2026-01-01", periods=5, freq="ME")
        fig = charts.equity_curve_chart(
            pd.Series([1.0, 1.1, 1.2, 1.15, 1.3], index=idx),
            pd.Series([1.0, 1.05, 1.08, 1.06, 1.1], index=idx),
        )
        assert [t.name for t in fig.data] == ["Strategy", "Benchmark"]

    def test_equity_curve_empty(self) -> None:
        fig = charts.equity_curve_chart(pd.Series(dtype=float))
        assert "No backtest" in fig.layout.annotations[0].text

    def test_figures_are_theme_transparent(self) -> None:
        # Transparent backgrounds let one set of figures work in both the light
        # and dark themes (Section 31) instead of looking wrong in one.
        fig = charts.allocation_pie({"Tech": 1.0})
        assert fig.layout.paper_bgcolor == "rgba(0,0,0,0)"
        assert fig.layout.plot_bgcolor == "rgba(0,0,0,0)"


class TestForecastEdgeCell:
    """The Streamlit forecast table's edge-over-naive column."""

    def test_the_edge_and_its_interval(self) -> None:
        from lib.format import format_edge_cell

        assert format_edge_cell(0.035, -0.009, 0.078) == "+3.5 pts [−0.9, +7.8]"

    def test_no_measured_edge_is_a_dash_not_a_zero(self) -> None:
        from lib.format import format_edge_cell

        assert format_edge_cell(None, None, None) == "—"
        assert format_edge_cell(float("nan"), 0.0, 0.1) == "—"
