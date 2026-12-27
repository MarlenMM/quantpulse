import math
import zipfile
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd
import pytest

from quantpulse.ingestion import edgar_13f_client


def _fake_settings(tmp_path: Path) -> Mock:
    settings = Mock()
    settings.ingestion_cache_dir = str(tmp_path)
    return settings


def _write_synthetic_zip(path: Path, *, infotable_tsv: str, submission_tsv: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("INFOTABLE.tsv", infotable_tsv)
        archive.writestr("SUBMISSION.tsv", submission_tsv)


_INFOTABLE_HEADER = (
    "ACCESSION_NUMBER\tINFOTABLE_SK\tNAMEOFISSUER\tTITLEOFCLASS\tCUSIP\tFIGI\tVALUE\t"
    "SSHPRNAMT\tSSHPRNAMTTYPE\tPUTCALL\tINVESTMENTDISCRETION\tOTHERMANAGER\t"
    "VOTING_AUTH_SOLE\tVOTING_AUTH_SHARED\tVOTING_AUTH_NONE"
)
_SUBMISSION_HEADER = "ACCESSION_NUMBER\tFILING_DATE\tSUBMISSIONTYPE\tCIK\tPERIODOFREPORT"


def _infotable_row(
    accession: str, sk: int, issuer: str, value: int, shares: int, *, cusip: str = "000000000"
) -> str:
    return "\t".join(
        [
            accession,
            str(sk),
            issuer,
            "COM",
            cusip,
            "",
            str(value),
            str(shares),
            "SH",
            "",
            "SOLE",
            "",
            str(shares),
            "0",
            "0",
        ]
    )


def _submission_row(
    accession: str, filing_date: str, submission_type: str, cik: str, period: str
) -> str:
    return "\t".join([accession, filing_date, submission_type, cik, period])


# --- quarter_window_for / _prior_quarter_window --------------------------------
# Expected values verified directly against SEC's real, currently published
# bulk-file URL list (module docstring) -- not derived from the code itself.


@pytest.mark.parametrize(
    ("as_of", "expected_start", "expected_end"),
    [
        (date(2026, 7, 22), date(2026, 6, 1), date(2026, 8, 31)),
        (date(2026, 2, 15), date(2025, 12, 1), date(2026, 2, 28)),
        (date(2026, 4, 1), date(2026, 3, 1), date(2026, 5, 31)),
        (date(2025, 10, 10), date(2025, 9, 1), date(2025, 11, 30)),
        (date(2025, 7, 1), date(2025, 6, 1), date(2025, 8, 31)),
        (date(2024, 12, 31), date(2024, 12, 1), date(2025, 2, 28)),
    ],
)
def test_quarter_window_for_matches_real_sec_windows(
    as_of: date, expected_start: date, expected_end: date
) -> None:
    assert edgar_13f_client.quarter_window_for(as_of) == (expected_start, expected_end)


def test_prior_quarter_window_chains_correctly() -> None:
    window = edgar_13f_client.quarter_window_for(date(2026, 4, 1))
    prior = edgar_13f_client._prior_quarter_window(window)
    assert prior == edgar_13f_client.quarter_window_for(date(2026, 1, 1))
    assert prior == (date(2025, 12, 1), date(2026, 2, 28))


@pytest.mark.parametrize(
    ("window", "expected"),
    [
        (
            (date(2026, 3, 1), date(2026, 5, 31)),
            "https://www.sec.gov/files/structureddata/data/form-13f-data-sets/"
            "01mar2026-31may2026_form13f.zip",
        ),
        (
            (date(2026, 6, 1), date(2026, 8, 31)),
            "https://www.sec.gov/files/datastandardsinnovation/data/form-13f-data-sets/"
            "01jun2026-31aug2026_form13f.zip",
        ),
        (
            (date(2026, 9, 1), date(2026, 11, 30)),
            "https://www.sec.gov/files/datastandardsinnovation/data/form-13f-data-sets/"
            "01sep2026-30nov2026_form13f.zip",
        ),
    ],
)
def test_bulk_zip_url_matches_real_observed_pattern(
    window: tuple[date, date], expected: str
) -> None:
    """Addresses that answered 200 on 2026-12-27, one per folder SEC has used."""
    assert edgar_13f_client._bulk_zip_url(window) == expected


# --- _normalize_issuer_name -----------------------------------------------------


@pytest.mark.parametrize(
    ("raw_name", "expected"),
    [
        ("EBAY INC.", "EBAY"),
        ("APPLE INC", "APPLE"),
        ("MICROSOFT CORP", "MICROSOFT"),
        ("BERKSHIRE HATHAWAY INC", "BERKSHIRE HATHAWAY"),
        ("3M CO", "3M"),
    ],
)
def test_normalize_issuer_name(raw_name: str, expected: str) -> None:
    assert edgar_13f_client._normalize_issuer_name(raw_name) == expected


def test_normalize_issuer_name_survives_a_blank_issuer() -> None:
    """The real bulk file has them, and one used to kill the whole quarter.

    A filer may leave `NAMEOFISSUER` empty; pandas reads that column as a float
    NaN, and `_normalize_issuer_name` raised `AttributeError: 'float' object has
    no attribute 'strip'` on the first chunk of the first real file ever parsed
    -- losing all 489 matchable names over a handful of unusable rows. An
    unnamed holding cannot be matched to a ticker by name, so an empty key is
    the honest result and the row drops out with every other non-match.
    """
    for blank in (float("nan"), None, 123.0):
        assert edgar_13f_client._normalize_issuer_name(blank) == ""


def test_holdings_skip_blank_issuer_rows_without_losing_the_file(tmp_path: Path) -> None:
    """One NaN issuer must cost that row, not the other 99.99% of the quarter."""
    window = edgar_13f_client.quarter_window_for(date(2026, 4, 1))
    infotable = "\n".join(
        [
            _INFOTABLE_HEADER,
            _infotable_row("0001", 1, "APPLE INC", 5_000, 100),
            # A blank issuer, exactly as the real file carries it.
            _infotable_row("0002", 2, "", 9_999, 999),
            _infotable_row("0003", 3, "EBAY INC.", 3_000, 60),
        ]
    )
    submissions = "\n".join(
        [
            _SUBMISSION_HEADER,
            _submission_row("0001", "15-May-2026", "13F-HR", "111", "31-Mar-2026"),
            _submission_row("0002", "15-May-2026", "13F-HR", "222", "31-Mar-2026"),
            _submission_row("0003", "15-May-2026", "13F-HR", "333", "31-Mar-2026"),
        ]
    )
    with patch.object(edgar_13f_client, "get_settings", return_value=_fake_settings(tmp_path)):
        _write_synthetic_zip(
            edgar_13f_client._local_zip_path(window),
            infotable_tsv=infotable,
            submission_tsv=submissions,
        )
        universe = pd.DataFrame(
            [{"symbol": "AAPL", "name": "Apple Inc."}, {"symbol": "EBAY", "name": "eBay Inc."}]
        )
        holdings = edgar_13f_client.fetch_quarterly_institutional_holdings(window, universe)
    assert sorted(holdings["symbol"]) == ["AAPL", "EBAY"]
    assert holdings["total_shares_held"].sum() == 160  # the 999 blank-issuer shares are not in it


def test_normalize_issuer_name_matches_ticker_universe_style_names() -> None:
    # Both sides of the join must normalize to the same key.
    assert edgar_13f_client._normalize_issuer_name(
        "Apple Inc."
    ) == edgar_13f_client._normalize_issuer_name("APPLE INC")


# --- ensure_bulk_zip_downloaded --------------------------------------------------


def test_ensure_bulk_zip_downloaded_fetches_and_caches(tmp_path: Path) -> None:
    window = (date(2026, 3, 1), date(2026, 5, 31))
    with (
        patch(
            "quantpulse.ingestion.edgar_13f_client.get_settings",
            return_value=_fake_settings(tmp_path),
        ),
        patch(
            "quantpulse.ingestion.edgar_13f_client.get_bytes", return_value=b"PK\x03\x04fakezip"
        ) as mock_get_bytes,
    ):
        path = edgar_13f_client.ensure_bulk_zip_downloaded(window)

    assert path.exists()
    assert path.read_bytes() == b"PK\x03\x04fakezip"
    mock_get_bytes.assert_called_once()
    _, kwargs = mock_get_bytes.call_args
    assert kwargs["timeout"] == edgar_13f_client._DOWNLOAD_TIMEOUT_SECONDS


def test_ensure_bulk_zip_downloaded_reuses_existing_file(tmp_path: Path) -> None:
    window = (date(2026, 3, 1), date(2026, 5, 31))
    with patch(
        "quantpulse.ingestion.edgar_13f_client.get_settings", return_value=_fake_settings(tmp_path)
    ):
        path = edgar_13f_client._local_zip_path(window)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"already-here")

        with patch("quantpulse.ingestion.edgar_13f_client.get_bytes") as mock_get_bytes:
            result = edgar_13f_client.ensure_bulk_zip_downloaded(window)

    assert result == path
    mock_get_bytes.assert_not_called()


