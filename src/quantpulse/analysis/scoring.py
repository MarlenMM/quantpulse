"""Composite scoring & ranking -- the project's core methodology (Section 7.5).

This is where the seven independent category signals become one ranking. It is
deliberately the most carefully-documented module in the repo, because (per
Section 21) this is exactly the place a subtle normalization or data-leakage
mistake silently produces wrong numbers rather than an error.

The pipeline, matching Section 7.5's numbered steps:

1. **Raw sub-score per category.** For the categories with a dedicated scorer,
   that module produces the raw score (`fundamental.score_fundamentals`,
   `analyst_consensus.score_analyst_consensus`, `smart_money.
   compute_smart_money_score`). The remaining categories -- technical,
   momentum/risk-adjusted, Tier-1 sentiment, and the Tier-2 industry tilt --
   are derived here from their underlying data (`score_technical`,
   `score_momentum`, sentiment polarity, `tier2_thematic_tilt`).

2. **Normalize to a 0-100 percentile within the peer universe.** Every
   category -- fundamental included -- is rank-percentiled across the scored
   universe, so all seven arrive on genuinely the same scale. Fundamental's
   sector-relativity (Section 7.5 step 2's "optionally sector-relative for
   fundamentals") is preserved because it is decided upstream in
   `fundamental.py`, which ranks metrics within a sector; percentiling is
   monotonic and cannot disturb that ordering. See `_normalized_subscores` for
   why passing fundamental through unpercentiled -- as this module originally
   did -- made the stated weights differ from the effective ones. Higher always
   means better; a category with no usable data for a symbol stays missing (NaN)
   and simply drops out of that symbol's weighting rather than counting as a zero.

3. **Weighted composite**, using an `InvestorProfile`'s weights (Section 23),
   renormalized over whichever categories had data -- the same coverage
   discipline as `fundamental.py`/`smart_money.py`, so a thinly-covered stock
   isn't penalized with phantom zeros. `data_confidence` (Section 7.5 step 6)
   is the fraction of category weight that had data.

4. **Rating**, default relative (peer-ranked, Section 7.5 step 4): top 10% Strong
   Buy, next 20% Buy, middle 40% Hold, next 20% Sell, bottom 10% Strong Sell.
   An absolute-threshold mode is also supported. In a risk-off market the
   Market Regime Index (Tier 3, Section 7.3) tightens the Strong-Buy cutoff so
   fewer are handed out -- the plan's "market-wide dampening filter."

**On Tier 3 / the Market Regime Index.** A market-wide value is the *same* for
every stock, so after a relative (percentile) normalization it cancels out and
cannot differentiate names -- normalizing it per-stock would be a no-op dressed
up as a signal. So Tier 3 does not enter the per-stock `industry_macro`
sub-score (that captures only the Tier-2 tilt, which genuinely varies by stock);
instead it acts where a market-wide signal belongs, on the rating step, exactly
as Section 7.3 describes. This is the honest reading of Section 22's "don't
treat a relative ranking as an absolute judgment."

**Point-in-time (Section 7.5 step 5).** Every input this module scores must be
data that was actually available as-of the scoring date. This module is pure --
it scores whatever frames it's handed -- so the point-in-time guarantee is the
caller's job (the nightly refresh reads only rows dated <= the as-of date); the
technical/momentum scorers additionally never read a bar past the frame's end.
"""

from collections.abc import Mapping
from dataclasses import dataclass

import numpy as np
import pandas as pd

from quantpulse.analysis import technical
from quantpulse.analysis.investor_profiles import CATEGORIES, InvestorProfile, get_profile

# Column name each category writes to `composite_scores` (Section 13).
#
# Already exported, and `app/pages/1_Screener.py` and `2_Stock_Detail.py` each
# rebuilt their own identical copy anyway -- the duplication that has made the
# two front ends disagree before, hiding in plain sight beside the value it
# duplicates. Both now import this one.
CATEGORY_SCORE_COLUMNS: dict[str, str] = {category: f"{category}_score" for category in CATEGORIES}
# The pre-normalization inputs, carried through to `composite_scores` alongside
# the normalized ones. The normalized columns are cross-sectional percentiles,
# and a rank cannot be turned back into an absolute reading -- so without these
# a stored row can only ever be re-scored in relative mode, whatever
# `rating_mode` a caller asks for later.
CATEGORY_RAW_COLUMNS: dict[str, str] = {category: f"{category}_raw" for category in CATEGORIES}

RATINGS = ("strong_buy", "buy", "hold", "sell", "strong_sell")

#: The one place a rating turns into words a person reads.
#:
#: Exported from here rather than kept privately by each consumer because three
#: copies of a constant is how the two front ends have drifted apart before
#: (Section 22): `portfolio.recommendations` renders these into holding advice,
#: `app.lib.format` pairs each with an icon and a colour for the UI, and
#: `alerting.rules` writes them into a webhook message that no test renders.
#: A rating added to `RATINGS` without a label here raises a `KeyError` at the
#: point of use instead of shipping `strong_buy` verbatim to a reader.
RATING_LABELS: dict[str, str] = {
    "strong_buy": "Strong Buy",
    "buy": "Buy",
    "hold": "Hold",
    "sell": "Sell",
    "strong_sell": "Strong Sell",
}

