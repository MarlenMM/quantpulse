# QuantPulse — deployment and operations

How the two public deployments are built and served, the on-demand data refresh
pipeline, the secrets that switch optional features on, and the engineering
notes behind key subsystems. The [README](../README.md) is the overview; this
is the operational detail.

- [The demo database is a release asset](#the-demo-database-is-a-release-asset)
- [GitHub Pages](#1-github-pages--the-public-link-fully-automated)
- [Streamlit Community Cloud](#2-streamlit-community-cloud--the-full-app-one-manual-step)
- [Data and secrets](#data-and-secrets)
- [Alerts](#alerts--the-refresh-telling-you-when-to-open-the-app)
- [Forward test](#forward-test--trading-the-ratings-not-re-reading-them)
- [Portfolio history](#portfolio-history--value-benchmark-dividends)
- [The SPA reaches parity with Streamlit](#the-spa-reaches-parity-with-streamlit)
- [Charting dependency](#charting-dependency-handled-deliberately)
- [Keyboard and screen-reader budget](#keyboard-and-screen-reader-budget)

## The demo database is a release asset

> **The demo database is a release asset, not a committed file.** As history
> accumulates it ranges from ~70 MB to ~140 MB, and forty committed revisions of
> it had previously reached **309 MB of a 317 MB repository** — 97.5%, against
> 8 MB for every source file, test and document combined. It now lives on the
> rolling [`demo-data`](https://github.com/MarlenMM/quantpulse/releases/tag/demo-data)
> release tag, and historical binary blobs were removed from git history so a
> full clone stays ~13 MB. `./run.sh` downloads it once on first run, and so do
> the Pages build and the hosted Streamlit app; nothing needs an API key.

## Deployments

There are two deployments, and they are deliberately different shapes.

### 1. GitHub Pages — the public link, fully automated

**<https://marlenmm.github.io/quantpulse/>**

The React SPA, served as static files, free on public repos, always on, nothing
to sign into. Pages cannot run Python, so `scripts/build_static_site.py`
pre-renders the read API instead: it runs the real FastAPI app through
Starlette's `TestClient` over the published demo database and writes every
response the client can ask for (525 files, ~29 MB). **The published numbers are
the API's own output**, not a second implementation — the same discipline that
keeps the two front ends agreeing.

Every route is a real file, not a fallback: the build writes an `index.html`
per page and per stock, so `…/stocks/NVDA` answers **200** with its own
`<title>` and Open Graph card rather than the 404-with-the-app-in-the-body that
a single `404.html` gives you. `404.html` is still present for paths that
genuinely do not exist.

`.github/workflows/pages.yml` builds and publishes the site on every push to
`main`, and `.github/workflows/refresh_data.yml` calls it directly after
uploading a refreshed database release asset.

Before publishing, the workflow loads the finished bundle in a real Chromium
browser and verifies rendered figures against the generated JSON payloads. That
gate is load-bearing: the generator and the client agree about filenames by
convention across two languages, and a filename mismatch would 404 requests at
runtime while TypeScript, the bundler, and Python unit tests all stayed green.

**What Pages cannot host:** the server-side Portfolio Manager solvers — the
three optimisers, the rebalancing trade list and the server-rendered history
panel. The demo's Portfolio page implements the browser-local subset (FIFO lots,
P/L, risk, concentration, sector gaps, recommendations); for the optimisers run
`./run.sh` or use the Streamlit deployment below. A CSV exported from the demo
imports into the full app unchanged.

### 2. Streamlit Community Cloud — the full app, one manual step

**Live at <https://quantpulse-demo.streamlit.app>** (Python 3.12, `app/Home.py`,
and the two settings below). On a cold container, whichever page receives the
first request downloads the release database once behind a spinner and upgrades
its schema to `head` if needed; `app/requirements.txt` installs only the
lightweight runtime dependencies (~80 packages, omitting torch, transformers and
spaCy).

Connecting a repository on Streamlit Community Cloud requires an interactive
GitHub sign-in:

1. Go to **<https://share.streamlit.io>** and sign in with GitHub.
2. **Create app** → **Deploy a public app from GitHub**.
3. Fill in: Repository `MarlenMM/quantpulse`, Branch `main`, Main file path
   `app/Home.py`. Under **Advanced settings**, set Python version **3.12**.
4. In the same **Advanced settings** panel, paste this into **Secrets**:
   ```toml
   DATABASE_URL = "sqlite:///./quantpulse_demo.db"
   PORTFOLIO_BACKEND = "session"
   ```
5. **Deploy**. First build takes a few minutes.
6. Open the app. The first page view on a fresh (or woken) container downloads
   the demo database behind a spinner; later views are instant. Any page can be
   the first one — a shared deep link straight to the Screener works.

`app/requirements.txt` is a synchronized copy of the root `requirements.txt`
beside the entrypoint so the host selects it ahead of `uv.lock` and omits
torch, transformers and spaCy — the refresh pipeline's local ML models (~2.5 GB
of wheels), which no UI page imports and the free container tier cannot fit. It
is generated from `uv.lock` by `scripts/sync_requirements.py`, and page-render
tests assert none of the three model libraries is imported during UI rendering.

`PORTFOLIO_BACKEND=session` (ADR 4.5) keeps every visitor's holdings isolated in
their own browser session rather than writing to a shared file. An LLM key
(Section 4.3) is optional — the app runs cleanly without one.

Streamlit Community Cloud auto-redeploys on every push to `main`, and
`quantpulse.demo_data` downloads the `demo-data` release asset on container
startup.

### Data and secrets

`.github/workflows/refresh_data.yml` updates the demo database
(`quantpulse_demo.db` — distinct from a local `quantpulse.db`, see `.gitignore`)
and publishes it to the `demo-data` release so neither public deployment needs
API keys of its own (ADR 4.4).

**Two separate database release assets exist by design:**
- `demo-data` is the published snapshot read by the public demo, the Pages
  build, the hosted Streamlit app, and `./run.sh`.
- [`ci-fixture`](https://github.com/MarlenMM/quantpulse/releases/tag/ci-fixture)
  is pinned by SHA-256 in `demo_data.CI_FIXTURE_SHA256` and read exclusively by
  CI jobs (`ci.yml`), ensuring code and dependency pull requests are tested
  against deterministic inputs rather than fluctuating external data. CI
  migrates `ci-fixture` to `head` before running `pytest` so new migrations are
  exercised immediately.

**On-demand refresh cadence (scheduled polling paused).** Automatic weekday cron
execution in `.github/workflows/refresh_data.yml` is paused so external free
APIs are not polled unattended. Both public deployments serve the latest
published snapshot, and all trailing-window readers anchor to the database's
snapshot date so charts, risk ratios, news feeds and freshness notes remain
consistent over time. To publish a fresh snapshot on demand, dispatch the
workflow manually (**Actions → Data Refresh → Run workflow**, optionally ticking
`force_weekly` or `ignore_market_calendar`), best run after the 16:00 ET US
market close. Before uploading, `scripts/demo_db_guard.py` verifies SQLite
integrity and checks that no append-only table lost rows relative to the pre-run
baseline, saving a one-deep `quantpulse_demo.previous.db` rollback copy.

The in-app refresh button stays disabled in hosted `session` mode
(`MANUAL_REFRESH_ENABLED`), preventing anonymous visitors from launching long
jobs on shared infrastructure where the heavy NLP model wheels are omitted.

To rebuild `quantpulse_demo.db` from scratch locally:

```bash
DATABASE_URL=sqlite:///./quantpulse_demo.db uv run alembic upgrade head
DATABASE_URL=sqlite:///./quantpulse_demo.db uv run python scripts/seed_initial_data.py
gh release upload demo-data quantpulse_demo.db --clobber
```

Optional features unlock via **repository secrets** (Settings → Secrets and
variables → Actions, or `.env` locally). **Without them the pipeline still
runs, leaving unconfigured datasets visibly marked "never run" rather than
scored as zero:**

   | Secret | What it unlocks — and what stays empty without it | Where to get it |
   |---|---|---|
   | `FINNHUB_API_KEY` | Short interest (Section 24's two readings: % of float short, days to cover). **Note:** Finnhub `/stock/metric` short-interest key names are best-effort mappings (`ingestion/short_interest_client.py`) and should be verified on the first run with a live key. Unset, the weekly run logs one line and skips short-interest fetches cleanly | Free key at [finnhub.io/register](https://finnhub.io/register) |
   | `FRED_API_KEY` | Fed funds, CPI, unemployment, GDP, and the 10Y/2Y Treasury series — providing the yield-curve spread, one of the Market Regime Index's four inputs. Unset, the weekly run logs one line naming the six skipped series, and the regime renormalizes over the remaining three inputs (and states so on screen) | Free with a FRED account: [fred.stlouisfed.org/docs/api/api_key.html](https://fred.stlouisfed.org/docs/api/api_key.html) |
   | `SEC_EDGAR_USER_AGENT` | Insider (Form 4) and 13F institutional ownership requests. **Not an API key** — SEC requires a descriptive contact string such as `"QuantPulse name@example.com"` | Any contact string matching [SEC's fair-access policy](https://www.sec.gov/os/accessing-edgar-data) |
   | `ALERT_DISCORD_WEBHOOK_URL` | All pipeline notifications: the rating/pattern data digest (below), failure notices naming the failed job and step with a run link, partial-run notices naming degraded steps, and demo-staleness checks. Unset, each step logs one line and sends nothing | A Discord channel's *Edit Channel → Integrations → Webhooks → New Webhook → Copy Webhook URL* |
   | `ALPACA_API_KEY_ID` + `ALPACA_API_SECRET_KEY` | The paper-trading forward test (below): weekly rebalancing into the top 20 Buy / Strong Buy names and daily equity snapshots in `paper_trading_snapshots`. Unset, the refresh logs one line, places no orders, and the Track Record page explains how to enable it. Records accrue forward from the date credentials are configured | [alpaca.markets](https://alpaca.markets) → switch to **Paper Trading** → generate an API key (both halves) |

   Everything else — prices, options chains, news RSS/GDELT, fundamentals,
   analyst consensus, and the index constituent list — uses keyless public
   endpoints, allowing composite scores to compute with zero credentials (at a
   correspondingly stated `data_confidence`).

   On the public demo repository only `SEC_EDGAR_USER_AGENT` is configured, so
   short interest, FRED Treasury yields, Discord alerts, and Alpaca paper
   trading remain unpopulated in the published demo asset. Each affected surface
   discloses the missing source explicitly rather than imputing neutral zeros or
   hiding the panel.

### Alerts — the refresh telling you when to open the app

Each refresh computes rating changes and newly completed chart formations. With
`ALERT_DISCORD_WEBHOOK_URL` configured, it posts concise, high-signal updates:

* **every** rating change on a held or watchlisted symbol,
* a newly detected chart formation on one of those symbols at confidence ≥ 70
  completed within the trailing 30 days,
* and, across the rest of the universe, only transitions that **land on** Strong
  Buy or Strong Sell.

Measured against the published demo database, reporting *every* universe rating
change would emit 96–195 lines per run — roughly twice Discord's 2,000-character
limit. The scoped rules above produce a single ~800-character message, and runs
with zero qualifying events send nothing at all.

**Pipeline health notices share the same webhook:** a failed `refresh_data.yml`
or `pages.yml` run posts the failed job, step name, and run URL
(`scripts/pipeline_alert.py failure`), and partial refreshes report which
optional step degraded. Treat the webhook URL as a credential; it is passed
exclusively via environment variables and redacted from exception messages.

### Forward test — trading the ratings, not re-reading them

The historical walk-forward backtest on the Track Record page evaluates the
**momentum category** rather than the full 7-category composite rating, because
five of the seven categories begin accumulating point-in-time history only from
the first pipeline run.

To evaluate the full published rating out-of-sample without look-ahead bias,
the pipeline supports forward paper trading via Alpaca. When credentials are
set, the weekly run rebalances equal-weight whole-share positions across the top
20 Buy / Strong Buy equities and records account equity snapshots in
`paper_trading_snapshots`:

* **The live brokerage host is unreachable by construction.** `paper-api.alpaca.markets`
  is a module constant in `src/quantpulse/execution/alpaca.py` re-validated on
  every request (allowing only the paper host or loopback in tests); no
  environment variable can redirect orders to `api.alpaca.markets`.
* **Short records are never annualised.** Total return is reported over its
  exact observation window rather than extrapolated into an unstable annualized
  CAGR before sufficient history exists.

### Portfolio history — value, benchmark, dividends

The Portfolio Manager's History section reconstructs historical performance
directly from the transaction ledger: invested market value over time, a
**time-weighted return** comparison against the S&P 500 (`^GSPC`), and cash
dividends credited strictly on shares held as of each dividend's **ex-date**.

Time-weighted return chains sub-period returns after stripping external cash
flows, preventing mid-period purchases or withdrawals from distorting strategy
performance against the index. Uninvested cash is excluded from historical
curves because `PortfolioState` records current cash rather than a dated
deposit/withdrawal ledger.

### The SPA reaches parity with Streamlit

The static React SPA includes client-side counterparts for key interactive
workflows while keeping the REST API strictly read-only (ADR 4.5):

- **CSV export** on the Screener (reflecting active weight sliders, filters, and
  rating mode) and on Track Record (including `signal_name` and
  `assumed_txn_cost`).
- **Compare mode** displaying 2–4 symbols' weight-independent sub-scores side by
  side, rendering missing categories as em dashes rather than zeros.
- **Browser-local Watchlist and Portfolio pages** backed by `localStorage`.
  `frontend/src/lib/portfolio.ts` ports the engine's FIFO lot accounting,
  recommendation rules, sector weights, and portfolio risk metrics, pinned
  against Python to `1e-9` via `frontend/tests/fixtures/portfolio-golden.json`.

### Charting dependency, handled deliberately

`frontend/src/lib/plotly.ts` registers only the three Plotly trace types the
application renders (`candlestick`, `scatter`, `scatterpolar`) via
`react-plotly.js/factory`, cutting the Stock Detail chart bundle by >70% while
keeping the landing Dashboard completely free of Plotly (`RegimeGauge.tsx` is a
zero-dependency SVG dial). Both Playwright suites load built bundles in real
Chromium browsers and assert rendered trace types so bundler or CJS/ESM interop
regressions cannot pass CI silently.

### Keyboard and screen-reader budget

Paginating the 503-company Screener at 50 rows per page reduces focusable
controls on the page from **1,535 to 178** (and DOM nodes from **7,695 to 962**)
while preserving absolute universe rank numbers, full-filter CSV export, native
browser find-in-page on visible rows, and a keyboard skip link past the header.