# --- fetch_quarterly_institutional_holdings -------------------------------------


@pytest.fixture
def universe() -> pd.DataFrame:
    return pd.DataFrame(
        {"symbol": ["AAPL", "MSFT"], "name": ["Apple Inc.", "Microsoft Corporation"]}
    )


def test_fetch_quarterly_institutional_holdings_aggregates_and_filters_stale_period(
    tmp_path: Path, universe: pd.DataFrame
) -> None:
    infotable = "\n".join(
        [
            _INFOTABLE_HEADER,
            # Two filers holding AAPL this quarter, one holding MSFT.
            _infotable_row("0001-26-000001", 1, "APPLE INC", 1000000, 5000, cusip="037833100"),
            _infotable_row("0001-26-000001", 2, "MICROSOFT CORP", 2000000, 3000, cusip="594918104"),
            _infotable_row("0002-26-000001", 1, "APPLE INC", 500000, 2500, cusip="037833100"),
            _infotable_row("0002-26-000001", 2, "RANDOM UNRELATED CO", 100, 10, cusip="999999999"),
            # A late amendment referencing an OLDER period -- must be excluded.
            _infotable_row("0003-26-000001", 1, "APPLE INC", 250000, 9999, cusip="037833100"),
        ]
    )
    submission = "\n".join(
        [
            _SUBMISSION_HEADER,
            _submission_row("0001-26-000001", "15-APR-2026", "13F-HR", "0001111111", "31-MAR-2026"),
            _submission_row("0002-26-000001", "20-APR-2026", "13F-HR", "0002222222", "31-MAR-2026"),
            _submission_row(
                "0003-26-000001", "25-APR-2026", "13F-NT/A", "0003333333", "31-DEC-2025"
            ),
        ]
    )
    zip_path = tmp_path / "synthetic.zip"
    _write_synthetic_zip(zip_path, infotable_tsv=infotable, submission_tsv=submission)

    window = edgar_13f_client.quarter_window_for(date(2026, 4, 1))
    with patch.object(edgar_13f_client, "ensure_bulk_zip_downloaded", return_value=zip_path):
        result = edgar_13f_client.fetch_quarterly_institutional_holdings(window, universe)

    assert list(result.columns) == edgar_13f_client._HOLDINGS_COLUMNS
    aapl = result[result["symbol"] == "AAPL"].iloc[0]
    msft = result[result["symbol"] == "MSFT"].iloc[0]

    # The stale Dec-2025 row (9999 shares) must NOT be included in AAPL's total.
    assert aapl["total_shares_held"] == 7500
    assert aapl["total_value"] == 1500000
    assert aapl["num_filers"] == 2
    assert str(aapl["quarter_end_date"]) == "2026-03-31"

    assert msft["total_shares_held"] == 3000
    assert msft["total_value"] == 2000000
    assert msft["num_filers"] == 1

    # The unrelated issuer must not leak into results at all.
    assert "RANDOM UNRELATED CO" not in result.to_string()