# Relative-rating percentile cutoffs (Section 7.5 step 4): top 10% / next 20% /
# middle 40% / next 20% / bottom 10%, expressed as the lower percentile bound
# of each rating.
_RELATIVE_CUTOFFS = ((90.0, "strong_buy"), (70.0, "buy"), (30.0, "hold"), (10.0, "sell"))
# Absolute-mode composite-score cutoffs -- an illustrative fixed bar for the
# alternative to peer-ranking (Section 7.5 step 4), tunable like the weights.
#
# These are applied to `_absolute_subscores`' fixed-bar composite, never to the
# peer-ranked one. That distinction is the whole mode: run against percentiled
# inputs -- as this originally was -- the composite is near-uniform on 0-100 by
# construction, so "absolute" cutoffs handed out the same count of Strong Buys
# in a boom and a crash, which is exactly Section 22's "treating a relative
# ranking as an absolute judgment" wearing the opposite label. A test now
# asserts that a universe of uniformly weak names earns no Strong Buys at all,
# however its members rank against each other.
_ABSOLUTE_CUTOFFS = ((75.0, "strong_buy"), (60.0, "buy"), (40.0, "hold"), (25.0, "sell"))

# How far a fully risk-off regime lifts the Strong-Buy percentile cutoff (from
# the top 10% toward the top 5%) -- the modest market-wide dampening filter
# (Section 7.3 Tier 3). Neutral/​risk-on regimes leave the cutoffs untouched.
_MAX_REGIME_STRONG_BUY_LIFT = 5.0
_REGIME_NEUTRAL = 50.0

# Trailing windows (trading days) for the derived technical/momentum scorers.
#
# Public rather than private because `refresh_data`'s backtest ranking signal
# calls `score_momentum` and has to size its own warm-up from the same numbers.
# A second copy over there is precisely how `MARKET_PANEL_DAYS` came to have
# three, and two front ends came to publish two different betas.
MOMENTUM_WINDOW = 126  # ~6 months of risk-adjusted trailing return
# Minimum trailing bars before a risk-adjusted momentum reading is reported at
# all. Raised from 21 (~1 month) to ~3 months, because 21 was low enough to
# produce a confident-looking number out of noise.
#
# This score is a Sharpe-like mean/std ratio, and the standard error of such an
# estimate is roughly 1/sqrt(n): at 21 observations that is ~0.22 in daily
# units, comparable to the entire cross-sectional spread of the signal itself.
# Ranking 500 companies on it is then close to ranking them at random -- while
# the category still counts at full weight toward `data_confidence`, so the
# output looks no less certain than a fully-supported one.
#
# The real cost of the old floor was visible in production: the deployed demo
# had 23 bars of history, cleared the 21-bar floor, and published a "6-month
# risk-adjusted momentum" for all 503 names computed from 22 daily returns --
# which correlated 0.96 with the technical score, i.e. one short-term price
# signal counted twice. 63 bars still errs generous against a 126-bar window,
# but it is past the point where the estimate is dominated by its own noise.
MIN_MOMENTUM_BARS = 63

# Technical-signal saturation bands: a move of this size reads as a maxed-out
# (+/-1) signal before averaging the component tilts.
_TREND_LONG_FULL = 0.20  # 20% above/below the 200-DMA
_TREND_MID_FULL = 0.10  # 10% above/below the 50-DMA
_ADX_FULL_STRENGTH = 25.0  # a "trending" ADX


def _clip_unit(value: float) -> float:
    return max(-1.0, min(1.0, value))


# --------------------------------------------------------------------------- #
# Derived category raw scorers (the categories without a dedicated module)
# --------------------------------------------------------------------------- #


def score_technical(prices: pd.DataFrame) -> float | None:
    """A single 0-100 technical bullishness score from `prices` (Section 7.1 -> 7.5).

    Averages a handful of transparent, non-redundant trend/momentum signals --
    price vs the 50- and 200-day MAs, the MACD histogram, RSI's tilt off 50, and
    the ADX-weighted directional index -- each mapped to [-1, 1], then rescaled
    to 0-100. Only the signals whose indicators are defined (enough history) are
    averaged, so a short-history name still scores on what it has; None if none
    are defined. A documented, tunable composite, not a fitted one.
    """
    if prices.empty:
        return None
    enriched = technical.compute_indicators(prices)
    row = enriched.iloc[-1]
    close = row.get("close")
    if close is None or pd.isna(close) or close <= 0:
        return None

    signals: list[float] = []
    if pd.notna(row.get("sma_200")) and row["sma_200"] > 0:
        signals.append(_clip_unit((close / row["sma_200"] - 1.0) / _TREND_LONG_FULL))
    if pd.notna(row.get("sma_50")) and row["sma_50"] > 0:
        signals.append(_clip_unit((close / row["sma_50"] - 1.0) / _TREND_MID_FULL))
    atr = row.get("atr_14")
    if pd.notna(row.get("macd_hist")) and pd.notna(atr) and atr > 0:
        signals.append(_clip_unit(float(row["macd_hist"]) / atr))
    if pd.notna(row.get("rsi_14")):
        signals.append(_clip_unit((float(row["rsi_14"]) - 50.0) / 50.0))
    plus_di, minus_di, adx = row.get("plus_di_14"), row.get("minus_di_14"), row.get("adx_14")
    if pd.notna(plus_di) and pd.notna(minus_di) and pd.notna(adx):
        di_sum = float(plus_di) + float(minus_di)
        if di_sum > 0:
            direction = (float(plus_di) - float(minus_di)) / di_sum
            strength = min(float(adx) / _ADX_FULL_STRENGTH, 1.0)
            signals.append(_clip_unit(direction * strength))

    if not signals:
        return None
    return 50.0 + 50.0 * (sum(signals) / len(signals))


