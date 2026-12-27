import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest
import sqlalchemy as sa
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

import refresh_data
from quantpulse.alerting import discord, rules
from quantpulse.analysis import backtest as bt
from quantpulse.analysis import risk, scoring
from quantpulse.execution import alpaca
from quantpulse.ingestion import historical_constituents_client as hist
from quantpulse.storage import persistence
from quantpulse.storage.models import (
    AnalystConsensus,
    BacktestResult,
    Base,
    CompositeScore,
    FundamentalsSnapshot,
    IndexMembershipHistory,
    MarketRegime,
    NewsEvent,
    OptionsSignal,
    PatternSignal,
    PriceHistory,
    RefreshLog,
    Ticker,
)
from quantpulse.utils.market_calendar import is_trading_day


@pytest.fixture(autouse=True)
def _google_news_fallback_is_offline() -> Iterator[None]:
    """Tier-2's Google News fallback returns nothing unless a test says otherwise.

    An *empty* GDELT week falls back to Google News, and many tests here
    mock GDELT to an empty frame and then run the weekly branch. Unstubbed, each
    of them fetched ~100 live headlines per basket and ran the real FinBERT and
    BART models over them: one test went from about a second to 23.5, the local
    suite from ~2 minutes to ~5.5, and CI's test step past 18 minutes --
    network-dependent and nondeterministic, and invisible to the Tier-2 tests,
    which all patch this call themselves.

    A test that wants articles patches it again inside; the innermost patch wins.
    """
    empty = pd.DataFrame(
        columns=["title", "link", "summary", "published_at", "source", "symbol", "tier"]
    )
    with patch("refresh_data.news_client.fetch_google_news_query", return_value=empty):
        yield


def _empty_df(columns: list[str]) -> pd.DataFrame:
    return pd.DataFrame(columns=columns)


def _stamp_migration_head(eng: Engine) -> None:
    """Record the current Alembic head on a `create_all`-built database.

    `run()` refuses to start against a database that isn't migrated up to head,
    and it now checks that through its *own* session -- i.e. the temporary
    database these tests actually use. A `create_all` schema has the right
    tables but no `alembic_version` row at all, so without this the guard sees
    "no revision" and (correctly) refuses. Stamping mirrors what
    `alembic upgrade head` leaves behind.
    """
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    root = Path(__file__).resolve().parents[2]
    head = ScriptDirectory.from_config(Config(str(root / "alembic.ini"))).get_current_head()
    with eng.begin() as connection:
        connection.execute(sa.text("CREATE TABLE IF NOT EXISTS alembic_version (version_num TEXT)"))
        connection.execute(sa.text("DELETE FROM alembic_version"))
        connection.execute(
            sa.text("INSERT INTO alembic_version (version_num) VALUES (:v)"), {"v": head}
        )


@pytest.fixture(autouse=True)
def _no_live_listing_fetch():
    """No test in this file may reach Nasdaq's symbol directory over the network.

    `run()` syncs the searchable catalogue, so without this every test that
    drives it would make a live HTTP call -- slow, flaky, and (worse) it would
    insert 13,000 real symbols into a fixture built around three. The catalogue
    tests below patch this with their own rows.
    """
    with patch(
        "refresh_data.listing_client.fetch_us_listings",
        return_value=pd.DataFrame(columns=["symbol", "name", "exchange", "asset_type"]),
    ):
        yield


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    eng = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(eng)
    _stamp_migration_head(eng)
    return eng


@pytest.fixture
def session(engine: Engine) -> Iterator[Session]:
    factory = sessionmaker(bind=engine)
    with factory() as s:
        yield s


def _price_df(symbol: str, start: str = "2026-07-13", rows: int = 5) -> pd.DataFrame:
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
            "volume": 1000,
        }
    )


def test_sync_universe_inserts_and_deactivates(session: Session) -> None:
    session.add(Ticker(symbol="OLD", name="Old Co", asset_type="equity", is_active=True))
    session.flush()

    constituents = pd.DataFrame(
        [
            {
                "symbol": "NEW",
                "name": "New Co",
                "sector": "Tech",
                "industry": "Software",
                "exchange": None,
                "asset_type": "equity",
                "is_active": True,
            }
        ]
    )
    with patch("refresh_data.wikipedia_client.fetch_sp500_constituents", return_value=constituents):
        count = refresh_data.sync_universe(session)

    assert count == 1
    tickers = {t.symbol: t for t in session.scalars(select(Ticker))}
    assert tickers["NEW"].is_active is True
    assert tickers["OLD"].is_active is False


_RECONCILE_DAY = date(2026, 7, 22)


def _member(session: Session, symbol: str, added: date, removed: date | None) -> None:
    session.add(
        IndexMembershipHistory(
            index_name="S&P 500", symbol=symbol, added_date=added, removed_date=removed
        )
    )


def test_reconcile_opens_interval_for_a_new_member(session: Session) -> None:
    session.add(Ticker(symbol="NEW", name="New", asset_type="equity", is_active=True))
    session.flush()
    changed = refresh_data.reconcile_index_membership(session, _RECONCILE_DAY)
    rows = session.scalars(
        select(IndexMembershipHistory).where(IndexMembershipHistory.symbol == "NEW")
    ).all()
    assert changed == 1
    assert len(rows) == 1 and rows[0].removed_date is None and rows[0].added_date == _RECONCILE_DAY


def test_reconcile_closes_interval_for_a_departed_member(session: Session) -> None:
    # A name still open in membership but no longer active in the index -> closed.
    session.add(Ticker(symbol="OLD", name="Old", asset_type="equity", is_active=False))
    _member(session, "OLD", date(2000, 1, 1), None)
    session.flush()
    changed = refresh_data.reconcile_index_membership(session, _RECONCILE_DAY)
    row = session.scalars(
        select(IndexMembershipHistory).where(IndexMembershipHistory.symbol == "OLD")
    ).one()
    assert changed == 1 and row.removed_date == _RECONCILE_DAY


def test_reconcile_is_idempotent_on_a_steady_index(session: Session) -> None:
    session.add(Ticker(symbol="AAA", name="A", asset_type="equity", is_active=True))
    _member(session, "AAA", date(2000, 1, 1), None)
    session.flush()
    assert refresh_data.reconcile_index_membership(session, _RECONCILE_DAY) == 0


def test_reconcile_reopens_a_readmitted_name_keeping_the_old_interval(session: Session) -> None:
    # AAA was a member, was removed, and is a current member again: a new open
    # interval opens while the old closed one is preserved (Section 6.9).
    session.add(Ticker(symbol="AAA", name="A", asset_type="equity", is_active=True))
    _member(session, "AAA", date(2000, 1, 1), date(2010, 1, 1))
    session.flush()
    changed = refresh_data.reconcile_index_membership(session, _RECONCILE_DAY)
    rows = session.scalars(
        select(IndexMembershipHistory)
        .where(IndexMembershipHistory.symbol == "AAA")
        .order_by(IndexMembershipHistory.added_date)
    ).all()
    assert changed == 1 and len(rows) == 2
    assert rows[0].removed_date == date(2010, 1, 1)  # old membership preserved
    assert rows[1].added_date == _RECONCILE_DAY and rows[1].removed_date is None  # reopened


def test_upsert_price_history_is_idempotent(session: Session) -> None:
    df = _price_df("AAPL", rows=3)

    first = refresh_data._upsert_price_history(session, df)
    second = refresh_data._upsert_price_history(session, df)
    session.flush()

    rows = session.scalars(select(PriceHistory).where(PriceHistory.symbol == "AAPL")).all()
    assert first == 3
    assert second == 3
    assert len(rows) == 3  # same (symbol, date) keys -> updated in place, not duplicated


def test_upsert_price_history_drops_bars_missing_a_required_field(session: Session) -> None:
    # The exact production failure (Actions run 30878926050): yfinance returned
    # a bar with a NaN close, the NOT NULL insert raised, and the whole nightly
    # run rolled back -- leaving the deployed demo four days stale while the
    # workflow still exited 0. An incomplete bar must cost that bar only.
    df = _price_df("AAPL", rows=3)
    df.loc[1, "close"] = float("nan")

    written = refresh_data._upsert_price_history(session, df)
    session.flush()

    rows = session.scalars(select(PriceHistory).where(PriceHistory.symbol == "AAPL")).all()
    assert written == 2
    assert len(rows) == 2
    assert all(row.close == 1.5 for row in rows)


def test_upsert_price_history_skips_a_frame_with_no_complete_bar(session: Session) -> None:
    df = _price_df("AAPL", rows=2)
    df["adj_close"] = float("nan")

    assert refresh_data._upsert_price_history(session, df) == 0
    session.flush()
    assert session.scalars(select(PriceHistory)).all() == []


def test_one_bad_ticker_does_not_discard_every_other_tickers_writes(session: Session) -> None:
    # Per-symbol SAVEPOINT isolation: the loop in `run()` writes ~500 tickers in
    # one session, so an exception on one used to take the whole batch with it.
    good_before = refresh_data._upsert_price_history(session, _price_df("AAPL", rows=2))

    try:
        with session.begin_nested():
            # A frame missing a NOT NULL column entirely still raises at insert
            # (the dropna guard can only drop rows, not invent a column) --
            # standing in for any per-symbol write failure.
            broken = _price_df("NOSUCH", rows=2).drop(columns=["adj_close"])
            refresh_data._upsert_price_history(session, broken)
            session.flush()
    except Exception:
        pass

    good_after = refresh_data._upsert_price_history(session, _price_df("MSFT", rows=2))
    session.flush()

    symbols = {row.symbol for row in session.scalars(select(PriceHistory)).all()}
    assert good_before == 2 and good_after == 2
    assert "AAPL" in symbols, "writes made before the failure must survive it"
    assert "MSFT" in symbols, "writes made after the failure must still land"
    assert "NOSUCH" not in symbols


def test_upsert_fundamentals_does_not_overwrite_same_day_snapshot(session: Session) -> None:
    today = date(2026, 7, 21)
    refresh_data._upsert_fundamentals(session, "AAPL", today, {"symbol": "AAPL", "pe": 10.0})
    refresh_data._upsert_fundamentals(session, "AAPL", today, {"symbol": "AAPL", "pe": 999.0})
    session.flush()

    row = session.scalars(
        select(FundamentalsSnapshot).where(
            FundamentalsSnapshot.symbol == "AAPL", FundamentalsSnapshot.as_of_date == today
        )
    ).one()
    assert row.pe == 10.0  # first write wins -- point-in-time data is append-only


def test_upsert_analyst_consensus_does_not_overwrite_same_day_snapshot(session: Session) -> None:
    today = date(2026, 7, 21)
    data = {
        "symbol": "AAPL",
        "strong_buy": 1,
        "buy": 2,
        "hold": 3,
        "sell": 0,
        "strong_sell": 0,
        "mean_price_target": 100.0,
    }
    refresh_data._upsert_analyst_consensus(session, "AAPL", today, data)
    refresh_data._upsert_analyst_consensus(
        session, "AAPL", today, {**data, "mean_price_target": 999.0}
    )
    session.flush()

    row = session.scalars(
        select(AnalystConsensus).where(
            AnalystConsensus.symbol == "AAPL", AnalystConsensus.as_of_date == today
        )
    ).one()
    assert row.mean_price_target == 100.0


def test_fetch_ticker_data_only_fetches_prices_on_non_weekly_days() -> None:
    with (
        patch(
            "refresh_data.yfinance_client.fetch_price_history", return_value=_price_df("AAPL")
        ) as mock_price,
        patch("refresh_data.yfinance_client.fetch_fundamentals") as mock_fundamentals,
        patch("refresh_data.yfinance_client.fetch_analyst_consensus") as mock_analyst,
        patch("refresh_data.options_client.fetch_options_signals", return_value=None),
    ):
        result = refresh_data.fetch_ticker_data("AAPL", last_price_date=None, is_weekly=False)

    mock_price.assert_called_once()
    mock_fundamentals.assert_not_called()
    mock_analyst.assert_not_called()
    assert result.errors == []
    assert result.price_df is not None


def test_fetch_ticker_data_filters_to_new_rows_only() -> None:
    df = _price_df("AAPL", rows=5)  # 2026-07-13 .. 2026-07-17
    with (
        patch("refresh_data.yfinance_client.fetch_price_history", return_value=df),
        patch("refresh_data.options_client.fetch_options_signals", return_value=None),
    ):
        result = refresh_data.fetch_ticker_data(
            "AAPL", last_price_date=date(2026, 7, 15), is_weekly=False
        )

    assert result.price_df is not None
    assert (result.price_df["date"] > pd.Timestamp(date(2026, 7, 15))).all()


def test_fetch_ticker_data_records_errors_without_raising() -> None:
    with (
        patch("refresh_data.yfinance_client.fetch_price_history", side_effect=RuntimeError("boom")),
        patch("refresh_data.options_client.fetch_options_signals", return_value=None),
    ):
        result = refresh_data.fetch_ticker_data("AAPL", last_price_date=None, is_weekly=False)

    assert result.price_df is None
    assert any("price_history" in e for e in result.errors)


def _pinned_clock() -> type[datetime]:
    """A real `datetime` subclass whose `now()` returns `.moment` -- to patch in as
    `refresh_data.datetime`.

    It replaced `patch("refresh_data.datetime", wraps=datetime)`, which turned the
    module's `datetime` into a MagicMock: `_coerce_date`'s `isinstance(value,
    datetime)` then raised "isinstance() arg 2 must be a type", and every weekly
    run through these harnesses closed with `failed step(s): backtest` -- a
    failure of the test's making that also shadowed the closing-line guard.
    A subclass is still a type, so `isinstance` keeps working.
    """

    class _Pinned(datetime):
        moment: datetime | None = None

        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            assert cls.moment is not None, "set the pinned moment before the run"
            return cls.moment

    return _Pinned


def _fake_session_factory(engine: Engine):
    factory = sessionmaker(bind=engine)

    @contextmanager
    def fake_get_session() -> Iterator[Session]:
        s = factory()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    return fake_get_session, factory


def test_run_end_to_end_with_tiny_mocked_universe(engine: Engine) -> None:
    fake_get_session, factory = _fake_session_factory(engine)
    tiny_universe = pd.DataFrame(
        [
            {
                "symbol": "AAPL",
                "name": "Apple Inc.",
                "sector": "Technology",
                "industry": "Consumer Electronics",
                "exchange": None,
                "asset_type": "equity",
                "is_active": True,
            }
        ]
    )

    # Every external source the (possibly-weekly) run can reach is mocked to a
    # benign value so the test is deterministic regardless of the weekday, and
    # so a real network call never leaks into CI.
    options_snapshot = {
        "symbol": "AAPL",
        "expiration": "2026-08-21",
        "put_call_ratio": 0.8,
        "atm_implied_volatility": 0.25,
    }
    # The clock is pinned to a Tuesday, and that is load-bearing rather than
    # tidy. `run()` derives `is_weekly` from the real weekday, so this test
    # silently exercised a different code path depending on the day it ran --
    # and on a Monday it took the weekly branch, where `institutional_ownership`
    # is mocked to an empty frame, lands in `_STEPS_EXPECTED_TO_WRITE`, and
    # correctly downgrades the run to "partial". The assertion below then failed
    # for a reason that had nothing to do with what the test is about. It was
    # written on a weekday and went red the first Monday after (2026-09-07).
    # The weekly branch has its own tests; this one is the daily path.
    with (
        patch("refresh_data.get_session", fake_get_session),
        patch("refresh_data.datetime", _pinned_clock()) as clock,
        patch("refresh_data.is_trading_day", return_value=True),
        patch("refresh_data.wikipedia_client.fetch_sp500_constituents", return_value=tiny_universe),
        patch(
            "refresh_data.yfinance_client.fetch_price_history",
            return_value=_price_df("AAPL", rows=2),
        ),
        patch("refresh_data.options_client.fetch_options_signals", return_value=options_snapshot),
        patch("refresh_data.yfinance_client.fetch_fundamentals", return_value={"symbol": "AAPL"}),
        patch(
            "refresh_data.yfinance_client.fetch_analyst_consensus",
            return_value={"symbol": "AAPL"},
        ),
        patch(
            "refresh_data.short_interest_client.fetch_short_interest",
            return_value={"symbol": "AAPL", "pct_float_short": None, "days_to_cover": None},
        ),
        patch(
            "refresh_data.edgar_client.fetch_insider_transactions",
            return_value=_empty_df(list(refresh_data._INSIDER_COLUMNS)),
        ),
        patch(
            "refresh_data.news_client.fetch_all_tier1_news",
            return_value=_empty_df(
                ["title", "link", "summary", "published_at", "source", "symbol"]
            ),
        ),
        patch(
            "refresh_data.edgar_13f_client.fetch_institutional_ownership_trend",
            return_value=_empty_df(list(refresh_data._INSTITUTIONAL_COLUMNS)),
        ),
        patch("refresh_data.gdelt_client.fetch_articles", return_value=_empty_df(["title", "url"])),
        patch(
            "refresh_data.gdelt_client.fetch_tone_timeline",
            return_value=_empty_df(["date", "tone", "query"]),
        ),
    ):
        clock.moment = datetime(2026, 7, 21, 22, 0)  # a Tuesday
        refresh_data.run(job_name="test_run")

    with factory() as session:
        prices = session.scalars(select(PriceHistory)).all()
        logs = session.scalars(select(RefreshLog)).all()
        options = session.scalars(select(OptionsSignal)).all()
        regimes = session.scalars(select(MarketRegime)).all()

    assert len(prices) == 2
    assert len(logs) == 1
    assert logs[0].status == "success"
    # The new wiring actually persisted: a daily options snapshot and a regime row.
    assert len(options) == 1
    assert options[0].put_call_ratio == 0.8
    assert len(regimes) == 1  # computed even with sparse inputs (breadth None here)


@pytest.mark.parametrize(
    ("absent", "expected_status"),
    [(["sentiment"], "partial"), ([], "success")],
)
def test_a_category_empty_across_the_universe_degrades_the_run(
    engine: Engine,
    caplog: pytest.LogCaptureFixture,
    absent: list[str],
    expected_status: str,
) -> None:
    """The outage that produced no other evidence for five weeks.

    Between 2026-08-10 and 2026-09-14 the tier-1 news step died on its budget
    every week, sentiment aged past `read_latest_sentiment`'s thirty-day window,
    and `refresh_composite_scores` went on writing 503 valid rows a night with
    that category null in every one. No step raised, so `step()` saw nothing. No
    step wrote zero rows, so `_STEPS_EXPECTED_TO_WRITE` saw nothing. Every run
    logged "success".

    The detector is patched rather than provoked with a 500-name fixture, and
    that still asserts the *caller*: if `run()` stopped calling it, the patched
    function would never fire and the run would come back "success" — which is
    exactly the parametrized second case, holding this honest in both
    directions.
    """
    fake_get_session, factory = _fake_session_factory(engine)
    tiny_universe = pd.DataFrame(
        [
            {
                "symbol": "AAPL",
                "name": "Apple Inc.",
                "sector": "Technology",
                "industry": "Consumer Electronics",
                "exchange": None,
                "asset_type": "equity",
                "is_active": True,
            }
        ]
    )
    with (
        patch("refresh_data.get_session", fake_get_session),
        patch("refresh_data.datetime", _pinned_clock()) as clock,
        patch("refresh_data.is_trading_day", return_value=True),
        patch("refresh_data.wikipedia_client.fetch_sp500_constituents", return_value=tiny_universe),
        patch(
            "refresh_data.yfinance_client.fetch_price_history",
            return_value=_price_df("AAPL", rows=2),
        ),
        patch("refresh_data.options_client.fetch_options_signals", return_value=None),
        patch("refresh_data.yfinance_client.fetch_fundamentals", return_value={"symbol": "AAPL"}),
        patch(
            "refresh_data.short_interest_client.fetch_short_interest",
            return_value={"symbol": "AAPL", "pct_float_short": None, "days_to_cover": None},
        ),
        patch(
            "refresh_data.edgar_client.fetch_insider_transactions",
            return_value=_empty_df(list(refresh_data._INSIDER_COLUMNS)),
        ),
        patch("refresh_data.gdelt_client.fetch_articles", return_value=_empty_df(["title", "url"])),
        patch(
            "refresh_data.gdelt_client.fetch_tone_timeline",
            return_value=_empty_df(["date", "tone", "query"]),
        ),
        patch.object(refresh_data.scoring, "zero_coverage_categories", return_value=absent),
        caplog.at_level(logging.WARNING),
    ):
        clock.moment = datetime(2026, 7, 21, 22, 0)  # a Tuesday: the daily path
        refresh_data.run(job_name="coverage_run")

    with factory() as session:
        logs = session.scalars(select(RefreshLog)).all()

    assert [log.status for log in logs] == [expected_status]
    summaries = [
        record.getMessage() for record in caplog.records if "finished" in record.getMessage()
    ]
    if absent:
        # **The run's closing line, not merely somewhere in the log.**
        # `degrade()` writes its own warning the moment it fires, so asserting
        # on `caplog.text` passed whether or not the summary guard included
        # these reasons -- the mutation that dropped `degraded_reasons` from
        # that guard survived this test until it was written this way. The last
        # line is what a reader of a three-hour log actually sees, and it is
        # where "partial" has to say *what* was partial.
        assert summaries, caplog.text
        assert "finished partial" in summaries[-1], summaries
        assert "news sentiment produced no data for any symbol" in summaries[-1], summaries
    else:
        assert "produced no data for any symbol" not in caplog.text


