import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest
from sqlalchemy import Engine, create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker

import seed_initial_data as seed
from quantpulse.analysis import risk
from quantpulse.storage.models import Base, IndexMembershipHistory, PriceHistory, RefreshLog, Ticker


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    eng = create_engine(f"sqlite:///{tmp_path / 'seed.db'}")
    Base.metadata.create_all(eng)
    return eng


@pytest.fixture
def factory(engine: Engine) -> sessionmaker:
    return sessionmaker(bind=engine)


def _session_factory(factory: sessionmaker):
    @contextmanager
    def _get_session() -> Iterator[Session]:
        s = factory()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    return _get_session


def _membership() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "index_name": "S&P 500",
                "symbol": "AAPL",
                "added_date": date(1996, 1, 2),
                "removed_date": None,
            },
            {
                "index_name": "S&P 500",
                "symbol": "AABA",
                "added_date": date(1999, 12, 8),
                "removed_date": date(2017, 6, 19),
            },
        ]
    )


def _price_df(symbol: str, start: str, rows: int = 3) -> pd.DataFrame:
    dates = pd.date_range(start, periods=rows, freq="D")
    return pd.DataFrame(
        {
            "date": dates,
            "symbol": symbol,
            "open": 1.0,
            "high": 2.0,
            "low": 0.5,
            "close": 1.5,
            "adj_close": 1.5,
            "volume": 100,
        }
    )


def test_seed_tickers_sets_active_flag_from_membership(factory: sessionmaker) -> None:
    current = pd.DataFrame(
        [{"symbol": "AAPL", "name": "Apple Inc.", "sector": "Tech", "industry": "Devices"}]
    )
    with (
        patch.object(seed.wikipedia_client, "fetch_sp500_constituents", return_value=current),
        factory() as session,
    ):
        count = seed.seed_tickers(session, _membership())
        session.commit()

    with factory() as session:
        tickers = {t.symbol: t for t in session.scalars(select(Ticker))}

    assert count == 2
    assert tickers["AAPL"].is_active is True
    assert tickers["AAPL"].sector == "Tech"  # enriched from current metadata
    assert tickers["AABA"].is_active is False  # removed name -> inactive placeholder
    assert tickers["AABA"].name == "AABA"


def test_seed_tickers_does_not_clobber_existing_rows(factory: sessionmaker) -> None:
    with factory() as session:
        session.add(Ticker(symbol="AAPL", name="Existing Rich Name", sector="RealSector"))
        session.commit()

    empty = pd.DataFrame(columns=["symbol", "name", "sector", "industry"])
    with (
        patch.object(seed.wikipedia_client, "fetch_sp500_constituents", return_value=empty),
        factory() as session,
    ):
        seed.seed_tickers(session, _membership())
        session.commit()

    with factory() as session:
        aapl = session.get(Ticker, "AAPL")
    assert aapl.name == "Existing Rich Name"  # on-conflict-do-nothing preserved it


def test_seed_index_membership_replaces_not_duplicates(factory: sessionmaker) -> None:
    with (
        patch.object(
            seed.wikipedia_client,
            "fetch_sp500_constituents",
            return_value=pd.DataFrame(columns=["symbol", "name", "sector", "industry"]),
        ),
        factory() as session,
    ):
        seed.seed_tickers(session, _membership())
        seed.seed_index_membership(session, _membership())
        seed.seed_index_membership(session, _membership())  # re-seed
        session.commit()

    with factory() as session:
        rows = session.scalar(select(func.count()).select_from(IndexMembershipHistory))
    assert rows == 2  # replaced, not appended to 4


def test_needs_backfill_logic(factory: sessionmaker) -> None:
    with factory() as session:
        session.add(Ticker(symbol="OLD", name="Old"))
        session.add(
            PriceHistory(
                symbol="OLD",
                date=date(2005, 1, 3),
                open=1,
                high=1,
                low=1,
                close=1,
                adj_close=1,
                volume=1,
            )
        )
        session.commit()

    cutoff = date(2026, 1, 1)
    with factory() as session:
        assert seed._needs_backfill(session, "OLD", cutoff) is False  # has deep history
        assert seed._needs_backfill(session, "MISSING", cutoff) is True