def score_momentum(prices: pd.DataFrame, *, prefer_low_volatility: bool = False) -> float | None:
    """Trailing risk-adjusted momentum from `prices` (Section 7.5's momentum category).

    Risk-adjusted trailing return -- mean daily return divided by daily
    volatility over the trailing window (a Sharpe-like measure; the ranking is
    scale-invariant so annualization is unnecessary). Returned raw (any real
    number, higher = stronger), to be percentile-normalized alongside the other
    categories. `prices` must be date-ordered with a `close` column; only bars
    up to the frame's end are read (point-in-time).

    `prefer_low_volatility` (the conservative profile, Section 23) instead
    scores toward *lower* trailing volatility -- returning negative volatility
    so a calmer name ranks higher -- rather than raw momentum.
    """
    if "close" not in prices.columns:
        raise ValueError("prices is missing required column: 'close'")
    closes = prices["close"].dropna()
    if len(closes) <= MIN_MOMENTUM_BARS:
        return None
    returns = closes.pct_change().dropna().iloc[-MOMENTUM_WINDOW:]
    if len(returns) < MIN_MOMENTUM_BARS:
        return None
    volatility = float(returns.std())
    if prefer_low_volatility:
        return -volatility  # lower volatility -> higher (less negative) score
    if volatility <= 0:
        return None  # a flat series has no risk-adjusted momentum to speak of
    return float(returns.mean()) / volatility


def sentiment_to_raw(polarity: float | None) -> float | None:
    """Tier-1 sentiment polarity ([-1, 1]) as a raw score, or None if absent.

    A pass-through: the polarity's ordering is all the percentile step needs, so
    no rescaling happens here (a [-1, 1] value ranks identically to its 0-100
    remap). Kept as a named seam so the sentiment category reads like the others.
    """
    if polarity is None or pd.isna(polarity):
        return None
    return float(polarity)


def tier2_thematic_tilt(
    symbol: str, tier2_events: pd.DataFrame, theme_members: dict[str, set[str]]
) -> float | None:
    """Average Tier-2 industry-news sentiment for the baskets `symbol` belongs to.

    `tier2_events` has `matched_theme` and `sentiment_score` columns (the
    stored Tier-2 `news_events`); `theme_members` maps a theme/basket name to
    its member symbols (from `thematic_baskets`). Returns the mean sentiment of
    events tagged to a basket that contains `symbol`, in [-1, 1], or None when
    the symbol is in no basket or none of its baskets have scored Tier-2 news --
    an honest "no industry signal," not a neutral zero (Section 22).

    This is the per-stock-varying part of the Industry/Macro category; the
    market-wide Tier-3 regime deliberately does not enter here (module
    docstring) -- it acts on the rating step instead.
    """
    themes = {theme for theme, members in theme_members.items() if symbol in members}
    if not themes or tier2_events.empty or "matched_theme" not in tier2_events.columns:
        return None
    relevant = tier2_events[tier2_events["matched_theme"].isin(themes)]
    scores = pd.to_numeric(relevant.get("sentiment_score"), errors="coerce").dropna()
    if scores.empty:
        return None
    return float(scores.mean())


# --------------------------------------------------------------------------- #
# Normalization + composite + rating
# --------------------------------------------------------------------------- #


def percentile_normalize(raw: pd.Series) -> pd.Series:
    """Rank-percentile `raw` to 0-100 within the (non-missing) peer universe.

    Higher raw -> higher percentile. Missing values stay missing (they don't
    count toward the ranking and don't receive a rank), so a category with no
    data for a symbol drops cleanly out of that symbol's weighting rather than
    being ranked as if it were the worst. A single non-missing value ranks at
    100 (it can't be discriminated against anyone) -- the same benign edge
    `fundamental.py` documents.
    """
    return raw.rank(pct=True) * 100.0


# --------------------------------------------------------------------------- #
# Absolute-mode scaling
#
# Categories whose raw score is ALREADY a fixed 0-100 reading -- each is built
# from saturation bands or count ratios that mean the same thing regardless of
# what else is in the universe (e.g. `score_technical`'s "20% above the 200-DMA
# is a maxed-out signal", `smart_money`'s insider/institutional/options bands,
# `analyst_consensus`'s rating mix). `fundamental` is included because a
# within-sector standing of 80 always means "ahead of 80% of sector peers",
# which does not move with the overall market level -- the thing Section 22
# actually warns about.
_ABSOLUTE_ALREADY_SCALED = ("fundamental", "technical", "analyst", "smart_money")
# Sentiment and the Tier-2 industry tilt are polarities in [-1, 1].
_ABSOLUTE_POLARITY = ("sentiment", "industry_macro")
# `score_momentum` returns mean daily return / daily volatility. Multiplied by
# sqrt(252) that is an annualized Sharpe, so anchoring the band at an annualized
# Sharpe of 2.0 gives an interpretable fixed bar ("exceptional") rather than an
# invented constant. Applied through tanh, so it never saturates into ties.
_MOMENTUM_ABSOLUTE_BAND = 2.0 / np.sqrt(252.0)


def _absolute_subscores(category_raw: pd.DataFrame) -> pd.DataFrame:
    """Per-category 0-100 sub-scores measured against a FIXED bar, not the peers.

    This is what makes `rating_mode="absolute"` actually absolute. The relative
    path percentile-ranks every category across the universe, which forces the
    composite to be near-uniform on 0-100 no matter what the market is doing --
    so fixed cutoffs applied to it still handed out the same count of Strong
    Buys in a boom and a crash. That is precisely Section 22's "treating a
    relative ranking as an absolute judgment", and it made the mode's name a
    lie: a test now asserts that a universe whose every underlying value is far
    worse genuinely receives worse absolute ratings.

    Nothing is invented to achieve it. Four of the seven categories already
    produce fixed 0-100 readings from saturation bands, so they are used
    directly; two are polarities mapped linearly; momentum's raw ratio is mapped
    through a band anchored at an annualized Sharpe of 2.0.

    Caveat worth knowing: an `InvestorProfile` with `prefer_low_volatility`
    makes `score_momentum` return *negative volatility* instead of a
    risk-adjusted return. That is a rank-only tilt with no absolute
    interpretation, so the momentum bar here does not describe it meaningfully;
    the conservative profile is best read in relative mode.
    """
    absolute = pd.DataFrame(index=category_raw.index)
    for category in CATEGORIES:
        if category not in category_raw.columns:
            absolute[category] = np.nan
            continue
        column = pd.to_numeric(category_raw[category], errors="coerce")
        if category in _ABSOLUTE_ALREADY_SCALED:
            absolute[category] = column.clip(0.0, 100.0)
        elif category in _ABSOLUTE_POLARITY:
            absolute[category] = 50.0 + 50.0 * column.clip(-1.0, 1.0)
        else:  # momentum
            absolute[category] = 50.0 + 50.0 * np.tanh(column / _MOMENTUM_ABSOLUTE_BAND)
    return absolute


