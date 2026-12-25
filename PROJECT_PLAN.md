# QuantPulse — Design Plan
### An open-source, zero-cost stock research & portfolio-management engine

**Status:** Original architectural specification and design plan. Phases 0–12 are complete; [README.md](README.md) and [ARCHITECTURE.md](ARCHITECTURE.md) describe the current system, and source modules cite the section and ADR numbers below where design trade-offs apply.

---

## Table of Contents

1. [Elevator Pitch & Goals](#1-elevator-pitch--goals)
2. [Scope: What This Is and Isn't](#2-scope-what-this-is-and-isnt)
3. [High-Level Architecture](#3-high-level-architecture)
4. [Key Architecture Decisions (mini-ADRs)](#4-key-architecture-decisions-mini-adrs)
5. [Data Sources Catalog](#5-data-sources-catalog)
6. [Data Pipeline & Storage Design](#6-data-pipeline--storage-design)
7. [The Analysis Engine](#7-the-analysis-engine)
8. [Function 1 — Stock Screener & Recommendation Engine](#8-function-1--stock-screener--recommendation-engine)
9. [Function 2 — Portfolio Manager](#9-function-2--portfolio-manager)
10. [Additional Features](#10-additional-features)
11. [LLM Integration Strategy (free tier only)](#11-llm-integration-strategy-free-tier-only)
12. [UI/UX Design](#12-uiux-design)
13. [Database Schema](#13-database-schema)
14. [Project Folder Structure](#14-project-folder-structure)
15. [Development Roadmap & Milestones](#15-development-roadmap--milestones)
16. [Testing Strategy](#16-testing-strategy)
17. [CI/CD & Free Deployment](#17-cicd--free-deployment)
18. [Security & Secrets](#18-security--secrets)
19. [Legal, Ethical & Compliance Notes](#19-legal-ethical--compliance-notes)
20. [Presentation on GitHub](#20-presentation-on-github)
21. [Risk & Effort Rating Per Component](#21-risk--effort-rating-per-component)
22. [Methodological Pitfalls to Avoid](#22-methodological-pitfalls-to-avoid)
23. [Investor Profiles & Personas](#23-investor-profiles--personas)
24. [Smart Money Signals (Insiders, Institutions, Options Positioning & Short Interest)](#24-smart-money-signals-insiders-institutions-options-positioning--short-interest)
25. [Live Demo, Sessions & Data Persistence](#25-live-demo-sessions--data-persistence)
26. [Usage Guide — Target Workflows & Cadence](#26-usage-guide--target-workflows--cadence)
27. [Portfolio Optimization & Rebalancing Math](#27-portfolio-optimization--rebalancing-math)
28. [Extended Macro & Cross-Asset Signals](#28-extended-macro--cross-asset-signals)
29. [Engineering Rigor & Operational Maturity](#29-engineering-rigor--operational-maturity)
30. [Portfolio Bookkeeping Edge Cases](#30-portfolio-bookkeeping-edge-cases)
31. [Further UX & Presentation Polish](#31-further-ux--presentation-polish)
32. [Future Extensions](#32-future-extensions)

---

## 1. Elevator Pitch & Goals

**QuantPulse is a self-hosted, zero-cost equity-research and portfolio-construction engine that (a) screens the S&P 500 to identify statistically attractive equities with a Strong Buy → Strong Sell rating, and (b) analyzes user-supplied holdings to produce portfolio-level risk metrics and Add / Trim / Hold / Sell guidance** — backed by transparent, reproducible quantitative methods rather than opaque LLM scoring.

Core design principles:

- **$0 recurring cost.** Every data source, model, hosting option, and library is free-tier or open-source. No paid subscription or credit card is required.
- **Statistics and ML do the thinking; the LLM does the talking.** Ranking, scoring, forecasting, and risk estimation are performed deterministically in Python. An optional free-tier LLM serves strictly as a grounded narration and Q&A layer on top of already-computed figures — never as the source of the figures themselves. This preserves auditability and keeps API usage well within free-tier rate limits.
- **Explicit uncertainty and baseline comparisons.** Forecasts are probabilistic, evaluated out-of-sample against a naive random-walk baseline, and paired with hit-rate sample counts; strategy backtests report moving-block bootstrap confidence intervals alongside transaction-cost assumptions.
- **Three-tier news intelligence.** Equity prices respond to company-specific headlines (Tier 1), industry and thematic developments (Tier 2), and macro/market-wide shifts (Tier 3). Section 7.3 models all three tiers explicitly and feeds them into composite scoring and market-regime dampening.
- **Production-grade engineering discipline.** Strict module layering, point-in-time append-only storage, reversible database migrations, static type checking, and unit, integration, property-based, and browser end-to-end test suites.

---

## 2. Scope: What This Is and Isn't

**In scope:**

| # | Function | One-line description |
|---|---|---|
| 1 | **Screener & Recommendation Engine** | Ranks a configurable equity universe (default: S&P 500) using technical, fundamental, news/sentiment, analyst, momentum, macro, and smart-money signals, outputting a Strong Buy → Strong Sell rating and probabilistic return forecasts. |
| 2 | **Portfolio Manager** | Accepts holdings via manual entry or CSV import, evaluates each position, computes portfolio-level risk and diversification metrics, and generates Add/Trim/Hold/Sell recommendations plus mathematically optimized target allocations and trade lists. |

**Explicitly out of scope (and why):**

- **No live brokerage connection or real-money order execution.** QuantPulse is a research and analytics engine, not an automated live trading bot. Paid brokerage aggregators (Plaid) and live execution endpoints introduce cost, credential-custody risk, and regulatory scope outside research software. Simulated forward testing via Alpaca's paper-trading endpoint is supported separately (Sections 10, 32) with the paper host hardcoded.
- **No claim of guaranteed predictive alpha.** Financial return forecasting operates near efficient-market limits. System value lies in transparent methodology, data-pipeline rigor, survivorship- and cost-aware evaluation, and honest uncertainty reporting.
- **No custody of brokerage credentials.** Users supply positions solely through manual entry or CSV import/export.
- **US-listed equities and ETFs in v1.** Free public sources (SEC EDGAR, FRED, yfinance, Finnhub free tier) provide their deepest coverage on US exchanges. ETFs are supported in the Portfolio Manager for price, technical, and risk analytics while omitting single-company fundamental ratios; international equities, fixed income, and digital assets remain future extensions (Section 32).
- **Batch research cadence, not intraday tick streaming.** Precomputing analytics in batch updates respects free-tier rate limits and matches medium-horizon equity research rather than intraday trading.
- **Long positions only.** Options chains and short-interest metrics serve as analytical input signals (Section 24), not as derivative or short positions held inside the portfolio ledger.
- **Informational tax-lot tracking only, never tax advice.** Holding-period classifications (short-term vs. long-term via FIFO lots) are purely descriptive and carry explicit disclaimers.
- **No personalized financial or retirement planning.** Portfolio optimization (Section 27) computes mathematical risk/return allocations over a given universe without modelling personal income, tax brackets, or retirement horizons.

---

## 3. High-Level Architecture

```mermaid
flowchart TB
    subgraph SRC["Free External Data Sources"]
        YF["yfinance (Yahoo Finance)"]
        FH["Finnhub free tier"]
        FRED["FRED (Federal Reserve macro data)"]
        EDGAR["SEC EDGAR (10-K/10-Q, Form 4, 13F)"]
        GDELT["GDELT (global news & tone)"]
        SOC["Reddit"]
        NEWS["Financial news RSS"]
        WIKI["Wikipedia (S&P 500 constituents)"]
    end

    subgraph ING["Ingestion Layer"]
        SCHED["Batch runner (on-demand CLI / UI / Actions dispatch)"]
        FETCH["Rate-limited, circuit-broken, cached fetch clients"]
    end

    subgraph STORE["Storage"]
        DB[("SQLite (SQLAlchemy + Alembic)")]
        CACHE[("Disk response cache")]
    end

    subgraph ENGINE["Analysis Engine"]
        TA["Technical Analysis"]
        PAT["Pattern Detection"]
        FA["Fundamental Analysis"]
        SENT["News Intelligence (FinBERT + BART-MNLI)"]
        AN["Analyst Consensus"]
        SM["Smart Money Signals"]
        SCORE["Composite Scoring & Ranking"]
        FCST["Forecasting Engine"]
        RISK["Risk & Portfolio Analytics"]
        BT["Walk-Forward Backtesting"]
    end

    subgraph LLM["Narrative Layer — optional, free-tier"]
        NARR["Gemini / Groq / local Ollama"]
    end

    subgraph APP["Presentation"]
        UI["Streamlit full app + FastAPI / React SPA"]
    end

    YF & FH & FRED & EDGAR & GDELT & SOC & NEWS & WIKI --> FETCH
    SCHED --> FETCH
    FETCH --> DB
    FETCH --> CACHE
    DB --> TA & PAT & FA & SENT & AN & SM
    TA & PAT --> SCORE
    FA --> SCORE
    SENT --> SCORE
    AN --> SCORE
    SM --> SCORE
    SCORE --> FCST
    SCORE --> RISK
    FCST --> BT
    SCORE & FCST & RISK --> NARR
    NARR --> UI
    SCORE & FCST & RISK & BT --> UI
```

**Data flow:** free external APIs feed rate-limited ingestion clients → normalized point-in-time records land in SQLite → pure functional analysis modules score each symbol across seven dimensions → sub-scores combine into composite rankings, graded forecasts, walk-forward backtests, and portfolio guidance → two UIs (Streamlit and React + FastAPI) present identical figures, optionally narrated by a grounded free-tier LLM.

---

## 4. Key Architecture Decisions (mini-ADRs)

### 4.1 ADR: UI Framework

| Dimension | Streamlit | React + FastAPI |
|---|---|---|
| Iteration speed | Fast — pure Python | Higher setup cost — separate client and API |
| Interactive write state | Built-in per-session state (`st.session_state`) and local SQLite access | Requires either a stateful backend with auth or browser-local storage |
| Custom layout & bundle control | Constrained by framework widget model | Full control over bundle size, routing, accessibility, and static pre-rendering |
| Zero-cost hosting | Streamlit Community Cloud | GitHub Pages (via pre-rendered static API JSON) |

**Decision:** Build the full seven-page interactive application in **Streamlit** and pair it with a **read-only FastAPI + React/TypeScript SPA** over the exact same `storage.persistence` readers. Because the analysis engine has zero UI imports (Section 14), both front ends share one analytical implementation without code duplication.

### 4.2 ADR: Database

| Dimension | SQLite | Managed Postgres (free tier) |
|---|---|---|
| Local setup | Zero configuration — single file | Requires external account and network credentials |
| Fit for workload | Ideal for single-node batch writes and read-heavy analytics (< 1 GB) | Required only for concurrent multi-user server writes |
| Cost & longevity | Free, offline-capable, portable as a release artifact | Subject to cloud free-tier pause policies |

**Decision:** **SQLite** accessed via SQLAlchemy ORM and Alembic migrations, keeping the schema portable across engines while allowing pre-built demo snapshots to be distributed as standalone release assets.

### 4.3 ADR: Free-Tier LLM Provider

| Provider | Free-tier profile | Best fit |
|---|---|---|
| **Google Gemini API** (`gemini-2.5-flash`) | Generous daily request quota, no credit card required | Default cloud narrator for grounded summaries |
| **Groq API** (Llama 3.x) | Low-latency OpenAI-compatible inference | Fast interactive stock Q&A responses |
| **Ollama (local)** | Unlimited local execution, $0, offline | Fully local operation with zero external API traffic |

**Decision:** Implement a unified `providers.py` interface supporting Gemini, Groq, and Ollama behind a shared grounding system prompt, degrading cleanly to `None` when no provider key is configured so the core engine has zero dependency on an LLM.

### 4.4 ADR: Hosting & Data Distribution

| Component | Free-tier host | Role |
|---|---|---|
| **GitHub Pages** | Static hosting on public repositories | Serves the React + TypeScript SPA over pre-rendered FastAPI JSON output (always awake, zero cold start) |
| **Streamlit Community Cloud** | Hosted Python runtime | Serves all seven Streamlit pages, including the full Portfolio Manager optimizers and optional LLM narration |
| **GitHub Releases (`demo-data` / `ci-fixture`)** | Binary release assets | Distributes the pre-built demo database and the pinned SHA-256 CI test fixture outside git history |
| **GitHub Actions** | CI & on-demand `workflow_dispatch` | Runs lint/type/test/browser gates on pushes and PRs, and executes on-demand data refreshes and Pages deployments |

**Decision:** Distribute the pre-built SQLite database via GitHub Release assets rather than committing binary snapshots into git history, keeping `git clone` lightweight while letting `./run.sh`, Streamlit Community Cloud, and GitHub Pages fetch the published snapshot automatically.

### 4.5 ADR: Portfolio Data Persistence on a Shared Public Demo

If a public multi-visitor deployment wrote portfolio transactions to a shared server-side SQLite file without authentication, visitors would view and overwrite one another's holdings.

| Dimension | Session-based (`PORTFOLIO_BACKEND=session`) | Persistent SQLite (`PORTFOLIO_BACKEND=sqlite`) |
|---|---|---|
| Visitor isolation | Per-browser session in memory (`st.session_state`) or `localStorage` on the static SPA | Single local persistent database |
| Cross-restart persistence | Export/import via CSV + one-click example portfolio | Automatic local persistence in `portfolio_transactions` |
| Target environment | Public hosted deployments and `./run.sh` demo mode | Personal local workstation |

**Decision:** Switch storage backends via `PORTFOLIO_BACKEND` (`session` vs. `sqlite`), ship a one-click **"Load example portfolio"** action so first-time visitors can inspect every analytics panel immediately, and provide lossless CSV export/import shared between both front ends.

---

## 5. Data Sources Catalog

All integrated sources operate at $0 cost:

| Source | Data provided | Access & limits | Auth | Role in QuantPulse |
|---|---|---|---|---|
| **yfinance** (Yahoo Finance) | Daily OHLCV history, splits, dividends, fundamental ratios, analyst targets, options chains | Unofficial public endpoints; self-throttled and disk-cached | None | Primary price, dividend, fundamental, analyst, and options source |
| **Finnhub** | Company profiles, headlines, recommendation trends, basic financials, short-interest metrics | ~60 requests/min on free tier | Free API key (optional) | Supplementary fundamentals, analyst consensus, headlines, short interest |
| **SEC EDGAR** (Submissions, XBRL Company Facts, Form 4) | 10-K/10-Q filings, GAAP/FFO facts, Form 4 insider transactions | Fair-access rate limit (≤10 req/s) with descriptive `User-Agent` | Contact string (`SEC_EDGAR_USER_AGENT`) | Filing excerpts, REIT FFO inputs, insider-cluster scoring |
| **SEC EDGAR 13F bulk data sets** | Quarterly institutional equity holdings | Quarterly bulk ZIP archive | Contact string | Institutional ownership breadth and quarter-over-quarter accumulation (Section 24) |
| **`pandas_market_calendars`** | NYSE trading sessions, holidays, early closes | Offline Python library | None | Exchange-aware scheduling and staleness calculations |
| **FRED** (Federal Reserve Economic Data) | Fed funds rate, CPI, unemployment, GDP, 10Y & 2Y Treasury yields | ~120 requests/min | Free API key (optional) | Macro series and 10Y−2Y yield-curve spread (Section 28) |
| **Reddit (via PRAW)** | Ticker mentions and discussion volume from finance subreddits | ~100 requests/min per registered app | Free app credentials (optional) | Supplementary Tier-1 retail sentiment |
| **Financial News RSS** (Yahoo Finance, Google News) | Company- and theme-queried headlines | Keyless public feeds | None | Tier-1 company news and Tier-2 fallback coverage |
| **GDELT Project** (DOC 2.0 API) | Global news articles and macro tone timelines | Free public API; rate-limited on shared IPs | None | Tier-2 thematic/sector news and Tier-3 macro news tone |
| **Wikipedia S&P 500 table + Nasdaq Trader symbol directory** | Current S&P 500 constituents/GICS sectors and full US-listed ticker directory | Public web/FTP tables | None | Active ranked universe (~503 equities) plus ~13,000 searchable catalogue symbols |
| **Historical S&P 500 constituents CSV** | Point-in-time index additions and removals | Public dataset or local CSV | None | Survivorship-aware historical universe reconstruction (Sections 6, 22) |
| **Cross-asset market tickers (`^GSPC`, `^VIX`, `CL=F`, `GC=F`, `DX-Y.NYB`)** | S&P 500 index, CBOE VIX, WTI crude, gold, US Dollar Index | Bundled via `yfinance` | None | Beta benchmark (`^GSPC`), Market Regime Index (`^VIX`), and sector macro overlays (Section 28) |
| **`PyPortfolioOpt`** | Mean-variance (MPT), Hierarchical Risk Parity (HRP), Black-Litterman | Open-source Python library | None | Portfolio optimization solvers (Section 27) |

**Survivorship-bias discipline:** Relying solely on today's Wikipedia S&P 500 table silently omits delisted, acquired, or bankrupt former constituents. Point-in-time membership intervals are stored in `index_membership_history`, and `seed_initial_data.py` explicitly measures and reports price-coverage gaps among delisted names rather than masking them (Section 22).

**In-house Market Regime Index:** Rather than scraping proprietary fear/greed gauges, QuantPulse computes a transparent Market Regime Index from four public inputs: VIX trailing percentile, S&P 500 breadth (% above 200-day moving average), GDELT macro news tone, and the 10Y−2Y Treasury yield-curve spread, renormalizing cleanly over live inputs whenever optional keys are absent.

---

## 6. Data Pipeline & Storage Design

1. **Universe definition:** Pull current S&P 500 constituents and GICS sectors into `tickers` (`is_active=True`, `coverage='ranked'`), while cataloguing broader US-listed equities (`coverage='catalogue'`) for on-demand lookup without bloating routine batch runs.
2. **Cold-start backfill vs. incremental refresh:** Separate the one-time, resumable historical backfill (`scripts/seed_initial_data.py`) from the incremental refresh (`scripts/refresh_data.py`).
3. **Cadence split (daily vs. weekly steps):** Fast-moving series (prices, options chains, cross-asset tickers, chart patterns, market regime, composite scores) run on every refresh; slower or compute-intensive workloads (fundamentals, analyst consensus, 13F institutional filings, walk-forward forecasts, strategy backtest, and FinBERT/BART-MNLI news intelligence) run on the weekly branch (the week's first trading day, or whenever `--force-weekly` is requested).
4. **Exchange-calendar awareness:** Resolve trading sessions in `America/New_York` via `pandas_market_calendars` so weekend and NYSE-holiday runs cleanly no-op unless explicitly overridden.
5. **Resilient HTTP & rate limiting:** Wrap external calls with per-host token-bucket rate limiters, jittered exponential backoff on transient 429/5xx responses, per-source circuit breakers, and local disk caching.
6. **Separated concurrent I/O and serial SQLite writes:** Execute external network fetches concurrently via `ThreadPoolExecutor` with no open database session, then persist records serially in savepoint-isolated transactions so SQLite's single-writer lock never contends across threads.
7. **Incremental bar fetching:** Query only OHLCV bars newer than each symbol's stored high-water mark.
8. **Point-in-time append-only history:** `composite_scores`, `forecasts`, `analyst_consensus`, `fundamentals_snapshot`, and `backtest_results` are append-only and keyed by date, never overwritten in place.
9. **Index reconstitution tracking:** Record constituent additions and removals in `index_membership_history` while preserving all historical rows for removed symbols.
10. **Model weight caching:** Cache Hugging Face weights (`ProsusAI/finbert`, `facebook/bart-large-mnli`) across workflow runs.
11. **Bounded wall-clock step budgets:** Isolate each pipeline stage behind explicit timeouts and classification deadlines so a slow upstream service degrades gracefully to `partial` status rather than aborting the entire run.
12. **Structured run correlation:** Tag every log entry with a run correlation ID and record step outcomes in `refresh_log`.

---

## 7. The Analysis Engine

### 7.1 Technical Analysis Module

- **Indicators (`pandas-ta-classic`):** Trend (SMA, EMA, MACD, ADX), momentum (RSI, Stochastic, Awesome Oscillator), volatility (Bollinger Bands, ATR), and volume (OBV, Chaikin Money Flow).
- **Candlestick & geometric chart patterns:** Combine single/multi-bar candlestick signals with from-scratch geometric detectors (`patterns.py`) using zig-zag local extrema and linear trendline fits for head-and-shoulders, inverse head-and-shoulders, double top/bottom, ascending/descending/symmetrical triangles, wedges, channels, and cup-and-handle formations, each scored on `[0, 100]` geometric confidence.
- **Support & resistance:** Cluster historical price extrema by density to identify recurring price floors and ceilings.
- **Relative strength & sector rotation:** Measure stock and GICS-sector performance relative to an equal-weighted market proxy to surface monthly sector rotation.
- **Volume/price anomaly flags:** Detect statistically extreme volume or return bars (>3σ over trailing 20-day baselines).
- **Return-correlation clustering (`clustering.py`):** Hierarchically cluster pairwise return correlations to expose co-moving holdings across different GICS sectors.

### 7.2 Fundamental Analysis Module

Evaluate valuation, profitability, growth, cash-flow, leverage, and dividend metrics **relative to each company's GICS sector** via within-sector percentile ranks. Apply sector-specific metric configurations (`fundamental.py`) so Financials down-weight corporate debt/equity ratios and Real Estate (REITs) incorporate Funds From Operations (FFO) derived from SEC XBRL tags rather than relying solely on GAAP P/E.

### 7.3 News & Event Intelligence Module (Three Tiers)

1. **Tier 1 — Company-specific news & social:** RSS headlines, Finnhub company news, and optional Reddit mentions matched to individual tickers.
2. **Tier 2 — Industry & thematic news:** GDELT and Google News RSS queries mapped across 11 GICS sector baskets and 6 cross-sector thematic baskets (`thematic_mapping.py`).
3. **Tier 3 — Macro & market-wide tone:** Broad economic and monetary-policy tone timelines feeding the Market Regime Index (`market_regime.py`).

**Processing pipeline (100% local open-source models, zero paid API calls):**

- **Entity extraction (`entity_extraction.py`):** Ticker/company-name gazetteer with `spaCy` (`en_core_web_sm`) NER fallback.
- **Zero-shot event classification (`event_classifier.py`):** `facebook/bart-large-mnli` classifies headlines into `earnings`, `m_and_a`, `regulatory_legal`, `macro_monetary`, `geopolitical`, `product_tech`, `management`, `labor`, or `other`.
- **Financial sentiment (`sentiment.py`):** `ProsusAI/finbert` computes signed polarity $P(\text{positive}) - P(\text{negative}) \in [-1, 1]$.
- **Event-aware exponential decay:** Weight each article by $0.5^{\,\text{age} / \text{half\_life}}$ according to its classified event type so short-lived rumors fade faster than monetary-policy shifts.

### 7.4 Analyst Consensus Aggregator

Aggregate Wall Street rating distributions (Strong Buy through Strong Sell), implied upside to mean price target, and trailing estimate-revision momentum (`analyst_consensus.py`), surfacing side-by-side comparisons between quantitative ratings and Street consensus.

### 7.5 Composite Scoring & Ranking Algorithm

1. Compute raw category signals across seven independent dimensions and normalize each to a `[0, 100]` peer-group percentile rank:

   | Category | Default Balanced Weight |
   |---|---|
   | Fundamental | 25% |
   | Technical | 20% |
   | Momentum / Risk-Adjusted Return | 15% |
   | Analyst Consensus | 10% |
   | Company News & Social Sentiment (Tier 1) | 10% |
   | Industry & Macro News Adjustment (Tiers 2 & 3) | 10% |
   | Smart Money Signals (Insiders, 13F, Options — Section 24) | 10% |

2. **Coverage-based renormalization:** Categories lacking data for a symbol are dropped from its denominator rather than scored as zero, while `data_confidence` records the covered weight percentage and `describe_composite_coverage` names any missing inputs.
3. **Rating conversion:** Support both **relative** peer-percentile ratings (top decile Strong Buy, modulated upward toward the 95th percentile during risk-off market regimes) and **absolute** fixed-threshold ratings.
4. **Exact additive attribution:** Decompose `composite_score - 50` into per-category signed contributions so every rating names its primary positive drivers and largest opposing factor.

### 7.6 Price Forecasting & Backtesting Module

- **Published horizons:** 5 and 20 trading days ahead — the horizons over which ~3.5 years of active price history provide at least 30 non-overlapping out-of-sample evaluation windows (`DEFAULT_HORIZONS = (5, 20)`). Longer horizons lacking sufficient independent windows are withheld rather than published ungraded.
- **Four modelling approaches:**
  1. **Random-walk / drift baseline** (the null hypothesis).
  2. **ARIMA / SARIMA** statistical time-series model (`statsmodels`).
  3. **Gradient-boosted decision trees** (`HistGradientBoostingRegressor`) over trailing technical, momentum, and volatility features, predicting forward *returns* with chronological validation holdouts.
  4. **Monte Carlo simulation** (10,000 Geometric Brownian Motion paths calibrated to historical drift and volatility, rendered as a 5th/50th/95th percentile fan chart).
- **Paired out-of-sample grading:** Evaluate ARIMA and GBR directional hit rates against the naive baseline on the *identical* evaluation windows, reporting paired bootstrap 90% confidence intervals on the model's edge (`paired_edge_ci`) and each forecast's percentile within the stock's own historical move distribution.
- **Walk-forward strategy backtesting (`backtest.py`):** Monthly-rebalanced, point-in-time-universe backtest charging assumed transaction costs (10 bps per unit turnover) and reporting Sharpe ratio, CAGR, max drawdown, and moving-block bootstrap 90% confidence intervals alongside S&P 500 and equal-weight universe benchmarks.

### 7.7 Risk & Portfolio Analytics Module

Compute annualized historical volatility, ATM implied volatility and implied-vs-realized premium, beta and $R^2$ regressed against `^GSPC` (with disclosed equal-weight fallback), Sharpe and Sortino ratios gated behind minimum sample-size floors (~1 trading year), maximum drawdown, historical/parametric Value-at-Risk and Expected Shortfall, and pairwise return correlations (`risk.py`).

---

## 8. Function 1 — Stock Screener & Recommendation Engine

1. Load precomputed rankings instantaneously from SQLite (or pre-rendered JSON on GitHub Pages).
2. Display a sortable, paginated table with ticker/company search, sector and rating filters, minimum-coverage filter, relative vs. absolute rating toggle, investor-profile selector, live client-side category weight sliders that re-score and re-rate across the entire universe, CSV export, watchlist stars, and 2–4 stock side-by-side **Compare** mode.
3. Link every symbol to **Stock Detail** (plus live on-demand computation in Streamlit for catalogued US tickers outside the ranked S&P 500): candlestick chart with overlays, support/resistance, and geometric patterns; 7-category sub-score radar and driver attribution; graded forecast table and Monte Carlo fan chart; risk block; dual-perspective short-interest reading; sector macro overlay; news feed; and optional grounded LLM summaries and Q&A.

---

## 9. Function 2 — Portfolio Manager

- **Inputs:** Append-only buy/sell transaction ledger (`portfolio_transactions`) supporting fractional shares, ETFs, cash balances, one-click example portfolio loading, and lossless CSV import/export.
- **Bookkeeping & per-holding guidance:** Reconstruct FIFO tax lots, cost basis, realized and unrealized P/L, holding-period classification (short- vs. long-term, informational only), and rule-based **Add / Trim / Hold / Sell** recommendations (`recommendations.py`).
- **Portfolio-level analytics:** Position and sector Herfindahl-Hirschman Index (HHI) concentration warnings, missing-sector gap candidates from top-ranked screener names, portfolio beta, Sharpe, Sortino, 1-day 95% VaR and Expected Shortfall, correlation heatmap and hierarchical correlation clusters, time-weighted return curve vs. S&P 500, and ex-date-accurate dividend history (`performance.py`).
- **Optimization & trade lists:** Mean-variance (MPT), Hierarchical Risk Parity (HRP), and composite-score-driven Black-Litterman target weights converted into whole- or fractional-share rebalancing trade lists (`optimization.py`, `rebalancing.py`).

---

## 10. Additional Features

- **Walk-forward Track Record page** with 90% bootstrap confidence intervals and explicit signal naming.
- **Alpaca paper-trading forward test** (`execution/`) recording live out-of-sample equity snapshots without look-ahead possibility.
- **Discord webhook alerting** (`alerting/`) for portfolio/watchlist rating transitions, high-confidence chart patterns, universe Strong Buy/Strong Sell arrivals, and pipeline failure/partial-run notices.
- **Grounded Stock Detail chatbot** (`llm/chatbot.py`) restricted strictly to computed context for the active symbol.
- **In-house Market Regime Index** gauge on the Dashboard.
- **Rating-changes diff table** comparing the two most recent scoring snapshots.
- **Shared 74-term plain-English glossary** powering both the dedicated Glossary page and inline UI tooltips across both front ends.

---

## 11. LLM Integration Strategy (free tier only)

**The LLM is a narrator, never an analyst:**

- Unified `LLMProvider` protocol (`llm/providers.py`) with adapters for Gemini, Groq, and local Ollama.
- Shared grounding prompt requiring every claim to cite figures supplied in the structured context payload and refusing personalized financial advice (buy or sell directives).
- Scoped to four optional surfaces in Streamlit: (1) rating rationale summary, (2) sentiment-move headline summary, (3) SEC 10-K/10-Q excerpt summary, and (4) single-stock Q&A chat. When disabled or unconfigured, every analytical view renders completely with no error or empty placeholder.

---

## 12. UI/UX Design

**Navigation structure:**

1. **Dashboard** — Market Regime Index gauge, data-freshness strip, top-ranked equities, rating changes since prior snapshot, monthly sector rotation, and market-moving Tier-2/3 stories.
2. **Screener** — Filterable universe ranking, profile presets, live category weight sliders, relative/absolute switch, Compare mode, watchlist filter, and CSV export.
3. **Stock Detail** — Price/pattern chart, sub-score radar & attribution, graded forecasts & Monte Carlo fan, risk metrics, short interest, macro overlay, news, and optional LLM panels.
4. **Portfolio** — FIFO lots, P/L, risk & correlation clusters, concentration & sector-gap diagnostics, Add/Trim/Hold/Sell guidance, MPT/HRP/Black-Litterman optimizers & trade lists (Streamlit), and time-weighted performance history (Streamlit), plus a parity-tested browser-local subset on the static SPA.
5. **Track Record (Backtest)** — Walk-forward performance with bootstrap confidence intervals, benchmark comparisons, fractional-Kelly sizing context, and forward-test status.
6. **Settings** *(Streamlit)* — Per-dataset freshness, on-demand background refresh runner, pipeline health log, effective-weights rank-correlation diagnostics, configuration status, and methodology notes.
7. **Glossary** — Searchable definitions for all 74 quantitative, fundamental, risk, and market-structure terms.

```mermaid
flowchart LR
    HOME["Dashboard"] --> SCREEN["Screener"]
    SCREEN --> DETAIL["Stock Detail"]
    HOME --> PORT["Portfolio"]
    PORT --> DETAIL
    HOME --> BT["Track Record"]
    HOME --> SET["Settings"]
    HOME --> GLOSS["Glossary"]
```

**Core visual and accessibility constraints:**

- **Never encode meaning with color alone:** Pair every rating and action badge with directional glyphs (`▲▲`, `▲`, `■`, `▼`, `▼▼`) and text labels; distinguish chart traces by dash pattern as well as hue; enforce WCAG AA contrast across light ("paper") and dark ("slate") themes (`test_text_contrast.py`).
- **Surface freshness and coverage alongside figures:** Display dataset timestamps and per-stock coverage percentages directly beside scores rather than implying uniform data completeness.

---

## 13. Database Schema

Core SQLAlchemy tables (26 tables across 19 reversible Alembic migrations; see `src/quantpulse/storage/models.py` for full column definitions):

| Table | Key columns | Purpose |
|---|---|---|
| `tickers` | symbol, name, sector, industry, exchange, asset_type, is_active, coverage | Ranked universe (`is_active=True`), benchmark index, and searchable US equity catalogue |
| `index_membership_history` | index_name, symbol, added_date, removed_date | Point-in-time S&P 500 membership intervals for survivorship-aware backtests |
| `price_history` | symbol, date, open, high, low, close, adj_close, volume | Daily OHLCV bars |
| `dividends` | symbol, ex_date, amount | Cash dividend history for ex-date-accurate portfolio income accounting |
| `fundamentals_snapshot` | symbol, as_of_date, valuation/profitability/growth/leverage ratios, sector_specific_metrics | Point-in-time fundamental snapshots (including REIT FFO fields) |
| `analyst_consensus` | symbol, as_of_date, strong_buy..strong_sell, mean_price_target | Wall Street rating counts and price targets |
| `sentiment_scores` | symbol, date, source, sentiment_score, mention_volume, total_weight | Decay-weighted Tier-1 company sentiment aggregates |
| `news_events` | article_id, published_at, tier, title, matched_symbols, matched_theme, event_type, sentiment_score, source, source_url | Deduplicated Tier-1/2/3 articles with event classifications and FinBERT polarity |
| `thematic_baskets` | theme_name, symbol | Sector and cross-sector thematic basket memberships for Tier-2 propagation |
| `market_regime` | date, vix_level, breadth_pct_above_200dma, macro_news_tone, macro_tone_as_of, yield_curve_spread, regime_score, regime_label | Daily Market Regime Index readings and input lineage |
| `insider_transactions` | symbol, filing_date, transaction_date, insider_name, transaction_code, acquired_disposed_code, shares, price_per_share | SEC Form 4 insider filings |
| `institutional_ownership` | symbol, quarter_end_date, total_shares_held, num_institutions, shares_change_pct | Quarterly SEC 13F institutional holdings aggregates |
| `source_checks` | source_name, checked_on, newest_period | Upstream publication checks for quarterly sources (13F) |
| `options_signals` | symbol, date, put_call_volume_ratio, put_call_oi_ratio, atm_implied_volatility, iv_rank | Options positioning and implied-volatility metrics |
| `short_interest` | symbol, as_of_date, pct_float_short, days_to_cover | Short-interest metrics surfaced with dual interpretation |
| `economic_calendar` | event_date, event_type, description, importance | Scheduled FOMC, CPI, and employment releases |
| `macro_indicators` | date, indicator_name, value | FRED macro series and daily cross-asset benchmarks (VIX, WTI oil, gold, DXY) |
| `pattern_signals` | id, symbol, date, pattern_type, direction, confidence, details | Detected candlestick and geometric chart formations |
| `composite_scores` | symbol, date, profile, 7 `<category>_score` & `<category>_raw` columns, composite_score, percentile_rank, rating, data_confidence | Append-only multi-profile rankings |
| `forecasts` | symbol, generated_date, horizon_days, model_name, point_return, point_price, lower_price, upper_price, historical_hit_rate, baseline_hit_rate, hit_rate_windows, edge_vs_naive, edge_ci_low, edge_ci_high, own_history_percentile, outside_own_history | Probabilistic return/price forecasts paired with out-of-sample grading |
| `backtest_results` | run_date, period_start, period_end, cadence, n_periods, sharpe (+ CI), cagr (+ CI), max_drawdown, win_rate, payoff_ratio, excess_win_rate, excess_payoff_ratio, signal_name, benchmark_cagr, benchmark_sharpe, avg_turnover, assumed_txn_cost | Walk-forward strategy evaluation records |
| `paper_trading_snapshots` | date, equity, cash, positions_value, benchmark_close, rebalanced, orders_placed, signal_name | Forward-test paper-trading equity ledger |
| `portfolio_transactions` | id, symbol, action, shares, price, date, notes | Append-only buy/sell ledger for local persistent mode |
| `portfolio_holdings` | symbol, asset_type, shares, cost_basis, purchase_date | Derived current-holdings snapshot (including a `CASH` row for uninvested cash) |
| `watchlist` | symbol, added_date | Persistent local watchlist entries |
| `refresh_log` | id, job_name, run_timestamp, status, rows_updated | Pipeline execution audit log |

```mermaid
erDiagram
    TICKERS ||--o{ PRICE_HISTORY : has
    TICKERS ||--o{ FUNDAMENTALS_SNAPSHOT : has
    TICKERS ||--o{ ANALYST_CONSENSUS : has
    TICKERS ||--o{ SENTIMENT_SCORES : has
    TICKERS ||--o{ NEWS_EVENTS : "mentioned in"
    TICKERS ||--o{ THEMATIC_BASKETS : "member of"
    TICKERS ||--o{ INSIDER_TRANSACTIONS : has
    TICKERS ||--o{ INSTITUTIONAL_OWNERSHIP : has
    TICKERS ||--o{ OPTIONS_SIGNALS : has
    TICKERS ||--o{ PATTERN_SIGNALS : has
    TICKERS ||--o{ COMPOSITE_SCORES : has
    TICKERS ||--o{ FORECASTS : has
    TICKERS ||--o{ PORTFOLIO_HOLDINGS : "held as"
```

---

## 14. Project Folder Structure

```
quantpulse/
├── .github/
│   ├── dependabot.yml              # grouped weekly dependency updates
│   └── workflows/
│       ├── ci.yml                  # ruff, mypy, pytest, TypeScript, Playwright, npm audit
│       ├── pages.yml               # static API pre-render + browser gate + GitHub Pages deploy
│       └── refresh_data.yml        # on-demand data refresh + release upload + Pages republish
├── src/quantpulse/
│   ├── alerting/                   # Discord webhook rules & pipeline notifications
│   ├── analysis/                   # pure functional quant modules (technical, patterns, fundamental,
│   │                               #   analyst_consensus, smart_money, macro, scoring, investor_profiles,
│   │                               #   forecasting, backtest, risk, clustering, freshness)
│   ├── api/                        # read-only FastAPI application & Pydantic schemas
│   ├── execution/                  # Alpaca paper-trading client, strategy & forward-test summary
│   ├── ingestion/                  # rate-limited, circuit-broken, cached external data clients
│   ├── llm/                        # Gemini / Groq / Ollama providers, grounded narratives & Q&A
│   ├── news_intelligence/          # entity extraction, BART-MNLI event classifier, FinBERT, market regime
│   ├── portfolio/                  # FIFO transactions, holdings, recommendations, performance, MPT/HRP/BL
│   ├── storage/                    # SQLAlchemy models, Alembic migrations, point-in-time persistence
│   ├── utils/                      # NYSE market calendar & structured logging
│   ├── config.py                   # pydantic-settings environment configuration
│   ├── demo_data.py                # release-asset fetcher & schema-upgrade helper
│   ├── glossary.py                 # single-source 74-term glossary shared across UIs
│   └── on_demand.py                # live single-ticker analysis for catalogued US equities
├── app/                            # 7-page Streamlit application (`Home.py`, `pages/1..6`, `lib/`)
├── frontend/                       # 6-page React 19 + TypeScript SPA (Vite + Playwright suites)
├── scripts/                        # backfill, incremental refresh, static-site builder, guards & tools
├── tests/                          # unit/, integration/, property/ (Hypothesis), support/
├── .env.example
├── .pre-commit-config.yaml
├── pyproject.toml & uv.lock
├── requirements.txt                # lightweight runtime pins for Streamlit Cloud & ./run.sh
└── run.sh                          # zero-key single-command local launcher
```

`analysis/`, `news_intelligence/`, and `portfolio/` never import from `app/`, `frontend/`, `api/`, or `llm/` — enforced continuously by `tests/unit/test_layering.py`.

---

## 15. Development Roadmap & Milestones

Completed across 13 sequential phases:

| Phase | Deliverable | Status |
|---|---|---|
| 0 — Setup | Repository structure, typed config, CI pipeline, `PORTFOLIO_BACKEND` switch, `uv.lock`, Alembic, pre-commit hooks | Complete |
| 1 — Data Layer | Rate-limited ingestion clients, disk cache, circuit breakers, SQLite schema, cold-start backfill & incremental refresh, NYSE calendar awareness | Complete |
| 2 — Technical Engine | Technical indicators, candlestick & geometric pattern detectors, support/resistance, relative strength, anomaly flags, sector rotation, correlation clustering | Complete |
| 3 — Fundamental & Analyst | Sector-relative fundamental scoring with Financials/REIT configurations, analyst consensus & revision trends | Complete |
| 4 — News & Event Intelligence | Gazetteer + spaCy NER, BART-MNLI zero-shot event classifier, FinBERT polarity + event-type decay, GDELT/RSS Tiers 1–3, economic calendar, macro overlays | Complete |
| 5 — Smart Money Signals | SEC Form 4 insider clusters, SEC 13F institutional holdings, options put/call & IV rank, Finnhub short-interest dual readings | Complete |
| 6 — Composite Scoring & Profiles | 7-category percentile normalization, missing-data renormalization, relative & absolute ratings, driver attribution, 6 investor-profile presets | Complete |
| 7 — Forecasting & Backtesting | Random-walk, ARIMA/SARIMA, HistGBR, Monte Carlo fan charts, paired out-of-sample hit-rate CIs, survivorship- and cost-aware walk-forward backtests with block bootstrap CIs | Complete |
| 8 — Portfolio Manager & Optimization | FIFO tax-lot ledger, ETFs & cash, risk/VaR/clustering, concentration & sector gaps, MPT/HRP/Black-Litterman optimizers, trade lists, time-weighted performance history | Complete |
| 9 — LLM Narrative Layer | Gemini/Groq/Ollama provider abstraction, grounded rating/sentiment/filing summaries, single-stock Q&A chat | Complete |
| 10 — Dual Front Ends | 7-page Streamlit app + 15-endpoint read-only FastAPI + 6-page React/TypeScript SPA with cross-language golden-file parity | Complete |
| 11 — Testing, CI/CD & Deploy | 2,100+ Python tests (unit, integration, Hypothesis property-based), Playwright E2E & static-site browser gates, GitHub Pages & Streamlit Cloud deployments | Complete |
| 12 — Documentation & Hardening | `README.md`, `ARCHITECTURE.md`, `HOW_TO_USE.md`, `docs/OPERATIONS.md`, `CONTRIBUTING.md`, WCAG AA contrast verification, automated count-drift guards | Complete |

---

## 16. Testing Strategy

- **Unit tests (`tests/unit/`):** Deterministic assertions per module over hand-checked inputs, edge cases, and architectural invariants (import layering, WCAG token contrast, documented counts, workflow permissions, cross-language portfolio golden files).
- **Integration tests (`tests/integration/`):** End-to-end ingestion against recorded HTTP fixtures, full `seed_initial_data.py` and `refresh_data.py` pipeline runs over temporary SQLite databases, and full Streamlit `AppTest` page renders against empty, synthetic, thin, and real databases.
- **Property-based tests (`tests/property/`):** Hypothesis suites verifying score bounds, monotonicity, missing-category renormalization invariance, FIFO share/cost-basis conservation, and seeded bootstrap reproducibility.
- **Browser runtime tests (`frontend/tests/`, `frontend/tests-static/`):** Playwright Chromium tests verifying both the Vite client against fixture payloads and the full pre-rendered static site (including Plotly trace mounting, mobile zero-horizontal-overflow, and route-level Open Graph/title metadata).

---

## 17. CI/CD & Free Deployment

- **`.github/workflows/ci.yml`:** Runs on every push to `main` and every pull request — executes `ruff check`, `ruff format --check`, `mypy src scripts app`, `pytest` (against the SHA-256-pinned `ci-fixture` database migrated to `head`), `npm run typecheck`, `npm run build`, Playwright `test:e2e`, `npm audit --audit-level=high`, and `test:static` whenever frontend dependencies change.
- **`.github/workflows/pages.yml`:** Pre-renders all 15 read-only API endpoints into static JSON against the `demo-data` release database, builds the React SPA, emits static per-route HTML pages and `sitemap.xml`, runs the 43-check Playwright static-site suite, and deploys to GitHub Pages.
- **`.github/workflows/refresh_data.yml`:** On-demand `workflow_dispatch` workflow that fetches the current `demo-data` database, captures a row-count baseline (`demo_db_guard.py`), runs incremental/weekly updates, validates SQLite integrity and non-decreasing append-only row counts, uploads the new snapshot (with a one-deep `.previous.db` rollback asset), and triggers `pages.yml`.

---

## 18. Security & Secrets

- Local credentials live exclusively in `.env` (gitignored), documented by `.env.example`.
- Workflow credentials live exclusively in GitHub Actions repository secrets, passed via step `env:` blocks (never interpolated into shell `run:` commands), with automated tests scanning workflows against literal URLs or live trading endpoints.
- Dependabot monitors `uv.lock`, `frontend/package-lock.json`, and GitHub Actions versions weekly.
- Paper trading hardcodes `paper-api.alpaca.markets` as an immutable module constant validated on every HTTP call.

---

## 19. Legal, Ethical & Compliance Notes

- **Persistent disclaimer across docs and UIs:** *"Educational/research tool. Not financial advice. Not a registered investment advisor. Past backtested performance does not guarantee future results."*
- **Provider Terms of Service compliance:** Self-throttled request rates, descriptive SEC EDGAR `User-Agent`, aggregated social sentiment scores rather than redistributed raw user posts, and synthetic price series for committed repository screenshots (`docs/screenshots/README.md`).
- **Zero live-money execution paths** anywhere in the repository.

---

## 20. Presentation on GitHub

- Lead `README.md` with clear system scope, live deployment links, local single-command quickstart (`./run.sh`), key quantitative metrics, system architecture diagram, methodology guardrails, and honest survivorship/data-coverage disclosures.
- License under **MIT** (`LICENSE`).
- Maintain automated documentation-drift tests (`tests/unit/test_documented_counts.py` and `tests/unit/test_operations_secrets.py`) so documented counts and secret tables stay synchronized with the codebase.

---

## 21. Risk & Effort Rating Per Component

Components where a subtle statistical or temporal defect silently corrupts output rather than raising an exception receive **High** or **Extra** risk ratings and correspondingly stricter test and invariant coverage:

| Component | Rating | Rationale |
|---|---|---|
| Repository scaffolding, configuration, boilerplate | Low | Standard packaging and environment setup |
| External data ingestion clients (yfinance, Finnhub, FRED, EDGAR) | Medium | External schema edge cases and missing-field handling |
| Rate-limit, retry, circuit-breaker & disk-cache layer | Medium–High | Shared I/O foundation across all upstream sources |
| Technical indicators (`pandas-ta-classic` integration) | Low | Well-tested indicator primitives over trailing series |
| **Geometric chart pattern detection (`patterns.py`)** | **High** | Non-trivial peak/trough geometry and false-positive control |
| Sector-relative fundamental scoring & Financials/REIT configs | Medium | Domain-specific metric selection and peer normalization |
| GDELT & RSS news ingestion clients (Tiers 1–3) | Medium | Rate-limit handling, language filtering, and RSS fallback |
| Entity extraction (gazetteer + spaCy NER fallback) | Medium | Ambiguous ticker symbols vs. common English words |
| **Event classification & thematic basket propagation** | **High** | Decay half-lives and basket mapping directly steer industry tilts |
| FinBERT sentiment scoring & recency-weighted aggregation | Medium–High | Batch inference budgeting and exponential decay math |
| Smart Money signals (Form 4, 13F, options chain, short interest) | Medium | Quarterly publication lags and multi-insider clustering |
| Investor Profile presets (`investor_profiles.py`) | Low–Medium | Category weight presets plus income/low-volatility rescoring |
| **Composite scoring & renormalization (`scoring.py`)** | **Extra** | Core ranking logic; missing-data handling and attribution accuracy are critical |
| **Forecasting models (`forecasting.py`)** | **High** | Stationarity, chronological validation holdouts, and horizon gradability |
| **Walk-forward backtesting engine (`backtest.py`)** | **Extra** | Highest risk of look-ahead bias, survivorship distortion, or cost omission |
| **Cold-start backfill & point-in-time membership (`seed_initial_data.py`)** | **Medium–High** | Determines historical universe integrity for every backtest |
| Monte Carlo simulation | Medium | Closed-form GBM calibration and quantile extraction |
| **Moving-block bootstrap confidence intervals** | **Medium–High** | Preserving serial return dependence during resampling |
| Portfolio risk analytics (beta, Sharpe/Sortino floors, VaR/ES) | High | Sample-size guards and benchmark resolution consistency across UIs |
| Return-correlation clustering (`clustering.py`) | Medium | NaN-safe pairwise distance matrix construction |
| **Portfolio optimization (`optimization.py`: MPT / HRP / Black-Litterman)** | **High** | Covariance conditioning, composite-to-view scaling, and solver stability |
| Rebalancing trade-list generation (`rebalancing.py`) | Medium | Whole-share rounding, cash conservation, and turnover thresholds |
| FIFO transaction & tax-lot bookkeeping (`transactions.py`) | Medium | Partial-lot splits, realized P/L conservation, and holding-period edges |
| Grounded LLM provider abstraction & prompt boundaries | Medium | Strict context grounding and graceful degradation |
| Dual UI parity, accessibility & responsive layout | Medium–High | Cross-language golden files, WCAG AA contrast, and mobile viewport budgets |

---

## 22. Methodological Pitfalls to Avoid

- **Look-ahead bias:** Enforce `as_of` date cutoffs inside `storage/persistence.py` and train forecasting models strictly on trailing windows with target-horizon purge gaps before validation folds.
- **Survivorship bias:** Reconstruct historical universe eligibility from `index_membership_history` and explicitly disclose delisted price-coverage gaps (`partial_survivorship_gap`) rather than silently dropping failed companies.
- **Weight overfitting:** Fix default category weights from established academic factor families (value/quality, momentum, low-volatility, sentiment, informed flow) rather than tuning weights to maximize historical backtest Sharpe.
- **Zero-cost turnover assumptions:** Charge explicit transaction costs on every simulated rebalance at a realistic monthly cadence.
- **Confusing relative rankings with absolute value:** Pair peer-relative Strong Buy → Strong Sell ratings with an explicit absolute-rating mode and the Market Regime Index.
- **Imputing missing categories as zero:** Drop missing categories from the weight denominator and surface reduced `data_confidence` plus explicit missing-category disclosures.
- **Publishing ungraded long-horizon forecasts:** Restrict published forecasts to horizons with ≥30 independent out-of-sample evaluation windows and report paired edge confidence intervals against the naive baseline.
- **Language and coverage bias in NLP models:** Filter GDELT feeds to English headlines before running English-trained FinBERT and BART-MNLI models.
- **Bare point-estimate backtest ratios:** Always accompany Sharpe and CAGR figures with moving-block bootstrap confidence intervals and withhold risk ratios below ~1 year of return observations.

---

## 23. Investor Profiles & Personas

Six named presets adjust how the seven signal categories combine (`src/quantpulse/analysis/investor_profiles.py`):

| Profile | Emphasis | Mechanism |
|---|---|---|
| **Balanced** (default) | Broad multi-factor baseline (Section 7.5 weights) | Default stored ranking |
| **Value** | Valuation relative to sector fundamentals | Higher Fundamental weight, lower Momentum weight |
| **Growth** | Earnings/revenue expansion and price trend | Higher Momentum and Technical weights |
| **Income** | Dividend yield and payout sustainability | Re-scores Fundamental metrics with an income-tilted sector configuration; stored separately |
| **Momentum** | Medium-term trend and news catalysts | Higher Technical, Momentum, and News weights |
| **Conservative** | Downside stability and lower volatility | Re-scores the momentum/risk category toward low volatility and down-weights noisy short-horizon signals; stored separately |

---

## 24. Smart Money Signals (Insiders, Institutions, Options Positioning & Short Interest)

Four public indicators of informed market positioning (`src/quantpulse/analysis/smart_money.py`):

- **Insider transactions (SEC Form 4):** Net open-market purchases vs. sales over trailing windows, up-weighted when multiple distinct corporate insiders buy within the same cluster window (excluding routine option exercises/grants).
- **Institutional ownership trend (SEC 13F, quarterly):** Quarter-over-quarter aggregate institutional share changes, tracked alongside an explicit `source_checks` record against SEC's quarterly bulk data publication schedule.
- **Options positioning (`yfinance` chains):** Volume and open-interest put/call ratios plus ATM implied-volatility rank against trailing 1-year history.
- **Short interest (Finnhub, optional key):** Surfaced individually on Stock Detail as two complementary readings — % of float short and days to cover — explaining both bearish positioning and short-squeeze potential rather than collapsing short interest into a one-directional score.

---

## 25. Live Demo, Sessions & Data Persistence

- **Local persistent mode (`PORTFOLIO_BACKEND=sqlite`):** Transactions, holdings, cash, and watchlist persist in local SQLite across restarts; manual background refreshes are enabled on the Settings page.
- **Public hosted mode (`PORTFOLIO_BACKEND=session`):** Streamlit stores holdings per visitor in `st.session_state` (and disables the multi-hour refresh button on shared infrastructure), while the static GitHub Pages SPA stores portfolio transactions and watchlist stars in browser `localStorage`. Both surfaces provide one-click example portfolio loading and compatible CSV import/export.

---

## 26. Usage Guide — Target Workflows & Cadence

- **Local self-hosted research:** Launch via `./run.sh` (using the published snapshot immediately with zero keys) or populate a custom local database via `seed_initial_data.py` and refresh on demand after the US market close from **Settings → Run a refresh**.
- **Interactive web evaluation (`https://marlenmm.github.io/quantpulse/` and `https://quantpulse-demo.streamlit.app`):** Inspect the Dashboard regime gauge, filter and re-weight the 503-stock Screener, audit out-of-sample forecast hit rates on Stock Detail, review bootstrap confidence intervals on Track Record, and test FIFO/risk/optimization workflows via **"Load example portfolio"**.
- **Codebase navigation & extension:** Start with [ARCHITECTURE.md](ARCHITECTURE.md) for the strict layer boundaries enforced by `tests/unit/test_layering.py`.

---

## 27. Portfolio Optimization & Rebalancing Math

- **Three optimization methods (`portfolio/optimization.py` via `PyPortfolioOpt`):**
  1. **Mean-Variance (MPT):** Max-Sharpe / efficient-frontier weights under shrinkage covariance estimation and per-asset weight bounds.
  2. **Hierarchical Risk Parity (HRP):** Tree-clustered risk allocation requiring no expected-return inversion.
  3. **Black-Litterman:** Combines market-implied equilibrium returns with investor views derived systematically from QuantPulse's own composite scores.
- **Fractional-Kelly sizing context:** Computes quarter-Kelly sizing fractions from out-of-sample excess win rate and payoff ratio over the benchmark (returning `0.0` whenever strategy edge is non-positive).
- **Concrete rebalancing trade lists (`portfolio/rebalancing.py`):** Translates target weights and current holdings/cash into actionable share-level buy and sell quantities while filtering trivial sub-threshold trades.

---

## 28. Extended Macro & Cross-Asset Signals

- **Static economic event calendar (`ingestion/economic_calendar.py`):** Flags upcoming FOMC, CPI, and nonfarm-payrolls release windows.
- **Explicit 10Y−2Y yield-curve spread:** Computed from FRED 10-year and 2-year Treasury series as a named Market Regime Index component.
- **Sector-targeted commodity & FX overlays (`analysis/macro.py`):** Applies WTI crude (`CL=F`), gold (`GC=F`), and US Dollar Index (`DX-Y.NYB`) trailing moves selectively to sectors with genuine economic sensitivity (e.g., Energy, Materials, multinationals) rather than uniformly across unrelated industries.

---

## 29. Engineering Rigor & Operational Maturity

- **Reversible Alembic migrations:** All 19 schema revisions support clean `upgrade head` and `downgrade` round-trips.
- **Deterministic dependency locking:** `uv.lock` pins the Python environment, `scripts/sync_requirements.py` generates lightweight deployment pins (`requirements.txt`, `app/requirements.txt`) verified in CI, and `frontend/package-lock.json` pins the client bundle.
- **Static analysis & git hooks:** `ruff` lint/format and `mypy` across `src/`, `scripts/`, and `app/` run in pre-commit and CI.
- **Snapshot-anchored presentation reads:** Presentation and API trailing-window queries anchor to the database's latest stored snapshot date (`read_latest_snapshot_date`) so static or paused snapshots remain consistent regardless of elapsed wall-clock time.
- **Cross-language golden-file testing:** `frontend/src/lib/portfolio.ts` and the Python portfolio engine are pinned to `frontend/tests/fixtures/portfolio-golden.json` to `1e-9` precision.

---

## 30. Portfolio Bookkeeping Edge Cases

- **Transaction ledger as single source of truth:** Derive positions, FIFO lots, cost basis, and realized/unrealized P/L deterministically from `portfolio_transactions`.
- **Fractional share precision:** Support decimal share quantities across buys, partial sells, and CSV round-trips.
- **Split awareness:** Prompt users to enter post-split share quantities and cost bases to match split-adjusted price series.
- **Graceful handling of unpriced or delisted holdings:** Omit unpriced symbols from market-value sums with explicit stale/unpriced flags rather than valuing missing prices at `$0.00` (which would fabricate a `-100%` loss in portfolio history).

---

## 31. Further UX & Presentation Polish

- **Staged ticker & company autocomplete** prioritizing exact ticker matches ahead of symbol prefixes, company-name prefixes, and substring matches across both ranked and catalogued equities.
- **Unified light ("paper") and dark ("slate") design tokens** shared between `frontend/src/styles.css` and `.streamlit/config.toml`, with custom-drawn SVG gauges and interval whiskers avoiding unnecessary 4 MB charting downloads on the landing page.
- **Mobile viewport discipline:** Tested at 375 px width in Playwright so wide tables scroll within bounded containers without horizontal document overflow, and paginated at 50 rows on the Screener to keep keyboard focus stops compact.
- **Per-route static HTML & Open Graph metadata:** `scripts/emit_route_pages.py` emits dedicated HTML entrypoints (HTTP 200), page titles, canonical links, Open Graph cards, and `sitemap.xml` for all routes and scored symbols on GitHub Pages.

---

## 32. Future Extensions

- Options-strategy payoff analytics and multi-asset class expansion (international equities, fixed income, digital assets).
- Earnings-call transcript and full 10-K section retrieval-augmented Q&A.
- Authenticated multi-user Postgres deployment mode for shared team workspaces.
- SHAP feature-attribution breakdowns per individual gradient-boosted return forecast.
