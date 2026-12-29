"""The figures: pure functions over synthetic records and unit text, with the clock passed in.

Each table row is one defect, and each asserts its own words: a defective marker line sits beside a good one, so a row
that makes the reader drop everything fails as well as a row that makes it keep the defect.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from test_verification import surfaces
from test_verification.conftest import bounded, key_of, make_a_pipe, make_record

from devbench.backlog.manager import BacklogManager
from devbench.config_loader import (
    RepoConfig,
    RuntimeConfig,
    VerificationConfig,
    VerificationRepoConfig,
    VerificationTierConfig,
)
from devbench.constants import (
    COMMENT_AGENT_TEMPLATE,
    VERIFICATION_COMMIT_CHECK_UNIT_ID,
    VERIFICATION_MARKER_TAG,
    VERIFICATION_MARKER_TEMPLATE,
    VERIFICATION_RECORD_READ_MAX_BYTES,
)
from devbench.verification import stats
from devbench.verification.stats import Marker, ReportUnit, StoreContents, listing_lines, read_unit_markers
from devbench.verification.store import RecordStore, StoredRecord

KEY_A = key_of("a")
KEY_B = key_of("b")
UNIT = "EX-F1-S1-T1"
OTHER_UNIT = "EX-F1-S1-T2"
NOW = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)
STAMP = "2026-01-02 03:04 UTC"
HEADER = "## Comments"


def stored(key: str, sequence: int = 1, **changes: Any) -> StoredRecord:
    return StoredRecord(sequence, make_record(key=key, sequence=sequence, **changes))


def contents_of(*items: StoredRecord, unreadable_keys: tuple[str, ...] = ()) -> StoreContents:
    grouped: dict[str, list[StoredRecord]] = {}
    for item in items:
        grouped.setdefault(item.record.key, []).append(item)
    return StoreContents(
        records={key: tuple(sorted(group, key=lambda s: s.sequence)) for key, group in grouped.items()},
        unreadable_keys=unreadable_keys,
    )


def marker_line(
    key: str,
    *,
    tier: str = "full",
    result: str = "pass",
    duration: float = 10.0,
    cached: bool = False,
    waited: float = 0.0,
    stamp: str = STAMP,
    author: str = "orchestrator",
) -> str:
    message = VERIFICATION_MARKER_TEMPLATE.format(
        tag=VERIFICATION_MARKER_TAG,
        key=key[:12],
        tier=tier,
        result=result,
        duration=duration,
        cached=str(cached).lower(),
        waited=waited,
    )
    return COMMENT_AGENT_TEMPLATE.format(timestamp=stamp, name=author, message=message).rstrip("\n")


def unit_text(*lines: str, before: tuple[str, ...] = ()) -> str:
    return "# Unit\n\n" + "\n".join(before) + f"\n\n{HEADER}\n\n" + "\n\n".join(lines) + "\n"


def only_marker(**changes: Any) -> Marker:
    marker = Marker(KEY_A, "full", "pass", 10.0, False, 0.0, datetime(2026, 1, 2, 3, 4, tzinfo=UTC))
    return dataclasses.replace(marker, **changes)


GOOD = marker_line(KEY_A)
WITH_RECORD_OF_A = contents_of(stored(KEY_A))


def test_the_real_writer_feeds_the_real_reader_for_a_fast_and_a_full_marker_cached_and_not(tmp_path: Path) -> None:
    unit_file = tmp_path / f"{UNIT}.md"
    unit_file.write_text(f"# Unit\n\n{HEADER}\n", encoding="utf-8")
    contents = contents_of(stored(KEY_A, tier="full"), stored(KEY_A, 2, tier="fast"), stored(KEY_B, tier="fast"))
    written = [
        ("full", "pass", 412.8, False, 3.0, KEY_A),
        ("full", "pass", 412.8, True, 0.0, KEY_A),
        ("fast", "fail", 7.5, False, 1.5, KEY_B),
        ("fast", "aborted", 7.5, True, 0.0, KEY_B),
    ]

    for tier, result, duration, cached, waited, key in written:
        BacklogManager().append_verification_run(
            unit_file,
            key=key[:12],
            tier=tier,
            result=result,
            duration_seconds=duration,
            cached=cached,
            waited_seconds=waited,
        )
    found = read_unit_markers(unit_file.read_text(encoding="utf-8"), contents)

    assert [(m.key, m.tier, m.result, m.duration_seconds, m.cached, m.waited_seconds) for m in found] == [
        (key, tier, result, duration, cached, waited) for tier, result, duration, cached, waited, key in written
    ]
    assert all(marker.when.tzinfo is UTC for marker in found)


DEFECTS: dict[str, Callable[[str], str]] = {
    "text-before-the-bracket": lambda line: "see: " + line,
    "text-after-the-last-s": lambda line: line + " extra",
    "another-author": lambda line: line.replace("[agent/orchestrator]", "[agent/executor]"),
    "a-tier-that-does-not-exist": lambda line: line.replace("tier=full", "tier=mid"),
    "a-result-that-does-not-exist": lambda line: line.replace("result=pass", "result=maybe"),
    "a-duration-that-is-not-a-number": lambda line: line.replace("duration=99.0s", "duration=nans"),
    "an-infinite-duration": lambda line: line.replace("duration=99.0s", "duration=infs"),
    "a-negative-duration": lambda line: line.replace("duration=99.0s", "duration=-1.0s"),
    "a-duration-of-400-nines": lambda line: line.replace("duration=99.0s", "duration=" + "9" * 400 + "s"),
    "a-wait-of-400-nines": lambda line: line.replace("waited=0.0s", "waited=" + "9" * 400 + "s"),
    "a-negative-wait": lambda line: line.replace("waited=0.0s", "waited=-3.0s"),
    "a-time-that-does-not-exist": lambda line: line.replace(STAMP, "2026-13-40 99:99 UTC"),
    "a-key-of-11-digits": lambda line: line.replace("key=" + KEY_A[:12], "key=" + KEY_A[:11]),
    "a-key-that-is-not-hex": lambda line: line.replace("key=" + KEY_A[:12], "key=" + "g" * 12),
    "a-key-of-13-digits": lambda line: line.replace("key=" + KEY_A[:12], "key=" + KEY_A[:13]),
    "a-refusal-that-quotes-the-marker-after-paths": lambda line: (
        "[" + STAMP + "] [agent/git_ops] [VERIFICATION_REFUSED] the staged tree is not the tree that was verified: "
        "paths=" + line
    ),
}


@pytest.mark.parametrize("defect", DEFECTS)
def test_a_defective_marker_line_is_not_counted_and_raises_nothing_beside_a_good_one(defect: str) -> None:
    other = marker_line(KEY_A, duration=20.0)
    text = unit_text(GOOD, DEFECTS[defect](marker_line(KEY_A, duration=99.0)), other)

    found = read_unit_markers(text, WITH_RECORD_OF_A)

    assert [marker.duration_seconds for marker in found] == [10.0, 20.0]


def test_a_marker_before_the_comments_header_is_not_counted() -> None:
    text = unit_text(GOOD, before=(marker_line(KEY_A, duration=99.0),))

    assert [marker.duration_seconds for marker in read_unit_markers(text, WITH_RECORD_OF_A)] == [10.0]


def test_a_file_without_the_comments_header_or_the_tag_has_no_markers() -> None:
    assert read_unit_markers(GOOD, WITH_RECORD_OF_A) == []
    assert read_unit_markers(unit_text("a plain comment"), WITH_RECORD_OF_A) == []


def test_a_marker_line_after_a_line_separator_of_another_comment_is_not_split_into_a_line() -> None:
    forged = "[" + STAMP + "] [agent/executor] a comment\u2028" + GOOD

    assert read_unit_markers(unit_text(forged), WITH_RECORD_OF_A) == []


def test_a_marker_with_a_carriage_return_after_the_last_s_is_not_counted() -> None:
    assert read_unit_markers(unit_text(GOOD + "\r"), WITH_RECORD_OF_A) == []


def test_a_marker_names_one_key_directory_that_holds_a_record_of_its_tier() -> None:
    twin = KEY_A[:12] + key_of("c")[12:]
    contents = contents_of(
        stored(KEY_A, tier="full"),
        stored(KEY_B, tier="full"),
        stored(twin, tier="full"),
        stored(key_of("d"), tier="full"),
        stored(key_of("e"), tier="full"),
    )
    only_full = contents_of(stored(key_of("f"), tier="full"))
    text = unit_text(
        marker_line(KEY_A),
        marker_line(KEY_B, duration=21.0),
        marker_line(key_of("9"), duration=22.0),
        marker_line(key_of("f"), tier="fast", duration=23.0),
    )

    assert [marker.duration_seconds for marker in read_unit_markers(text, contents)] == [21.0]
    assert [marker.duration_seconds for marker in read_unit_markers(text, only_full)] == []
    assert only_full.resolve(key_of("f")[:12], "full") == key_of("f")
    assert only_full.resolve(key_of("f")[:12], "fast") is None
    assert only_full.resolve(key_of("9")[:12], "full") is None


def test_a_marker_that_names_a_key_directory_that_could_not_be_read_is_not_counted() -> None:
    contents = contents_of(stored(KEY_A), unreadable_keys=(KEY_A[:12] + key_of("c")[12:], KEY_B))

    assert read_unit_markers(unit_text(marker_line(KEY_A), marker_line(KEY_B)), contents) == []


@pytest.mark.parametrize(
    ("hours_from_utc", "zone", "stamp"),
    [(9, "JST", "0001-01-01 00:00"), (-8, "PST", "9999-12-31 23:59")],
    ids=["year-1-ahead-of-utc", "year-9999-behind-utc"],
)
def test_a_time_that_no_date_can_hold_in_a_marker_is_not_counted_and_raises_nothing(
    hours_from_utc: int, zone: str, stamp: str
) -> None:
    text = unit_text(
        GOOD, marker_line(KEY_A, duration=99.0, stamp=f"{stamp} {zone}"), marker_line(KEY_A, duration=20.0)
    )
    comment_zone = timezone(timedelta(hours=hours_from_utc))

    with mock.patch("devbench.comment_time.resolve_comment_timezone", lambda: comment_zone):
        found = read_unit_markers(text, WITH_RECORD_OF_A)

    assert [marker.duration_seconds for marker in found] == [10.0, 20.0]


def run(
    unit_id: str, key: str, sequence: int, *, duration: float, tier: str = "full", result: str = "pass"
) -> StoredRecord:
    return stored(key, sequence, unit_id=unit_id, tier=tier, result=result, duration_seconds=duration)


def test_runs_come_from_records_by_unit_with_aborted_ones_counted_and_fast_ones_not() -> None:
    contents = contents_of(
        run(UNIT, KEY_A, 1, duration=100.0),
        run(UNIT, KEY_A, 2, duration=10.0, result="aborted"),
        run(UNIT, KEY_B, 1, duration=5.0, tier="fast"),
        run(OTHER_UNIT, key_of("c"), 1, duration=7.0),
    )

    figures = stats.unit_figures(UNIT, contents, [])

    assert (figures.runs, figures.records, figures.markers) == (2, 3, 0)
    assert (figures.hits, figures.answered) == (0, 0)
    assert figures.wait_seconds == 115.0
    assert stats.unit_figures("EX-NO-SUCH-UNIT", contents, []).has_evidence is False
    assert figures.has_evidence is True


def test_a_sharer_of_a_run_adds_no_run_and_counts_only_its_wait() -> None:
    contents = contents_of(run(UNIT, KEY_A, 1, duration=100.0))
    sharer = [only_marker(cached=False, duration_seconds=100.0, waited_seconds=40.0)]

    runner = stats.unit_figures(UNIT, contents, [only_marker(cached=False, duration_seconds=100.0, waited_seconds=3.0)])
    shared = stats.unit_figures(OTHER_UNIT, contents, sharer)

    assert (runner.runs, runner.wait_seconds, runner.answered, runner.hits) == (1, 103.0, 1, 0)
    assert (shared.runs, shared.wait_seconds, shared.answered, shared.hits) == (0, 40.0, 1, 0)


def test_hits_and_answers_count_the_full_tier_and_a_fast_marker_adds_to_the_wait_alone() -> None:
    contents = contents_of(stored(KEY_A, tier="full"), stored(KEY_B, tier="fast"))
    markers = [
        only_marker(cached=True, duration_seconds=60.0),
        only_marker(cached=True, duration_seconds=120.0),
        only_marker(cached=False, duration_seconds=30.0, waited_seconds=5.0),
        only_marker(key=KEY_B, tier="fast", cached=True, duration_seconds=900.0, waited_seconds=7.0),
    ]

    figures = stats.unit_figures(OTHER_UNIT, contents, markers)

    assert (figures.hits, figures.answered, figures.runs) == (2, 3, 0)
    assert figures.saved_seconds == 180.0
    assert figures.saved_minutes == 3.0
    assert figures.wait_seconds == 12.0
    assert figures.wait_minutes == 0.2


def test_a_marker_duration_is_a_saving_and_never_a_wait() -> None:
    contents = contents_of(stored(KEY_A))

    figures = stats.unit_figures(OTHER_UNIT, contents, [only_marker(cached=True, duration_seconds=500.0)])

    assert (figures.wait_seconds, figures.saved_seconds) == (0.0, 500.0)


@pytest.mark.parametrize(
    ("hits", "answered", "percent"),
    [(7, 9, 78), (0, 4, 0), (4, 4, 100), (1, 3, 33), (0, 0, None)],
    ids=["seven-of-nine", "none-of-four", "all", "a-third", "nothing-answered"],
)
def test_the_hit_rate_is_a_whole_percent_and_absent_without_answers(
    hits: int, answered: int, percent: int | None
) -> None:
    assert stats.hit_percent(hits, answered) == percent


def test_the_commit_label_is_a_unit_of_its_own_and_is_not_attributed_to_a_unit() -> None:
    contents = contents_of(
        run(VERIFICATION_COMMIT_CHECK_UNIT_ID, KEY_A, 1, duration=50.0),
        run(UNIT, KEY_B, 1, duration=1.0),
    )

    assert stats.unit_figures(UNIT, contents, []).runs == 1
    assert stats.unit_figures(VERIFICATION_COMMIT_CHECK_UNIT_ID, contents, []).runs == 1


@pytest.mark.parametrize(
    "size", [10**306, 17 * 10**307], ids=["two-of-1e306-as-integers", "two-of-1.7e308-as-integers"]
)
def test_durations_of_any_size_are_a_wait_and_never_an_error(size: int) -> None:
    contents = contents_of(run(UNIT, KEY_A, 1, duration=size), run(UNIT, KEY_B, 1, duration=size))
    first_claim = NOW - timedelta(hours=1)

    figures = stats.unit_figures(UNIT, contents, [])
    line = stats.budget_warning(UNIT, figures.wait_seconds, 3600.0, 0.5)
    reported = stats.report_figures(
        [ReportUnit(UNIT, True, None, first_claim)], contents, unscoped=False, share_limit=0.5, now=NOW
    )

    assert isinstance(figures.wait_seconds, float)
    assert line is not None and line.startswith("warning: suite wait for ")
    assert [over.unit_id for over in reported.over] == [UNIT]


@pytest.mark.parametrize(
    ("results", "disagrees"),
    [
        (("pass", "fail"), True),
        (("fail", "pass"), False),
        (("pass", "aborted", "fail"), True),
        (("fail",), False),
        (("aborted",), False),
        (("aborted", "fail"), False),
        (("pass", "aborted"), False),
        (("pass", "pass"), False),
        (("fail", "pass", "fail"), True),
    ],
    ids=[
        "pass-then-fail",
        "fail-then-pass",
        "pass-aborted-fail",
        "fail-only",
        "aborted-only",
        "aborted-then-fail",
        "pass-then-aborted",
        "two-passes",
        "fail-pass-fail",
    ],
)
def test_a_disagreement_is_a_fail_after_a_pass_of_the_same_key_and_an_abort_is_neither_side(
    results: tuple[str, ...], disagrees: bool
) -> None:
    records = [stored(KEY_A, index, result=result) for index, result in enumerate(results, start=1)]

    sequences = stats.disagreeing_sequences(records)

    assert bool(sequences) is disagrees
    assert sequences <= {index for index, result in enumerate(results, start=1) if result == "fail"}


def test_the_disagreeing_record_is_the_fail_after_the_first_pass_and_nothing_else() -> None:
    records = [stored(KEY_A, i, result=result) for i, result in enumerate(("fail", "pass", "fail", "pass", "fail"), 1)]

    assert stats.disagreeing_sequences(records) == {3, 5}


def test_disagreements_are_counted_per_key_for_the_shown_units() -> None:
    contents = contents_of(
        run(UNIT, KEY_A, 1, duration=1.0),
        run(UNIT, KEY_A, 2, duration=1.0, result="fail"),
        run(UNIT, KEY_A, 3, duration=1.0, result="fail"),
        run(OTHER_UNIT, KEY_B, 1, duration=1.0),
        run(OTHER_UNIT, KEY_B, 2, duration=1.0, result="fail"),
        run("EX-OTHER", key_of("c"), 1, duration=1.0),
        run("EX-OTHER", key_of("c"), 2, duration=1.0, result="fail"),
    )
    units = [ReportUnit(UNIT, True, None, None), ReportUnit(OTHER_UNIT, False, None, None)]

    figures = stats.report_figures(units, contents, unscoped=False, share_limit=None, now=NOW)

    assert figures.disagreements == 2
    assert figures.runs == 5


def test_an_unscoped_report_counts_the_commit_label_and_a_scoped_one_does_not() -> None:
    label = VERIFICATION_COMMIT_CHECK_UNIT_ID
    contents = contents_of(
        run(label, KEY_A, 1, duration=1.0),
        run(label, KEY_A, 2, duration=1.0, result="fail"),
        run(label, KEY_B, 1, duration=1.0, tier="fast"),
        run(UNIT, key_of("c"), 1, duration=1.0),
    )
    units = [ReportUnit(UNIT, True, None, None)]

    unscoped = stats.report_figures(units, contents, unscoped=True, share_limit=None, now=NOW)
    scoped = stats.report_figures(units, contents, unscoped=False, share_limit=None, now=NOW)

    assert (unscoped.commit_runs, unscoped.disagreements, unscoped.runs) == (2, 1, 1)
    assert (scoped.commit_runs, scoped.disagreements, scoped.runs) == (None, 0, 1)


def test_the_totals_cover_every_unit_but_the_panel_and_the_share_cover_the_active_ones() -> None:
    contents = contents_of(
        run(UNIT, KEY_A, 1, duration=600.0),
        run(OTHER_UNIT, KEY_B, 1, duration=600.0),
        run("EX-QUIET", key_of("c"), 1, duration=1.0, tier="fast"),
    )
    claim = NOW - timedelta(seconds=1000)
    cached = marker_line(KEY_A, cached=True, duration=120.0, waited=0.0)
    units = [
        ReportUnit(UNIT, True, unit_text(cached), claim),
        ReportUnit(OTHER_UNIT, False, None, claim),
        ReportUnit("EX-IDLE", True, None, claim),
        ReportUnit("EX-QUIET", True, None, claim),
    ]

    figures = stats.report_figures(units, contents, unscoped=True, share_limit=0.5, now=NOW)

    assert (figures.runs, figures.hits, figures.answered, figures.saved_minutes) == (2, 1, 1, 2.0)
    assert [unit_id for unit_id, _ in figures.panel] == [UNIT, "EX-QUIET"]
    assert [entry.unit_id for entry in figures.over] == [UNIT]
    assert dataclasses.astuple(figures.over[0])[1:] == (60.0, pytest.approx(1000 / 60), 50.0)


@pytest.mark.parametrize(
    ("wait", "elapsed", "limit", "over"),
    [
        (51.0, 100.0, 0.5, True),
        (50.0, 100.0, 0.5, False),
        (49.0, 100.0, 0.5, False),
        (150.0, 100.0, 1.0, True),
        (100.0, 100.0, 1.0, False),
        (10.0, 0.0, 0.5, False),
        (10.0, -5.0, 0.5, False),
        (10.0, None, 0.5, False),
    ],
    ids=[
        "above",
        "equal",
        "below",
        "share-one-and-one-and-a-half",
        "share-one-equal",
        "elapsed-zero",
        "elapsed-negative",
        "no-claim",
    ],
)
def test_a_unit_is_over_its_share_only_when_the_wait_is_strictly_more(
    wait: float, elapsed: float | None, limit: float, over: bool
) -> None:
    claim = None if elapsed is None else NOW - timedelta(seconds=elapsed)
    measured = stats.elapsed_seconds(claim, NOW)

    assert stats.is_over_share(wait, measured, limit) is over
    assert (stats.budget_warning(UNIT, wait, measured, limit) is not None) is over


def test_the_budget_warning_is_the_template_with_numbers_only() -> None:
    line = stats.budget_warning(UNIT, 1500.0, 2400.0, 0.5)

    assert line == (
        f"warning: suite wait for {UNIT} is 62.5% of its elapsed time (25.0 of 40.0 minutes); the limit is 50%"
    )


def test_the_elapsed_time_needs_a_claim_and_is_above_zero() -> None:
    assert stats.elapsed_seconds(None, NOW) is None
    assert stats.elapsed_seconds(NOW, NOW) is None
    assert stats.elapsed_seconds(NOW + timedelta(seconds=5), NOW) is None
    assert stats.elapsed_seconds(NOW - timedelta(seconds=90), NOW) == 90.0


def listed(contents: StoreContents, markers: dict[str, list[Marker]] | None = None, **filters: str) -> list[str]:
    return listing_lines(contents, markers or {}, **filters)


def test_a_record_is_a_line_of_the_template_and_a_cached_marker_is_one_with_dashes() -> None:
    contents = contents_of(
        run(UNIT, KEY_A, 1, duration=412.84, result="pass"),
        stored(KEY_B, 1, unit_id=UNIT, result="aborted", duration_seconds=3.0, ended_at="2026-01-02T03:05:59+00:00"),
    )
    marker = only_marker(
        key=KEY_A, cached=True, duration_seconds=412.84, when=datetime(2026, 1, 2, 3, 31, 40, tzinfo=UTC)
    )

    lines = listed(contents, {OTHER_UNIT: [marker, only_marker(cached=False)]})

    assert lines == [
        f"2026-01-02T03:04Z ran tier=full result=pass key={KEY_A[:12]} seq=0001 duration=412.8s abort_reason=- "
        f'disagreement=false unit="{UNIT}" repo="{surfaces.REPO}"',
        f"2026-01-02T03:05Z aborted tier=full result=aborted key={KEY_B[:12]} seq=0001 duration=3.0s "
        f'abort_reason=timeout disagreement=false unit="{UNIT}" repo="{surfaces.REPO}"',
        f"2026-01-02T03:31Z cached tier=full result=pass key={KEY_A[:12]} seq=- duration=412.8s abort_reason=- "
        f'disagreement=- unit="{OTHER_UNIT}" repo="{surfaces.REPO}"',
    ]


def test_the_listing_marks_the_failing_record_that_disagrees_and_only_that_one() -> None:
    contents = contents_of(
        stored(KEY_A, 1, result="pass"),
        stored(KEY_A, 2, result="fail"),
        stored(KEY_B, 1, result="fail"),
    )

    marks = {
        line.split(" key=")[1][:12] + line.split(" seq=")[1][:4]: line.split("disagreement=")[1].split(" ")[0]
        for line in listed(contents)
    }

    assert marks == {KEY_A[:12] + "0001": "false", KEY_A[:12] + "0002": "true", KEY_B[:12] + "0001": "false"}


def test_the_listing_is_ordered_by_minute_then_records_before_cached_answers_then_key_sequence_and_unit() -> None:
    minute = "2026-01-02T03:04:{second:02d}+00:00"
    early = datetime(2026, 1, 2, 3, 3, tzinfo=UTC)
    same = datetime(2026, 1, 2, 3, 4, 59, tzinfo=UTC)
    contents = contents_of(
        stored(KEY_B, 1, unit_id="EX-B", ended_at=minute.format(second=1)),
        stored(KEY_A, 2, unit_id="EX-A", ended_at=minute.format(second=58)),
        stored(KEY_A, 1, unit_id="EX-Z", ended_at=minute.format(second=30)),
        stored(key_of("c"), 1, unit_id="EX-A", ended_at="2026-01-02T02:00:00+00:00"),
    )
    markers = {
        "EX-A": [only_marker(key=KEY_B, cached=True, when=same), only_marker(key=KEY_A, cached=True, when=early)],
        "EX-0": [only_marker(key=KEY_B, cached=True, when=same), only_marker(key=KEY_A, cached=True, when=same)],
    }

    lines = listed(contents, markers)

    shown = [
        (line[:17], line.split(" ")[1], line.split(" key=")[1][:12], line.split(" unit=")[1].split(" ")[0])
        for line in lines
    ]
    assert shown == [
        ("2026-01-02T02:00Z", "ran", key_of("c")[:12], '"EX-A"'),
        ("2026-01-02T03:03Z", "cached", KEY_A[:12], '"EX-A"'),
        ("2026-01-02T03:04Z", "ran", KEY_A[:12], '"EX-Z"'),
        ("2026-01-02T03:04Z", "ran", KEY_A[:12], '"EX-A"'),
        ("2026-01-02T03:04Z", "ran", KEY_B[:12], '"EX-B"'),
        ("2026-01-02T03:04Z", "cached", KEY_A[:12], '"EX-0"'),
        ("2026-01-02T03:04Z", "cached", KEY_B[:12], '"EX-0"'),
        ("2026-01-02T03:04Z", "cached", KEY_B[:12], '"EX-A"'),
    ]


def test_a_unit_and_a_repository_are_json_strings_in_ascii_whatever_they_hold() -> None:
    hostile = 'q"uote\\back\nline caf\u00e9'
    contents = contents_of(stored(KEY_A, unit_id=hostile, repo=hostile))

    (line,) = listed(contents)

    assert line.count("\n") == 0
    assert line.isascii()
    assert line.endswith(f"unit={json.dumps(hostile)} repo={json.dumps(hostile)}")
    assert json.loads(line.split(" unit=")[1].split(" repo=")[0]) == hostile


def test_the_filters_are_exact_matches_on_the_repository_and_the_unit() -> None:
    contents = contents_of(
        stored(KEY_A, unit_id=UNIT, repo="org/repo-a"),
        stored(KEY_B, unit_id=OTHER_UNIT, repo="org/repo-b"),
        stored(key_of("c"), unit_id=VERIFICATION_COMMIT_CHECK_UNIT_ID, repo="org/repo-a"),
    )
    markers = {UNIT: [only_marker(key=KEY_A, cached=True)], OTHER_UNIT: [only_marker(key=KEY_B, cached=True)]}

    def units_of(lines: list[str]) -> list[str]:
        return sorted(line.split(" unit=")[1].split(" repo=")[0] for line in lines)

    assert units_of(listed(contents, markers, repo="org/repo-a")) == sorted(
        [f'"{UNIT}"', f'"{UNIT}"', f'"{VERIFICATION_COMMIT_CHECK_UNIT_ID}"']
    )
    assert units_of(listed(contents, markers, unit=OTHER_UNIT)) == [f'"{OTHER_UNIT}"'] * 2
    assert units_of(listed(contents, markers, unit=UNIT[:-1])) == []
    assert units_of(listed(contents, markers, repo="org/repo")) == []
    assert units_of(listed(contents, markers, repo="org/repo-a", unit=VERIFICATION_COMMIT_CHECK_UNIT_ID)) == [
        f'"{VERIFICATION_COMMIT_CHECK_UNIT_ID}"'
    ]


def test_a_cached_line_takes_its_repository_from_the_records_of_its_key() -> None:
    contents = contents_of(stored(KEY_A, repo="org/repo-z"))

    (line,) = listed(contents, {UNIT: [only_marker(cached=True)]}, repo="org/repo-z")[1:]

    assert line.endswith(f'unit="{UNIT}" repo="org/repo-z"')


def test_read_store_reads_every_key_and_counts_the_directories_it_could_not(record_store: RecordStore) -> None:
    record_store.write(KEY_A, 1, make_record(key=KEY_A))
    record_store.write(KEY_B, 1, make_record(key=KEY_B))
    corrupt = key_of("c")
    record_store.ensure_key_dir(corrupt)
    (record_store.key_dir(corrupt) / "0001.json").write_text("{", encoding="utf-8")
    piped = key_of("d")
    record_store.ensure_key_dir(piped)
    make_a_pipe(record_store.key_dir(piped) / "0001.json")
    stray = record_store.key_dir(KEY_A).parent / "canary.json"
    stray.write_text("{}", encoding="utf-8")

    with bounded():
        contents = stats.read_store(record_store)

    assert sorted(contents.records) == [KEY_A, KEY_B]
    assert sorted(contents.unreadable_keys) == [corrupt, piped]
    assert (contents.unreadable, contents.root_unreadable) == (2, False)


@pytest.mark.parametrize(
    "ended_at",
    ["yesterday", "2026-01-02T03:04:05", "0001-01-01T00:00:00+23:59", "9999-12-31T23:59:59-23:59"],
    ids=["not-a-time", "no-offset", "year-1-with-the-largest-offset", "year-9999-with-the-smallest-offset"],
)
def test_a_record_whose_end_time_does_not_name_an_instant_makes_its_directory_unreadable(
    record_store: RecordStore, ended_at: str
) -> None:
    record_store.write(KEY_A, 1, make_record(key=KEY_A, ended_at=ended_at))

    contents = stats.read_store(record_store)

    assert (contents.records, contents.unreadable_keys) == ({}, (KEY_A,))


def read_a_store_with_one_hostile_directory(record_store: RecordStore, hostile: bytes) -> StoreContents:
    """What ``read_store`` makes of a good key and, beside it, a key directory whose one record file is ``hostile``."""
    record_store.write(KEY_A, 1, make_record(key=KEY_A))
    record_store.ensure_key_dir(KEY_B)
    (record_store.key_dir(KEY_B) / "0001.json").write_bytes(hostile)
    with bounded():
        return stats.read_store(record_store)


def good_key_read_and_hostile_directory_counted(contents: StoreContents) -> bool:
    return sorted(contents.records) == [KEY_A] and contents.unreadable_keys == (KEY_B,) and not contents.root_unreadable


@pytest.mark.parametrize(
    "hostile",
    [b"[" * 100000, b"[" * VERIFICATION_RECORD_READ_MAX_BYTES, b'{"a":' * 100000],
    ids=["nested-arrays", "nested-arrays-at-the-cap", "nested-objects"],
)
def test_a_record_file_that_the_json_reader_cannot_read_makes_its_directory_unreadable(
    record_store: RecordStore, hostile: bytes
) -> None:
    contents = read_a_store_with_one_hostile_directory(record_store, hostile)

    assert good_key_read_and_hostile_directory_counted(contents)


def a_record_text_with(duration: float | int | None, replaced: str | None = None) -> bytes:
    """The text of a valid record of ``KEY_B`` with the duration ``duration``, or with ``replaced`` in its place."""
    text = json.dumps(make_record(duration_seconds=1.0 if duration is None else duration, key=KEY_B).to_document())
    if replaced is None:
        return text.encode()
    assert '"duration_seconds": 1.0' in text
    return text.replace('"duration_seconds": 1.0', f'"duration_seconds": {replaced}').encode()


@pytest.mark.parametrize(
    "hostile",
    [
        a_record_text_with(float("nan")),
        a_record_text_with(float("inf")),
        a_record_text_with(float("-inf")),
        a_record_text_with(10**400),
        a_record_text_with(None, replaced="1e999"),
    ],
    ids=["nan", "infinity", "minus-infinity", "an-integer-over-a-float", "1e999"],
)
def test_a_record_with_a_number_that_is_not_finite_makes_its_directory_unreadable(
    record_store: RecordStore, hostile: bytes
) -> None:
    contents = read_a_store_with_one_hostile_directory(record_store, hostile)

    assert good_key_read_and_hostile_directory_counted(contents)


def test_a_records_directory_that_cannot_be_listed_counts_as_one_unreadable_directory(
    record_store: RecordStore,
) -> None:
    root = record_store.key_dir(KEY_A).parent
    root.parent.mkdir(parents=True, exist_ok=True)
    root.write_text("a file", encoding="utf-8")

    contents = stats.read_store(record_store)

    assert (contents.records, contents.unreadable, contents.root_unreadable) == ({}, 1, True)


def test_a_missing_records_directory_has_nothing_to_read(record_store: RecordStore) -> None:
    assert stats.read_store(record_store) == StoreContents(records={})


def repository(**verification: Any) -> RuntimeConfig:
    return dataclasses.replace(
        RuntimeConfig(),
        repos={"org/repo-a": RepoConfig(), "org/repo-b": RepoConfig()},
        verification=VerificationConfig(**verification),
    )


def test_the_enabled_repositories_follow_the_project_switch_and_each_repository_override() -> None:
    full = {"full": VerificationTierConfig(("true",))}
    off_for_b = {"org/repo-b": VerificationRepoConfig(enabled=False)}
    on_for_b = {"org/repo-b": VerificationRepoConfig(enabled=True)}

    assert stats.enabled_repos(repository(enabled=True, tiers=full, repos=off_for_b)) == ["org/repo-a"]
    assert stats.enabled_repos(repository(enabled=False, tiers=full, repos=on_for_b)) == ["org/repo-b"]
    assert stats.enabled_repos(repository(enabled=False, tiers=full)) == []
    assert stats.enabled_repos(repository(enabled=True, tiers=full)) == ["org/repo-a", "org/repo-b"]
    assert stats.enabled_repos(RuntimeConfig()) == []