def test_backfill_prices_skips_already_backfilled_and_fetches_the_rest(
    factory: sessionmaker,
) -> None:
    with factory() as session:
        for sym in ("AAPL", "AABA"):
            session.add(Ticker(symbol=sym, name=sym))
        # AAPL already has deep history (backfilled); AABA has none.
        session.add(
            PriceHistory(
                symbol="AAPL",
                date=date(2000, 1, 3),
                open=1,
                high=1,
                low=1,
                close=1,
                adj_close=1,
                volume=1,
            )
        )
        session.commit()

    with patch.object(
        seed.yfinance_client, "fetch_price_history", return_value=_price_df("AABA", "2015-01-05")
    ) as mock_fetch:
        written, skipped = seed.backfill_prices(
            ["AAPL", "AABA"],
            period="max",
            session_factory=_session_factory(factory),
            today=date(2026, 7, 22),
        )

    mock_fetch.assert_called_once_with("AABA", period="max")
    assert skipped == 1
    assert written == 3


def test_backfill_drops_incomplete_bars_instead_of_aborting(factory: sessionmaker) -> None:
    # The first real 1,206-symbol run died 12 seconds in on
    # "NOT NULL constraint failed: price_history.close" -- deep history for a
    # long-dead ticker is full of partial bars. One must cost one bar.
    with factory() as session:
        session.add(Ticker(symbol="AABA", name="AABA"))
        session.commit()

    df = _price_df("AABA", "2015-01-05")
    df.loc[1, "close"] = float("nan")

    with patch.object(seed.yfinance_client, "fetch_price_history", return_value=df):
        written, _ = seed.backfill_prices(
            ["AABA"],
            period="max",
            session_factory=_session_factory(factory),
            today=date(2026, 7, 22),
        )

    assert written == 2
    with factory() as session:
        assert len(session.scalars(select(PriceHistory)).all()) == 2


def test_deep_price_history_fits_the_default_variable_limit(factory: sessionmaker) -> None:
    # Forty years of daily bars is about 10,000 rows of eight columns. Debian's
    # SQLite takes that in one statement; the default limit of 32,766 does not.
    with factory() as session:
        driver = session.connection().connection.driver_connection
        driver.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32_766)
        session.add(Ticker(symbol="AAPL", name="AAPL"))

        bars = _price_df("AAPL", "1986-01-01", 10_000)
        assert seed._upsert_price_history(session, bars) == 10_000
        assert session.scalar(select(func.count()).select_from(PriceHistory)) == 10_000


def test_one_unstorable_symbol_does_not_abort_the_whole_backfill(factory: sessionmaker) -> None:
    # The caller's try/except used to wrap only the fetch, so a write failure
    # took the entire run with it. Symbols after the bad one must still land.
    with factory() as session:
        for sym in ("AABA", "GOOD"):
            session.add(Ticker(symbol=sym, name=sym))
        session.commit()

    broken = _price_df("AABA", "2015-01-05").drop(columns=["adj_close"])
    good = _price_df("GOOD", "2015-01-05")

    with patch.object(seed.yfinance_client, "fetch_price_history", side_effect=[broken, good]):
        written, _ = seed.backfill_prices(
            ["AABA", "GOOD"],
            period="max",
            session_factory=_session_factory(factory),
            today=date(2026, 7, 22),
        )

    assert written == 3, "the symbol after the failure must still be written"
    with factory() as session:
        stored = {row.symbol for row in session.scalars(select(PriceHistory)).all()}
    assert stored == {"GOOD"}


def test_run_end_to_end_historical_mode(factory: sessionmaker) -> None:
    current = pd.DataFrame(
        [{"symbol": "AAPL", "name": "Apple Inc.", "sector": "Tech", "industry": "Devices"}]
    )
    with (
        patch.object(seed, "resolve_membership", return_value=(_membership(), "historical")),
        patch.object(seed.wikipedia_client, "fetch_sp500_constituents", return_value=current),
        patch.object(
            seed.yfinance_client,
            "fetch_price_history",
            side_effect=lambda symbol, period: _price_df(symbol, "2010-01-04"),
        ),
    ):
        seed.run(period="max", session_factory=_session_factory(factory))

    with factory() as session:
        # Two constituents plus the market index, which a cold start backfills
        # alongside them so a fresh database comes up with a beta benchmark as
        # deep as the history it will be regressed against.
        assert session.scalar(select(func.count()).select_from(Ticker)) == 3
        assert session.scalar(select(func.count()).select_from(IndexMembershipHistory)) == 2
        assert session.scalar(select(func.count()).select_from(PriceHistory)) == 9
        benchmark = session.get(Ticker, risk.MARKET_INDEX_SYMBOL)
        assert benchmark is not None
        # The two flags that keep it out of the screener, the search catalogue
        # and every scoring read. A seeded index without them is a 501st stock.
        assert benchmark.asset_type == "index"
        assert benchmark.is_active is False
        assert (
            session.scalar(
                select(func.count())
                .select_from(PriceHistory)
                .where(PriceHistory.symbol == risk.MARKET_INDEX_SYMBOL)
            )
            == 3
        )
        logs = session.scalars(select(RefreshLog)).all()
    assert len(logs) == 1
    assert logs[0].status == "success"