def test_refresh_cross_asset_macro_writes_series(session: Session) -> None:
    from quantpulse.storage.models import MacroIndicator

    with patch(
        "refresh_data.yfinance_client.fetch_price_history", return_value=_price_df("X", rows=3)
    ):
        rows = refresh_data.refresh_cross_asset_macro(session, date(2026, 7, 22))
    session.flush()

    names = {m.indicator_name for m in session.scalars(select(MacroIndicator))}
    assert rows == 4
    assert names == {"vix", "oil_wti", "gold", "dollar_index"}


def test_persist_smart_money_writes_options_short_and_insider(session: Session) -> None:
    from quantpulse.storage.models import InsiderTransaction, OptionsSignal, ShortInterest

    session.add(Ticker(symbol="AAPL", name="Apple Inc.", asset_type="equity", is_active=True))
    session.flush()

    insider = pd.DataFrame(
        [
            {
                "symbol": "AAPL",
                "insider_name": "Jane Doe",
                "insider_title": "CEO",
                "filing_date": date(2026, 7, 1),
                "transaction_date": date(2026, 7, 1),
                "transaction_code": "P",
                "acquired_disposed_code": "A",
                "shares": 1000.0,
                "price_per_share": 150.0,
                "shares_owned_after": 5000.0,
            }
        ]
    )
    result = refresh_data.TickerFetchResult(
        symbol="AAPL",
        options_signals={
            "symbol": "AAPL",
            "expiration": "2026-08-21",
            "put_call_ratio": 1.2,
            "atm_implied_volatility": 0.3,
        },
        short_interest={"symbol": "AAPL", "pct_float_short": 4.5, "days_to_cover": 2.0},
        insider_df=insider,
    )

    refresh_data._persist_per_ticker_smart_money(session, result, date(2026, 7, 22))
    session.flush()

    options = session.scalars(select(OptionsSignal)).one()
    assert options.put_call_ratio == 1.2
    assert options.iv_rank is None  # no prior history to rank against yet
    assert session.scalars(select(ShortInterest)).one().pct_float_short == 4.5
    assert session.scalars(select(InsiderTransaction)).one().transaction_code == "P"


def test_iv_rank_uses_prior_history_point_in_time(session: Session) -> None:
    from quantpulse.storage.models import OptionsSignal

    session.add(Ticker(symbol="AAPL", name="Apple Inc.", asset_type="equity", is_active=True))
    session.flush()
    # Two prior daily IV snapshots, both below today's 0.30 -> today ranks at the top.
    for d, iv in [(date(2026, 7, 20), 0.10), (date(2026, 7, 21), 0.20)]:
        session.add(
            OptionsSignal(symbol="AAPL", date=d, atm_implied_volatility=iv, put_call_ratio=1.0)
        )
    session.flush()

    result = refresh_data.TickerFetchResult(
        symbol="AAPL",
        options_signals={
            "symbol": "AAPL",
            "expiration": None,
            "put_call_ratio": 1.0,
            "atm_implied_volatility": 0.30,
        },
    )
    refresh_data._persist_per_ticker_smart_money(session, result, date(2026, 7, 22))
    session.flush()

    today_row = session.scalars(
        select(OptionsSignal).where(OptionsSignal.date == date(2026, 7, 22))
    ).one()
    assert today_row.iv_rank == 100.0  # above both prior snapshots


def test_refresh_static_config_writes_baskets_and_calendar(session: Session) -> None:
    from quantpulse.storage.models import EconomicCalendarEvent, ThematicBasket

    rows = refresh_data.refresh_static_config(session, date(2026, 7, 22))
    session.flush()

    baskets = session.scalars(select(ThematicBasket)).all()
    assert rows > 0
    assert any(b.theme_name == "ai_theme" and b.symbol == "NVDA" for b in baskets)
    assert session.scalars(select(EconomicCalendarEvent)).all()  # upcoming events populated


def test_refresh_market_regime_computes_from_stored_inputs(session: Session) -> None:
    from quantpulse.storage.models import MacroIndicator, MarketRegime

    as_of = date(2026, 7, 22)
    session.add(Ticker(symbol="AAPL", name="Apple Inc.", asset_type="equity", is_active=True))
    # A VIX history + level, and a normal (non-inverted) yield curve.
    for i in range(40):
        session.add(
            MacroIndicator(
                date=date(2026, 6, 1) + timedelta(days=i), indicator_name="vix", value=15.0
            )
        )
    session.add(MacroIndicator(date=as_of, indicator_name="vix", value=15.0))
    session.add(MacroIndicator(date=as_of, indicator_name="DGS10", value=4.5))
    session.add(MacroIndicator(date=as_of, indicator_name="DGS2", value=4.0))
    # 210 rising bars so AAPL is above its 200-DMA -> breadth 100.
    for offset in range(210):
        session.add(
            PriceHistory(
                symbol="AAPL",
                date=as_of - timedelta(days=210 - offset),
                open=1.0,
                high=1.0,
                low=1.0,
                close=float(offset + 1),
                adj_close=float(offset + 1),
                volume=1,
            )
        )
    session.flush()

    with patch(
        "refresh_data.gdelt_client.fetch_tone_timeline",
        return_value=pd.DataFrame([{"date": as_of, "tone": 2.0, "query": "q"}]),
    ):
        refresh_data.refresh_market_regime(session, as_of)
    session.flush()

    regime = session.scalars(select(MarketRegime)).one()
    assert regime.breadth_pct_above_200dma == 100.0
    assert regime.yield_curve_spread == pytest.approx(0.5)
    assert regime.regime_score is not None
    assert regime.regime_label in {"risk_on", "neutral", "risk_off"}


@pytest.mark.parametrize(("classified", "eligible", "expected"), [(1, 3, [(1, 3)]), (3, 3, [])])
def test_process_tier1_news_reports_a_short_classification(
    classified: int, eligible: int, expected: list[tuple[int, int]]
) -> None:
    from quantpulse.news_intelligence.event_classifier import EventClassification, EventType
    from quantpulse.news_intelligence.sentiment import SentimentScore

    as_of = date(2026, 7, 22)
    universe = pd.DataFrame([{"symbol": "AAPL", "name": "Apple Inc.", "sector": "IT"}])
    news = pd.DataFrame(
        [
            {
                "title": "Apple earnings",
                "link": "https://ex.com/a",
                "summary": "",
                "published_at": pd.Timestamp(as_of),
                "source": "yahoo",
                "symbol": "AAPL",
            }
        ]
    )
    result = refresh_data.TickerFetchResult(symbol="AAPL", tier1_news_df=news)
    labels = pd.Series([EventClassification(EventType.EARNINGS, 0.9, {}, 7.0)])
    labels.attrs.update(classified=classified, eligible=eligible)
    reported: list[tuple[int, int]] = []
    with (
        patch("refresh_data.entity_extraction.tag_articles", return_value=pd.Series([["AAPL"]])),
        patch("refresh_data.event_classifier.classify_articles", return_value=labels),
        patch(
            "refresh_data.sentiment.score_articles",
            return_value=pd.Series([SentimentScore(0.5, 0.6, 0.1, 0.3)]),
        ),
    ):
        refresh_data.process_tier1_news(
            [result], universe, as_of, on_short_classification=lambda c, e: reported.append((c, e))
        )
    assert reported == expected


def test_process_tier1_news_produces_sentiment_and_events() -> None:
    from quantpulse.news_intelligence.event_classifier import EventClassification, EventType
    from quantpulse.news_intelligence.sentiment import SentimentScore

    as_of = date(2026, 7, 22)
    universe = pd.DataFrame([{"symbol": "AAPL", "name": "Apple Inc.", "sector": "Technology"}])
    news = pd.DataFrame(
        [
            {
                "title": "Apple beats earnings",
                "link": "https://ex.com/a",
                "summary": "",
                "published_at": pd.Timestamp(as_of),
                "source": "yahoo",
                "symbol": "AAPL",
                "tier": 1,
            }
        ]
    )
    result = refresh_data.TickerFetchResult(symbol="AAPL", tier1_news_df=news)

    classification = EventClassification(EventType.EARNINGS, 0.9, {}, 5.0)
    with (
        patch(
            "refresh_data.entity_extraction.tag_articles",
            return_value=pd.Series([["AAPL"]], index=news.index),
        ),
        patch(
            "refresh_data.event_classifier.classify_articles",
            return_value=pd.Series([classification], index=news.index),
        ),
        patch(
            "refresh_data.sentiment.score_articles",
            return_value=pd.Series(
                [SentimentScore(polarity=0.6, positive=0.7, negative=0.1, neutral=0.2)],
                index=news.index,
            ),
        ),
    ):
        sentiment_records, news_records = refresh_data.process_tier1_news([result], universe, as_of)

    assert len(news_records) == 1
    assert news_records[0]["matched_symbols"] == ["AAPL"]
    assert news_records[0]["event_type"] == "earnings"
    assert len(sentiment_records) == 1
    assert sentiment_records[0]["symbol"] == "AAPL"
    assert sentiment_records[0]["sentiment_score"] == pytest.approx(0.6)


def test_refresh_tier2_news_writes_themed_events(session: Session) -> None:
    from quantpulse.news_intelligence.event_classifier import EventClassification, EventType
    from quantpulse.news_intelligence.sentiment import SentimentScore
    from quantpulse.storage.models import NewsEvent

    gdelt_articles = pd.DataFrame(
        [
            {
                "title": "New AI chip export controls announced",
                "url": "https://ex.com/ai",
                "domain": "ex.com",
                "published_at": pd.Timestamp(date(2026, 7, 22)),
                "source_country": "US",
                "language": "eng",
                "query": "ai",
            }
        ]
    )
    classification = EventClassification(EventType.REGULATORY_LEGAL, 0.8, {}, 14.0)
    with (
        patch("refresh_data.gdelt_client.fetch_articles", return_value=gdelt_articles),
        patch(
            "refresh_data.event_classifier.classify_articles",
            return_value=pd.Series([classification], index=gdelt_articles.index),
        ),
        patch(
            "refresh_data.sentiment.score_articles",
            return_value=pd.Series(
                [SentimentScore(polarity=-0.3, positive=0.1, negative=0.4, neutral=0.5)],
                index=gdelt_articles.index,
            ),
        ),
    ):
        rows = refresh_data.refresh_tier2_news(session, date(2026, 7, 22))
    session.flush()

    events = session.scalars(select(NewsEvent).where(NewsEvent.tier == 2)).all()
    assert rows >= 1
    assert any(e.matched_theme is not None and e.event_type == "regulatory/legal" for e in events)
    # Recorded as the source that answered. When GDELT works, that is GDELT.
    assert {e.source for e in events} == {"gdelt"}


class TestTier2SourceFallback:
    """Tier-2 news when GDELT refuses -- which, measured, is every weekly run.

    GDELT throttled the shared GitHub runner on every weekly run from 2026-09-08
    and answered a single unpaced request with HTTP 429 on 2026-09-17. With no
    fallback, no Tier-2 article landed after 2026-08-18, `read_tier2_news`'s
    21-day window emptied, and `industry_macro` fell to 0 of 503 names.
    """

    @staticmethod
    def _google_frame() -> pd.DataFrame:
        """What `news_client.fetch_google_news_query` returns, HTML summary included."""
        return pd.DataFrame(
            [
                {
                    "title": "Freight rates climb for a third week",
                    "link": "https://news.example/freight",
                    "summary": '<a href="https://news.example/freight">Freight rates</a>'
                    '&nbsp;<font color="#6f6f6f">Example Wire</font>',
                    "published_at": datetime(2026, 9, 15, 12, 0),
                    "source": "google_news",
                    "symbol": "",
                    "tier": 1,
                }
            ]
        )

    @staticmethod
    def _models() -> tuple[Any, Any, list[pd.DataFrame]]:
        from quantpulse.news_intelligence.event_classifier import EventClassification, EventType
        from quantpulse.news_intelligence.sentiment import SentimentScore

        scored: list[pd.DataFrame] = []

        def classify(frame: pd.DataFrame) -> pd.Series:
            label = EventClassification(EventType.OTHER, 0.5, {}, 1.0)
            return pd.Series([label] * len(frame), index=frame.index)

        def score(frame: pd.DataFrame) -> pd.Series:
            scored.append(frame)
            reading = SentimentScore(polarity=0.2, positive=0.5, negative=0.1, neutral=0.4)
            return pd.Series([reading] * len(frame), index=frame.index)

        return classify, score, scored

    def _run(self, session: Session, *, gdelt: Any) -> tuple[int, Any, Any, list[pd.DataFrame]]:
        classify, score, scored = self._models()
        with (
            patch("refresh_data.gdelt_client.fetch_articles", **gdelt) as gdelt_fetch,
            patch(
                "refresh_data.news_client.fetch_google_news_query",
                return_value=self._google_frame(),
            ) as google_fetch,
            patch("refresh_data.event_classifier.classify_articles", side_effect=classify),
            patch("refresh_data.sentiment.score_articles", side_effect=score),
        ):
            rows = refresh_data.refresh_tier2_news(session, date(2026, 9, 16))
        session.flush()
        return rows, gdelt_fetch, google_fetch, scored

    # GDELT's artlist is multilingual. Of 3,761 tier-2 rows stored
    # from 2026-09-22, 347 GDELT titles were in non-Latin scripts (Ukrainian,
    # Russian, Serbian, Chinese, Malayalam...) and ~79 more in Spanish, Portuguese,
    # French or Italian -- all scored by FinBERT, an English model, into the
    # industry tilts.

    @staticmethod
    def _mixed_gdelt() -> pd.DataFrame:
        def row(title: str, url: str, language: str) -> dict[str, Any]:
            return {
                "title": title,
                "url": url,
                "domain": "ex.com",
                "published_at": pd.Timestamp(date(2026, 9, 15)),
                "source_country": "",
                "language": language,
                "query": "q",
            }

        return pd.DataFrame(
            [
                row("Chipmakers lift guidance on AI demand", "https://ex.com/en", "English"),
                row("Країни G7 мобілізують допомогу Україні", "https://ex.com/uk", "Ukrainian"),
                row("特朗普7月狂做1156笔交易", "https://ex.com/zh", "Chinese"),
                row("Venezuela afianza alianzas con África", "https://ex.com/es", "Spanish"),
            ]
        )

    def test_only_english_gdelt_articles_are_scored_or_stored(self, session: Session) -> None:
        from quantpulse.storage.models import NewsEvent

        _, gdelt_fetch, google_fetch, scored = self._run(
            session, gdelt={"return_value": self._mixed_gdelt()}
        )

        titles = {title for frame in scored for title in frame["title"]}
        assert titles == {"Chipmakers lift guidance on AI demand"}, titles
        stored = {e.title for e in session.scalars(select(NewsEvent).where(NewsEvent.tier == 2))}
        assert stored == {"Chipmakers lift guidance on AI demand"}
        google_fetch.assert_not_called()
        # And GDELT is asked for English, so its record budget is spent on it.
        assert all("sourcelang:english" in c.args[0] for c in gdelt_fetch.call_args_list)

    def test_a_basket_with_nothing_in_english_asks_the_fallback(self, session: Session) -> None:
        non_english = self._mixed_gdelt().iloc[1:]
        rows, _, google_fetch, _ = self._run(session, gdelt={"return_value": non_english})
        assert google_fetch.call_count >= 1
        assert rows == 1  # the Google News fixture article

    def test_once_gdelt_refuses_it_is_not_asked_again_this_run(self, session: Session) -> None:
        """Each refusal cost about a minute of 429 backoff on the runner, per basket
        -- asking again seventeen times is the budget going nowhere."""
        from quantpulse.storage.models import NewsEvent

        rows, gdelt_fetch, google_fetch, _ = self._run(
            session, gdelt={"side_effect": RuntimeError("429 Client Error: Too Many Requests")}
        )

        assert gdelt_fetch.call_count == 1
        baskets = len(google_fetch.call_args_list)
        assert baskets >= 2, "the fallback must serve every remaining basket, not only the first"
        assert rows == 1  # the same fixture article, deduped on its URL across baskets
        events = session.scalars(select(NewsEvent).where(NewsEvent.tier == 2)).all()
        assert {e.source for e in events} == {"google_news"}

    def test_an_empty_gdelt_week_asks_the_fallback_without_giving_up_on_gdelt(
        self, session: Session
    ) -> None:
        """A whole sector with nothing for a week is not a plausible answer -- but it
        is not a refusal either, so the next basket still tries GDELT first."""
        empty = pd.DataFrame(columns=["title", "url", "published_at"])
        _, gdelt_fetch, google_fetch, _ = self._run(session, gdelt={"return_value": empty})

        assert gdelt_fetch.call_count == google_fetch.call_count
        assert gdelt_fetch.call_count >= 2

    def test_both_sources_are_asked_for_the_week_not_the_day(self, session: Session) -> None:
        """Tier-2 runs weekly and fetched one day. A Monday where every request
        succeeded still captured one day in seven of a 21-day window."""
        _, gdelt_fetch, google_fetch, _ = self._run(
            session, gdelt={"side_effect": RuntimeError("429")}
        )

        assert gdelt_fetch.call_args.kwargs["timespan"] == "7d"
        assert all(call.kwargs["days"] == 7 for call in google_fetch.call_args_list)

    def test_google_headlines_are_scored_without_their_html_summaries(
        self, session: Session
    ) -> None:
        """GDELT supplies titles; Google News supplies titles plus markup. Scoring
        both on the same text is what keeps one basket's average meaningful."""
        _, _, _, scored = self._run(session, gdelt={"side_effect": RuntimeError("429")})

        assert scored, "no articles reached the sentiment model"
        for frame in scored:
            assert "summary" not in frame.columns
            assert frame["title"].tolist() == ["Freight rates climb for a third week"]

    def test_only_the_newest_eight_are_classified_and_every_article_is_scored(
        self, session: Session
    ) -> None:
        """The cap is 8 because it is the smallest one that provably suffices: an
        article among the 8 newest overall is necessarily among its own basket's 8
        newest. So the eight classified must be the *newest* eight, not any eight --
        and sentiment, which feeds every tilt, must still see all of them."""
        from quantpulse.news_intelligence.event_classifier import EventClassification, EventType
        from quantpulse.news_intelligence.sentiment import SentimentScore

        twenty = pd.DataFrame(
            [
                {
                    "title": f"Story {day}",
                    "link": f"https://news.example/{day}",
                    "summary": "",
                    "published_at": datetime(2026, 9, 1) + timedelta(hours=day),
                    "source": "google_news",
                    "symbol": "",
                    "tier": 1,
                }
                # Deliberately out of order, so "the first eight" and "the newest
                # eight" are different sets and the test can tell them apart.
                for day in [3, 17, 0, 11, 19, 5, 8, 14, 1, 18, 9, 16, 2, 12, 7, 15, 4, 10, 13, 6]
            ]
        )
        classified: list[pd.DataFrame] = []
        scored: list[pd.DataFrame] = []

        def classify(frame: pd.DataFrame) -> pd.Series:
            classified.append(frame)
            label = EventClassification(EventType.OTHER, 0.5, {}, 1.0)
            return pd.Series([label] * len(frame), index=frame.index)

        def score(frame: pd.DataFrame) -> pd.Series:
            scored.append(frame)
            reading = SentimentScore(polarity=0.1, positive=0.4, negative=0.1, neutral=0.5)
            return pd.Series([reading] * len(frame), index=frame.index)

        with (
            patch("refresh_data.gdelt_client.fetch_articles", side_effect=RuntimeError("429")),
            patch("refresh_data.news_client.fetch_google_news_query", return_value=twenty),
            patch("refresh_data.event_classifier.classify_articles", side_effect=classify),
            patch("refresh_data.sentiment.score_articles", side_effect=score),
        ):
            refresh_data.refresh_tier2_news(session, date(2026, 9, 16))

        assert refresh_data._MAX_CLASSIFIED_TIER2_PER_BASKET == 8
        first = classified[0]
        assert len(first) == 8
        assert sorted(first["title"]) == sorted(f"Story {day}" for day in range(12, 20))
        assert len(scored[0]) == 20