def _normalized_subscores(category_raw: pd.DataFrame) -> pd.DataFrame:
    """Every category rank-percentiled to a comparable 0-100 scale.

    **Fundamental is percentiled too, and that is a deliberate correction.** It
    used to be passed through untouched, on the reasoning that it "is already a
    sector-relative 0-100 percentile". It is not. `fundamental.score_fundamentals`
    percentile-ranks each *metric* within a sector and then takes a weighted
    *average* of those percentiles -- and an average of percentiles is not
    uniform, it concentrates toward the middle. Measured across 500 synthetic
    names with 8 metrics: fundamental_score has std 11.4 and spans 12.6-81.8,
    against std 28.9 spanning 0.2-100 for a genuinely percentiled category.

    The consequence was that the stated weights were not the effective weights.
    A category contributes to a weighted average in proportion to weight x
    spread, so the balanced profile's nominal 25% fundamental weight was
    actually driving about 12% of the composite's variation -- fundamentals
    counted for half what the profile said, silently.

    Percentiling it fixes the scale without touching what it measures: the
    transform is monotonic, so the sector-relative ordering `score_fundamentals`
    produced survives exactly. A bank at the 80th percentile of banks and a
    software firm at the 80th percentile of software firms had equal raw scores
    and remain tied afterwards; no cross-sector comparison of raw ratios is
    introduced. Section 7.5 step 2's "optionally sector-relative for
    fundamentals" is about which peer group the metrics are ranked in, which is
    `fundamental.py`'s job and is unchanged.
    """
    normalized = pd.DataFrame(index=category_raw.index)
    for category in CATEGORIES:
        if category not in category_raw.columns:
            normalized[category] = np.nan
            continue
        normalized[category] = percentile_normalize(
            pd.to_numeric(category_raw[category], errors="coerce")
        )
    return normalized


def _rating_from_percentile(percentile_rank: float, strong_buy_cutoff: float) -> str:
    if percentile_rank >= strong_buy_cutoff:
        return "strong_buy"
    for cutoff, rating in _RELATIVE_CUTOFFS[1:]:
        if percentile_rank >= cutoff:
            return rating
    return "strong_sell"


def _rating_from_absolute(composite_score: float) -> str:
    for cutoff, rating in _ABSOLUTE_CUTOFFS:
        if composite_score >= cutoff:
            return rating
    return "strong_sell"


def strong_buy_cutoff(regime_score: float | None) -> float:
    """The Strong-Buy percentile cutoff, lifted in a risk-off regime (Section 7.3 Tier 3).

    Public because the React front end re-rates client-side and has to use the
    *same* cutoff as the Python that produced the stored ratings -- otherwise a
    risk-off night quietly hands out a different number of Strong Buys in each
    front end. Served in the screener API response rather than re-derived in
    TypeScript, so there is one implementation of the dampener.
    """
    base = _RELATIVE_CUTOFFS[0][0]
    if regime_score is None:
        return base
    # 0 when calm/neutral, up to 1 at a maximally risk-off regime.
    risk_off = max(0.0, (_REGIME_NEUTRAL - regime_score) / _REGIME_NEUTRAL)
    return base + _MAX_REGIME_STRONG_BUY_LIFT * risk_off


@dataclass(frozen=True)
class CompositeResult:
    """The scored universe (`scores`) and the profile/rating context it was built with."""

    scores: pd.DataFrame  # one row per ranked symbol, `composite_scores`-shaped
    profile: str
    rating_mode: str