def test_run_flags_survivorship_bias_in_fallback_mode(factory: sessionmaker) -> None:
    with (
        patch.object(seed, "resolve_membership", return_value=(_membership(), "current_only")),
        patch.object(
            seed.wikipedia_client,
            "fetch_sp500_constituents",
            return_value=pd.DataFrame(columns=["symbol", "name", "sector", "industry"]),
        ),
    ):
        seed.run(skip_prices=True, session_factory=_session_factory(factory))

    with factory() as session:
        logs = session.scalars(select(RefreshLog)).all()
    assert logs[0].status == "partial_survivorship_biased"


def _seed_membership_rows(session: Session, rows: list[dict]) -> None:
    for row in rows:
        session.add(IndexMembershipHistory(index_name="S&P 500", **row))


def test_assess_survivorship_coverage_counts_removed_names_with_prices(
    factory: sessionmaker,
) -> None:
    with factory() as session:
        _seed_membership_rows(
            session,
            [
                {"symbol": "LIVE", "added_date": date(2000, 1, 1), "removed_date": None},
                {
                    "symbol": "COVERED",
                    "added_date": date(2001, 1, 1),
                    "removed_date": date(2017, 1, 1),
                },
                {
                    "symbol": "MISSING",
                    "added_date": date(2002, 1, 1),
                    "removed_date": date(2019, 1, 1),
                },
            ],
        )
        # Only the delisted COVERED name has price history; MISSING has none.
        session.add(
            PriceHistory(
                symbol="COVERED",
                date=date(2016, 1, 4),
                open=1,
                high=1,
                low=1,
                close=1,
                adj_close=1,
                volume=1,
            )
        )
        session.commit()

    with factory() as session:
        coverage = seed.assess_survivorship_coverage(session)

    assert coverage.removed_members == 2  # COVERED + MISSING (LIVE is still open)
    assert coverage.removed_with_prices == 1  # only COVERED
    assert coverage.coverage == 0.5


def test_assess_survivorship_coverage_is_full_when_nothing_removed(factory: sessionmaker) -> None:
    with factory() as session:
        _seed_membership_rows(
            session, [{"symbol": "LIVE", "added_date": date(2000, 1, 1), "removed_date": None}]
        )
        session.commit()
    with factory() as session:
        coverage = seed.assess_survivorship_coverage(session)
    assert coverage.removed_members == 0 and coverage.coverage == 1.0 and not coverage.has_gap


def test_run_flags_survivorship_gap_when_delisted_prices_are_missing(
    factory: sessionmaker,
) -> None:
    # Historical membership resolves fine, but yfinance returns nothing for the
    # delisted name (as it usually does) -- the run must report the gap, not an
    # unqualified success.
    current = pd.DataFrame(
        [{"symbol": "AAPL", "name": "Apple Inc.", "sector": "Tech", "industry": "Devices"}]
    )
    empty_prices = pd.DataFrame(
        columns=["date", "symbol", "open", "high", "low", "close", "adj_close", "volume"]
    )

    def _fetch(symbol: str, period: str) -> pd.DataFrame:
        return _price_df(symbol, "2010-01-04") if symbol == "AAPL" else empty_prices

    with (
        patch.object(seed, "resolve_membership", return_value=(_membership(), "historical")),
        patch.object(seed.wikipedia_client, "fetch_sp500_constituents", return_value=current),
        patch.object(seed.yfinance_client, "fetch_price_history", side_effect=_fetch),
    ):
        seed.run(period="max", session_factory=_session_factory(factory))

    with factory() as session:
        logs = session.scalars(select(RefreshLog)).all()
    # AABA (removed 2017) got no prices -> 0% coverage of removed names -> gap.
    assert logs[0].status == "partial_survivorship_gap"