def test_fetch_quarterly_institutional_holdings_empty_universe_skips_download(
    tmp_path: Path,
) -> None:
    empty_universe = pd.DataFrame({"symbol": [], "name": []})
    window = edgar_13f_client.quarter_window_for(date(2026, 4, 1))
    with patch.object(edgar_13f_client, "ensure_bulk_zip_downloaded") as mock_ensure:
        result = edgar_13f_client.fetch_quarterly_institutional_holdings(window, empty_universe)
    assert result.empty
    assert list(result.columns) == edgar_13f_client._HOLDINGS_COLUMNS
    # The whole point of the fix: an unmatchable universe must not trigger
    # the ~100MB bulk download at all.
    mock_ensure.assert_not_called()


def test_fetch_quarterly_institutional_holdings_no_matches_returns_empty_shape(
    tmp_path: Path, universe: pd.DataFrame
) -> None:
    infotable = "\n".join(
        [_INFOTABLE_HEADER, _infotable_row("0001-26-000001", 1, "SOME OTHER COMPANY", 100, 10)]
    )
    submission = "\n".join(
        [
            _SUBMISSION_HEADER,
            _submission_row("0001-26-000001", "15-APR-2026", "13F-HR", "0001111111", "31-MAR-2026"),
        ]
    )
    zip_path = tmp_path / "synthetic.zip"
    _write_synthetic_zip(zip_path, infotable_tsv=infotable, submission_tsv=submission)

    window = edgar_13f_client.quarter_window_for(date(2026, 4, 1))
    with patch.object(edgar_13f_client, "ensure_bulk_zip_downloaded", return_value=zip_path):
        result = edgar_13f_client.fetch_quarterly_institutional_holdings(window, universe)
    assert result.empty
    assert list(result.columns) == edgar_13f_client._HOLDINGS_COLUMNS


