"""Every Streamlit page renders against the *real* committed data, and against thin data.

`test_ui_pages_render.py` already renders all seven pages against an empty
database and a synthetic seed. This adds the two shapes that have actually
produced bugs in this project, neither of which a hand-built fixture reproduces:

* **The committed `quantpulse_demo.db`** -- the file the live demo serves, with
  503 real tickers, three years of prices, and *partial* category coverage
  (fundamentals, analyst and sentiment are empty until a weekly run completes).
  The Screener once crashed with `StreamlitDuplicateElementId` in exactly this
  state, and nothing caught it because every existing fixture seeded all seven
  categories.
* **A deliberately thin holding** -- a newly-added constituent with a handful of
  bars and no score at all, which is what a real index addition looks like the
  day it lands.

**One subprocess per page, and that is load-bearing.** Rendering several pages
against the full-size demo database inside one interpreter dies with SIGSEGV
(exit 139) and no traceback -- a native-level crash in this environment that is
indistinguishable from a page bug until you isolate it. `tests/support/
render_one_page.py` is the child; this file is the parent.
"""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
APP = REPO / "app"
RUNNER = REPO / "tests" / "support" / "render_one_page.py"
DEMO_DB = REPO / "quantpulse_demo.db"

PAGES = [APP / "Home.py", *sorted((APP / "pages").glob("*.py"))]

pytestmark = pytest.mark.skipif(
    not DEMO_DB.exists(),
    reason="quantpulse_demo.db is not present; nothing real to render against",
)


def _render(
    page: Path, database: Path, holding: str | None = None
) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, str(RUNNER), str(page), str(database)]
    if holding:
        command.append(holding)
    return subprocess.run(command, capture_output=True, text=True, timeout=300, cwd=REPO)


@pytest.fixture(scope="module")
def real_database(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A copy of the committed demo database -- never the file itself."""
    target = tmp_path_factory.mktemp("real-data") / "demo.db"
    shutil.copy(DEMO_DB, target)
    return target


@pytest.fixture(scope="module")
def thin_database(real_database: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The real database plus a newly-added ticker: priced, but not yet scored.

    This is the shape a real index addition takes on day one -- present in the
    universe, a few bars of history, no composite score, no forecast. Pages have
    to cope with a symbol that is in some reads and absent from others.
    """
    target = tmp_path_factory.mktemp("thin-data") / "demo.db"
    shutil.copy(real_database, target)

    connection = sqlite3.connect(target)
    try:
        connection.execute(
            "INSERT OR REPLACE INTO tickers (symbol, name, sector, asset_type, is_active)"
            " VALUES ('NEWCO', 'NewCo Holdings', 'Industrials', 'equity', 1)"
        )
        max_date_row = connection.execute("SELECT MAX(date) FROM price_history").fetchone()
        last = (
            date.fromisoformat(max_date_row[0])
            if max_date_row and max_date_row[0]
            else date.today()
        )
        level = 42.0
        for offset in range(8, 0, -1):
            level *= 1.004
            connection.execute(
                "INSERT OR IGNORE INTO price_history"
                " (symbol, date, open, high, low, close, adj_close, volume)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "NEWCO",
                    (last - timedelta(days=offset)).isoformat(),
                    level,
                    level * 1.01,
                    level * 0.99,
                    level,
                    level,
                    500_000,
                ),
            )
        connection.commit()
    finally:
        connection.close()
    return target


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.stem)
def test_page_renders_against_the_committed_demo_database(page: Path, real_database: Path) -> None:
    result = _render(page, real_database)
    assert result.returncode == 0, (
        f"{page.name} failed against the real demo database\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr[-2000:]}"
    )


def test_stock_detail_names_the_categories_behind_the_score(real_database: Path) -> None:
    """Not the coverage percentage -- the categories themselves.

    "good coverage (80%)" says how much of the profile's weight had data and
    never says what was missing. On the committed database that 80% is news
    sentiment and industry/macro being absent from all 503 names, and for five
    weeks in 2026 that state was indistinguishable on this page from a fully
    covered one.

    Asserted against the real database rather than a fixture because this state
    only occurs naturally there: a hand-built row would have to have the absence planted
    in it, at which point the test asserts the plant.
    """
    page = next(candidate for candidate in PAGES if candidate.stem == "2_Stock_Detail")
    result = _render(page, real_database)
    assert result.returncode == 0, result.stderr[-2000:]
    assert "behind this score" in result.stdout, result.stdout[-1500:]
    # The sentence has to name a category, not merely count them.
    assert "news sentiment" in result.stdout, result.stdout[-1500:]