def test_reit_ffo_is_computed_and_stored_in_snapshot(session: Session) -> None:
    from quantpulse.storage.models import FundamentalsSnapshot

    # A REIT's FFO inputs -> P/FFO = market_cap / (net_income + D&A).
    fundamentals = {"symbol": "O", "pe": 40.0, "div_yield": 0.05}
    ffo_inputs = {
        "symbol": "O",
        "market_cap": 1000.0,
        "net_income": 60.0,
        "depreciation_amortization": 40.0,
    }
    enriched = refresh_data._fundamentals_with_ffo(fundamentals, ffo_inputs)
    assert enriched["sector_specific_metrics"] == {"p_ffo": 10.0}  # 1000 / (60 + 40)

    session.add(Ticker(symbol="O", name="Realty Income", asset_type="equity", is_active=True))
    refresh_data._upsert_fundamentals(session, "O", date(2026, 7, 22), enriched)
    session.flush()
    stored = session.scalars(select(FundamentalsSnapshot)).one()
    assert stored.sector_specific_metrics == {"p_ffo": 10.0}


def test_ffo_inputs_only_fetched_for_reits() -> None:
    with (
        patch("refresh_data.yfinance_client.fetch_price_history", return_value=_price_df("AAPL")),
        patch("refresh_data.options_client.fetch_options_signals", return_value={}),
        patch("refresh_data.yfinance_client.fetch_fundamentals", return_value={"symbol": "AAPL"}),
        patch("refresh_data.yfinance_client.fetch_analyst_consensus", return_value={}),
        patch("refresh_data.short_interest_client.fetch_short_interest", return_value={}),
        patch("refresh_data.edgar_client.fetch_insider_transactions", return_value=pd.DataFrame()),
        patch("refresh_data.news_client.fetch_all_tier1_news", return_value=pd.DataFrame()),
        patch("refresh_data.yfinance_client.fetch_ffo_inputs") as mock_ffo,
    ):
        # A Technology name must not trigger the REIT-only FFO fetch.
        refresh_data.fetch_ticker_data(
            "AAPL", None, is_weekly=True, sector="Information Technology", today=date(2026, 7, 22)
        )
        mock_ffo.assert_not_called()
        # A Real Estate name must.
        refresh_data.fetch_ticker_data(
            "O", None, is_weekly=True, sector="Real Estate", today=date(2026, 7, 22)
        )
        mock_ffo.assert_called_once()


def test_run_skips_on_non_trading_day(engine: Engine) -> None:
    fake_get_session, factory = _fake_session_factory(engine)

    with (
        patch("refresh_data.get_session", fake_get_session),
        patch("refresh_data.is_trading_day", return_value=False),
    ):
        refresh_data.run(job_name="test_run_skip")

    with factory() as session:
        logs = session.scalars(select(RefreshLog)).all()

    assert len(logs) == 1
    assert logs[0].status == "skipped_non_trading_day"


def _one_name_universe() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "symbol": "SYM0",
                "name": "SYM0",
                "sector": "Technology",
                "industry": "Software",
                "exchange": None,
                "asset_type": "equity",
                "is_active": True,
            }
        ]
    )


def _run_recording_weekly_flag(engine: Engine, **kwargs: object) -> tuple[list[bool], list[str]]:
    """Run once and report the `is_weekly` each ticker fetch was handed."""
    fake_get_session, factory = _fake_session_factory(engine)
    seen: list[bool] = []

    def record(
        symbol: str, last_price_date: date | None, is_weekly: bool, **_: object
    ) -> refresh_data.TickerFetchResult:
        seen.append(is_weekly)
        return refresh_data.TickerFetchResult(symbol=symbol, price_df=_price_df(symbol, rows=1))

    with (
        patch("refresh_data.get_session", fake_get_session),
        patch(
            "refresh_data.wikipedia_client.fetch_sp500_constituents",
            return_value=_one_name_universe(),
        ),
        patch("refresh_data.fetch_ticker_data", side_effect=record),
        patch(
            "refresh_data.edgar_13f_client.fetch_institutional_ownership_trend",
            return_value=_empty_df(list(refresh_data._INSTITUTIONAL_COLUMNS)),
        ),
        patch("refresh_data.gdelt_client.fetch_articles", return_value=_empty_df(["title", "url"])),
        patch(
            "refresh_data.gdelt_client.fetch_tone_timeline",
            return_value=_empty_df(["date", "tone", "query"]),
        ),
    ):
        refresh_data.run(job_name="test_run_overrides", **kwargs)  # type: ignore[arg-type]

    with factory() as session:
        statuses = [log.status for log in session.scalars(select(RefreshLog)).all()]
    return seen, statuses


def test_ignore_market_calendar_runs_on_a_closed_day(engine: Engine) -> None:
    """The catch-up override.

    Without it a database that has missed a run cannot be brought up to date
    except by waiting for the calendar to agree -- which for the weekly branch
    means waiting a week.
    """
    with patch("refresh_data.is_trading_day", return_value=False):
        seen, statuses = _run_recording_weekly_flag(engine, ignore_market_calendar=True)

    assert seen, "the run skipped the closed day instead of overriding it"
    assert "skipped_non_trading_day" not in statuses


def test_a_closed_day_is_still_skipped_by_default(engine: Engine) -> None:
    """Mutation guard: the test above must be testing the override, not the day."""
    with patch("refresh_data.is_trading_day", return_value=False):
        seen, statuses = _run_recording_weekly_flag(engine)

    assert seen == []
    assert statuses == ["skipped_non_trading_day"]


def test_force_weekly_runs_the_weekly_branch_on_a_non_weekly_day(engine: Engine) -> None:
    """The weekly branch is where fundamentals, analyst consensus, news and
    sentiment come from, and it is the branch that has actually failed on a
    runner. Learning whether a fix worked should not take a week.

    The clock is pinned to an ordinary Thursday rather than the weekday constant
    being patched. The constant stopped deciding this when the weekly branch
    moved to "the week's first *trading* day" (US market holidays cluster on
    Mondays, so asking for Monday handed the branch a week off roughly one week
    in ten) -- after which patching it changed nothing, and the test failed the
    first time the real date happened to be a week's first trading day: Tuesday
    2026-09-08, the day after Labor Day.
    """
    ordinary_thursday = datetime(2026, 9, 17, 22, 0)
    assert ordinary_thursday.date().weekday() == 3

    with (
        patch("refresh_data.is_trading_day", return_value=True),
        patch("refresh_data.datetime", _pinned_clock()) as clock,
    ):
        clock.moment = ordinary_thursday
        forced, _ = _run_recording_weekly_flag(engine, force_weekly=True)
        default, _ = _run_recording_weekly_flag(engine)

    assert forced == [True]
    # The default is untouched: an ordinary day is still a daily run.
    assert default == [False]


# --------------------------------------------------------------------------- #
# Concurrency (Section 21: "worth testing carefully for race conditions").
# The module docstring's design claim -- every ticker's I/O fetch runs
# concurrently in a thread pool, and all DB writes happen afterwards,
# serially -- is exercised here with real threads and a real (if simulated)
# per-ticker failure, rather than just trusted from reading the code.
# --------------------------------------------------------------------------- #


def test_ticker_fetches_run_concurrently_and_survive_one_failure(engine: Engine) -> None:
    fake_get_session, factory = _fake_session_factory(engine)
    symbols = [f"SYM{i}" for i in range(6)]
    universe = pd.DataFrame(
        [
            {
                "symbol": s,
                "name": s,
                "sector": "Technology",
                "industry": "Software",
                "exchange": None,
                "asset_type": "equity",
                "is_active": True,
            }
            for s in symbols
        ]
    )

    active = 0
    max_active = 0
    lock = threading.Lock()
    seen_threads: set[int] = set()

    def fake_fetch_ticker_data(
        symbol: str, last_price_date: date | None, is_weekly: bool, **kwargs: object
    ) -> refresh_data.TickerFetchResult:
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            seen_threads.add(threading.get_ident())
        try:
            if symbol == "SYM3":
                raise RuntimeError("simulated source outage")
            time.sleep(0.05)  # long enough for the pool to genuinely overlap calls
            return refresh_data.TickerFetchResult(symbol=symbol, price_df=_price_df(symbol, rows=1))
        finally:
            with lock:
                active -= 1

    with (
        patch("refresh_data.get_session", fake_get_session),
        patch("refresh_data.is_trading_day", return_value=True),
        patch("refresh_data.wikipedia_client.fetch_sp500_constituents", return_value=universe),
        patch("refresh_data.fetch_ticker_data", side_effect=fake_fetch_ticker_data),
        patch(
            "refresh_data.edgar_13f_client.fetch_institutional_ownership_trend",
            return_value=_empty_df(list(refresh_data._INSTITUTIONAL_COLUMNS)),
        ),
        patch("refresh_data.gdelt_client.fetch_articles", return_value=_empty_df(["title", "url"])),
        patch(
            "refresh_data.gdelt_client.fetch_tone_timeline",
            return_value=_empty_df(["date", "tone", "query"]),
        ),
        # The benchmark step calls the yfinance client directly rather than
        # going through `fetch_ticker_data`, so the patch above does not cover
        # it and an unpatched run reaches the network.
        patch(
            "refresh_data.yfinance_client.fetch_price_history",
            side_effect=lambda symbol, period="5y": _price_df(symbol, rows=3),
        ),
    ):
        refresh_data.run(job_name="test_run_concurrency")

    # Genuine parallelism: more than one fetch was in flight at once, and the
    # work landed on more than one thread -- not the pool silently
    # collapsing to sequential execution on the main thread.
    assert max_active > 1
    assert len(seen_threads) > 1

    with factory() as session:
        prices = session.scalars(select(PriceHistory)).all()
        logs = session.scalars(select(RefreshLog)).all()

    # SYM3's simulated failure didn't stop the other 5 tickers from being
    # fetched and written -- one bad future doesn't take the run down.
    #
    # The market index is written by its own step, not by the per-ticker pool
    # this test is about, so it is removed rather than added to the expectation:
    # the claim is still "exactly the five surviving constituents", not "at
    # least them".
    written_symbols = {p.symbol for p in prices} - {risk.MARKET_INDEX_SYMBOL}
    assert written_symbols == set(symbols) - {"SYM3"}
    assert len(logs) == 1
    assert logs[0].status == "partial"  # downgraded, not aborted (Section 6.12)


def test_equal_weight_benchmark_survives_a_zero_first_price() -> None:
    # One symbol whose first observation is 0.0 used to turn the whole
    # benchmark into `inf` (it was rebased by division), so every
    # strategy-vs-market comparison on the Track Record page was against
    # infinity. Real case: DEC, 732 bars of adj_close = 0.0.
    index = pd.date_range("2024-01-01", periods=4, freq="D")
    panel = pd.DataFrame(
        {
            "GOOD": [10.0, 11.0, 12.0, 13.0],
            "ALSOGOOD": [50.0, 50.0, 55.0, 60.0],
            "DEC": [0.0, 0.0, 0.0, 0.0],
        },
        index=index,
    )

    benchmark = refresh_data._equal_weight_benchmark(panel)

    assert np.isfinite(benchmark).all(), "a zero-priced symbol must not make the index infinite"
    assert benchmark.iloc[0] == pytest.approx(1.0)
    # Each day's mean return of the two usable names, chained.
    daily = [(11 / 10 + 50 / 50) / 2, (12 / 11 + 55 / 50) / 2, (13 / 12 + 60 / 55) / 2]
    assert benchmark.iloc[-1] == pytest.approx(float(np.prod(daily)))


def test_equal_weight_benchmark_ignores_which_names_have_the_last_bar() -> None:
    # The 2026-10-19 run published the benchmark at -10.7% a year after ~+26%
    # every earlier week. Averaging rebased levels re-weights the index over
    # whichever names have a bar on a date, so a night on which only part of
    # the universe had its close moved the whole level. Chained returns don't.
    index = pd.date_range("2024-01-01", periods=3, freq="D")
    full = pd.DataFrame(
        {
            "UP": [10.0, 20.0, 22.0],  # doubled, then +10%
            "FLAT": [10.0, 10.0, 11.0],  # flat, then +10%
        },
        index=index,
    )
    partial = full.copy()
    partial.loc[index[-1], "UP"] = np.nan  # its last close has not arrived yet

    level_full = refresh_data._equal_weight_benchmark(full)
    level_partial = refresh_data._equal_weight_benchmark(partial)

    # Day 2 is the mean of +100% and 0%; day 3 is +10% whichever names report it.
    assert level_full.iloc[-1] == pytest.approx(1.5 * 1.1)
    assert level_partial.iloc[-1] == pytest.approx(1.5 * 1.1)
    # The old average of rebased levels: (2.2 + 1.1) / 2 = 1.65 with both, but
    # 1.1 with only FLAT -- a third of the index gone in a night.


def test_equal_weight_benchmark_does_not_move_when_a_name_lists() -> None:
    index = pd.date_range("2024-01-01", periods=3, freq="D")
    panel = pd.DataFrame(
        {"OLD": [10.0, 15.0, 15.0], "NEW": [np.nan, np.nan, 40.0]},
        index=index,
    )

    benchmark = refresh_data._equal_weight_benchmark(panel)

    # NEW's first bar is not a return; the level carries on from OLD alone.
    assert benchmark.tolist() == pytest.approx([1.0, 1.5, 1.5])


def test_equal_weight_benchmark_is_empty_when_no_symbol_is_usable() -> None:
    index = pd.date_range("2024-01-01", periods=3, freq="D")
    panel = pd.DataFrame({"DEC": [0.0, 0.0, 0.0]}, index=index)

    benchmark = refresh_data._equal_weight_benchmark(panel)

    assert len(benchmark) == 3
    assert benchmark.isna().all(), "no usable name -> no benchmark, not a fabricated one"


class TestCriticalStepsFailLoudly:
    """ "Partial" must not cover for a run that produced nothing usable.

    A real nightly reported `partial` and exited 0 while `composite_scores` --
    every rating in the Screener, on Home and on every Stock Detail page -- was
    completely empty. Prices and options had landed, so "partial" was literally
    true and entirely misleading. News, 13F and macro genuinely are optional:
    ratings still compute without them, at a lower `data_confidence` the UI
    already displays.
    """

    @staticmethod
    def _run_steps(failing: str) -> tuple[str, list[str]]:
        """Drive `run`'s `step` closure in isolation via a tiny stand-in."""
        status = "success"
        failed: list[str] = []

        def step(name: str, fn) -> int:
            nonlocal status
            try:
                return fn()
            except Exception:
                failed.append(name)
                if name in refresh_data._CRITICAL_STEPS:
                    status = "failed"
                elif status != "failed":
                    status = "partial"
                return 0

        def boom() -> int:
            raise RuntimeError("source down")

        for name in ("tier1_news", "composite_scores", "market_regime", "backtest"):
            step(name, boom if name == failing else (lambda: 1))
        return status, failed

    def test_an_optional_source_failing_is_only_partial(self) -> None:
        status, failed = self._run_steps("tier1_news")
        assert status == "partial"
        assert failed == ["tier1_news"]

    def test_composite_scores_failing_makes_the_whole_run_failed(self) -> None:
        status, failed = self._run_steps("composite_scores")
        assert status == "failed"
        assert failed == ["composite_scores"]

    def test_market_regime_is_critical_too(self) -> None:
        assert self._run_steps("market_regime")[0] == "failed"

    def test_a_later_optional_failure_cannot_downgrade_failed_to_partial(self) -> None:
        # Ordering matters: composite_scores fails first, then an optional step.
        # The run must stay "failed" rather than being talked back down.
        status = "success"

        def step(name: str, ok: bool) -> None:
            nonlocal status
            if ok:
                return
            if name in refresh_data._CRITICAL_STEPS:
                status = "failed"
            elif status != "failed":
                status = "partial"

        step("composite_scores", ok=False)
        step("tier1_news", ok=False)
        assert status == "failed"


class TestPooledHitRateWindows:
    """A pooled hit rate is only worth as much as its number of distinct windows.

    Pooling twenty symbols multiplies the graded-pair count twentyfold without
    adding a single window -- they all share one trading calendar, so they are
    twenty readings of the same history. Measured on real data that inflated the
    one-year horizon's apparent sample from 1-3 windows to 20-60 pairs, and the
    ML model's "60% hit rate vs 52% naive" there was twenty correlated readings
    of a single year.
    """

    @staticmethod
    def _frames(n_symbols: int, bars: int) -> dict[str, pd.DataFrame]:
        index = pd.DatetimeIndex(pd.bdate_range("2020-01-01", periods=bars))
        out: dict[str, pd.DataFrame] = {}
        for i in range(n_symbols):
            rng = np.random.default_rng(100 + i)
            close = 100 * np.exp(np.cumsum(rng.normal(0.0004, 0.015, bars)))
            out[f"S{i}"] = pd.DataFrame(
                {
                    "open": close,
                    "high": close * 1.01,
                    "low": close * 0.99,
                    "close": close,
                    "volume": 1_000_000,
                },
                index=index,
            )
        return out

    def _rates(self, frames: dict[str, pd.DataFrame], horizons: tuple[int, ...]):
        with (
            patch.object(refresh_data, "_FORECAST_HORIZONS", horizons),
            patch.object(
                refresh_data,
                "_FORECAST_RUNNERS",
                {"baseline": refresh_data._FORECAST_RUNNERS["baseline"]},
            ),
        ):
            return refresh_data._pooled_hit_rates(frames)

    def test_windows_count_periods_not_pooled_pairs(self) -> None:
        # Ten symbols on one shared calendar: the pair count is ten times the
        # window count, and it is the window count that gets reported.
        frames = self._frames(n_symbols=10, bars=700)
        rates = self._rates(frames, (5,))
        assert ("baseline", 5) in rates
        windows = rates[("baseline", 5)].windows
        single = self._rates({"S0": frames["S0"]}, (5,))
        assert windows == single[("baseline", 5)].windows, (
            "adding nine more symbols over the same dates must not add windows"
        )

    def test_a_thin_horizon_is_not_published_at_all(self) -> None:
        # 700 bars grades plenty of 5-day windows and far too few 252-day ones
        # (the horizon gate alone leaves almost no room), so the long horizon
        # must be absent rather than reported from a handful of periods.
        frames = self._frames(n_symbols=5, bars=700)
        rates = self._rates(frames, (5, 252))
        assert ("baseline", 5) in rates
        assert rates[("baseline", 5)].windows >= bt.MIN_GRADED_WINDOWS
        assert ("baseline", 252) not in rates

    def test_a_published_rate_always_clears_the_minimum(self) -> None:
        frames = self._frames(n_symbols=3, bars=900)
        for (_model, _h), accuracy in self._rates(frames, (5, 20, 63, 252)).items():
            assert 0.0 <= accuracy.rate <= 1.0
            assert accuracy.windows >= bt.MIN_GRADED_WINDOWS