# --- fetch_institutional_ownership_trend ----------------------------------------


def test_fetch_institutional_ownership_trend_computes_change_and_honest_nan(
    tmp_path: Path, universe: pd.DataFrame
) -> None:
    window = edgar_13f_client.quarter_window_for(date(2026, 4, 1))
    prior_window = edgar_13f_client._prior_quarter_window(window)

    current_infotable = "\n".join(
        [
            _INFOTABLE_HEADER,
            _infotable_row("0001-26-000001", 1, "APPLE INC", 1000000, 5000, cusip="037833100"),
            _infotable_row("0002-26-000001", 1, "APPLE INC", 500000, 2500, cusip="037833100"),
            _infotable_row("0003-26-000001", 1, "MICROSOFT CORP", 2000000, 3000, cusip="594918104"),
        ]
    )
    current_submission = "\n".join(
        [
            _SUBMISSION_HEADER,
            _submission_row("0001-26-000001", "15-APR-2026", "13F-HR", "0001111111", "31-MAR-2026"),
            _submission_row("0002-26-000001", "20-APR-2026", "13F-HR", "0002222222", "31-MAR-2026"),
            _submission_row("0003-26-000001", "20-APR-2026", "13F-HR", "0002222222", "31-MAR-2026"),
        ]
    )
    current_zip = tmp_path / "current.zip"
    _write_synthetic_zip(
        current_zip, infotable_tsv=current_infotable, submission_tsv=current_submission
    )

    # Prior quarter: AAPL held (smaller position), MSFT not held by anyone.
    prior_infotable = "\n".join(
        [
            _INFOTABLE_HEADER,
            _infotable_row("0010-26-000001", 1, "APPLE INC", 900000, 4000, cusip="037833100"),
            _infotable_row("0011-26-000001", 1, "APPLE INC", 400000, 2000, cusip="037833100"),
        ]
    )
    prior_submission = "\n".join(
        [
            _SUBMISSION_HEADER,
            _submission_row("0010-26-000001", "15-JAN-2026", "13F-HR", "0001111111", "31-DEC-2025"),
            _submission_row("0011-26-000001", "20-JAN-2026", "13F-HR", "0002222222", "31-DEC-2025"),
        ]
    )
    prior_zip = tmp_path / "prior.zip"
    _write_synthetic_zip(prior_zip, infotable_tsv=prior_infotable, submission_tsv=prior_submission)

    paths_by_window = {window: current_zip, prior_window: prior_zip}

    def _fake_ensure(w: tuple[date, date]) -> Path:
        return paths_by_window[w]

    with patch.object(edgar_13f_client, "ensure_bulk_zip_downloaded", side_effect=_fake_ensure):
        result = edgar_13f_client.fetch_institutional_ownership_trend(window, universe)

    assert list(result.columns) == edgar_13f_client._TREND_COLUMNS
    aapl = result[result["symbol"] == "AAPL"].iloc[0]
    msft = result[result["symbol"] == "MSFT"].iloc[0]

    # AAPL: current 7500 shares, prior 4000+2000=6000 -> +1500
    assert aapl["change_from_prior_quarter"] == 1500

    # MSFT: no prior match at all -> honest NaN, never a filled 0.
    assert math.isnan(msft["change_from_prior_quarter"])