def test_the_screener_says_when_a_category_is_missing_from_every_row(
    real_database: Path,
) -> None:
    """Universe-level companion check for missing-category reporting.

    One name missing a category is ordinary. Every name missing it is a broken
    input, and the table looks identical either way: 503 valid rows, all reading
    "good coverage (80%)".
    """
    page = next(candidate for candidate in PAGES if candidate.stem == "1_Screener")
    result = _render(page, real_database)
    assert result.returncode == 0, result.stderr[-2000:]
    assert "Missing from every row below" in result.stdout, result.stdout[-1500:]


def test_portfolio_renders_holding_only_a_newly_added_ticker(thin_database: Path) -> None:
    """The Portfolio page, holding nothing but an eight-bar unscored symbol.

    Only this page is parametrized on the thin shape, and that is a deliberate
    narrowing rather than an oversight. An unscored ticker is invisible to every
    other page -- they all read the scored universe -- so rendering them against
    the thin database produced byte-identical output to the real one. Seven
    duplicate tests that cannot fail differently are worse than one that can.

    Holding it is what forces the short-history path: volatility, Sharpe,
    Sortino, beta, VaR, all three optimizers and the correlation clustering each
    have to decline on eight observations and say why, rather than raising or
    publishing a number built from nothing.
    """
    page = APP / "pages" / "3_Portfolio.py"
    result = _render(page, thin_database, holding="NEWCO")
    assert result.returncode == 0, (
        "Portfolio failed while holding a newly-added, unscored, 8-bar ticker\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr[-2000:]}"
    )


def test_portfolio_history_renders_against_the_real_database(real_database: Path) -> None:
    """The Portfolio page's time axis, holding the example portfolio.

    The default render of this page holds nothing, so `render_history` returns
    before it draws anything -- the seven-page sweep above proves the section
    does not crash a page that never reaches it. This one holds five long-held,
    well-covered names against the committed database, which is the only way the
    value curve, the time-weighted benchmark comparison and the dividend total
    are actually exercised.
    """
    portfolio = next(page for page in PAGES if page.stem == "3_Portfolio")
    result = _render(portfolio, real_database, "example")

    assert result.returncode == 0, (
        f"the Portfolio page failed while rendering its history panels\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr[-2000:]}"
    )
    # The section has to have been reached, not merely not-crashed: the page
    # renders happily without it.
    assert "History" in result.stdout, result.stdout[-1500:]
    assert "time-weighted" in result.stdout.lower(), (
        "the benchmark comparison must be labelled time-weighted -- a portfolio "
        "curve beside an index without that label is the value-ratio mistake\n"
        f"{result.stdout[-1500:]}"
    )


def test_settings_reports_effective_weights_against_the_real_ranking(
    real_database: Path,
) -> None:
    """Effective-weights panel: stated weight compared against realised rank influence.

    Asserted on the real database because this discrepancy only occurs naturally there — the
    disagreement between weight and influence comes from the correlation
    structure of 503 real names, and any fixture small enough to hand-write
    would have to have that structure planted in it, at which point the test is
    asserting the plant rather than the pipeline.
    """
    settings = next(page for page in PAGES if page.stem == "5_Settings")
    result = _render(settings, real_database)
    assert result.returncode == 0, (
        f"the Settings page failed rendering its effective-weights panel\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr[-2000:]}"
    )
    rendered = result.stdout

    assert "Effective weights" in rendered
    # Influence is named as a rank correlation, not left to look like a weight.
    assert "rank correlation" in rendered, rendered[-1500:]
    # The pair that explains the column must be shown, not just the column.
    assert "move together" in rendered, rendered[-1500:]
    assert "Technical" in rendered and "Momentum" in rendered

    # Whether the zero-coverage warning should appear is read from the database
    # rather than from the page. Phrasing it as `if "had no data" in rendered`
    # made the assertion cancel itself: deleting the sentence also deleted the
    # check, and that mutation passed.
    import sqlite3

    from quantpulse.analysis.investor_profiles import CATEGORIES

    connection = sqlite3.connect(real_database)
    try:
        as_of = connection.execute(
            "select max(date) from composite_scores where profile='balanced'"
        ).fetchone()[0]
        uncovered = [
            category
            for category in CATEGORIES
            if connection.execute(
                f"select count({category}_score) from composite_scores "
                f"where profile='balanced' and date=?",
                (as_of,),
            ).fetchone()[0]
            == 0
        ]
    finally:
        connection.close()

    if uncovered:
        assert "had no data at all" in rendered, (uncovered, rendered[-1500:])
        # A phrase unique to this warning. Asserting on "renormalized" passed
        # with the whole sentence rewritten, because the Methodology section
        # further down the same page uses that word too.
        assert "doing more work than its stated weight says" in rendered, (
            uncovered,
            rendered[-1500:],
        )
    else:
        assert "had no data at all" not in rendered, rendered[-1500:]