class TestEdgeOverNaive:
    """A hit rate is shown with the naive rate over the same pairs, and the edge.

    GBR needs a longer training history than the naive forecast, so it is graded
    over fewer windows (34 against 39 on the published data). The stored naive
    rate was the naive forecast's rate over *its own* windows -- 49.4% -- while
    over GBR's periods it was 48.2%, and the page says "over the same periods".
    """

    def _rates(self, frames):
        runners = {
            "baseline": refresh_data._FORECAST_RUNNERS["baseline"],
            "arima": refresh_data._FORECAST_RUNNERS["arima"],
        }
        with (
            patch.object(refresh_data, "_FORECAST_HORIZONS", (5,)),
            patch.object(refresh_data, "_FORECAST_RUNNERS", runners),
        ):
            return refresh_data._pooled_hit_rates(frames)

    def test_the_edge_is_the_model_minus_naive_over_the_same_pairs(self) -> None:
        frames = TestPooledHitRateWindows._frames(n_symbols=4, bars=700)
        rates = self._rates(frames)
        model = rates[("arima", 5)]
        assert model.edge is not None
        assert model.edge.point == pytest.approx(model.rate - model.baseline_rate)
        assert model.edge.low <= model.edge.point <= model.edge.high
        # Windows are the resampling unit and the count the reader sees.
        assert model.edge.n_observations == model.windows

    def test_the_naive_forecast_has_no_edge_over_itself(self) -> None:
        frames = TestPooledHitRateWindows._frames(n_symbols=2, bars=700)
        naive = self._rates(frames)[("baseline", 5)]
        assert naive.edge is None
        assert naive.baseline_rate == pytest.approx(naive.rate)

    def test_a_model_graded_on_fewer_windows_is_compared_on_those_windows(self) -> None:
        """The production case: GBR is graded on 34 windows, the naive forecast on 39.

        A stand-in model that declines to call (NaN) on every other window is
        graded on a strict subset of the naive forecast's pairs. Its naive
        comparison must come from that subset, not from the naive forecast's
        own record -- the two differ, and the old code published the latter.
        """
        from dataclasses import replace

        from quantpulse.analysis.forecasting import baseline_forecast

        def sometimes(prices, horizon_days, **kwargs):
            forecast = baseline_forecast(prices, horizon_days, **kwargs)
            if len(prices) % 2:
                return replace(forecast, point_return=float("nan"))
            return replace(forecast, point_return=-forecast.point_return)

        frames = TestPooledHitRateWindows._frames(n_symbols=3, bars=900)
        runners = {
            "baseline": refresh_data._FORECAST_RUNNERS["baseline"],
            "sometimes": (sometimes, "sometimes"),
        }
        with (
            patch.object(refresh_data, "_FORECAST_HORIZONS", (5,)),
            patch.object(refresh_data, "_FORECAST_RUNNERS", runners),
        ):
            rates = refresh_data._pooled_hit_rates(frames)
        model, naive = rates[("sometimes", 5)], rates[("baseline", 5)]
        assert model.windows < naive.windows
        assert model.baseline_rate != pytest.approx(naive.rate, abs=1e-6), (
            "the naive comparison was taken from the naive forecast's own windows"
        )
        assert model.edge.point == pytest.approx(model.rate - model.baseline_rate)


class TestPatternSignalsAreProduced:
    """`pattern_signals` had a table, a reader and a panel in both front ends -- and no writer.

    `analysis/patterns.py` (head-and-shoulders, double top/bottom, triangles/
    wedges/channels, cup-and-handle) was never called by anything, so the
    "Detected patterns" panel was permanently empty and the README's "4 pattern
    families detected" described a library rather than the app.
    """

    @staticmethod
    def _seed(session: Session, symbol: str = "AAA") -> pd.DataFrame:
        session.add(
            Ticker(symbol=symbol, name="Alpha", sector="Tech", asset_type="equity", is_active=True)
        )
        # A deliberate double top: rise, peak, dip, matching peak, break down.
        shape = (
            list(np.linspace(100, 140, 60))
            + list(np.linspace(140, 118, 30))
            + list(np.linspace(118, 139, 30))
            + list(np.linspace(139, 105, 40))
        )
        for offset, close in enumerate(shape):
            session.add(
                PriceHistory(
                    symbol=symbol,
                    date=date(2026, 7, 22) - timedelta(days=len(shape) - offset),
                    open=close,
                    high=close * 1.005,
                    low=close * 0.995,
                    close=close,
                    adj_close=close,
                    volume=1_000_000,
                )
            )
        session.flush()
        return pd.DataFrame([{"symbol": symbol, "name": "Alpha", "sector": "Tech"}])

    def test_detected_patterns_are_stored(self, session: Session) -> None:
        universe = self._seed(session)
        written = refresh_data.refresh_pattern_signals(session, universe, date(2026, 7, 22))
        session.flush()
        rows = session.scalars(select(PatternSignal)).all()
        assert written > 0
        assert rows
        assert {r.direction for r in rows} <= {"bullish", "bearish", "neutral"}
        assert all(0.0 <= r.confidence <= 100.0 for r in rows)

    def test_a_rerun_does_not_duplicate_the_same_formation(self, session: Session) -> None:
        # `pattern_signals` has an autoincrement id, so a bare ON CONFLICT DO
        # NOTHING would happily insert every formation again every night.
        universe = self._seed(session)
        refresh_data.refresh_pattern_signals(session, universe, date(2026, 7, 22))
        session.flush()
        before = session.scalars(select(PatternSignal)).all()
        refresh_data.refresh_pattern_signals(session, universe, date(2026, 7, 22))
        session.flush()
        after = session.scalars(select(PatternSignal)).all()
        assert len(after) == len(before)

    def test_no_price_history_writes_nothing_rather_than_raising(self, session: Session) -> None:
        session.add(
            Ticker(symbol="ZZZ", name="Zed", sector="Tech", asset_type="equity", is_active=True)
        )
        session.flush()
        universe = pd.DataFrame([{"symbol": "ZZZ", "name": "Zed", "sector": "Tech"}])
        assert refresh_data.refresh_pattern_signals(session, universe, date(2026, 7, 22)) == 0