def build_composite(
    category_raw: pd.DataFrame,
    *,
    profile: InvestorProfile | str | None = None,
    rating_mode: str = "relative",
    regime_score: float | None = None,
) -> CompositeResult:
    """Blend per-category raw scores into the ranked `composite_scores` frame (Section 7.5).

    `category_raw` is indexed by symbol with a column per category (a subset of
    `CATEGORIES`; fundamental's column is already a sector-relative 0-100 score,
    the rest are raw). Steps 2-4 of Section 7.5 happen here: normalize, weight
    (renormalized over available categories), rate. Symbols with usable data in
    no category are dropped -- they can't be scored, so they aren't ranked
    (rather than given a fake composite).

    `rating_mode` is "relative" (peer-ranked, the default) or "absolute"
    (fixed thresholds). `regime_score` (0-100, the Market Regime Index) tightens
    the relative Strong-Buy cutoff in a risk-off market.

    Returns a `CompositeResult` whose `scores` has columns: symbol, the seven
    `<category>_score` sub-scores, composite_score, percentile_rank, rating,
    data_confidence.
    """
    resolved = profile if isinstance(profile, InvestorProfile) else get_profile(profile)
    if rating_mode not in ("relative", "absolute"):
        raise ValueError(f"rating_mode must be 'relative' or 'absolute', got {rating_mode!r}")

    # The two rating modes are genuinely different scorings, not one scoring
    # with two sets of cutoffs. Absolute mode measures each category against a
    # fixed bar (`_absolute_subscores`); relative mode ranks it against today's
    # peers. Applying fixed cutoffs to peer-ranked inputs is what made the old
    # "absolute" mode indistinguishable from the relative one.
    normalized = (
        _absolute_subscores(category_raw)
        if rating_mode == "absolute"
        else _normalized_subscores(category_raw)
    )
    weights = pd.Series(resolved.weights)

    present = normalized.notna()
    available_weight = present.mul(weights, axis=1).sum(axis=1)
    weighted_sum = normalized.fillna(0.0).mul(weights, axis=1).sum(axis=1)

    scored = available_weight > 0
    composite = pd.Series(np.nan, index=normalized.index)
    composite[scored] = weighted_sum[scored] / available_weight[scored]
    data_confidence = available_weight * 100.0  # weights sum to 1.0

    result = normalized.copy()
    result.insert(0, "symbol", result.index)
    result["composite_score"] = composite
    result["data_confidence"] = data_confidence
    result = result[scored].copy()

    if result.empty:
        result["percentile_rank"] = pd.Series(dtype=float)
        result["rating"] = pd.Series(dtype=str)
    else:
        percentile_rank = result["composite_score"].rank(pct=True) * 100.0
        result["percentile_rank"] = percentile_rank
        if rating_mode == "relative":
            cutoff = strong_buy_cutoff(regime_score)
            result["rating"] = percentile_rank.apply(lambda pr: _rating_from_percentile(pr, cutoff))
        else:
            result["rating"] = result["composite_score"].apply(_rating_from_absolute)

    # Carry the inputs through untouched next to the normalized outputs, so a
    # stored row can be re-scored in EITHER mode later (see CATEGORY_RAW_COLUMNS).
    for category in CATEGORIES:
        source = category_raw[category] if category in category_raw.columns else np.nan
        result[CATEGORY_RAW_COLUMNS[category]] = pd.to_numeric(
            pd.Series(source, index=category_raw.index), errors="coerce"
        ).reindex(result.index)

    ordered_columns = (
        ["symbol"]
        + [CATEGORY_SCORE_COLUMNS[c] for c in CATEGORIES]
        + [CATEGORY_RAW_COLUMNS[c] for c in CATEGORIES]
        + ["composite_score", "percentile_rank", "rating", "data_confidence"]
    )
    result = result.rename(columns=CATEGORY_SCORE_COLUMNS)
    result = result[ordered_columns].sort_values("composite_score", ascending=False)
    result = result.reset_index(drop=True)
    return CompositeResult(scores=result, profile=resolved.name, rating_mode=rating_mode)


# --------------------------------------------------------------------------- #
# "Why is this one rated Buy?" -- decomposing the composite (Section 10)
#
# The radar plots seven sub-scores and never says which of them moved the
# ranking. SHAP for the ML forecaster was planned and is absent, but the honest
# answer for the *composite* needs no model and no new dependency, because
# `build_composite` is a weighted mean and a weighted mean decomposes exactly:
#
#     composite = sum(w_i * s_i) / A           where A = sum of present weights
#     composite - 50 = sum( (w_i / A) * (s_i - 50) )
#
# Every contribution is in composite points, they add up, and the identity is
# asserted in the tests rather than assumed. That is an attribution, not a
# ranking of plausible-looking numbers.
#
# 50 is the baseline because the sub-scores are cross-sectional percentiles: 50
# is the median name by construction, so a contribution answers "how far did
# this category push the name away from an ordinary one, and which way". In
# absolute rating mode 50 is the midpoint of the fixed bar instead, which is a
# different sentence but the same arithmetic.
# --------------------------------------------------------------------------- #

#: The sub-score of a name that is exactly ordinary in a category.
NEUTRAL_SUB_SCORE = 50.0

#: How many categories the sentence leads with.
_HEADLINE_DRIVERS = 2

#: A contributor pushing *against* the name's overall verdict is named when it
#: is at least this fraction of the largest contribution.
#:
#: Chosen by counting, over the 503 names scored on 2026-09-05:
#:
#: ==========  =====================  ======================  =================
#:  threshold   clause fires (all)     clause fires (Buys)     median size
#: ==========  =====================  ======================  =================
#:       0.25                   82%                     70%       4.8 points
#:       0.33                   75%                     57%       5.0 points
#:       0.50                   53%                     34%       5.5 points
#: ==========  =====================  ======================  =================
#:
#: 0.33, and the high firing rate is the finding rather than a problem with it:
#: most names genuinely are good at some things and bad at others, and the
#: median clause is worth 5 composite points against rating bands 10-20 points
#: wide. Staying quiet about that is the overclaim being guarded against.
#:
#: Hoping the drag turns up among the top few by magnitude is not enough -- it
#: missed the drag for 27% of the Buy-rated names that had one, and each of
#: those would have read as rated Buy *because* of two strengths with no hint
#: it was rated Buy *despite* something.
_MATERIAL_COUNTERWEIGHT = 0.33

#: A driver must be at least this fraction of the largest contribution to be
#: worth naming. Without it a name with one dominant category and six sitting on
#: the median reads as "... on fundamentals (+11.2) and news sentiment (-0.1)",
#: presenting rounding dust as an explanation. No name in the committed database
#: has that shape today (0 of 503), which is exactly why it needs a guard rather
#: than a note: nothing would catch it appearing.
_MATERIAL_DRIVER = 0.10

CATEGORY_WORDS: dict[str, str] = {
    "fundamental": "fundamentals",
    "technical": "technicals",
    "analyst": "analyst consensus",
    "sentiment": "news sentiment",
    "momentum": "momentum",
    "industry_macro": "industry/macro",
    "smart_money": "smart money",
}

#: Words rather than digits, so the sentence below reads as prose.
_COUNT_WORDS: tuple[str, ...] = (
    "None",
    "One",
    "Two",
    "Three",
    "Four",
    "Five",
    "Six",
    "Seven",
)


