# Architecture

A code-first tour for a contributor who wants to understand how QuantPulse is
laid out without needing to run the Streamlit app first. For the *why* behind
these choices — data source trade-offs, scoring methodology, and ADRs — see
[PROJECT_PLAN.md](PROJECT_PLAN.md); this file covers the *what* and *where*.
The system-level diagram lives in [README.md's Architecture section](README.md#architecture)
rather than being duplicated here.

## The one rule that shapes everything else

**`src/quantpulse/analysis/` (and `portfolio/`, `news_intelligence/`) never
import from `app/`, `frontend/`, or `src/quantpulse/api/`.** The analysis
engine is a plain Python library that takes DataFrames/dataclasses in and
returns DataFrames/dataclasses out — no Streamlit, no FastAPI, no UI
framework anywhere in its import graph. That separation enables two independent
front ends over one engine (`app/` and `frontend/` + `src/quantpulse/api/`)
without duplicating a single line of scoring, forecasting, or risk logic. It is
enforced automatically: `tests/unit/test_layering.py` inspects every module's
imports and fails CI if an engine module reaches Streamlit, FastAPI, `app/`,
`api/`, or the LLM layer.

## Layers, outside in

```
external APIs  →  ingestion/  →  storage/ (SQLite)  →  analysis/ · news_intelligence/ · portfolio/  →  alerting/ · execution/ · llm/ (optional)  →  app/ · api/+frontend/
```

| Directory | What lives here | Imports from |
|---|---|---|
| `src/quantpulse/ingestion/` | One client per external data source (`yfinance_client.py`, `finnhub_client.py`, `edgar_client.py`, `edgar_13f_client.py`, `fred_client.py`, `gdelt_client.py`, `reddit_client.py`, `news_client.py`, `wikipedia_client.py`, `listing_client.py`, `options_client.py`, `short_interest_client.py`, `historical_constituents_client.py`, `economic_calendar.py`), plus the shared `rate_limit.py` / `circuit_breaker.py` / `cache.py` / `http.py` infrastructure. Pure I/O — no DB access. | Nothing else in `src/quantpulse/` |
| `src/quantpulse/storage/` | `models.py` (SQLAlchemy ORM, 26 tables), `migrations/` (Alembic, 19 revisions), `persistence.py` (point-in-time read/write helpers — the single place outside migrations that queries a `Session` directly for most callers), `db.py` (engine/session factory) | `config.py`, `analysis/forecasting.py`, `analysis/freshness.py` |
| `src/quantpulse/analysis/` | Pure quantitative functions: `technical.py` / `patterns.py` (indicators + geometric pattern detection), `fundamental.py` (sector-relative ratios), `analyst_consensus.py`, `smart_money.py`, `macro.py`, `scoring.py` (composite-scoring core & attribution), `forecasting.py`, `backtest.py`, `risk.py`, `clustering.py`, `investor_profiles.py`, `freshness.py` | Nothing outside `analysis/` — every function takes plain DataFrames/dataclasses in, never a DB session |
| `src/quantpulse/news_intelligence/` | `entity_extraction.py`, `event_classifier.py`, `thematic_mapping.py`, `sentiment.py` (FinBERT), `market_regime.py` — the three-tier (company/industry/market) news pipeline feeding `scoring.py`'s sentiment and industry/macro categories | Nothing outside `news_intelligence/` — pure functions over article DataFrames, wired to storage by `scripts/refresh_data.py` |
| `src/quantpulse/portfolio/` | Holdings-specific logic: `transactions.py` (FIFO tax lots), `optimization.py` (MPT/HRP/Black-Litterman), `rebalancing.py` (trade-list generation), `performance.py` (time-weighted return & ex-date dividend accounting), `recommendations.py` (Add/Trim/Hold/Sell + concentration/sector-gap diagnostics), and `holdings.py` (ADR 4.5's session-vs-sqlite backend switch) | `recommendations.py` → `analysis/scoring.py`; `holdings.py` → `storage/models.py`, `config.py` |
| `src/quantpulse/alerting/` & `execution/` | `alerting/` (`rules.py`, `discord.py`, `pipeline.py` — rating/pattern digest and pipeline failure/partial notifications); `execution/` (`alpaca.py`, `strategy.py`, `record.py` — hardcoded paper-trading forward test) | `config.py`, `ingestion/http.py`, `utils/market_calendar.py` |
| `src/quantpulse/llm/` | `providers.py` (Gemini/Groq/Ollama abstraction, ADR 4.3), `narrative.py` (grounded explanation prompts), `chatbot.py`. Every provider shares one grounding instruction; the layer degrades cleanly to `None` when no key is configured. | `ingestion/http.py`, `config.py` — never `analysis/`; narrates numbers handed to it |
| `src/quantpulse/api/` | `main.py` (FastAPI app, 15 endpoints, all GET — asserted over the OpenAPI schema), `schemas.py` (Pydantic response models) | `storage/persistence.py` and pure `analysis/` / `execution/` helpers — the *same* readers `app/` uses |
| `src/quantpulse/glossary.py`, `config.py`, `demo_data.py`, `on_demand.py`, `utils/` | UI-agnostic shared content (74 term definitions), typed settings (`pydantic-settings`), release-asset database downloader & schema helper, live single-symbol analysis for catalogued equities, NYSE calendar wrapper, and structured run logging | Domain packages above, never UI frameworks |
| `app/` | Streamlit full app: `Home.py` + `pages/1_Screener.py` … `6_Glossary.py`, `lib/` (thin `@st.cache_data` wrappers over `storage/persistence.py`, `refresh.py` subprocess controller for Settings' refresh button, and `charts.py` / `format.py` / `search.py` / `glossary.py` presentation helpers) | `storage/persistence.py`, `quantpulse.analysis.*`, `quantpulse.portfolio.*`, `quantpulse.llm.*` |
| `frontend/` | React 19 + TypeScript SPA (Vite), 6 pages, lightweight custom History-API router, trimmed Plotly bundle lazy-loaded only on Stock Detail, and browser-local Portfolio/Watchlist state pinned by golden files | `src/quantpulse/api/` over HTTP (or static pre-rendered JSON on GitHub Pages) |
| `scripts/` | `seed_initial_data.py` (one-time survivorship-aware historical backfill), `refresh_data.py` (incremental/weekly refresh job, run on demand from Settings, CLI, or GitHub Actions dispatch), `build_static_site.py` / `emit_route_pages.py` (static Pages generator), `demo_db_guard.py`, and screenshot/requirement utilities | Everything above |
| `tests/` | `unit/` (fast deterministic module & invariant tests), `integration/` (recorded-fixture ingestion, end-to-end pipeline runs, and Streamlit `AppTest` renders), `property/` (Hypothesis invariant suites) | Mirrors `src/`, `scripts/`, `app/` |

## Design principles worth knowing before changing anything

Covered in depth in [PROJECT_PLAN.md Section 22](PROJECT_PLAN.md#22-methodological-pitfalls-to-avoid):

- **Point-in-time discipline.** Every scorer, forecaster, and backtester reads only data dated on or before its `as_of` date, enforced at read time in `storage/persistence.py`.
- **Coverage-based renormalization, never a phantom zero.** When a category or sub-score has no data for a symbol, it drops out of that symbol's weight denominator (`scoring.build_composite`, the Screener's client-side `reweight`, `recommendations.py`) rather than being counted as zero.
- **Abstain rather than fabricate.** Statistics computed from insufficient observations return `None` rather than unstable figures — VaR's minimum tail size, Sharpe/Sortino's ~1-year observation floor, and the bootstrap's minimum window count all enforce this rule.
- **Relative ranking vs. absolute judgment.** The default rating scheme ranks stocks against peers, so it always assigns Strong Buy to the top decile (modulated in risk-off regimes) — absolute rating mode and the Market Regime Index keep peer rank distinct from market-wide conditions.

## Testing philosophy

Three layers catch distinct failure classes: `tests/unit/` pins deterministic behavior and architectural invariants against hand-checked inputs; `tests/integration/` verifies end-to-end wiring across recorded HTTP fixtures, real temporary SQLite databases, concurrent `ThreadPoolExecutor` runs, and full UI page renders; `tests/property/` generalizes mathematical invariants across randomized Hypothesis inputs (percentile bounds, missing-category renormalization, FIFO lot conservation, and bootstrap reproducibility). `uv run pytest` executes all three.