class TestTrackRecordSuppression:
    """A run too short to bracket is not a track record.

    `cagr` raises a period's growth to the power of the periods per year, so two
    monthly periods over five weeks annualize into a headline. On the deployed
    demo database that produced a benchmark "CAGR" of 26.6% from returns of
    +1.6% and +2.4%, next to a strategy CAGR of 0.0% that came from a signal
    with too little history to rank anything -- so it held cash and never
    traded. The Track Record page said "the run was too short to bootstrap
    honestly" directly beneath both numbers.
    """

    @staticmethod
    def _seed(session: Session, *, days: int) -> None:
        rng = np.random.default_rng(4)
        for symbol in ("AAA", "BBB", "CCC"):
            session.add(
                Ticker(
                    symbol=symbol, name=symbol, sector="Tech", asset_type="equity", is_active=True
                )
            )
            session.add(
                IndexMembershipHistory(
                    index_name="S&P 500",
                    symbol=symbol,
                    added_date=date(2020, 1, 1),
                    removed_date=None,
                )
            )
            level = 100.0
            for offset in range(days, 0, -1):
                level *= float(np.exp(rng.normal(0.0004, 0.012)))
                session.add(
                    PriceHistory(
                        symbol=symbol,
                        date=date(2026, 7, 22) - timedelta(days=offset),
                        open=level,
                        high=level,
                        low=level,
                        close=level,
                        adj_close=level,
                        volume=1_000_000,
                    )
                )
        session.flush()

    def test_a_two_period_run_is_not_stored(self, session: Session) -> None:
        self._seed(session, days=40)
        assert refresh_data.refresh_backtest(session, date(2026, 7, 22)) == 0

    def test_a_run_where_the_strategy_never_traded_is_not_stored(
        self, session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Long enough history for plenty of periods, but a signal that ranks
        # nothing -- so every period sits in cash. Storing that as a 0% track
        # record reads as "the strategy lost to the market"; it never ran.
        self._seed(session, days=900)
        monkeypatch.setattr(refresh_data, "_momentum_signal", lambda as_of, panel: {})
        assert refresh_data.refresh_backtest(session, date(2026, 7, 22)) == 0

    def test_a_run_that_sat_in_cash_for_most_periods_is_not_stored(
        self, session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The half of this failure the "never traded" guard above misses.

        Real shape, found on real data: three years of prices behind an index
        membership history only days deep, so the point-in-time universe came
        back empty for 38 of 39 monthly periods. The strategy held cash for all
        of them, took one position at the end, and the stored run read Sharpe
        0.555 / CAGR 0.99% against a 29.3% benchmark -- which reads as "the strategy
        underperformed the market" rather than "nothing was ever tested".
        Average turnover was 1/39, so it sailed past `avg_turnover <= 0`.
        """
        self._seed(session, days=900)
        real_signal = refresh_data._momentum_signal
        cutoff = date(2026, 5, 1)
        monkeypatch.setattr(
            refresh_data,
            "_momentum_signal",
            lambda as_of, panel: real_signal(as_of, panel) if as_of >= cutoff else {},
        )
        assert refresh_data.refresh_backtest(session, date(2026, 7, 22)) == 0

    def test_a_long_enough_run_that_traded_is_stored(self, session: Session) -> None:
        from quantpulse.storage.models import BacktestResult

        self._seed(session, days=900)
        written = refresh_data.refresh_backtest(session, date(2026, 7, 22))
        session.flush()
        assert written == 1
        stored = session.scalars(select(BacktestResult)).one()
        assert stored.n_periods >= bt.MIN_TRACK_RECORD_PERIODS
        assert stored.avg_turnover > 0


class TestStepBudget:
    """A stalled step must cost that step, not the whole night.

    The failure this guards against actually happened: the weekly news step
    classified every article it could fetch through a local NLI model, emitted
    no output for 5h38m, and was cancelled at GitHub's 6-hour job limit. Because
    the job was *killed* rather than failing, the workflow's "commit the
    refreshed database" step never ran either -- so a run that had already
    fetched every price and fundamental successfully committed nothing at all.
    A hang is not an exception, so `step()`'s `except` could never have caught
    it; only a wall-clock budget can.
    """

    def test_a_stalled_step_times_out_and_the_run_continues(self) -> None:
        ran_after = []

        def _stall() -> int:
            time.sleep(30)  # far beyond the 1s budget injected below
            return 99

        with (
            patch.dict(refresh_data._STEP_TIMEOUT_SECONDS, {"slow": 1}, clear=False),
            patch.object(refresh_data, "_DEFAULT_STEP_TIMEOUT_SECONDS", 1),
        ):
            started = time.monotonic()
            status, rows, failed = _drive_steps(
                [("slow", _stall), ("after", lambda: ran_after.append(True) or 7)]
            )
            elapsed = time.monotonic() - started

        assert elapsed < 20, "the budget did not interrupt the stall"
        assert failed == ["slow"]
        assert status == "partial"
        # The decisive assertion: work queued behind the stall still happened.
        assert ran_after == [True]
        assert rows == 7

    def test_a_timeout_in_a_critical_step_fails_the_run(self) -> None:
        # `_CRITICAL_STEPS` must keep meaning "the app is unusable without
        # this", whether the step raised or simply never returned.
        with (
            patch.dict(refresh_data._STEP_TIMEOUT_SECONDS, {"composite_scores": 1}, clear=False),
        ):
            status, _, failed = _drive_steps([("composite_scores", lambda: time.sleep(30))])

        assert failed == ["composite_scores"]
        assert status == "failed"

    def test_a_fast_step_is_unaffected(self) -> None:
        status, rows, failed = _drive_steps([("quick", lambda: 5)])
        assert (status, rows, failed) == ("success", 5, [])

    def test_the_alarm_is_disarmed_afterwards(self) -> None:
        import signal

        _drive_steps([("quick", lambda: 1)])
        # A leaked alarm would fire during some unrelated later step.
        assert signal.alarm(0) == 0


def _drive_steps(steps: list[tuple[str, object]]) -> tuple[str, int, list[str]]:
    """Run `step()`'s real body over `steps`, returning (status, rows, failed).

    `run()` itself needs a database, a universe and network mocks; this exercises
    the isolation/budget logic alone, which is what the tests above are about.
    Mirrors `run()`'s closure exactly.
    """
    status = "success"
    rows_updated = 0
    failed_steps: list[str] = []

    def step(name: str, fn: object) -> int:
        nonlocal status
        budget = refresh_data._STEP_TIMEOUT_SECONDS.get(
            name, refresh_data._DEFAULT_STEP_TIMEOUT_SECONDS
        )
        try:
            with refresh_data._step_timeout(budget, name):
                return fn() or 0  # type: ignore[operator]
        except Exception:
            failed_steps.append(name)
            if name in refresh_data._CRITICAL_STEPS:
                status = "failed"
            elif status != "failed":
                status = "partial"
            return 0

    for name, fn in steps:
        rows_updated += step(name, fn)
    return status, rows_updated, failed_steps


def test_news_runs_after_the_steps_a_visitor_actually_looks_at() -> None:
    """Ordering is load-bearing, so it is pinned rather than left to review.

    News is the most expensive step and the only one that has ever exhausted
    the job's budget. When it sat mid-run, everything behind it -- regime,
    patterns, composite scores, forecasts, backtest -- never ran at all.
    """
    source = Path(refresh_data.__file__).read_text()
    order = {
        name: source.index(f'step(\n                "{name}"')
        if f'step(\n                "{name}"' in source
        else source.index(f'"{name}"')
        for name in (
            "market_regime",
            "pattern_signals",
            "composite_scores",
            "forecasts",
            "backtest",
            "tier1_news",
            "tier2_news",
        )
    }
    for earlier in (
        "market_regime",
        "pattern_signals",
        "composite_scores",
        "forecasts",
        "backtest",
    ):
        assert order[earlier] < order["tier1_news"], (
            f"{earlier} must be dispatched before tier1_news -- a news stall "
            "otherwise takes the whole weekly branch down with it"
        )
    assert order["tier1_news"] < order["tier2_news"]


# --------------------------------------------------------------------------- #
# The searchable catalogue (Ticker.coverage).
#
# The nightly job can afford to score a few hundred names; the US market lists
# about 13,000. The catalogue records the rest as *names only* so they can be
# searched for and analysed on demand. Two properties make that safe, and both
# are the kind that fail silently if they break: a ranked symbol must never be
# demoted to a name, and 12,500 new rows must not leak into any fetch loop,
# ranking, or survivorship-aware backtest.
# --------------------------------------------------------------------------- #


def _listings(*rows: tuple[str, str, str, str]) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=["symbol", "name", "exchange", "asset_type"])


def test_catalogue_records_symbols_the_ranked_universe_does_not_have(session: Session) -> None:
    session.add(Ticker(symbol="AAPL", name="Apple", asset_type="equity", is_active=True))
    session.flush()

    listings = _listings(
        ("AAPL", "Apple Inc.", "Nasdaq", "equity"),
        ("RKLB", "Rocket Lab", "Nasdaq", "equity"),
        ("SPY", "SPDR S&P 500 ETF", "NYSE Arca", "etf"),
    )
    with patch("refresh_data.listing_client.fetch_us_listings", return_value=listings):
        added = refresh_data.sync_catalogue(session)

    tickers = {t.symbol: t for t in session.scalars(select(Ticker))}
    assert added == 2
    assert tickers["RKLB"].coverage == Ticker.CATALOGUE
    assert tickers["SPY"].coverage == Ticker.CATALOGUE


def test_catalogue_never_demotes_a_ranked_symbol(session: Session) -> None:
    """The ranked row has three years of prices behind it; the listing row has a name.

    The two sources disagree constantly -- on share classes, on recent index
    changes, on how a company is spelled. Whenever they do, the row with data
    behind it has to win, or a nightly sync quietly drops a scored stock out of
    the Screener.
    """
    session.add(
        Ticker(
            symbol="AAPL",
            name="Apple",
            sector="Information Technology",
            asset_type="equity",
            is_active=True,
            coverage=Ticker.RANKED,
        )
    )
    session.flush()

    with patch(
        "refresh_data.listing_client.fetch_us_listings",
        return_value=_listings(("AAPL", "Apple Inc. - Common Stock", "Nasdaq", "equity")),
    ):
        added = refresh_data.sync_catalogue(session)

    apple = session.get(Ticker, "AAPL")
    assert added == 0
    assert apple is not None
    assert apple.coverage == Ticker.RANKED
    assert apple.is_active is True
    assert apple.sector == "Information Technology"  # not blanked by the listing row


def test_catalogue_rows_stay_out_of_the_active_universe(session: Session) -> None:
    """The one property that keeps a 13,000-row catalogue from becoming a
    13,000-ticker nightly job.

    Every existing reader and the whole fetch loop filter on `is_active`, so a
    catalogue row being active is not a cosmetic mistake -- it is thousands of
    price fetches, a ranking full of unscored names, and bogus S&P 500
    membership intervals.
    """
    session.add(Ticker(symbol="AAPL", name="Apple", asset_type="equity", is_active=True))
    session.flush()
    with patch(
        "refresh_data.listing_client.fetch_us_listings",
        return_value=_listings(*[(f"SYM{i}", f"Co {i}", "Nasdaq", "equity") for i in range(50)]),
    ):
        refresh_data.sync_catalogue(session)

    active = refresh_data._active_universe(session)
    assert list(active["symbol"]) == ["AAPL"]
    assert len(session.scalars(select(Ticker)).all()) == 51


def test_catalogue_sync_is_idempotent(session: Session) -> None:
    listings = _listings(("RKLB", "Rocket Lab", "Nasdaq", "equity"))
    with patch("refresh_data.listing_client.fetch_us_listings", return_value=listings):
        first = refresh_data.sync_catalogue(session)
        second = refresh_data.sync_catalogue(session)
    assert (first, second) == (1, 0)


class TestAStepThatWritesNothingIsNotASuccess:
    """ "Zero rows, no exception" was the shape the 13F bug wore for months.

    `refresh_institutional_ownership` caught its own 404, logged it and returned
    0. `step()` saw a clean return, so a source that had *never once* produced a
    row was indistinguishable from a source that simply had nothing new.

    The guard now covers `benchmark_prices` alone. The 13F step left it because
    it has an honest empty run -- most Mondays its newest window is already
    stored -- and its silent failures raise instead; see
    `TestThirteenFKnowsWhenItIsAlreadyCurrent`. The example here moved with it.

    These drive the real `run()` rather than a stand-in `step`, because the
    behaviour under test lives in that closure -- a reimplementation in the test
    would pass whatever the real one did.
    """

    @staticmethod
    def _run_with_benchmark(engine: Engine, rows: int) -> tuple[str, list[str]]:
        fake_get_session, factory = _fake_session_factory(engine)
        records: list[str] = []

        class _Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record.getMessage())

        handler = _Capture()
        logging.getLogger("refresh_data").addHandler(handler)
        try:
            with (
                patch("refresh_data.get_session", fake_get_session),
                patch(
                    "refresh_data.wikipedia_client.fetch_sp500_constituents",
                    return_value=_one_name_universe(),
                ),
                patch(
                    "refresh_data.fetch_ticker_data",
                    side_effect=lambda symbol, *a, **k: refresh_data.TickerFetchResult(
                        symbol=symbol, price_df=_price_df(symbol, rows=1)
                    ),
                ),
                patch("refresh_data.refresh_benchmark_prices", return_value=rows),
                # Already current, which is a clean zero now -- and unpatched, a
                # forced weekly run would reach SEC and a ~100MB download.
                patch("refresh_data.refresh_institutional_ownership", return_value=0),
                patch(
                    "refresh_data.yfinance_client.fetch_price_history",
                    side_effect=lambda symbol, period="5y": _price_df(symbol, rows=3),
                ),
                patch(
                    "refresh_data.gdelt_client.fetch_articles",
                    return_value=_empty_df(["title", "url"]),
                ),
                patch(
                    "refresh_data.gdelt_client.fetch_tone_timeline",
                    return_value=_empty_df(["date", "tone", "query"]),
                ),
            ):
                # `ignore_market_calendar` so the assertion is about the step's
                # own emptiness on any day of the week, not about the calendar.
                refresh_data.run(
                    job_name="test_empty_step",
                    force_weekly=True,
                    ignore_market_calendar=True,
                )
        finally:
            logging.getLogger("refresh_data").removeHandler(handler)

        with factory() as session:
            log = session.scalars(select(RefreshLog)).all()[-1]
        return log.status, records

    def test_an_empty_benchmark_step_downgrades_the_run(self, engine: Engine) -> None:
        status, messages = self._run_with_benchmark(engine, rows=0)
        assert status == "partial", (
            "a benchmark step that wrote nothing reported a clean run -- the shape "
            "six months of empty institutional ownership once wore"
        )
        assert any("wrote no rows" in m for m in messages), (
            f"nothing in the log named the empty step; messages were {messages}"
        )
        assert any("benchmark_prices" in m and "wrote nothing" in m for m in messages), (
            "the run summary did not name which step wrote nothing"
        )

    def test_a_benchmark_step_that_writes_rows_does_not(self, engine: Engine) -> None:
        """The other half, or the assertion above is satisfied by any run at all."""
        status, messages = self._run_with_benchmark(engine, rows=42)
        assert status == "success", messages
        assert not any("wrote no rows" in m for m in messages)

    def test_membership_is_narrow_on_purpose(self) -> None:
        """Steps with honest empty runs must stay out, or the signal becomes noise.

        `backtest` explicitly declines to store a run that would describe
        nothing, `tier2_news` finds no matching articles some days, and
        `macro_indicators` is empty without a FRED key. `institutional_ownership`
        turned out to be another: listing it marked about eleven Mondays in
        twelve "partial" for correctly finding nothing new.
        """
        assert refresh_data._STEPS_EXPECTED_TO_WRITE == {"benchmark_prices"}
        assert not (refresh_data._STEPS_EXPECTED_TO_WRITE & refresh_data._CRITICAL_STEPS)


def _thirteen_f_trend(quarter_end: date = date(2026, 3, 31)) -> pd.DataFrame:
    """One matched holding, in the shape `fetch_institutional_ownership_trend` returns."""
    return pd.DataFrame(
        [
            {
                "symbol": "SYM0",
                "quarter_end_date": quarter_end,
                "total_shares_held": 1_000.0,
                "total_value": 50_000.0,
                "num_filers": 3,
                "change_from_prior_quarter": 0.1,
            }
        ]
    )


class TestInstitutionalOwnershipAsksWhichWindowExists:
    """The pipeline must *use* the resolver, not merely have one available.

    Unit tests for `latest_published_window` pass whether or not
    `refresh_institutional_ownership` calls it -- reverting the call site to
    `quarter_window_for(today)` left every one of them green. The bug was
    always in the caller, so the assertion has to be there too.
    """

    @staticmethod
    def _fetch_window(engine: Engine, resolved: tuple[date, date]) -> tuple[int, list]:
        universe = _one_name_universe()[["symbol", "name", "sector"]]
        with (
            patch.object(
                refresh_data.edgar_13f_client, "latest_published_window", return_value=resolved
            ),
            patch.object(
                refresh_data.edgar_13f_client,
                "fetch_institutional_ownership_trend",
                return_value=_thirteen_f_trend(),
            ) as fetch,
        ):
            with sessionmaker(bind=engine)() as session:
                session.add(Ticker(symbol="SYM0", name="SYM0", asset_type="equity", is_active=True))
                session.flush()
                rows = refresh_data.refresh_institutional_ownership(
                    session, universe, date(2026, 9, 5)
                )
        return rows, fetch.call_args_list

    def test_it_fetches_the_resolved_window_not_the_computed_one(self, engine: Engine) -> None:
        today = date(2026, 9, 5)
        resolved = (date(2026, 3, 1), date(2026, 5, 31))
        rows, calls = self._fetch_window(engine, resolved)

        assert rows == 1
        assert len(calls) == 1
        assert calls[0].args[0] == resolved
        # The window the old code computed, named explicitly: on this date it is
        # Sep-Nov 2026, a quarter that has not finished and that SEC therefore
        # has not published. Fetching it is the whole bug.
        assert calls[0].args[0] != refresh_data.edgar_13f_client.quarter_window_for(today)

    def test_no_published_window_fails_the_step_and_downloads_nothing(self, engine: Engine) -> None:
        """`None` means give up, not guess -- and never quietly.

        This returned 0 once, which is precisely the shape of the months this step
        stored nothing: a clean return that nothing reads. It raises now, so
        `step()` names `institutional_ownership` among the failed steps.
        """
        universe = _one_name_universe()[["symbol", "name", "sector"]]
        with (
            patch.object(
                refresh_data.edgar_13f_client, "latest_published_window", return_value=None
            ),
            patch.object(
                refresh_data.edgar_13f_client, "fetch_institutional_ownership_trend"
            ) as fetch,
        ):
            with sessionmaker(bind=engine)() as session:
                with pytest.raises(RuntimeError, match="no published bulk window"):
                    refresh_data.refresh_institutional_ownership(
                        session, universe, date(2026, 9, 5)
                    )
        fetch.assert_not_called()


class TestThirteenFKnowsWhenItIsAlreadyCurrent:
    """Prevent a weekly run from marking "partial" when 13F filings are already current.

    SEC publishes one 13F window a quarter, so most weeks the newest window is one
    this step has already ingested. It re-downloaded the ~100MB file anyway,
    correctly inserted nothing, and `_STEPS_EXPECTED_TO_WRITE` then marked the
    run "partial" -- the 2026-09-08 run's own summary read "step(s) that wrote
    nothing: institutional_ownership". A status that is "partial" every week is
    one nobody reads, which undoes the guard it came from.
    """

    WINDOW = (date(2026, 3, 1), date(2026, 5, 31))
    UNIVERSE_COLUMNS = ["symbol", "name", "sector"]

    @staticmethod
    def _seed(session: Session, *quarters: date) -> None:
        from quantpulse.storage.models import InstitutionalOwnership

        session.add(Ticker(symbol="SYM0", name="SYM0", asset_type="equity", is_active=True))
        for quarter in quarters:
            session.add(
                InstitutionalOwnership(
                    symbol="SYM0",
                    quarter_end_date=quarter,
                    total_shares_held=1.0,
                    total_value=1.0,
                    num_filers=1,
                )
            )
        session.flush()

    def _refresh(self, session: Session, **fetch: Any) -> tuple[int, Any]:
        universe = _one_name_universe()[self.UNIVERSE_COLUMNS]
        with (
            patch.object(
                refresh_data.edgar_13f_client, "latest_published_window", return_value=self.WINDOW
            ),
            patch.object(
                refresh_data.edgar_13f_client, "fetch_institutional_ownership_trend", **fetch
            ) as fetch_mock,
        ):
            rows = refresh_data.refresh_institutional_ownership(
                session, universe, date(2026, 9, 14)
            )
        return rows, fetch_mock

    def test_a_stored_quarter_is_not_downloaded_again(
        self, session: Session, caplog: pytest.LogCaptureFixture
    ) -> None:
        self._seed(session, date(2026, 3, 31))
        with caplog.at_level(logging.INFO, logger="refresh_data"):
            rows, fetch = self._refresh(session, return_value=_thirteen_f_trend())

        assert rows == 0
        fetch.assert_not_called()
        assert "already stored" in caplog.text

    def test_a_quarter_not_yet_stored_is_downloaded_and_written(self, session: Session) -> None:
        self._seed(session)  # the ticker, no quarters
        rows, fetch = self._refresh(session, return_value=_thirteen_f_trend())

        assert rows == 1
        fetch.assert_called_once()
        assert fetch.call_args.args[0] == self.WINDOW

    def test_a_failed_download_fails_the_step(self, session: Session) -> None:
        """It used to be caught and turned into a clean 0."""
        self._seed(session)
        with pytest.raises(OSError, match="connection reset"):
            self._refresh(session, side_effect=OSError("connection reset"))

    def test_a_window_matching_no_holdings_fails_the_step(self, session: Session) -> None:
        self._seed(session)
        with pytest.raises(RuntimeError, match="matched no holdings"):
            self._refresh(
                session,
                return_value=pd.DataFrame(columns=list(refresh_data._INSTITUTIONAL_COLUMNS)),
            )

    def test_the_file_wins_when_it_disagrees_with_the_deadline_rule(
        self, session: Session, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The rule only decides whether to download. If the file then reports a
        quarter that is already stored, that is not a failure -- it is the rule
        being wrong about this file, and the log should say exactly that."""
        self._seed(session, date(2025, 12, 31))
        with caplog.at_level(logging.WARNING, logger="refresh_data"):
            rows, fetch = self._refresh(
                session, return_value=_thirteen_f_trend(quarter_end=date(2025, 12, 31))
            )

        assert rows == 0
        fetch.assert_called_once()
        assert "filing-deadline rule predicted" in caplog.text

    # The freshness strip says "the newest SEC publishes" only on the
    # strength of this record, so each path must leave the right one -- or none.

    def test_a_check_finding_the_quarter_stored_is_recorded(self, session: Session) -> None:
        from quantpulse.analysis.freshness import THIRTEEN_F_CHECK

        self._seed(session, date(2026, 3, 31))
        self._refresh(session, return_value=_thirteen_f_trend())
        assert persistence.read_source_check(session, THIRTEEN_F_CHECK) == (
            date(2026, 9, 14),
            date(2026, 3, 31),
        )

    def test_an_ingest_records_the_quarter_the_file_reports(self, session: Session) -> None:
        from quantpulse.analysis.freshness import THIRTEEN_F_CHECK

        self._seed(session)
        self._refresh(session, return_value=_thirteen_f_trend(quarter_end=date(2025, 12, 31)))
        assert persistence.read_source_check(session, THIRTEEN_F_CHECK) == (
            date(2026, 9, 14),
            date(2025, 12, 31),
        )

    def test_a_failed_check_records_nothing(self, session: Session) -> None:
        from quantpulse.analysis.freshness import THIRTEEN_F_CHECK

        self._seed(session)
        with pytest.raises(OSError):
            self._refresh(session, side_effect=OSError("connection reset"))
        assert persistence.read_source_check(session, THIRTEEN_F_CHECK) is None

    @staticmethod
    def _weekly_run(
        engine: Engine, *, window: tuple[date, date] | None, stored: bool
    ) -> tuple[str, list[str], Any]:
        fake_get_session, factory = _fake_session_factory(engine)
        if stored:
            with factory() as session:
                TestThirteenFKnowsWhenItIsAlreadyCurrent._seed(session, date(2026, 3, 31))
                session.commit()
        messages: list[str] = []

        class _Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                messages.append(record.getMessage())

        handler = _Capture()
        logging.getLogger("refresh_data").addHandler(handler)
        try:
            with (
                patch("refresh_data.get_session", fake_get_session),
                patch(
                    "refresh_data.wikipedia_client.fetch_sp500_constituents",
                    return_value=_one_name_universe(),
                ),
                patch(
                    "refresh_data.fetch_ticker_data",
                    side_effect=lambda symbol, *a, **k: refresh_data.TickerFetchResult(
                        symbol=symbol, price_df=_price_df(symbol, rows=1)
                    ),
                ),
                patch("refresh_data.refresh_benchmark_prices", return_value=42),
                patch.object(
                    refresh_data.edgar_13f_client, "latest_published_window", return_value=window
                ),
                patch.object(
                    refresh_data.edgar_13f_client,
                    "fetch_institutional_ownership_trend",
                    return_value=_thirteen_f_trend(),
                ) as fetch,
                patch(
                    "refresh_data.yfinance_client.fetch_price_history",
                    side_effect=lambda symbol, period="5y": _price_df(symbol, rows=3),
                ),
                patch(
                    "refresh_data.gdelt_client.fetch_articles",
                    return_value=_empty_df(["title", "url"]),
                ),
                patch(
                    "refresh_data.gdelt_client.fetch_tone_timeline",
                    return_value=_empty_df(["date", "tone", "query"]),
                ),
            ):
                refresh_data.run(
                    job_name="test_13f_current", force_weekly=True, ignore_market_calendar=True
                )
        finally:
            logging.getLogger("refresh_data").removeHandler(handler)

        with factory() as session:
            status = session.scalars(select(RefreshLog)).all()[-1].status
        return status, messages, fetch

    def test_a_weekly_run_whose_quarter_is_stored_is_a_clean_run(self, engine: Engine) -> None:
        """End-to-end check: when the quarter is already stored, no download and no "partial"."""
        status, messages, fetch = self._weekly_run(engine, window=self.WINDOW, stored=True)

        fetch.assert_not_called()
        assert status == "success", [m for m in messages if "finished" in m]
        assert not any("institutional_ownership" in m and "finished" in m for m in messages)

    def test_a_weekly_run_with_no_published_window_names_the_failed_step(
        self, engine: Engine
    ) -> None:
        """Leaving the zero-rows guard must not reopen the silence it was for."""
        status, messages, _ = self._weekly_run(engine, window=None, stored=False)

        summary = [m for m in messages if "finished" in m]
        assert status == "partial", summary
        assert any("failed step(s)" in m and "institutional_ownership" in m for m in summary)


class TestIndustryMacroCoversTheUniverse:
    """`industry_macro` reached 24 of ~500 names; these pin both halves of the fix.

    The category carries 8-10% of the composite weight in every investor
    profile, but a symbol only gets a value if (a) it is in a basket and (b)
    Tier-2 articles are tagged to that basket. Only the six curated themes
    satisfied either, so for 95% of the index the weight was renormalized away
    and the advertised seven-category composite was a six-category one.
    """

    @staticmethod
    def _universe_frame() -> pd.DataFrame:
        return pd.DataFrame(
            [
                {"symbol": "AAA", "name": "AAA Inc", "sector": "Financials"},
                {"symbol": "BBB", "name": "BBB Inc", "sector": "Financials"},
                {"symbol": "CCC", "name": "CCC Inc", "sector": "Utilities"},
            ]
        )

    def test_static_config_writes_a_basket_for_every_sector(self, engine: Engine) -> None:
        fake_get_session, factory = _fake_session_factory(engine)
        with (
            patch("refresh_data.get_session", fake_get_session),
            patch("refresh_data._active_universe", return_value=self._universe_frame()),
        ):
            with factory() as session:
                refresh_data.refresh_static_config(session, date(2026, 9, 5))
                session.commit()

        with factory() as session:
            members = persistence.read_theme_members(session)

        covered = set().union(*members.values()) if members else set()
        assert {"Financials", "Utilities"} <= set(members)
        assert members["Financials"] == {"AAA", "BBB"}
        # The property that matters: nothing in the universe is left basketless.
        assert {"AAA", "BBB", "CCC"} <= covered

    def _run_tier2(self, engine: Engine, articles_per_basket: int) -> tuple[list, dict]:
        """Drive `refresh_tier2_news` with a fixed article count per basket."""
        fake_get_session, factory = _fake_session_factory(engine)

        def fake_articles(query: str, **_: object) -> pd.DataFrame:
            return pd.DataFrame(
                [
                    {
                        "title": f"story {i} for {query[:18]}",
                        "url": f"https://example.test/{abs(hash(query))}/{i}",
                        "published_at": datetime(2026, 9, 5, 12, 0)
                        - timedelta(minutes=i),  # newest first is i=0
                    }
                    for i in range(articles_per_basket)
                ]
            )

        def fake_classify(frame: pd.DataFrame) -> pd.DataFrame:
            return pd.DataFrame({"event_type": ["earnings"] * len(frame)})

        def fake_sentiment(frame: pd.DataFrame) -> pd.DataFrame:
            return pd.DataFrame({"polarity": [0.25] * len(frame)})

        with (
            patch("refresh_data.get_session", fake_get_session),
            patch("refresh_data._active_universe", return_value=self._universe_frame()),
            patch("refresh_data.gdelt_client.fetch_articles", side_effect=fake_articles),
            patch(
                "refresh_data.event_classifier.classify_articles", side_effect=fake_classify
            ) as classify,
            patch("refresh_data.sentiment.score_articles", side_effect=fake_sentiment),
        ):
            with factory() as session:
                refresh_data.refresh_tier2_news(session, date(2026, 9, 5))
                session.commit()

        with factory() as session:
            rows = session.scalars(sa.select(NewsEvent).where(NewsEvent.tier == 2)).all()
        return classify.call_args_list, {
            "themes": {r.matched_theme for r in rows},
            "total": len(rows),
            "classified": sum(1 for r in rows if r.event_type is not None),
            "scored": sum(1 for r in rows if r.sentiment_score is not None),
        }

    def test_sector_baskets_are_queried_not_only_curated_themes(self, engine: Engine) -> None:
        _, seen = self._run_tier2(engine, articles_per_basket=3)
        assert {"Financials", "Utilities"} <= seen["themes"], (
            "no Tier-2 article was tagged to a sector, so every sector basket would "
            "cover its members with news that does not exist"
        )
        assert "ai_theme" in seen["themes"], "the curated themes must keep working too"

    def test_classification_is_capped_per_basket_but_sentiment_is_not(self, engine: Engine) -> None:
        """The trade that makes sector coverage affordable, asserted as a ratio.

        Measured on real articles: classifying costs 192 ms each against
        sentiment's 21 ms, and `event_type` is read only by the Dashboard's 8
        most recent stories while `sentiment_score` feeds every stock's tilt.
        """
        over = refresh_data._MAX_CLASSIFIED_TIER2_PER_BASKET + 15
        calls, seen = self._run_tier2(engine, articles_per_basket=over)

        assert seen["scored"] == seen["total"], "every article must carry a sentiment score"
        assert seen["classified"] < seen["total"], (
            "every article was classified -- the cap is not in effect, and the weekly "
            "news budget is back to being spent on labels nothing reads"
        )
        assert all(
            len(frame) <= refresh_data._MAX_CLASSIFIED_TIER2_PER_BASKET
            for (frame,) in (c.args for c in calls)
        )

    def test_the_classified_articles_are_the_newest_ones(self, engine: Engine) -> None:
        """The Dashboard shows the 8 most recent, so the cap must keep those labelled."""
        over = refresh_data._MAX_CLASSIFIED_TIER2_PER_BASKET + 15
        calls, _ = self._run_tier2(engine, articles_per_basket=over)
        for (frame,) in (c.args for c in calls):
            stamps = list(frame["published_at"])
            assert stamps == sorted(stamps, reverse=True)
            assert stamps[0] == datetime(2026, 9, 5, 12, 0), (
                "the newest article in the basket was not among those classified"
            )

    def test_news_themes_and_basket_membership_use_the_same_names(self, engine: Engine) -> None:
        """The join is by string, and a mismatch fails silently as "no industry signal".

        `refresh_static_config` writes basket membership and `refresh_tier2_news`
        writes `matched_theme`; `scoring.tier2_thematic_tilt` joins them by name.
        If the two ever disagree, every symbol keeps a basket and every article
        keeps a theme, and the category quietly goes back to None for everyone --
        the original bug wearing a full `thematic_baskets` table.
        """
        fake_get_session, factory = _fake_session_factory(engine)
        with (
            patch("refresh_data.get_session", fake_get_session),
            patch("refresh_data._active_universe", return_value=self._universe_frame()),
        ):
            with factory() as session:
                refresh_data.refresh_static_config(session, date(2026, 9, 5))
                session.commit()
        with factory() as session:
            membership_names = set(persistence.read_theme_members(session))

        _, seen = self._run_tier2(engine, articles_per_basket=2)
        assert seen["themes"] <= membership_names, (
            f"themes tagged on articles but absent from thematic_baskets: "
            f"{seen['themes'] - membership_names}"
        )


class TestTheBacktestRanksWhatThePageClaims:
    """The Track Record page said "followed the algorithm's ratings" and did not.

    Every stored run was ranked by a hand-rolled trailing return while the page
    described itself as a track record of the app's ratings, and nothing in the
    row or on the screen could have told a reader otherwise. Two things follow:
    the signal is now the app's own scorer, and the run records which one it was.
    """

    def test_the_signal_is_the_apps_own_momentum_scorer(self) -> None:
        """Not a proxy for `score_momentum` — the same function, same answer.

        Asserted against `scoring.score_momentum` itself rather than against a
        recomputed formula, so the backtest cannot drift away from the scorer the
        nightly composite calls without this failing.
        """
        rng = np.random.default_rng(7)
        n = scoring.MOMENTUM_WINDOW + 40
        panel = pd.DataFrame(
            {
                "AAA": 100.0 * np.exp(np.cumsum(rng.normal(0.0015, 0.01, n))),
                "BBB": 100.0 * np.exp(np.cumsum(rng.normal(-0.0005, 0.02, n))),
            },
            index=pd.date_range("2024-01-01", periods=n, freq="B"),
        )
        signal = refresh_data._momentum_signal(date(2026, 9, 5), panel)

        assert set(signal) == {"AAA", "BBB"}
        for symbol in ("AAA", "BBB"):
            expected = scoring.score_momentum(
                panel[symbol].tail(scoring.MOMENTUM_WINDOW + 1).to_frame(name="close")
            )
            assert signal[symbol] == pytest.approx(expected)

    def test_it_is_not_the_old_trailing_return(self) -> None:
        """A risk-adjusted score ranks differently from a raw return, or nothing changed.

        Two names built so the higher raw return is the *more volatile* one: a
        trailing-return ranking prefers it, a risk-adjusted one does not. If both
        rankings agreed here the switch would be cosmetic.
        """
        n = scoring.MOMENTUM_WINDOW + 5
        rng = np.random.default_rng(3)
        calm = 100.0 * np.exp(np.cumsum(rng.normal(0.0010, 0.004, n)))
        wild = 100.0 * np.exp(np.cumsum(rng.normal(0.0018, 0.040, n)))
        panel = pd.DataFrame(
            {"CALM": calm, "WILD": wild},
            index=pd.date_range("2024-01-01", periods=n, freq="B"),
        )
        signal = refresh_data._momentum_signal(date(2026, 9, 5), panel)
        raw_return = {s: float(panel[s].iloc[-1] / panel[s].iloc[0] - 1.0) for s in panel.columns}

        assert raw_return["WILD"] > raw_return["CALM"], "fixture: WILD must win on raw return"
        assert signal["CALM"] > signal["WILD"], (
            "the risk-adjusted score ranked the same way a raw trailing return does, so "
            "this fixture cannot tell the two signals apart"
        )

    def test_it_uses_scorings_own_window_not_a_second_copy(self) -> None:
        """A shorter frame silently truncates `score_momentum`'s 126-bar window.

        The backtest would then publish a different momentum score than the
        nightly composite computes for the same prices -- the same shape of bug
        as the three copies of the beta window.
        """
        n = scoring.MOMENTUM_WINDOW + 60
        rng = np.random.default_rng(11)
        series = 100.0 * np.exp(np.cumsum(rng.normal(0.001, 0.012, n)))
        panel = pd.DataFrame(
            {"AAA": series}, index=pd.date_range("2024-01-01", periods=n, freq="B")
        )
        from_backtest = refresh_data._momentum_signal(date(2026, 9, 5), panel)["AAA"]
        from_scorer = scoring.score_momentum(panel[["AAA"]].rename(columns={"AAA": "close"}))
        assert from_backtest == pytest.approx(from_scorer)

    def test_a_stored_run_records_which_signal_produced_it(self, engine: Engine) -> None:
        """Without it a row is uninterpretable after the signal changes -- as it just did."""
        fake_get_session, factory = _fake_session_factory(engine)
        rng = np.random.default_rng(5)
        n = 400
        dates = pd.date_range("2024-01-01", periods=n, freq="B")
        with factory() as session:
            for symbol in ("AAA", "BBB", "CCC"):
                session.add(Ticker(symbol=symbol, name=symbol, sector="Tech", asset_type="equity"))
                session.add(
                    IndexMembershipHistory(
                        index_name=hist.INDEX_NAME, symbol=symbol, added_date=dates[0].date()
                    )
                )
                level = 100.0
                for day, shock in zip(dates, rng.normal(0.0005, 0.012, n), strict=True):
                    level *= float(np.exp(shock))
                    session.add(
                        PriceHistory(
                            symbol=symbol,
                            date=day.date(),
                            open=level,
                            high=level,
                            low=level,
                            close=level,
                            adj_close=level,
                            volume=1_000_000,
                        )
                    )
            session.commit()

        with patch("refresh_data.get_session", fake_get_session):
            with factory() as session:
                refresh_data.refresh_backtest(session, dates[-1].date())
                session.commit()

        with factory() as session:
            runs = session.scalars(sa.select(BacktestResult)).all()
        assert runs, "the fixture produced no stored run to assert on"
        assert runs[-1].signal_name == refresh_data._BACKTEST_SIGNAL_NAME
        assert runs[-1].signal_name is not None


class TestAlerting:
    """Section 10's alert, asserted at the caller rather than at the helper.

    `send_alerts` has unit coverage through `alerting.rules`, `alerting.discord`
    and the three persistence reads. None of that says the nightly run ever
    calls it, which is the mistake this project has now shipped twice: a
    resolver with passing unit tests that the pipeline never invoked. So every
    test here drives `refresh_data.run()`.
    """

    _SYMBOLS = ("AAA", "BBB", "CCC", "DDD", "EEE")

    @staticmethod
    def _sloped_prices(symbol: str, today: date, rows: int = 60) -> pd.DataFrame:
        """A distinct trend per symbol, because a tie ranks as no change.

        The first version of this fixture reused `_price_df`, which returns the
        same flat series for every symbol. Five identical inputs percentile-rank
        identically, so all five came out "hold" -- the same rating they were
        seeded with -- and the run correctly reported that nothing had changed.
        The test was measuring the fixture, not the alert.
        """
        index = TestAlerting._SYMBOLS.index(symbol)
        drift = 1.0 + (index - 2) * 0.01  # AAA falls hardest, EEE rises hardest
        closes = np.array([100.0 * drift**step for step in range(rows)])
        return pd.DataFrame(
            {
                "date": pd.date_range(end=pd.Timestamp(today), periods=rows, freq="D"),
                "symbol": symbol,
                "open": closes,
                "high": closes * 1.02,
                "low": closes * 0.98,
                "close": closes,
                "adj_close": closes,
                "volume": 1_000_000,
            }
        )

    def _universe(self) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "symbol": symbol,
                    "name": f"{symbol} Inc.",
                    "sector": "Technology",
                    "industry": "Software",
                    "exchange": None,
                    "asset_type": "equity",
                    "is_active": True,
                }
                for symbol in self._SYMBOLS
            ]
        )

    def _seed_snapshot(self, factory, day: date, rating: str, *, add_tickers: bool) -> None:
        """A stored scoring snapshot with every name on the same rating.

        Uniform on purpose. The composite ranks cross-sectionally, so five names
        come out spread across the five ratings whatever their inputs -- which
        means at least four must differ from a uniform "hold", and two of those
        land on strong_buy / strong_sell. That makes the universe-wide rule fire
        without the test having to predict a score.
        """
        with factory() as session:
            for index, symbol in enumerate(self._SYMBOLS):
                if add_tickers:
                    session.add(
                        Ticker(symbol=symbol, name=symbol, asset_type="equity", is_active=True)
                    )
                session.add(
                    CompositeScore(
                        symbol=symbol,
                        date=day,
                        profile="balanced",
                        composite_score=50.0 + index,
                        percentile_rank=50.0,
                        rating=rating,
                        data_confidence=80.0,
                    )
                )
            session.commit()

    @contextmanager
    def _driven_run(
        self,
        engine: Engine,
        *,
        settings,
        today: date,
        seed=("hold",),
        short_interest_error: Exception | None = None,
        benchmark_rows: int = 1,
    ):
        """`run()` with every upstream source mocked and the clock pinned.

        `seed` is the ratings to store for the days before `today`, oldest
        first, so a test can arrange more than one prior snapshot. `()` seeds
        none.
        """
        fake_get_session, factory = _fake_session_factory(engine)
        for offset, rating in enumerate(reversed(seed), start=1):
            self._seed_snapshot(
                factory, today - timedelta(days=offset), rating, add_tickers=offset == len(seed)
            )
        options = {
            "symbol": "AAA",
            "expiration": "2026-08-21",
            "put_call_ratio": 0.8,
            "atm_implied_volatility": 0.25,
        }
        with (
            patch("refresh_data.get_session", fake_get_session),
            patch("refresh_data.get_settings", return_value=settings),
            patch("refresh_data.is_trading_day", return_value=True),
            patch("refresh_data.datetime", _pinned_clock()) as clock,
            patch(
                "refresh_data.wikipedia_client.fetch_sp500_constituents",
                return_value=self._universe(),
            ),
            patch(
                "refresh_data.yfinance_client.fetch_price_history",
                side_effect=lambda symbol, **_: self._sloped_prices(symbol, today),
            ),
            patch("refresh_data.options_client.fetch_options_signals", return_value=options),
            patch("refresh_data.yfinance_client.fetch_fundamentals", return_value={}),
            patch("refresh_data.yfinance_client.fetch_analyst_consensus", return_value={}),
            patch(
                "refresh_data.short_interest_client.fetch_short_interest",
                return_value={"symbol": "AAA", "pct_float_short": None, "days_to_cover": None},
                side_effect=short_interest_error,
            ) as short_interest,
            patch(
                "refresh_data.edgar_client.fetch_insider_transactions",
                return_value=_empty_df(list(refresh_data._INSIDER_COLUMNS)),
            ),
            # 13F stubbed as already current. Unpatched, this harness reached SEC
            # live on its Monday dates -- a HEAD probe, then a ~100MB download
            # whenever the probe found a window -- and the failure was swallowed
            # as "wrote nothing" until that step learned to fail by name.
            patch("refresh_data.refresh_institutional_ownership", return_value=0),
            patch(
                "refresh_data.news_client.fetch_all_tier1_news",
                return_value=_empty_df(
                    ["title", "link", "summary", "published_at", "source", "symbol"]
                ),
            ),
            patch(
                "refresh_data.edgar_13f_client.fetch_institutional_ownership_trend",
                return_value=_empty_df(list(refresh_data._INSTITUTIONAL_COLUMNS)),
            ),
            patch(
                "refresh_data.gdelt_client.fetch_articles",
                return_value=_empty_df(["title", "url"]),
            ),
            patch(
                "refresh_data.gdelt_client.fetch_tone_timeline",
                return_value=_empty_df(["date", "tone", "query"]),
            ),
            patch("refresh_data.discord.send", return_value=1) as send,
            # The universe has no ^GSPC, so the real step writes nothing and the
            # night closes "partial" -- which, since a partial night sends its own
            # notice, puts a second message beside every digest these tests
            # count. A clean night by default; `benchmark_rows=0` for a partial.
            patch("refresh_data.refresh_benchmark_prices", return_value=benchmark_rows),
        ):
            clock.moment = datetime.combine(today, datetime.min.time())
            self.short_interest = short_interest
            yield send, factory

    @staticmethod
    def _settings(**overrides):
        from quantpulse.config import Settings

        return Settings(
            _env_file=None,
            **{
                "alert_discord_webhook_url": "https://discord.test/api/webhooks/1/tok",
                **overrides,
            },
        )

    # A "partial" night used to tell nobody: the job is green on purpose, and
    # the failure webhook fires only for a failed job.

    def _partial_run(self, engine: Engine, settings, *, benchmark: int = 0) -> tuple[Any, str]:
        """`benchmark=0` makes the benchmark step write nothing, which closes the
        night "partial"; `benchmark=1` is a clean night."""
        with (
            patch.dict(
                "os.environ",
                {
                    "GITHUB_SERVER_URL": "https://github.com",
                    "GITHUB_REPOSITORY": "o/r",
                    "GITHUB_RUN_ID": "42",
                },
            ),
        ):
            with self._driven_run(
                engine, settings=settings, today=date(2026, 7, 22), benchmark_rows=benchmark
            ) as (send, _):
                status = refresh_data.run(job_name="test_partial")
        return send, status

    def test_a_partial_night_sends_its_reasons_and_link(self, engine: Engine) -> None:
        send, status = self._partial_run(engine, self._settings())
        assert status == "partial"
        notices = [c.args[1] for c in send.call_args_list if "finished partial" in c.args[1]]
        assert len(notices) == 1, [c.args[1][:60] for c in send.call_args_list]
        assert "step(s) that wrote nothing: benchmark_prices" in notices[0]
        assert "https://github.com/o/r/actions/runs/42" in notices[0]

    def test_a_clean_night_sends_no_partial_notice(self, engine: Engine) -> None:
        send, status = self._partial_run(engine, self._settings(), benchmark=1)
        assert status == "success"
        assert not [c for c in send.call_args_list if "finished partial" in c.args[1]]

    def test_without_a_webhook_a_partial_night_logs_one_line(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO):
            send, status = self._partial_run(engine, self._settings(alert_discord_webhook_url=None))
        assert status == "partial"
        send.assert_not_called()
        assert "not sending the partial-run notice" in caplog.text

    def test_a_refusing_webhook_does_not_fail_a_finished_night(self, engine: Engine) -> None:
        from quantpulse.alerting.discord import WebhookError

        with patch("refresh_data.discord.send", side_effect=WebhookError("refused")):
            _, status = self._partial_run(engine, self._settings())
        assert status == "partial"

    def test_a_classification_cut_short_marks_the_night_partial(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        """When the deadline cuts tier-1 classification short, the closing summary
        marks the run partial (triggering the partial-run notice) rather than only logging."""
        real = refresh_data._persist_tier1_news

        def short(results, universe, today, *, deadline=None, on_short_classification=None):
            assert on_short_classification is not None, "run() must pass its degrade hook"
            on_short_classification(312, 500)
            return 0

        with (
            caplog.at_level(logging.INFO),
            patch("refresh_data._persist_tier1_news", side_effect=short) as persist,
        ):
            with self._driven_run(engine, settings=self._settings(), today=self.WEEKLY_DAY):
                status = refresh_data.run(job_name="test_short", force_weekly=True)

        assert persist.called and real is not None
        closing = next(
            r.getMessage() for r in caplog.records if "test_short finished" in r.getMessage()
        )
        assert status == "partial"
        assert "tier-1 classified 312 of 500 articles before its deadline" in closing, closing

    def test_the_harness_clock_does_not_break_the_backtest_step(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Pinning the clock must not break datetime isinstance checks in the code under test.

        `patch("refresh_data.datetime", wraps=datetime)` makes the module's
        `datetime` a MagicMock, so `_coerce_date`'s `isinstance(value, datetime)`
        raised "isinstance() arg 2 must be a type" and every run through this
        harness closed with `failed step(s): backtest` -- a reason of the
        harness's own that enters the closing-line guard and so shadowed it
        (a closing-line mutation could otherwise hide behind it).
        """
        with caplog.at_level(logging.INFO):
            with self._driven_run(engine, settings=self._settings(), today=self.WEEKLY_DAY):
                refresh_data.run(job_name="test_clock", force_weekly=True)
        # The step did run (the weekly branch), and did not fail.
        assert "backtest" in caplog.text
        assert "step backtest failed" not in caplog.text
        assert "isinstance() arg 2 must be a type" not in caplog.text

    # One missing key used to write one identical warning per ticker -- 503 a
    # weekly run -- and marked the run "partial" with no reason in its closing
    # line. The real per-ticker failures sat in the middle of them.

    WEEKLY_DAY = date(2026, 7, 20)  # a Monday

    def test_a_missing_finnhub_key_is_one_line_per_run(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        settings = self._settings(finnhub_api_key=None)
        with caplog.at_level(logging.INFO):
            with self._driven_run(
                engine,
                settings=settings,
                today=self.WEEKLY_DAY,
                # What the real client raises without the key, per ticker.
                short_interest_error=ValueError("FINNHUB_API_KEY is not set"),
            ):
                refresh_data.run(job_name="test_keys", force_weekly=True)

        mentions = [r.getMessage() for r in caplog.records if "FINNHUB_API_KEY" in r.getMessage()]
        assert len(mentions) == 1, mentions
        assert "short interest" in mentions[0].lower()
        self.short_interest.assert_not_called()
        assert not any(": short_interest:" in r.getMessage() for r in caplog.records)

    def test_a_real_per_ticker_failure_is_still_logged_and_named_at_the_close(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        settings = self._settings(finnhub_api_key="test-key")
        # This harness's universe has no ^GSPC, so the benchmark step writes
        # nothing and enters the closing guard by itself -- which would let a
        # guard that ignores ticker errors pass. It is taken away, so ticker
        # errors are the only reason left. (The harness's other reason, its
        # clock breaking the backtest, is fixed: `_pinned_clock`.)
        with (
            caplog.at_level(logging.INFO),
            patch("refresh_data.refresh_benchmark_prices", return_value=1),
        ):
            with self._driven_run(
                engine,
                settings=settings,
                today=self.WEEKLY_DAY,
                short_interest_error=RuntimeError("HTTP 503 from Finnhub"),
            ):
                status = refresh_data.run(job_name="test_keys", force_weekly=True)

        per_ticker = [
            r.getMessage() for r in caplog.records if ": short_interest: HTTP 503" in r.getMessage()
        ]
        assert len(per_ticker) == len(self._SYMBOLS)
        assert status == "partial"
        closing = next(
            r.getMessage() for r in caplog.records if "test_keys finished" in r.getMessage()
        )
        assert closing.startswith(
            f"test_keys finished partial -- {len(self._SYMBOLS)} ticker(s) with fetch errors "
            "(AAA, BBB, CCC, DDD, EEE; each logged above)"
        ), closing

    def test_the_nightly_run_sends_the_digest(self, engine: Engine) -> None:
        today = date(2026, 7, 22)
        with self._driven_run(engine, settings=self._settings(), today=today) as (send, _):
            refresh_data.run(job_name="test_alerts")

        send.assert_called_once()
        url, digest = send.call_args.args
        assert url == "https://discord.test/api/webhooks/1/tok"
        assert "2026-07-22" in digest and "2026-07-21" in digest
        assert rules.UNIVERSE_HEADING in digest

    def test_an_unconfigured_webhook_sends_nothing_and_does_not_degrade_the_run(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Every fork of this public repo runs this workflow with no secret.

        The status is not asserted directly: this mocked universe has no
        `^GSPC`, so `benchmark_prices` writes nothing and the run is "partial"
        whatever alerting does. An assertion on the status alone would pass
        without alerting being involved at all, so what is asserted is that the
        step is not among the ones named as failed.
        """
        today = date(2026, 7, 22)
        settings = self._settings(alert_discord_webhook_url=None)
        with caplog.at_level(logging.INFO):
            with self._driven_run(engine, settings=settings, today=today) as (send, _):
                status = refresh_data.run(job_name="test_alerts")

        send.assert_not_called()
        assert status != "failed"
        assert "failed step(s)" not in caplog.text
        assert "Alerting is not configured" in caplog.text

    def test_the_kill_switch_stops_the_send(self, engine: Engine) -> None:
        today = date(2026, 7, 22)
        settings = self._settings(alerts_enabled=False)
        with self._driven_run(engine, settings=settings, today=today) as (send, _):
            refresh_data.run(job_name="test_alerts")
        send.assert_not_called()

    def test_a_webhook_failure_costs_the_message_and_nothing_else(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The night's data is already committed; a Discord outage must cost the
        message alone.

        `status == "partial"` is not enough on its own -- this fixture is
        already partial for an unrelated reason -- so the log has to name
        `alerts` as the failed step, and the day's scores have to be in the
        database regardless.
        """
        today = date(2026, 7, 22)
        with caplog.at_level(logging.INFO):
            with self._driven_run(engine, settings=self._settings(), today=today) as (
                send,
                factory,
            ):
                send.side_effect = discord.WebhookError("discord.test said no")
                status = refresh_data.run(job_name="test_alerts")

        assert status == "partial"
        assert "failed step(s): alerts" in caplog.text
        with factory() as session:
            scored = session.scalars(
                select(CompositeScore.symbol).where(CompositeScore.date == today)
            ).all()
        assert set(scored) == set(self._SYMBOLS)

    def test_no_alert_when_this_run_did_not_write_todays_scores(self, engine: Engine) -> None:
        """A failed composite step leaves the two newest snapshots unchanged, so
        an unguarded alert would re-send the previous run's digest as tonight's
        news -- and `step()`'s isolation means a red run still reaches this
        point.

        **Two** prior snapshots, and they differ. An earlier version of this
        test seeded one, so a failed composite left a single snapshot and the
        "needs two snapshots" guard fired first -- the `current != today` guard
        this test is named for was never reached, and deleting it changed
        nothing that any test could see. With hold -> strong_buy already
        stored, an unguarded run has a perfectly good digest to send, and only
        the date check stops it.
        """
        today = date(2026, 7, 22)
        with self._driven_run(
            engine, settings=self._settings(), today=today, seed=("hold", "strong_buy")
        ) as (send, _):
            with patch("refresh_data.refresh_composite_scores", side_effect=RuntimeError("boom")):
                refresh_data.run(job_name="test_alerts")
        send.assert_not_called()

    def test_a_fresh_database_says_why_it_cannot_compare_yet(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        """One stored snapshot is not a comparison.

        Behaviourally this is covered by the "scores are not today's" guard
        anyway, so the branch exists for its message: on a first run "needs two
        snapshots" and "the composite step failed" want different answers from
        whoever reads the log, and collapsing them would make a cold start look
        like a fault.
        """
        with caplog.at_level(logging.INFO):
            with self._driven_run(
                engine, settings=self._settings(), today=date(2026, 7, 21), seed=()
            ) as (send, _):
                refresh_data.run(job_name="test_alerts")
        send.assert_not_called()
        assert "needs two stored scoring snapshots" in caplog.text

    def test_a_quiet_night_sends_no_message_at_all(self, engine: Engine) -> None:
        """An alert that arrives every night regardless stops being read.

        Two consecutive runs over the same price shape: the second run's
        cross-sectional ranking is identical to the first's, so no rating moves
        and there is nothing to say. Driven through `run()` because "send
        nothing" is a decision the caller has to actually honour -- replacing
        the empty digest with a placeholder string is otherwise invisible.
        """
        with self._driven_run(
            engine, settings=self._settings(), today=date(2026, 7, 21), seed=()
        ) as (send, _):
            refresh_data.run(job_name="test_alerts")
        send.assert_not_called()  # only one snapshot exists yet

        with self._driven_run(
            engine, settings=self._settings(), today=date(2026, 7, 22), seed=()
        ) as (send, factory):
            refresh_data.run(job_name="test_alerts")

        with factory() as session:
            snapshots = set(session.scalars(select(CompositeScore.date).distinct()).all())
        assert len(snapshots) == 2, "the second run must have written a snapshot to compare"
        send.assert_not_called()

    def test_a_new_formation_on_a_watched_name_reaches_the_digest(self, engine: Engine) -> None:
        """The end-to-end path for the pattern trigger: the watermark taken
        before the sweep, the rows the sweep inserted, the watchlist scope, and
        the confidence floor -- all through `run()`."""
        from quantpulse.storage.models import WatchlistEntry

        today = date(2026, 7, 22)
        settings = self._settings()
        detected = pd.DataFrame(
            [
                {
                    "symbol": "AAA",
                    "date": pd.Timestamp(today - timedelta(days=30)),
                    "pattern_type": "cup_and_handle",
                    "direction": "bullish",
                    "confidence": 88.0,
                }
            ]
        )
        with self._driven_run(engine, settings=settings, today=today) as (send, factory):
            with factory() as session:
                session.add(WatchlistEntry(symbol="AAA", added_date=today))
                session.commit()
            with patch("refresh_data.patterns.detect_chart_patterns", return_value=detected):
                refresh_data.run(job_name="test_alerts")

        _, digest = send.call_args.args
        assert rules.TRACKED_HEADING in digest
        assert "cup and handle" in digest and "88" in digest

    def test_a_re_detected_formation_is_not_reported_as_new(self, engine: Engine) -> None:
        """The watermark's whole job. The sweep re-detects the same formation
        every night; only the run that first inserted it may say so."""
        from quantpulse.storage.models import WatchlistEntry

        today = date(2026, 7, 22)
        detected = pd.DataFrame(
            [
                {
                    "symbol": "AAA",
                    "date": pd.Timestamp(today - timedelta(days=30)),
                    "pattern_type": "cup_and_handle",
                    "direction": "bullish",
                    "confidence": 88.0,
                }
            ]
        )
        with self._driven_run(engine, settings=self._settings(), today=today) as (send, factory):
            with factory() as session:
                session.add(WatchlistEntry(symbol="AAA", added_date=today))
                session.commit()
            with patch("refresh_data.patterns.detect_chart_patterns", return_value=detected):
                refresh_data.run(job_name="test_alerts")
                send.reset_mock()
                refresh_data.run(job_name="test_alerts")

        if send.call_args is not None:
            assert "cup and handle" not in send.call_args.args[1]


class TestPaperTrading:
    """The forward test, asserted through `run()`.

    Same discipline as the alert: unit tests for `execution.alpaca` and
    `execution.strategy` say nothing about whether the nightly job ever calls
    them. Every test here drives `refresh_data.run()`, and `alpaca` is patched
    at the boundary that talks to the network -- so the paper-only guard, the
    credential check and the order validation all still execute.
    """

    _SYMBOLS = TestAlerting._SYMBOLS

    @staticmethod
    def _settings(**overrides):
        from quantpulse.config import Settings

        return Settings(
            _env_file=None,
            **{
                "alpaca_api_key_id": "PKTEST",
                "alpaca_api_secret_key": "shh",
                "alerts_enabled": False,
                **overrides,
            },
        )

    @contextmanager
    def _driven(self, engine: Engine, *, settings, today: date, account=None, positions=None):
        account = account or alpaca.Account(
            status="ACTIVE", equity=100_000.0, cash=100_000.0, buying_power=200_000.0
        )
        with TestAlerting()._driven_run(engine, settings=settings, today=today) as (_, factory):
            with (
                patch("refresh_data.alpaca.get_account", return_value=account) as get_account,
                patch("refresh_data.alpaca.list_positions", return_value=dict(positions or {})),
                patch("refresh_data.alpaca.submit_order", return_value={"id": "x"}) as submit,
            ):
                yield get_account, submit, factory

    def _snapshots(self, factory) -> list:
        from quantpulse.storage.models import PaperTradingSnapshot

        with factory() as session:
            return list(session.scalars(select(PaperTradingSnapshot)).all())

    def test_a_weekly_run_rebalances_and_records_the_account(self, engine: Engine) -> None:
        today = date(2026, 7, 20)  # a Monday -- the weekly branch
        assert today.weekday() == refresh_data._WEEKLY_REFRESH_WEEKDAY
        with self._driven(engine, settings=self._settings(), today=today) as (_, submit, factory):
            refresh_data.run(job_name="test_paper")

        rows = self._snapshots(factory)
        assert len(rows) == 1
        assert rows[0].equity == 100_000.0
        assert rows[0].rebalanced is True
        assert rows[0].signal_name == "composite_rating"
        assert submit.call_count > 0, "a weekly run with scores must actually place orders"
        assert rows[0].orders_submitted == submit.call_count

    def test_a_weekday_run_snapshots_without_trading(self, engine: Engine) -> None:
        """Section 7.6's cadence rule. A daily rebalance racks up turnover no
        real investor would accept, and the equity curve does not need trades
        to have daily resolution."""
        today = date(2026, 7, 21)  # a Tuesday
        with self._driven(engine, settings=self._settings(), today=today) as (_, submit, factory):
            refresh_data.run(job_name="test_paper")

        rows = self._snapshots(factory)
        assert len(rows) == 1 and rows[0].rebalanced is False
        submit.assert_not_called()

    def test_nothing_happens_without_credentials(self, engine: Engine) -> None:
        """The default in every fork of this public repo."""
        settings = self._settings(alpaca_api_key_id=None, alpaca_api_secret_key=None)
        with self._driven(engine, settings=settings, today=date(2026, 7, 20)) as (
            get_account,
            submit,
            factory,
        ):
            status = refresh_data.run(job_name="test_paper")

        get_account.assert_not_called()
        submit.assert_not_called()
        assert self._snapshots(factory) == []
        assert status != "failed"

    def test_the_kill_switch_stops_it_with_credentials_present(self, engine: Engine) -> None:
        with self._driven(
            engine, settings=self._settings(paper_trading_enabled=False), today=date(2026, 7, 20)
        ) as (get_account, submit, factory):
            refresh_data.run(job_name="test_paper")
        get_account.assert_not_called()
        assert self._snapshots(factory) == []

    def test_a_non_active_account_records_nothing(self, engine: Engine) -> None:
        """A restricted account still answers with a number, and recording it
        would flat-line the published curve at whatever it froze on."""
        frozen = alpaca.Account(status="ACCOUNT_CLOSED", equity=99.0, cash=0.0, buying_power=0.0)
        with self._driven(
            engine, settings=self._settings(), today=date(2026, 7, 20), account=frozen
        ) as (_, submit, factory):
            refresh_data.run(job_name="test_paper")
        assert self._snapshots(factory) == []
        submit.assert_not_called()

    def test_one_rejected_order_does_not_abandon_the_rest(self, engine: Engine) -> None:
        """A half-rebalanced book is worse than a fully rebalanced one, and a
        run that mostly failed must be visible rather than looking quiet."""
        today = date(2026, 7, 20)
        with self._driven(engine, settings=self._settings(), today=today) as (_, submit, factory):
            calls = {"n": 0}

            def flaky(*args, **kwargs):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise alpaca.AlpacaError("rejected")
                return {"id": "x"}

            submit.side_effect = flaky
            refresh_data.run(job_name="test_paper")

        row = self._snapshots(factory)[0]
        assert row.orders_rejected == 1
        assert row.orders_submitted == submit.call_count - 1 > 0

    def test_an_alpaca_outage_does_not_fail_the_run(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The night's data is already committed; a broker being down costs the
        snapshot and nothing else."""
        with caplog.at_level(logging.INFO):
            with self._driven(engine, settings=self._settings(), today=date(2026, 7, 20)) as (
                get_account,
                _,
                factory,
            ):
                get_account.side_effect = alpaca.AlpacaError("paper-api unreachable")
                status = refresh_data.run(job_name="test_paper")

        assert status == "partial"
        assert "failed step(s): paper_trading" in caplog.text
        assert self._snapshots(factory) == []

    def test_re_running_the_same_day_corrects_rather_than_duplicates(self, engine: Engine) -> None:
        today = date(2026, 7, 20)
        with self._driven(engine, settings=self._settings(), today=today) as (_, __, factory):
            refresh_data.run(job_name="test_paper")
            refresh_data.run(job_name="test_paper")
        assert len(self._snapshots(factory)) == 1

    def test_the_benchmark_close_is_stored_beside_the_equity(self, engine: Engine) -> None:
        """So the comparison stays point-in-time rather than being re-joined
        against an index series that may later be re-ingested."""
        today = date(2026, 7, 20)
        with self._driven(engine, settings=self._settings(), today=today) as (_, __, factory):
            with factory() as session:
                session.add(
                    Ticker(
                        symbol=risk.MARKET_INDEX_SYMBOL,
                        name="S&P 500",
                        asset_type="index",
                        is_active=False,
                    )
                )
                session.add(
                    PriceHistory(
                        symbol=risk.MARKET_INDEX_SYMBOL,
                        date=today,
                        open=1.0,
                        high=1.0,
                        low=1.0,
                        close=5500.0,
                        adj_close=5500.0,
                        volume=1,
                    )
                )
                session.commit()
            refresh_data.run(job_name="test_paper")

        assert self._snapshots(factory)[0].benchmark_close == pytest.approx(5500.0)

    def test_the_orders_it_places_are_whole_share_buys_of_rated_names(self, engine: Engine) -> None:
        """The end-to-end shape: only names the app rates Buy/Strong Buy, whole
        positive quantities, sells before buys."""
        today = date(2026, 7, 20)
        with self._driven(
            engine, settings=self._settings(), today=today, positions={"ZZZZ": 4.0}
        ) as (_, submit, factory):
            refresh_data.run(job_name="test_paper")

        placed = [(c.args[0], c.kwargs["qty"], c.kwargs["side"]) for c in submit.call_args_list]
        assert placed, "expected orders"
        assert placed[0] == ("ZZZZ", 4, "sell"), "an unrated holding is sold, and sells go first"
        for _symbol, qty, side in placed:
            assert isinstance(qty, int) and qty > 0
            assert side in ("buy", "sell")


class TestWeeklyBranchCadence:
    """Which day carries the weekly branch, and why it is not simply "Monday".

    US market holidays cluster on Mondays by construction -- MLK, Presidents'
    Day, Memorial Day and Labor Day are each "the nth Monday of" a month -- so
    asking `today.weekday() == 0` hands the whole weekly branch (fundamentals,
    analyst consensus, 13F, forecasts, backtest, news and sentiment) a silent
    week off roughly one week in ten.

    That happened: the scheduled run for Monday 2026-09-07 logged
    `skipped_non_trading_day` because it was Labor Day, and the sector-basket
    work waiting for a weekly run since 2026-09-03 went untested for another
    week while the newest stored news article stayed three weeks old. Four of
    2026's fifty-two Mondays are closed.
    """

    def test_an_ordinary_monday_carries_it(self) -> None:
        assert refresh_data.is_weekly_run(date(2026, 9, 14)) is True

    def test_an_ordinary_tuesday_does_not(self) -> None:
        assert refresh_data.is_weekly_run(date(2026, 9, 15)) is False

    def test_the_tuesday_after_a_closed_monday_carries_it(self) -> None:
        """The whole point: the weekly work lands one day late rather than not
        at all."""
        assert not is_trading_day(date(2026, 9, 7)), "2026-09-07 is Labor Day"
        assert refresh_data.is_weekly_run(date(2026, 9, 8)) is True

    def test_a_closed_monday_is_not_itself_the_weeks_first_trading_day(self) -> None:
        assert refresh_data.is_weekly_run(date(2026, 9, 7)) is False

    def test_every_closed_monday_in_2026_hands_off_to_its_tuesday(self) -> None:
        """All four of them, not just the one that broke."""
        closed_mondays = [
            day
            for day in (date(2026, 1, 1) + timedelta(days=n) for n in range(365))
            if day.weekday() == 0 and not is_trading_day(day)
        ]
        assert len(closed_mondays) == 4, closed_mondays
        for monday in closed_mondays:
            assert refresh_data.is_weekly_run(monday) is False, monday
            assert refresh_data.is_weekly_run(monday + timedelta(days=1)) is True, monday

    def test_exactly_one_day_a_week_carries_it(self) -> None:
        """Two weekly runs in a week would double the heaviest job in the
        project; none is the outage this replaced."""
        for week in range(52):
            monday = date(2026, 1, 5) + timedelta(weeks=week)
            carriers = [
                monday + timedelta(days=n)
                for n in range(7)
                if refresh_data.is_weekly_run(monday + timedelta(days=n))
            ]
            assert len(carriers) == 1, (monday, carriers)

    def test_a_fully_closed_week_carries_it_on_no_day(self) -> None:
        """Not reachable from the NYSE calendar, but the arithmetic must not
        invent a trading day if it ever were."""
        with patch("refresh_data.is_trading_day", return_value=False):
            assert refresh_data.is_weekly_run(date(2026, 9, 14)) is False

    def test_the_run_itself_takes_the_weekly_branch_after_a_closed_monday(
        self, engine: Engine
    ) -> None:
        """Asserted through `run()`, not through the helper.

        The first version of these tests checked `is_weekly_run` alone, and
        reverting `run()`'s call site to `today.weekday() == 0` changed nothing
        any of them could see -- the same "assert the caller" mistake this
        project has now made three times.
        """
        settings = TestPaperTrading._settings(alpaca_api_key_id=None, alpaca_api_secret_key=None)
        labor_day_tuesday = date(2026, 9, 8)
        with TestAlerting()._driven_run(engine, settings=settings, today=labor_day_tuesday) as (
            _,
            __,
        ):
            with patch("refresh_data.refresh_forecasts", return_value=0) as forecasts:
                refresh_data.run(job_name="test_cadence")

        forecasts.assert_called(), "the Tuesday after Labor Day must carry the weekly branch"

    def test_the_run_skips_the_weekly_branch_on_an_ordinary_tuesday(self, engine: Engine) -> None:
        settings = TestPaperTrading._settings(alpaca_api_key_id=None, alpaca_api_secret_key=None)
        with TestAlerting()._driven_run(engine, settings=settings, today=date(2026, 9, 15)) as (
            _,
            __,
        ):
            with patch("refresh_data.refresh_forecasts", return_value=0) as forecasts:
                refresh_data.run(job_name="test_cadence")

        forecasts.assert_not_called()


class TestDividendRefresh:
    """The dividend step, asserted through `run()` as well as directly."""

    def _universe(self) -> pd.DataFrame:
        return pd.DataFrame([{"symbol": "AAA"}, {"symbol": "BBB"}])

    def _history(self, symbol: str, rows: list[tuple[str, float]]) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {"symbol": symbol, "ex_date": pd.Timestamp(day), "amount": amount}
                for day, amount in rows
            ]
        )

    def test_it_stores_each_name_s_history(self, session: Session) -> None:
        from quantpulse.storage.models import Dividend

        session.add(Ticker(symbol="AAA", name="A", asset_type="equity", is_active=True))
        session.add(Ticker(symbol="BBB", name="B", asset_type="equity", is_active=True))
        session.flush()
        with patch(
            "refresh_data.yfinance_client.fetch_dividends",
            side_effect=lambda s: self._history(s, [("2026-02-06", 0.24)]),
        ):
            written = refresh_data.refresh_dividends(session, self._universe())
        session.flush()

        assert written == 2
        stored = session.scalars(select(Dividend)).all()
        assert {row.symbol for row in stored} == {"AAA", "BBB"}
        assert stored[0].ex_date == date(2026, 2, 6)

    def test_a_second_run_over_the_same_history_stores_nothing(self, session: Session) -> None:
        """The source returns a name's whole history on every call, so this is
        what almost every week looks like."""
        session.add(Ticker(symbol="AAA", name="A", asset_type="equity", is_active=True))
        session.flush()
        universe = pd.DataFrame([{"symbol": "AAA"}])
        with patch(
            "refresh_data.yfinance_client.fetch_dividends",
            side_effect=lambda s: self._history(s, [("2026-02-06", 0.24)]),
        ):
            assert refresh_data.refresh_dividends(session, universe) == 1
            session.flush()
            assert refresh_data.refresh_dividends(session, universe) == 0

    def test_a_name_that_pays_nothing_is_not_an_error(self, session: Session) -> None:
        """Most of the index. This has to be a quiet zero, not a traceback."""
        session.add(Ticker(symbol="AAA", name="A", asset_type="equity", is_active=True))
        session.flush()
        with patch("refresh_data.yfinance_client.fetch_dividends", return_value=pd.DataFrame()):
            assert refresh_data.refresh_dividends(session, pd.DataFrame([{"symbol": "AAA"}])) == 0

    def test_one_failing_symbol_does_not_cost_the_others(self, session: Session) -> None:
        session.add(Ticker(symbol="AAA", name="A", asset_type="equity", is_active=True))
        session.add(Ticker(symbol="BBB", name="B", asset_type="equity", is_active=True))
        session.flush()

        def flaky(symbol: str) -> pd.DataFrame:
            if symbol == "AAA":
                raise RuntimeError("throttled")
            return self._history(symbol, [("2026-02-06", 0.24)])

        with patch("refresh_data.yfinance_client.fetch_dividends", side_effect=flaky):
            assert refresh_data.refresh_dividends(session, self._universe()) == 1

    def _run_on(self, engine: Engine, day: date):
        settings = TestPaperTrading._settings(alpaca_api_key_id=None, alpaca_api_secret_key=None)
        with TestAlerting()._driven_run(engine, settings=settings, today=day) as (_, __):
            with patch("refresh_data.refresh_dividends", return_value=0) as called:
                refresh_data.run(job_name="test_divs")
        return called

    def test_the_weekly_run_calls_it(self, engine: Engine) -> None:
        """Weekly, because the source returns a full history every time and the
        storage is append-only -- a daily run would re-fetch 503 complete
        histories to insert nothing."""
        self._run_on(engine, date(2026, 9, 14)).assert_called()

    def test_a_daily_run_does_not(self, engine: Engine) -> None:
        """A separate engine from the weekly test on purpose: two `run()` calls
        against one database collide, because the first writes the very scoring
        date the second seeds as its "previous" snapshot."""
        self._run_on(engine, date(2026, 9, 15)).assert_not_called()


class TestTier2NewsDeadline:
    """Why a slow Tier-2 week must not cost the whole week's Tier-2 news.

    The sector baskets took this step from 6 GDELT queries to 17, and on
    2026-09-08 -- the first weekly run that carried them -- it exceeded its
    1800s budget and was killed. It had accumulated every article into one list
    and persisted after the loop, so the `StepTimeout` discarded all of it:
    thirty minutes of fetching and FinBERT scoring, zero rows stored, and
    `industry_macro` coverage fell from 19/503 to **0/503** because the
    composite reads the latest stored Tier-2 sentiment and there was none.

    The step's own docstring had budgeted for model inference and not for the
    network: 17 serial fetches against a rate-limited free API is what actually
    spends the half hour.

    So it now stops cleanly on a deadline, keeping what it has, exactly as
    `tier1_news` already did.
    """

    def _baskets(self, count: int):
        from quantpulse.news_intelligence.thematic_mapping import ThematicBasket

        return [
            ThematicBasket(name=f"theme_{i}", members=frozenset({"AAA"}), keywords=(f"kw{i}",))
            for i in range(count)
        ]

    def _articles(self, n: int = 2) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "title": f"headline {i}",
                    "url": f"https://example.test/{i}",
                    "published_at": pd.Timestamp("2026-09-08"),
                }
                for i in range(n)
            ]
        )

    @contextmanager
    def _stubbed(self, baskets):
        """GDELT and both models replaced; only the loop's control flow is real.

        Yields the `fetch_articles` mock, because how many baskets the sweep
        actually reached is the thing under test -- asserting only that rows
        were written passes whether or not the deadline is honoured, which is
        how the first version of these tests let two mutations through.
        """
        scores = pd.DataFrame([{"polarity": 0.1}] * 50)
        with (
            patch("refresh_data.thematic_mapping.THEMATIC_BASKETS", tuple(baskets)),
            patch("refresh_data.thematic_mapping.sector_baskets", return_value=()),
            patch(
                "refresh_data.gdelt_client.fetch_articles", return_value=self._articles()
            ) as fetch,
            patch("refresh_data.event_classifier.classify_articles", return_value=None),
            patch("refresh_data.sentiment.score_articles", return_value=scores),
        ):
            yield fetch

    def _sweep(self, engine: Engine, baskets, *, deadline=None, clock=None):
        factory = sessionmaker(bind=engine)
        with self._stubbed(baskets) as fetch:
            ticker = patch("refresh_data.time.monotonic", side_effect=clock) if clock else None
            if ticker:
                ticker.start()
            try:
                with factory() as session:
                    # `merge`, not `add`: a test may have seeded this ticker
                    # already in order to set up the basket ordering.
                    session.merge(
                        Ticker(symbol="AAA", name="A", asset_type="equity", is_active=True)
                    )
                    session.flush()
                    written = refresh_data.refresh_tier2_news(
                        session, date(2026, 9, 8), deadline=deadline
                    )
                    session.commit()
            finally:
                if ticker:
                    ticker.stop()
        return written, fetch

    def test_an_expired_deadline_stops_the_sweep_and_keeps_what_it_fetched(
        self, engine: Engine
    ) -> None:
        """The regression, directly: some baskets and some rows, rather than
        thirty minutes of work discarded.

        Both halves are asserted. Checking only that rows were written passes
        even when the deadline is ignored entirely -- a sweep that runs to
        completion also writes rows -- so the fetch count is what proves it
        stopped. The first version of this test asserted only the rows and let
        two mutations through.
        """
        from quantpulse.storage.models import NewsEvent

        # Time jumps past the deadline once the first basket is done.
        elapsed = iter([0.0, 0.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0])
        written, fetch = self._sweep(
            engine, self._baskets(6), deadline=50.0, clock=lambda: next(elapsed, 100.0)
        )

        assert written > 0, "a deadline that expires mid-sweep must keep what it fetched"
        assert fetch.call_count < 6, (
            f"the sweep reached {fetch.call_count} of 6 baskets; the deadline did not stop it"
        )
        factory = sessionmaker(bind=engine)
        with factory() as session:
            stored = session.scalars(select(NewsEvent).where(NewsEvent.tier == 2)).all()
        assert len(stored) == written

    def test_no_deadline_processes_every_basket(self, engine: Engine) -> None:
        written, fetch = self._sweep(engine, self._baskets(4))
        assert written > 0
        assert fetch.call_count == 4, "every basket must be fetched when there is time"

    def test_baskets_are_ordered_least_recently_covered_first(self, engine: Engine) -> None:
        """Ordering only matters because the sweep can now stop early.

        With a fixed order a short week would fetch the same leading baskets
        every time and the tail would never be covered at all -- which is the
        outage the deadline fixes, wearing a different shape.
        """
        from quantpulse.storage.models import NewsEvent

        factory = sessionmaker(bind=engine)
        baskets = self._baskets(3)
        with factory() as session:
            session.add(Ticker(symbol="AAA", name="A", asset_type="equity", is_active=True))
            # theme_0 is freshest, theme_1 older, theme_2 never seen at all.
            for theme, when in (
                ("theme_0", datetime(2026, 9, 11)),
                ("theme_1", datetime(2026, 8, 1)),
            ):
                session.add(
                    NewsEvent(
                        article_id=f"id-{theme}",
                        tier=2,
                        title="t",
                        published_at=when,
                        matched_theme=theme,
                        source="gdelt",
                        source_url=f"https://example.test/{theme}",
                    )
                )
            session.commit()

        _, fetch = self._sweep(engine, baskets)
        queried = [call.args[0] for call in fetch.call_args_list]
        # The query string carries the basket's own keyword, so the order of
        # calls is the order of baskets.
        assert queried[0].count("kw2"), f"never-seen basket must go first: {queried}"
        assert queried[1].count("kw1"), f"then the stalest: {queried}"
        assert queried[2].count("kw0"), f"freshest last: {queried}"

    def test_the_run_gives_the_step_a_deadline(self, engine: Engine) -> None:
        """Asserted at the caller. A deadline the step supports and `run()` never
        passes is the same outage with more code."""
        settings = TestPaperTrading._settings(alpaca_api_key_id=None, alpaca_api_secret_key=None)
        with TestAlerting()._driven_run(engine, settings=settings, today=date(2026, 9, 14)) as (
            _,
            __,
        ):
            with patch("refresh_data.refresh_tier2_news", return_value=0) as tier2:
                refresh_data.run(job_name="test_tier2")

        tier2.assert_called()
        assert tier2.call_args.kwargs.get("deadline") is not None, tier2.call_args