def missing_categories(row: "Mapping[str, object] | pd.Series") -> list[str]:
    """Which of the seven categories have no sub-score in a stored row.

    Reads the `<category>_score` columns, which is the shape `composite_scores`
    rows and the API's `ScreenerRow` both carry.
    """
    absent: list[str] = []
    for category in CATEGORIES:
        value = row.get(CATEGORY_SCORE_COLUMNS[category]) if hasattr(row, "get") else None
        if value is None or bool(pd.isna(value)):
            absent.append(category)
    return absent


def describe_composite_coverage(row: "Mapping[str, object] | pd.Series") -> str:
    """A sentence naming which categories are actually behind this score.

    **`build_composite` renormalizes over whatever it has**, which is the right
    behaviour and the reason this exists. A name scored without news sentiment
    and a name scored with all seven both render as a coverage percentage --
    "good coverage (80%)" -- which says *how much* is missing and never *what*.

    That gap is not hypothetical. Between 2026-08-10 and 2026-09-14 the tier-1
    news step failed on its budget, sentiment aged past the thirty days
    `read_latest_sentiment` looks back over, and every one of 503 names was
    scored with no sentiment at all. Nothing on any page named the category. The
    only visible trace was a percentage dropping from 90 to 80 and a freshness
    strip on another page.

    Composed on the server and printed verbatim by both front ends, the same way
    `market_regime.describe_regime_coverage` is -- the alternative is each
    surface assembling its own claim about how a number was computed.

    Deliberately does not say *why* a category is absent: a stock with no
    analyst coverage and a pipeline step that failed last night look identical
    from here. It says what is missing and points at the freshness strip, which
    is the surface that does know.
    """
    absent = missing_categories(row)
    total = len(CATEGORIES)
    if not absent:
        return f"All {_COUNT_WORDS[total].lower()} categories are behind this score."
    live = total - len(absent)
    if live == 0:
        return "No category produced a reading, so there is no score to read."
    joined = _join_words([CATEGORY_WORDS[category] for category in absent])
    return (
        f"{_COUNT_WORDS[live]} of the {_COUNT_WORDS[total].lower()} categories "
        f"{'is' if live == 1 else 'are'} behind "
        f"this score — {joined} {'is' if len(absent) == 1 else 'are'} missing, so the "
        f"weights are renormalized over the rest rather than counting "
        f"{'it' if len(absent) == 1 else 'them'} as neutral. The dashboard's data-freshness "
        "strip shows when each source last updated."
    )


#: Below this many scored names, "absent from every row" is not evidence about
#: the pipeline at all. One name missing a category is ordinary -- the median
#: name in the committed database carries 0.90 of its profile's weight -- and on
#: a universe of one the two statements are literally the same statement. The
#: real run scores 503; the refresh's end-to-end test scores one, and went red
#: the moment this function existed without a floor. It also keeps the Screener
#: quiet when a reader's filters narrow the table to a handful of rows.
MIN_UNIVERSE_FOR_COVERAGE_CLAIM = 20


def zero_coverage_categories(
    scores: pd.DataFrame, *, min_symbols: int = MIN_UNIVERSE_FOR_COVERAGE_CLAIM
) -> list[str]:
    """Categories that produced nothing for the *entire* universe.

    A single name missing a category is ordinary. A category missing for every
    name is a broken input, and it looked exactly the same from the outside for
    five weeks. The refresh calls this and degrades the run, so the next one
    cannot be quiet about it.

    `min_symbols` is what separates the two readings; see
    `MIN_UNIVERSE_FOR_COVERAGE_CLAIM`.
    """
    if len(scores) < min_symbols:
        return []
    return [
        category
        for category in CATEGORIES
        if CATEGORY_SCORE_COLUMNS[category] in scores.columns
        and not scores[CATEGORY_SCORE_COLUMNS[category]].notna().any()
    ]


def _join_words(items: list[str]) -> str:
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return f"{', '.join(items[:-1])} and {items[-1]}"


@dataclass(frozen=True)
class CategoryContribution:
    """One category's share of the distance between this name and an average one."""

    category: str
    sub_score: float
    #: The category's weight *after* renormalizing over the categories that had
    #: data -- what `build_composite` actually applied, not the profile's
    #: stated weight. These sum to 1 across `contributions`.
    effective_weight: float
    #: `effective_weight * (sub_score - 50)`, in composite points.
    contribution: float


@dataclass(frozen=True)
class CompositeExplanation:
    """The composite, taken apart into the categories that produced it."""

    contributions: tuple[CategoryContribution, ...]  # ranked by |contribution|
    missing: tuple[str, ...]
    composite: float
    baseline: float
    #: Share of the profile's weight that had data behind it, 0-1. The median
    #: name in the committed database carries 0.90, and only 19 of 503 carry
    #: 1.0 -- so this is a normal condition to report, not an error.
    covered_weight: float


def explain_composite(
    sub_scores: Mapping[str, float | None],
    *,
    profile: InvestorProfile | str | None = None,
) -> CompositeExplanation | None:
    """Decompose one name's composite into per-category contributions.

    `sub_scores` maps category to its 0-100 normalized sub-score, with `None`
    for a category that had no data -- exactly the shape a `composite_scores`
    row carries. Returns `None` when nothing had data, because a name with no
    inputs has no composite to explain (and `build_composite` drops it too).

    The effective weights are renormalized over the present categories, matching
    `build_composite` exactly. Getting that wrong would produce contributions
    that do not add up to the composite shown on the page, which is worse than
    no explanation at all.
    """
    resolved = profile if isinstance(profile, InvestorProfile) else get_profile(profile)
    weights = resolved.weights

    present = {
        category: float(score)
        for category, score in sub_scores.items()
        if category in weights and score is not None and not pd.isna(score)
    }
    missing = tuple(category for category in CATEGORIES if category not in present)
    covered = sum(weights[category] for category in present)
    if covered <= 0:
        return None

    contributions = tuple(
        sorted(
            (
                CategoryContribution(
                    category=category,
                    sub_score=score,
                    effective_weight=weights[category] / covered,
                    contribution=(weights[category] / covered) * (score - NEUTRAL_SUB_SCORE),
                )
                for category, score in present.items()
            ),
            key=lambda c: (-abs(c.contribution), c.category),
        )
    )
    composite = sum(c.effective_weight * c.sub_score for c in contributions)
    return CompositeExplanation(
        contributions=contributions,
        missing=missing,
        composite=composite,
        baseline=NEUTRAL_SUB_SCORE,
        covered_weight=covered,
    )