def test_fetch_institutional_ownership_trend_empty_current_returns_empty_shape(
    tmp_path: Path, universe: pd.DataFrame
) -> None:
    window = edgar_13f_client.quarter_window_for(date(2026, 4, 1))
    empty_infotable = _INFOTABLE_HEADER
    empty_submission = _SUBMISSION_HEADER
    empty_zip = tmp_path / "empty.zip"
    _write_synthetic_zip(empty_zip, infotable_tsv=empty_infotable, submission_tsv=empty_submission)

    with patch.object(edgar_13f_client, "ensure_bulk_zip_downloaded", return_value=empty_zip):
        result = edgar_13f_client.fetch_institutional_ownership_trend(window, universe)

    assert result.empty
    assert list(result.columns) == edgar_13f_client._TREND_COLUMNS


# --- latest_published_window ---------------------------------------------------


class TestLatestPublishedWindow:
    """The window resolver, and the bug it exists to make impossible.

    `refresh_institutional_ownership` asked `quarter_window_for(today)` for the
    life of the project. That names the quarter currently *being filed*, and SEC
    publishes a window's bulk file only once the window has closed -- so the URL
    could not exist on any day of any quarter, the fetch 404ed, and
    `institutional_ownership` held zero rows all-time.
    """

    @staticmethod
    def _published(*urls: str):
        """A `resource_exists` stand-in that only knows about `urls`."""
        available = set(urls)
        return lambda url, **_: url in available

    def test_it_never_assumes_the_in_progress_quarter_exists(self, tmp_path: Path) -> None:
        """The regression itself, stated as the property rather than as a date.

        The old code *computed* `quarter_window_for(today)` and fetched it. So
        the property is not "it never returns the in-progress window" -- if SEC
        ever did publish one early, using it would be right -- but "it never
        returns a window it has not confirmed". With nothing published, the
        honest answer is `None`, and the old code would have handed back the
        in-progress window on every one of these dates.
        """
        with patch.object(edgar_13f_client, "get_settings", return_value=_fake_settings(tmp_path)):
            for as_of in (
                date(2026, 9, 5),
                date(2026, 1, 15),
                date(2026, 3, 1),
                date(2026, 6, 30),
                date(2026, 12, 31),
            ):
                with patch.object(
                    edgar_13f_client, "resource_exists", side_effect=self._published()
                ):
                    assert edgar_13f_client.latest_published_window(as_of) is None
                # ...and the window the old code would have used is exactly the
                # one nothing confirmed.
                assert edgar_13f_client.quarter_window_for(as_of)[1] >= as_of

    def test_it_prefers_the_newest_published_window(self, tmp_path: Path) -> None:
        """Walking back stops at the first hit, so a fresher file always wins."""
        jun_aug = (date(2026, 6, 1), date(2026, 8, 31))
        mar_may = (date(2026, 3, 1), date(2026, 5, 31))
        with (
            patch.object(edgar_13f_client, "get_settings", return_value=_fake_settings(tmp_path)),
            patch.object(
                edgar_13f_client,
                "resource_exists",
                side_effect=self._published(
                    edgar_13f_client._bulk_zip_url(jun_aug),
                    edgar_13f_client._bulk_zip_url(mar_may),
                ),
            ),
        ):
            assert edgar_13f_client.latest_published_window(date(2026, 9, 5)) == jun_aug

    def test_it_walks_back_past_a_closed_but_unpublished_window(self, tmp_path: Path) -> None:
        """Closing is not publishing, and the lag is weeks.

        Measured live on 2026-09-05: Jun-Aug had closed five days earlier and
        still 404ed, while Mar-May served 200. Any fix that subtracted a fixed
        number of quarters would be the same bug with a different constant, so
        the resolver asks.
        """
        mar_may = (date(2026, 3, 1), date(2026, 5, 31))
        with (
            patch.object(edgar_13f_client, "get_settings", return_value=_fake_settings(tmp_path)),
            patch.object(
                edgar_13f_client,
                "resource_exists",
                side_effect=self._published(edgar_13f_client._bulk_zip_url(mar_may)),
            ),
        ):
            assert edgar_13f_client.latest_published_window(date(2026, 9, 5)) == mar_may

    def test_a_cached_zip_counts_as_published_without_a_request(self, tmp_path: Path) -> None:
        """A warm cache stays usable with the network refusing every probe.

        Nothing is "published" as far as `resource_exists` is concerned, so the
        only way to reach Jun-Aug is the cache -- and the probe must have been
        asked about the newer window and not about the cached one.
        """
        sep_nov = (date(2026, 9, 1), date(2026, 11, 30))
        jun_aug = (date(2026, 6, 1), date(2026, 8, 31))
        with (
            patch.object(edgar_13f_client, "get_settings", return_value=_fake_settings(tmp_path)),
            patch.object(
                edgar_13f_client, "resource_exists", side_effect=self._published()
            ) as probe,
        ):
            edgar_13f_client._local_zip_path(jun_aug).write_bytes(b"cached")
            assert edgar_13f_client.latest_published_window(date(2026, 9, 5)) == jun_aug
        probed = [call.args[0] for call in probe.call_args_list]
        assert probed == [edgar_13f_client._bulk_zip_url(sep_nov)]

    def test_it_gives_up_rather_than_guessing(self, tmp_path: Path) -> None:
        """`None`, not a window nobody checked.

        Returning an unverified guess is how the original bug published a URL
        that could not exist; the caller logs a warning and writes nothing.
        """
        with (
            patch.object(edgar_13f_client, "get_settings", return_value=_fake_settings(tmp_path)),
            patch.object(edgar_13f_client, "resource_exists", side_effect=self._published()),
        ):
            assert edgar_13f_client.latest_published_window(date(2026, 9, 5)) is None

    def test_the_walk_is_bounded(self, tmp_path: Path) -> None:
        """An SEC outage costs a handful of HEADs, not an unbounded crawl."""
        with (
            patch.object(edgar_13f_client, "get_settings", return_value=_fake_settings(tmp_path)),
            patch.object(
                edgar_13f_client, "resource_exists", side_effect=self._published()
            ) as probe,
        ):
            edgar_13f_client.latest_published_window(date(2026, 9, 5), max_lookback=3)
        assert probe.call_count == 3

    def test_it_does_not_ingest_a_window_older_than_the_lookback(self, tmp_path: Path) -> None:
        """A year-old window is worse than nothing when labelled "this quarter's trend"."""
        ancient = (date(2025, 3, 1), date(2025, 5, 31))
        with (
            patch.object(edgar_13f_client, "get_settings", return_value=_fake_settings(tmp_path)),
            patch.object(
                edgar_13f_client,
                "resource_exists",
                side_effect=self._published(edgar_13f_client._bulk_zip_url(ancient)),
            ),
        ):
            assert edgar_13f_client.latest_published_window(date(2026, 9, 5)) is None