class TestTheCatalogueWaitsForTheUniverse:
    """Ensure the catalogue update does not fail with "database is locked" when it
    mattered most -- on the nights new tickers appear.

    `sync_universe` flushes through the run's shared session, and SQLAlchemy only
    emits SQL for values that changed. On an ordinary night nothing changes and no
    write lock is taken. On a night the index changes -- the empty-database night,
    and 2026-09-21, the Monday S&P's quarterly rebalance took effect -- the flush
    writes, SQLite holds that lock until the shared session commits, and the
    catalogue, running *inside* that block in a session of its own, waited out the
    busy timeout and failed.

    The lock was also covering an ordering bug. The catalogue's own session cannot
    see the shared session's uncommitted new constituents, so without the lock it
    would insert them as catalogue rows and the shared commit would then collide
    on the primary key, rolling back the universe sync with it.
    """

    @staticmethod
    def _constituents(*symbols: str) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "symbol": symbol,
                    "name": f"{symbol} Inc",
                    "sector": "Industrials",
                    "industry": "Machinery",
                    "exchange": "NYSE",
                    "asset_type": "equity",
                    "is_active": True,
                }
                for symbol in symbols
            ]
        )

    def test_no_step_opens_its_own_session_inside_an_open_shared_one(self) -> None:
        """SQLite has one writer. An own-session write nested inside a shared
        session that has written is a deadlock waiting for a night when both
        write, so the shape itself is refused -- not only the one instance of it
        that failed in production."""
        import ast
        import inspect
        import textwrap

        tree = ast.parse(textwrap.dedent(inspect.getsource(refresh_data.run)))
        nested: list[int] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.With):
                continue
            opens_shared = any(
                isinstance(item.context_expr, ast.Call)
                and getattr(item.context_expr.func, "id", None) == "get_session"
                for item in node.items
            )
            if not opens_shared:
                continue
            for inner in ast.walk(node):
                if isinstance(inner, ast.Call) and getattr(inner.func, "id", None) == "_in_session":
                    nested.append(inner.lineno)
        assert nested == [], (
            f"`_in_session` is called inside an open `get_session()` block at run() "
            f"lines {nested}; it will deadlock on any night both sessions write"
        )

    def test_a_rebalance_night_catalogues_without_locking_or_demoting(self, tmp_path: Path) -> None:
        """The 2026-09-21 shape, end to end through `run()`.

        A real SQLite *file* -- in-memory SQLite has no cross-connection locking --
        with a short busy timeout, so a regression fails in a fraction of a
        second rather than after the default five.
        """
        engine = create_engine(
            f"sqlite:///{tmp_path / 'rebalance.db'}", connect_args={"timeout": 0.3}
        )
        Base.metadata.create_all(engine)
        _stamp_migration_head(engine)
        fake_get_session, factory = _fake_session_factory(engine)
        with factory() as session:  # last week's index: AAA and BBB
            for symbol in ("AAA", "BBB"):
                session.add(
                    Ticker(symbol=symbol, name=f"{symbol} Inc", asset_type="equity", is_active=True)
                )
            session.commit()

        listings = pd.DataFrame(
            [
                # NEWCO joins the index tonight *and* is in the listing directory:
                # the collision the ordering exists to prevent.
                {
                    "symbol": "NEWCO",
                    "name": "NewCo Inc",
                    "exchange": "NYSE",
                    "asset_type": "equity",
                },
                {
                    "symbol": "SOMEETF",
                    "name": "Some ETF",
                    "exchange": "Cboe BZX",
                    "asset_type": "etf",
                },
            ]
        )
        messages: list[str] = []

        class _Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                messages.append(record.getMessage())

        handler = _Capture()
        logging.getLogger("refresh_data").addHandler(handler)
        try:
            with (
                patch("refresh_data.get_session", fake_get_session),
                # A Tuesday, pinned: `run()` takes the weekly branch on a Monday,
                # and a test that reads the real weekday is not a test.
                patch("refresh_data.datetime", _pinned_clock()) as clock,
                patch("refresh_data.is_trading_day", return_value=True),
                patch(
                    "refresh_data.wikipedia_client.fetch_sp500_constituents",
                    return_value=self._constituents("AAA", "NEWCO"),
                ),
                patch("refresh_data.listing_client.fetch_us_listings", return_value=listings),
                patch(
                    "refresh_data.fetch_ticker_data",
                    side_effect=lambda symbol, *a, **k: refresh_data.TickerFetchResult(
                        symbol=symbol, price_df=_price_df(symbol, rows=1)
                    ),
                ),
                patch("refresh_data.refresh_benchmark_prices", return_value=1),
                patch("refresh_data.refresh_institutional_ownership", return_value=0),
                patch(
                    "refresh_data.yfinance_client.fetch_price_history",
                    side_effect=lambda symbol, period="5y": _price_df(symbol, rows=3),
                ),
                patch(
                    "refresh_data.gdelt_client.fetch_tone_timeline",
                    return_value=_empty_df(["date", "tone", "query"]),
                ),
            ):
                clock.moment = datetime(2026, 7, 21, 22, 0)  # a Tuesday
                refresh_data.run(job_name="test_rebalance")
        finally:
            logging.getLogger("refresh_data").removeHandler(handler)

        assert not any("step catalogue failed" in m for m in messages), [
            m for m in messages if "catalogue" in m.lower()
        ]
        with factory() as session:
            rows = {
                symbol: (coverage, is_active)
                for symbol, coverage, is_active in session.execute(
                    select(Ticker.symbol, Ticker.coverage, Ticker.is_active)
                )
            }
        assert rows["SOMEETF"] == (Ticker.CATALOGUE, False)
        # "A ranked symbol is never demoted" -- on the one night it could be.
        assert rows["NEWCO"] == ("ranked", True)
        assert rows["BBB"][1] is False