def _phrase(contribution: CategoryContribution) -> str:
    word = CATEGORY_WORDS.get(contribution.category, contribution.category)
    return f"{word} ({contribution.contribution:+.1f})"


def describe_composite(explanation: CompositeExplanation, *, rating: str) -> str:
    """One sentence saying what moved this name's rating, and what worked against it.

    Built here rather than in each front end for the same reason the Kelly
    fraction is computed server-side: two front ends wording one explanation
    differently is how a limitation stops being one, and the Track Record
    page's signal labels already carry a comment asking for two copies to be
    kept in step by hand.

    The counterweight clause is the part that matters. A name rated Buy on two
    strong categories while a third drags hard is rated Buy *despite* that
    third, and a sentence naming only the strengths would be the same
    overclaim -- describing itself more confidently than its data supports --
    that the rest of this project has been unpicking.
    """
    if rating not in RATING_LABELS:
        raise ValueError(f"rating must be one of {RATINGS}, got {rating!r}")
    label = RATING_LABELS[rating]

    ranked = list(explanation.contributions)
    coverage = _coverage_clause(explanation)
    biggest = abs(ranked[0].contribution) if ranked else 0.0

    if biggest < 0.05:
        return (
            f"Rated {label}: nothing sets this name apart — every category with data "
            f"lands close to the average name.{coverage}"
        )

    # Split by sign FIRST, then take the strongest of each side. Ranking by
    # magnitude alone and calling the top two "what it is rated on" produced
    # sentences like "Rated Sell mostly on technicals (-9.9) and fundamentals
    # (+5.3)" against real rows -- where fundamentals were the one thing holding
    # the name *up*, presented as a reason it was rated down. Only visible by
    # running it over the committed database; every unit test passed.
    direction = 1.0 if explanation.composite >= explanation.baseline else -1.0
    agreeing = [c for c in ranked if c.contribution * direction > 0]
    opposing = [c for c in ranked if c.contribution * direction < 0]

    # `agreeing` cannot be empty, and neither can `drivers`: the contributions
    # sum to `composite - baseline`, so whichever way that lands, the categories
    # on that side must outweigh the ones opposing. With seven categories the
    # largest of them is therefore always at least a seventh of the opposing
    # total, comfortably clearing `_MATERIAL_DRIVER`. A fallback branch here
    # would be unreachable, and unreachable code that no test can exercise is
    # worse than none -- it reads as a case someone has thought about.
    drivers = [
        c for c in agreeing[:_HEADLINE_DRIVERS] if abs(c.contribution) >= _MATERIAL_DRIVER * biggest
    ]

    counterweight = next(
        (c for c in opposing if abs(c.contribution) >= _MATERIAL_COUNTERWEIGHT * biggest),
        None,
    )

    lead = " and ".join(_phrase(c) for c in drivers)
    sentence = f"Rated {label} mostly on {lead}"
    if counterweight is not None:
        # Neutral wording, because this clause has to be true in both
        # directions: for a Buy the counterweight is holding it back, for a Sell
        # it is propping it up, and one phrase has to cover both without
        # asserting either.
        sentence += f" — pulling the other way, {_phrase(counterweight)}"
    return f"{sentence}.{coverage}"


def _coverage_clause(explanation: CompositeExplanation) -> str:
    """Name the categories that had nothing behind them, or say nothing.

    Never silent when coverage is partial. Only 19 of 503 names in the committed
    database had all seven categories and the median carried 90% of the weight,
    so a sentence that read as a seven-category verdict on six categories' data
    would be the normal case rather than a rare one.
    """
    if not explanation.missing:
        return ""
    words = [CATEGORY_WORDS.get(category, category) for category in explanation.missing]
    listed = words[0] if len(words) == 1 else ", ".join(words[:-1]) + f" and {words[-1]}"
    share = explanation.covered_weight * 100.0
    # Terse on purpose. 484 of 503 names are missing industry/macro, so this
    # clause lands on nearly every sentence; at the length it was first written
    # it was 110 of a 188-character sentence, which is how a reader learns to
    # skip it. Short enough to read every time, specific enough to act on.
    return f" No {listed} data, so this rests on {share:.0f}% of the profile's weight."