# --- quarter_end_for_window ---------------------------------------------------


@pytest.mark.parametrize(
    ("as_of", "expected_quarter_end"),
    [
        (date(2026, 1, 15), date(2025, 12, 31)),
        (date(2026, 4, 15), date(2026, 3, 31)),
        (date(2026, 7, 15), date(2026, 6, 30)),
        (date(2026, 10, 15), date(2026, 9, 30)),
    ],
)
def test_quarter_end_for_window_is_the_quarter_ending_in_its_first_month(
    as_of: date, expected_quarter_end: date
) -> None:
    window = edgar_13f_client.quarter_window_for(as_of)
    assert edgar_13f_client.quarter_end_for_window(window) == expected_quarter_end


def test_every_quarter_is_due_inside_the_window_the_rule_assigns_it() -> None:
    """The rule's premise, checked across a whole year rather than asserted.

    Rule 13f-1 gives filers 45 days after quarter end. If that deadline ever fell
    outside the window this function names, the window's dominant period would be
    a different quarter and the "already stored?" check would ask about the wrong
    one -- so the check is on the deadline, not only on the date arithmetic.
    """
    from datetime import timedelta

    for month in range(1, 13):
        window = edgar_13f_client.quarter_window_for(date(2026, month, 15))
        quarter_end = edgar_13f_client.quarter_end_for_window(window)
        deadline = quarter_end + timedelta(days=45)
        assert window[0] <= quarter_end <= window[1], (window, quarter_end)
        assert window[0] <= deadline <= window[1], (window, quarter_end, deadline)