class TestMacroSeriesAndTheFredKey:
    """Missing FRED_API_KEY should log once per run rather than six times.

    And a second fault in the same `except`: any `ValueError` was reported as the
    key being unset, so a malformed response with the key present would have been
    logged as a configuration problem rather than as the failure it was.
    """

    @staticmethod
    def _fetchers(calls: list[str], error: Exception | None = None) -> tuple:
        def fetch_cpi(*, start_date: date, end_date: date) -> pd.DataFrame:
            calls.append("fetch_cpi")
            if error is not None:
                raise error
            return pd.DataFrame(columns=["date", "indicator_name", "value"])

        def fetch_gdp(*, start_date: date, end_date: date) -> pd.DataFrame:
            calls.append("fetch_gdp")
            return pd.DataFrame(columns=["date", "indicator_name", "value"])

        return (fetch_cpi, fetch_gdp)

    @staticmethod
    def _run(engine: Engine, fetchers: tuple, **settings: Any) -> int:
        from quantpulse.config import Settings

        with (
            patch.object(refresh_data, "_MACRO_SERIES_FETCHERS", fetchers),
            patch("refresh_data.get_settings", return_value=Settings(_env_file=None, **settings)),
            sessionmaker(bind=engine)() as session,
        ):
            return refresh_data.refresh_macro_indicators(session)

    def test_no_key_is_one_line_and_no_request(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        calls: list[str] = []
        with caplog.at_level(logging.INFO, logger="refresh_data"):
            rows = self._run(engine, self._fetchers(calls), fred_api_key=None)

        assert rows == 0
        assert calls == []
        lines = [r.getMessage() for r in caplog.records if "FRED_API_KEY" in r.getMessage()]
        assert len(lines) == 1, lines
        assert "fetch_cpi" in lines[0] and "fetch_gdp" in lines[0]

    def test_a_real_value_error_is_reported_as_a_failure_not_a_missing_key(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        calls: list[str] = []
        error = ValueError("could not convert string to float: '.'")
        with caplog.at_level(logging.INFO, logger="refresh_data"):
            self._run(engine, self._fetchers(calls, error), fred_api_key="test-key")

        assert calls == ["fetch_cpi", "fetch_gdp"]
        assert "not set" not in caplog.text
        assert "Failed to fetch macro series fetch_cpi" in caplog.text


class TestMacroToneRetriesThenCarriesForward:
    """Retry macro-tone fetches and carry forward recent readings on HTTP 429.

    GDELT answered the nightly's single macro-tone request with HTTP 429 on
    roughly four nights in ten (tone present on 22 of 36 regime days since
    August) -- shared runner IPs, which the HTTP layer's ~7 s of retries cannot
    wait out. So: two more attempts with real waits, then the newest stored
    reading if it is at most three trading sessions old, dated by the day it was
    *read* so a carried value cannot be carried again past that.
    """

    TODAY = date(2026, 10, 1)  # a Thursday; 9/28-9/30 are sessions

    @staticmethod
    def _refused() -> Exception:
        import requests

        return requests.exceptions.HTTPError("429 Client Error: Too Many Requests")

    @staticmethod
    def _tone(value: float, day: date = date(2026, 10, 1)) -> pd.DataFrame:
        return pd.DataFrame([{"date": day, "tone": value, "query": "q"}])

    def _run(self, session: Session, outcomes: list) -> tuple[Any, list[float]]:
        from quantpulse.storage.models import MarketRegime

        waits: list[float] = []
        with (
            patch("refresh_data.gdelt_client.fetch_tone_timeline", side_effect=outcomes),
            patch("refresh_data.time.sleep", side_effect=waits.append),
        ):
            refresh_data.refresh_market_regime(session, self.TODAY)
        session.flush()
        row = session.scalars(select(MarketRegime).where(MarketRegime.date == self.TODAY)).one()
        return row, waits

    @staticmethod
    def _stored(session: Session, day: date, tone: float | None, as_of: date | None = None) -> None:
        from quantpulse.storage.models import MarketRegime

        session.add(MarketRegime(date=day, macro_news_tone=tone, macro_tone_as_of=as_of))
        session.flush()

    def test_a_refusal_then_an_answer_is_tonights_reading(self, session: Session) -> None:
        row, waits = self._run(session, [self._refused(), self._refused(), self._tone(1.5)])
        assert row.macro_news_tone == 1.5
        assert row.macro_tone_as_of == self.TODAY
        assert waits == list(refresh_data._MACRO_TONE_RETRY_WAITS)

    def test_a_stalled_timeline_is_dated_by_its_last_point(self, session: Session) -> None:
        """The stored tone for 2026-10-02 and 2026-10-05 was the same value,
        -0.8164 -- GDELT's timeline had not moved, and the run stamped a 2 Oct
        reading as read on 5 Oct. The reading is dated by the timeline's last
        point, so the sentence says so and the three-session limit applies."""
        row, _ = self._run(session, [self._tone(-0.8164, date(2026, 9, 29))])
        assert row.macro_news_tone == -0.8164
        assert row.macro_tone_as_of == date(2026, 9, 29)

    def test_a_timeline_stalled_past_three_sessions_is_not_used(self, session: Session) -> None:
        row, _ = self._run(session, [self._tone(-0.8164, date(2026, 9, 25))])
        assert row.macro_news_tone is None
        assert row.macro_tone_as_of is None

    def test_refused_three_times_carries_a_recent_reading_with_its_date(
        self, session: Session
    ) -> None:
        self._stored(session, date(2026, 9, 29), -0.51)
        row, _ = self._run(session, [self._refused()] * 3)
        assert row.macro_news_tone == -0.51
        assert row.macro_tone_as_of == date(2026, 9, 29)

    def test_a_reading_exactly_three_sessions_old_is_carried(self, session: Session) -> None:
        self._stored(session, date(2026, 9, 28), -0.4)  # Mon: 9/29, 9/30, 10/1 since
        row, _ = self._run(session, [self._refused()] * 3)
        assert row.macro_news_tone == -0.4
        assert row.macro_tone_as_of == date(2026, 9, 28)

    def test_a_reading_more_than_three_sessions_old_is_not_carried(self, session: Session) -> None:
        self._stored(session, date(2026, 9, 25), -0.51)  # Fri: 9/28, 9/29, 9/30, 10/1 since
        row, _ = self._run(session, [self._refused()] * 3)
        assert row.macro_news_tone is None
        assert row.macro_tone_as_of is None

    def test_a_carried_reading_is_not_carried_again_past_its_own_date(
        self, session: Session
    ) -> None:
        # Yesterday's row holds a tone carried from 9/25; today that is four
        # sessions old, so it must not be passed on just because yesterday's row
        # has it.
        self._stored(session, date(2026, 9, 25), -0.51)
        self._stored(session, date(2026, 9, 30), -0.51, as_of=date(2026, 9, 25))
        row, _ = self._run(session, [self._refused()] * 3)
        assert row.macro_news_tone is None