# --------------------------------------------------------------------------- #
# Effective weights: what each category actually does to the ranking
#
# The stated weights are honoured arithmetically -- `explain_composite` asserts
# the decomposition sums exactly. This answers a different question. A weight is
# an *input*; influence on the final ordering is an *output*, and on real data
# the two disagree badly. Measured over all 503 balanced scores on 2026-09-11:
#
#     category        stated   rank correlation with the composite
#     technical         0.20   0.701
#     momentum          0.15   0.646
#     fundamental       0.25   0.483
#     smart_money       0.10   0.193
#     analyst           0.10   0.133
#
# Technical carries a fifth of the weight and steers the ranking more than
# fundamental, which carries a quarter; analyst and smart money carry a tenth
# each and barely steer it at all. The reason is correlation structure, not
# arithmetic: technical and momentum move together (+0.685 measured), so they
# reinforce, while the independent categories average one another away.
#
# **The obvious measure would have hidden all of it.** A variance-share panel --
# each category's share of the spread in contributions -- recovers the stated
# weight almost exactly (25/20/10/10/15/9/10% against .25/.20/.10/.10/.15/
# .10/.10), because every sub-score is a percentile and therefore every category
# has near-identical dispersion by construction. Seven bars matching seven
# weights, reporting that everything is fine.
#
# So influence is measured as the **rank** correlation between a category's
# sub-score and the published composite. Rank rather than linear because the
# composite's product is an ordering -- the Screener is a ranked table and the
# ratings are percentile cutoffs -- so how a category moves *positions* is the
# question a reader has.
# --------------------------------------------------------------------------- #

#: Below this many jointly-present names, a rank correlation's confidence
#: interval spans most of [-1, 1]. Printing its point estimate beside a stated
#: weight would be exactly the false precision this project keeps removing, so
#: it is reported as "cannot say" instead.
MIN_NAMES_FOR_INFLUENCE = 30

#: Pairs weaker than this are ordinary and not worth a reader's attention.
DEFAULT_MIN_PAIR_CORRELATION = 0.3


@dataclass(frozen=True)
class CategoryInfluence:
    """One category's stated weight beside what it actually did to the ordering."""

    category: str
    stated_weight: float
    #: Share of names that had a usable sub-score, 0-1.
    coverage: float
    #: Spearman correlation between this category's sub-score and the published
    #: composite. `None` when it cannot honestly be computed -- no data, no
    #: variance, or too few names. Never 0.0 as a stand-in: "this category does
    #: nothing" and "insufficient data to tell" are different answers.
    influence: float | None
    #: 1 = heaviest. Always defined, because a weight is always stated.
    weight_rank: int
    #: 1 = most influential, among the categories that could be measured.
    influence_rank: int | None


@dataclass(frozen=True)
class CategoryPair:
    """Two categories that move together, and how many names that was measured over."""

    a: str
    b: str
    correlation: float
    overlap: int


def _spearman(left: pd.Series, right: pd.Series) -> float | None:
    """Rank correlation, or `None` when it cannot honestly be computed.

    scipy returns NaN rather than raising for a constant input, which would
    otherwise reach a page as "nan" -- so that case is converted here rather
    than left for each caller to remember.
    """
    from scipy.stats import spearmanr

    both = pd.concat([left, right], axis=1).dropna()
    if len(both) < MIN_NAMES_FOR_INFLUENCE:
        return None
    if both.iloc[:, 0].nunique() < 2 or both.iloc[:, 1].nunique() < 2:
        return None
    # No `pd.isna` fallback after this: scipy returns NaN here only for a
    # constant input, which the guard above has already refused. A branch no
    # test can reach reads as a case someone considered.
    return float(spearmanr(both.iloc[:, 0], both.iloc[:, 1]).statistic)


def effective_weights(
    sub_scores: pd.DataFrame,
    composite: pd.Series,
    *,
    profile: InvestorProfile | str | None = None,
) -> list[CategoryInfluence]:
    """Each category's stated weight, coverage and realised influence.

    `sub_scores` is one column per category (0-100 normalized), indexed like
    `composite`. Categories absent from the frame are reported with zero
    coverage and no influence rather than omitted -- a category that the
    pipeline failed to produce is the single most useful thing this panel can
    show, and dropping the row would hide it.
    """
    resolved = profile if isinstance(profile, InvestorProfile) else get_profile(profile)
    weights = resolved.weights
    total = len(composite)

    by_weight = sorted(CATEGORIES, key=lambda c: (-weights[c], c))
    weight_rank = {category: index + 1 for index, category in enumerate(by_weight)}

    measured: dict[str, float | None] = {}
    coverage: dict[str, float] = {}
    for category in CATEGORIES:
        column = sub_scores[category] if category in sub_scores.columns else None
        if column is None or total == 0:
            coverage[category] = 0.0
            measured[category] = None
            continue
        coverage[category] = float(column.notna().sum()) / total
        measured[category] = _spearman(column, composite)

    ranked = sorted(
        (c for c in CATEGORIES if measured[c] is not None),
        key=lambda c: (-(measured[c] or 0.0), c),
    )
    influence_rank = {category: index + 1 for index, category in enumerate(ranked)}

    return [
        CategoryInfluence(
            category=category,
            stated_weight=weights[category],
            coverage=coverage[category],
            influence=measured[category],
            weight_rank=weight_rank[category],
            influence_rank=influence_rank.get(category),
        )
        for category in CATEGORIES
    ]


def category_correlations(
    sub_scores: pd.DataFrame,
    *,
    min_abs_correlation: float = DEFAULT_MIN_PAIR_CORRELATION,
) -> list[CategoryPair]:
    """Category pairs that move together, strongest first.

    This is the half that explains the other. Technical and momentum measured
    +0.685 on real data: two of the three heaviest inputs are largely one
    signal, which is why they jointly steer the ranking more than their weights
    suggest. A reader shown only the influence column would see the effect and
    not the cause.
    """
    pairs: list[CategoryPair] = []
    present = [c for c in CATEGORIES if c in sub_scores.columns]
    for index, first in enumerate(present):
        for second in present[index + 1 :]:
            both = sub_scores[[first, second]].dropna()
            correlation = _spearman(sub_scores[first], sub_scores[second])
            if correlation is None or abs(correlation) < min_abs_correlation:
                continue
            pairs.append(
                CategoryPair(a=first, b=second, correlation=correlation, overlap=len(both))
            )
    return sorted(pairs, key=lambda p: (-abs(p.correlation), p.a, p.b))
