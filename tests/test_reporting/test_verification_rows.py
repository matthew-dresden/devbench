"""The verification rows and panel of ``report``: the three builders, and what ``generate_report`` shows of them.

The builders are pure functions of the figures, so each is tested with figures written out. ``generate_report`` is
tested over a workspace with a log, five units, records and markers, with the clock of the report frozen so that the
elapsed time of a unit is exact. The rows and the panel appear only with verification enabled for a repository, and
only when they have something to say; with it off nothing new is read.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self
from unittest import mock

import pytest
from test_verification import surfaces
from test_verification.conftest import (
    VerificationWorkspace,
    add_a_unit,
    append_marker,
    bounded,
    key_of,
    make_a_pipe,
    make_record,
    verification_section,
)

from devbench.backlog.parser import BacklogParser
from devbench.backlog.work_unit import WorkUnit, WorkUnitStatus
from devbench.config_loader import load_runtime_config
from devbench.constants import (
    VERIFICATION_RECORD_READ_MAX_BYTES,
    VERIFICATION_REPORT_LABEL_WIDTH,
    VERIFICATION_REPORT_PANEL_HEADING,
    VERIFICATION_REPORT_TOTALS_LABEL,
    VERIFICATION_REPORT_WARNING_LABEL,
)
from devbench.reporting.report import (
    generate_report,
    verification_panel_lines,
    verification_totals_line,
    verification_warning_line,
)
from devbench.scope import ScopeFilter
from devbench.verification.stats import OverShare, ReportFigures, UnitFigures
from devbench.verification.store import RecordStore

FIRST = surfaces.UNIT_ID
SECOND = "EX-F1-S1-T2"
THIRD = "EX-F1-S1-T3"
DECLINED = "EX-F1-S1-T4"
GIT_OPS = "git-ops"
NOW = datetime(2026, 3, 5, 12, 0, tzinfo=UTC)
TOTALS_LABEL = f"{VERIFICATION_REPORT_TOTALS_LABEL:<{VERIFICATION_REPORT_LABEL_WIDTH}}"
WARNING_LABEL = f"{VERIFICATION_REPORT_WARNING_LABEL:<{VERIFICATION_REPORT_LABEL_WIDTH}}"
NOTHING = ReportFigures(
    runs=0,
    hits=0,
    answered=0,
    saved_minutes=0.0,
    disagreements=0,
    unreadable=0,
    commit_runs=None,
    panel=(),
    over=(),
)


def figures(**changes: Any) -> ReportFigures:
    return dataclasses.replace(NOTHING, **changes)


def unit_figures(**changes: Any) -> UnitFigures:
    fields = {
        "runs": 0,
        "hits": 0,
        "answered": 0,
        "wait_seconds": 0.0,
        "saved_seconds": 0.0,
        "records": 0,
        "markers": 0,
    }
    return UnitFigures(**{**fields, **changes})


def test_the_labels_are_padded_to_the_width_of_the_existing_rows_plus_two() -> None:
    assert len(TOTALS_LABEL) == len(WARNING_LABEL) == VERIFICATION_REPORT_LABEL_WIDTH == 26
    assert TOTALS_LABEL == "Verification" + " " * 14
    assert WARNING_LABEL == "Suite wait over limit" + " " * 5


class TestTheTotalsRow:
    def test_a_report_with_no_figures_has_no_row(self) -> None:
        assert verification_totals_line(NOTHING) is None

    def test_the_row_says_runs_hits_of_answers_with_a_rate_minutes_saved_and_disagreements(self) -> None:
        row = verification_totals_line(
            figures(runs=12, hits=31, answered=43, saved_minutes=184.5, disagreements=1, commit_runs=2)
        )

        assert row == (
            f"{TOTALS_LABEL}full-tier runs 12, cache hits 31 of 43 (72%), minutes saved 184.5, disagreements 1"
        )

    @pytest.mark.parametrize(
        ("hits", "answered", "percent"),
        [(1, 3, "33"), (2, 3, "67"), (5, 8, "62"), (3, 8, "38"), (1, 1, "100"), (0, 4, "0"), (199, 200, "100")],
    )
    def test_the_rate_is_the_whole_percent_of_the_answers_that_were_cached(
        self, hits: int, answered: int, percent: str
    ) -> None:
        row = verification_totals_line(figures(runs=1, hits=hits, answered=answered))

        assert row is not None
        assert f"cache hits {hits} of {answered} ({percent}%)," in row

    def test_with_no_answer_there_is_no_rate(self) -> None:
        row = verification_totals_line(figures(runs=3))

        assert row == f"{TOTALS_LABEL}full-tier runs 3, cache hits 0 of 0, minutes saved 0.0, disagreements 0"

    @pytest.mark.parametrize(
        "changes",
        [{"runs": 1}, {"answered": 1}, {"disagreements": 1}, {"unreadable": 1}],
        ids=["a-run", "an-answer", "a-disagreement", "an-unreadable-key-directory"],
    )
    def test_any_one_of_the_four_counts_is_enough_for_the_row(self, changes: dict[str, int]) -> None:
        assert verification_totals_line(figures(**changes)) is not None

    @pytest.mark.parametrize(
        "changes",
        [{"hits": 1}, {"saved_minutes": 5.0}, {"commit_runs": 4}, {"commit_runs": 0}],
        ids=["a-hit-with-no-answer", "minutes-saved-alone", "commit-runs-alone", "no-commit-runs"],
    )
    def test_the_other_figures_alone_do_not_make_a_row(self, changes: dict[str, Any]) -> None:
        assert verification_totals_line(figures(**changes)) is None

    def test_an_unreadable_key_directory_is_counted_at_the_end_of_the_row(self) -> None:
        row = verification_totals_line(figures(runs=2, unreadable=1))

        assert row is not None
        assert row.endswith(", disagreements 0, unreadable key directories 1")

    def test_with_none_unreadable_the_row_does_not_mention_them(self) -> None:
        row = verification_totals_line(figures(runs=2))

        assert row is not None
        assert "unreadable" not in row

    @pytest.mark.parametrize(("saved", "text"), [(0.04, "0.0"), (0.05, "0.1"), (12.25, "12.2"), (184.5, "184.5")])
    def test_minutes_saved_has_one_decimal(self, saved: float, text: str) -> None:
        row = verification_totals_line(figures(runs=1, saved_minutes=saved))

        assert row is not None
        assert f"minutes saved {text}," in row


class TestTheWarningRow:
    def test_with_no_unit_over_the_share_there_is_no_row(self) -> None:
        assert verification_warning_line(NOTHING) is None

    def test_the_row_names_each_unit_over_the_share_in_the_order_given(self) -> None:
        row = verification_warning_line(
            figures(over=(OverShare("E1-F1-S1-T2", 62.3, 41.0, 50.0), OverShare("E1-F2-S1-T1", 80.0, 12.5, 50.0)))
        )

        assert row == (
            f"{WARNING_LABEL}E1-F1-S1-T2 62.3% of 41.0 min (limit 50%); E1-F2-S1-T1 80.0% of 12.5 min (limit 50%)"
        )

    def test_one_unit_gives_one_entry_and_the_limit_has_no_trailing_zeros(self) -> None:
        row = verification_warning_line(figures(over=(OverShare("E1-F1-S1-T2", 33.333, 12.04, 12.5),)))

        assert row == f"{WARNING_LABEL}E1-F1-S1-T2 33.3% of 12.0 min (limit 12.5%)"


class TestThePanel:
    def test_with_nothing_to_show_there_is_no_panel(self) -> None:
        assert verification_panel_lines(NOTHING) == []
        assert verification_panel_lines(figures(commit_runs=0)) == []

    def test_the_panel_has_a_heading_a_line_per_unit_and_the_line_of_the_commit_checks(self) -> None:
        panel = verification_panel_lines(
            figures(
                panel=(
                    (
                        "E1-F1-S1-T2",
                        unit_figures(runs=3, hits=5, answered=8, wait_seconds=1536.0, saved_seconds=750.0, records=3),
                    ),
                ),
                commit_runs=2,
            )
        )

        assert panel == [
            "",
            VERIFICATION_REPORT_PANEL_HEADING,
            "  - E1-F1-S1-T2: full-tier runs 3, cache hits 5 of 8 (62%), suite wait 25.6 min, saved 12.5 min",
            "  - git-ops (commit checks): full-tier runs 2",
        ]
        assert VERIFICATION_REPORT_PANEL_HEADING == "Verification by unit (active units):"

    def test_a_unit_with_records_and_no_answers_has_no_rate(self) -> None:
        panel = verification_panel_lines(
            figures(panel=(("E1-F1-S1-T2", unit_figures(runs=1, wait_seconds=60.0, records=1)),))
        )

        assert panel[-1] == "  - E1-F1-S1-T2: full-tier runs 1, cache hits 0 of 0, suite wait 1.0 min, saved 0.0 min"

    def test_the_units_keep_the_order_given(self) -> None:
        panel = verification_panel_lines(
            figures(panel=(("B", unit_figures(records=1)), ("A", unit_figures(records=1))))
        )

        assert [line.split(":")[0] for line in panel[2:]] == ["  - B", "  - A"]

    def test_the_commit_checks_alone_make_a_panel(self) -> None:
        assert verification_panel_lines(figures(commit_runs=1)) == [
            "",
            VERIFICATION_REPORT_PANEL_HEADING,
            "  - git-ops (commit checks): full-tier runs 1",
        ]

    def test_a_scoped_report_has_no_commit_line(self) -> None:
        panel = verification_panel_lines(figures(panel=(("A", unit_figures(records=1)),), commit_runs=None))

        assert not [line for line in panel if "commit checks" in line]


class FrozenClock(datetime):
    """``datetime`` whose ``now`` is one fixed time, so that the elapsed time of a unit is exact."""

    @classmethod
    def now(cls, tz: Any = None) -> Self:
        return cls.combine(NOW.date(), NOW.timetz())


def log_line(stamp: str, unit: str, state: str) -> str:
    return f"{stamp} [devbench.backlog_manager] INFO Set {unit} to '{state}'"


@dataclass
class Scene:
    """A workspace to report on: units in an index, a log of claims, records and markers, and a clock."""

    prepared: VerificationWorkspace
    log: Path
    base_config: str
    monkeypatch: pytest.MonkeyPatch

    @property
    def root(self) -> Path:
        return self.prepared.workspace.root

    def unit_file(self, unit: str) -> Path:
        return self.root / "backlog" / f"{unit}.md"

    def store(self) -> RecordStore:
        return RecordStore(self.prepared.records)

    def configure(self, *, enabled: bool = True, share: float | None = 0.5, section: bool = True) -> None:
        extra = (
            verification_section(enabled=enabled, full=["true"], fast=None, timeout=30, suite_wait_warning_share=share)
            if section
            else ""
        )
        workspace = self.prepared.workspace
        workspace.config_file.write_text(self.base_config + extra, encoding="utf-8")
        self.monkeypatch.setattr(
            "devbench.reporting.report.RUNTIME_CONFIG", load_runtime_config(workspace.config_file, workspace.env)
        )

    def report(self, **arguments: Any) -> str:
        return generate_report(self.log, **arguments)

    def lines(self, **arguments: Any) -> list[str]:
        return self.report(**arguments).splitlines()

    def populate(self) -> None:
        """Records and markers for three units and the commit check, with exact figures (see the expected rows)."""
        store = self.store()
        for key, unit, seconds in (("a", FIRST, 1000.0), ("b", FIRST, 536.0), ("c", SECOND, 100.0)):
            store.write(key_of(key), 1, make_record(key=key_of(key), unit_id=unit, duration_seconds=seconds))
        store.write(key_of("d"), 1, make_record(key=key_of("d"), unit_id=THIRD, duration_seconds=1000.0))
        later = make_record(key=key_of("d"), sequence=2, unit_id=THIRD, result="fail", duration_seconds=1000.0)
        store.write(key_of("d"), 2, later)
        store.write(key_of("e"), 1, make_record(key=key_of("e"), unit_id=GIT_OPS))
        store.write(key_of("f"), 1, make_record(key=key_of("f"), unit_id=GIT_OPS))
        store.write(key_of("7"), 1, make_record(key=key_of("7"), unit_id=GIT_OPS, tier="fast"))
        first = self.unit_file(FIRST)
        append_marker(first, key_of("a"), duration=1000.0)
        append_marker(first, key_of("a"), duration=1000.0, cached=True)
        append_marker(first, key_of("a"), duration=1000.0, cached=True)
        append_marker(first, key_of("b"), duration=536.0)
        append_marker(self.unit_file(SECOND), key_of("c"), duration=100.0)


@pytest.fixture
def make_scene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Scene]:
    """A workspace of four units (two in progress, one done, one declined) and a log that claims them.

    ``EX-F1-S1-T1`` is claimed twice, 41 minutes and 20 minutes before the frozen now, ``EX-F1-S1-T2`` 10 minutes
    before it, and ``EX-F1-S1-T3`` 41 minutes before it and done.
    """

    def make(*, populate: bool = True, **configuration: Any) -> Scene:
        workspace = surfaces.build_workspace(tmp_path / "workspace")
        prepared = VerificationWorkspace(workspace=workspace, repo=tmp_path)
        for unit, status in ((SECOND, "in-progress"), (THIRD, "done"), (DECLINED, "declined")):
            add_a_unit(prepared, unit, status=status)
        log = workspace.root / "orchestrator.log"
        log.write_text(
            "\n".join(
                [
                    log_line("2026-03-05T11:19:00Z", FIRST, "in-progress"),
                    log_line("2026-03-05T11:19:00Z", THIRD, "in-progress"),
                    log_line("2026-03-05T11:40:00Z", FIRST, "in-progress"),
                    log_line("2026-03-05T11:50:00Z", SECOND, "in-progress"),
                    log_line("2026-03-05T11:55:00Z", THIRD, "done"),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        monkeypatch.delenv("DEVBENCH_ORCHESTRATOR_SESSION_ID", raising=False)
        monkeypatch.setattr("devbench.reporting.report.WORKSPACE_ROOT", workspace.root)
        monkeypatch.setattr("devbench.reporting.report.BACKLOG_ROOT", workspace.root / "backlog")
        monkeypatch.setattr("devbench.reporting.report.BACKLOG_INDEX", workspace.root / "BACKLOG.md")
        monkeypatch.setattr("devbench.reporting.report.datetime", FrozenClock)
        monkeypatch.setattr("devbench.cli.datetime", FrozenClock)
        scene = Scene(prepared, log, workspace.config_file.read_text(encoding="utf-8"), monkeypatch)
        scene.configure(**configuration)
        if populate:
            scene.populate()
        return scene

    return make


TOTALS = f"{TOTALS_LABEL}full-tier runs 5, cache hits 2 of 5 (40%), minutes saved 33.3, disagreements 1"
WARNING = f"{WARNING_LABEL}{FIRST} 62.4% of 41.0 min (limit 50%)"
PANEL = [
    "",
    VERIFICATION_REPORT_PANEL_HEADING,
    f"  - {FIRST}: full-tier runs 2, cache hits 2 of 4 (50%), suite wait 25.6 min, saved 33.3 min",
    f"  - {SECOND}: full-tier runs 1, cache hits 0 of 1 (0%), suite wait 1.7 min, saved 0.0 min",
    "  - git-ops (commit checks): full-tier runs 2",
]


def rows_of(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith((TOTALS_LABEL, WARNING_LABEL))]


def only_the_first_unit() -> ScopeFilter:
    return ScopeFilter(include=[FIRST], exclude=[], expanded_ids={FIRST})


def test_with_data_the_report_has_the_totals_row_the_warning_row_and_the_panel(
    make_scene: Callable[..., Scene],
) -> None:
    lines = make_scene().lines()

    assert rows_of(lines) == [TOTALS, WARNING]
    start = lines.index(VERIFICATION_REPORT_PANEL_HEADING) - 1
    assert lines[start : start + len(PANEL)] == PANEL


def test_a_finished_unit_is_in_the_totals_and_in_neither_the_panel_nor_the_warning_row(
    make_scene: Callable[..., Scene],
) -> None:
    lines = make_scene().lines()

    assert [line for line in lines if THIRD in line and ("suite wait" in line or "% of" in line)] == []
    assert "full-tier runs 5," in rows_of(lines)[0]


def test_the_rows_come_right_after_the_existing_rows_and_before_the_table(make_scene: Callable[..., Scene]) -> None:
    scene = make_scene()
    scene.log.write_text(
        scene.log.read_text(encoding="utf-8")
        + "2026-03-05T11:56:00Z [devbench.cli] INFO [ORCHESTRATOR_TRANSPORT_RESTART] attempt=1 max=5\n",
        encoding="utf-8",
    )
    with scene.unit_file(FIRST).open("a", encoding="utf-8") as handle:
        handle.write("\n[2026-03-05 11:30 UTC] [judge/doc_review] [REVIEW_FAIL] round 1\n")

    lines = scene.lines()

    assert lines[1].startswith("Transport restarts")
    assert lines[2].startswith("Review rejections")
    assert lines[3:5] == [TOTALS, WARNING]
    assert lines[5] == ""


def test_the_panel_comes_after_the_declined_listing_and_before_the_closing_line(
    make_scene: Callable[..., Scene],
) -> None:
    lines = make_scene().lines()

    declined = [index for index, line in enumerate(lines) if line.startswith("Declined (")]
    heading = lines.index(VERIFICATION_REPORT_PANEL_HEADING)
    assert len(declined) == 1 and declined[0] < heading
    assert lines[heading - 1 :][: len(PANEL)] == PANEL
    assert heading - 1 + len(PANEL) == len(lines) - 2
    assert lines[-2] == ""


def test_with_no_share_there_is_no_warning_row_and_the_totals_and_the_panel_stay(
    make_scene: Callable[..., Scene],
) -> None:
    lines = make_scene(share=None).lines()

    assert rows_of(lines) == [TOTALS]
    assert VERIFICATION_REPORT_PANEL_HEADING in lines


def test_the_first_claim_of_a_unit_is_its_earliest_not_its_latest(make_scene: Callable[..., Scene]) -> None:
    lines = make_scene().lines()

    assert f"{FIRST} 62.4% of 41.0 min" in rows_of(lines)[1]


@pytest.mark.parametrize(("seconds", "warned"), [(299.5, False), (300.0, False), (300.5, True)])
def test_a_unit_is_over_the_share_only_when_its_wait_is_strictly_more_than_the_share_of_its_time(
    make_scene: Callable[..., Scene], seconds: float, warned: bool
) -> None:
    scene = make_scene(populate=False)
    scene.store().write(key_of("a"), 1, make_record(key=key_of("a"), unit_id=SECOND, duration_seconds=seconds))

    lines = scene.lines()

    assert [row for row in rows_of(lines) if row.startswith(WARNING_LABEL)] == (
        [f"{WARNING_LABEL}{SECOND} {100 * seconds / 600:.1f}% of 10.0 min (limit 50%)"] if warned else []
    )


def test_a_scoped_report_counts_its_own_units_and_has_no_commit_line(make_scene: Callable[..., Scene]) -> None:
    scene = make_scene()
    lines = scene.lines(scope_filter=only_the_first_unit())

    assert rows_of(lines) == [
        f"{TOTALS_LABEL}full-tier runs 2, cache hits 2 of 4 (50%), minutes saved 33.3, disagreements 0",
        WARNING,
    ]
    assert [line for line in lines if "commit checks" in line] == []
    assert [line for line in lines if line.startswith(f"  - {SECOND}")] == []
    assert [line for line in lines if line.startswith(f"  - {FIRST}")] != []


def test_a_session_filtered_report_has_no_commit_line_either(make_scene: Callable[..., Scene]) -> None:
    scene = make_scene()
    with scene.unit_file(FIRST).open("a", encoding="utf-8") as handle:
        handle.write("\n[2026-03-05 11:19 UTC] [agent/orchestrator] [WU_CLAIMED] session=alpha\n")

    lines = scene.lines(session_name="alpha")

    assert rows_of(lines)[0].startswith(f"{TOTALS_LABEL}full-tier runs 2,")
    assert [line for line in lines if "commit checks" in line] == []


def test_a_disagreement_of_a_key_that_holds_no_record_of_a_shown_unit_is_not_counted(
    make_scene: Callable[..., Scene],
) -> None:
    scene = make_scene()
    store = scene.store()
    store.write(key_of("6"), 1, make_record(key=key_of("6"), unit_id=GIT_OPS))
    store.write(key_of("6"), 2, make_record(key=key_of("6"), sequence=2, unit_id=GIT_OPS, result="fail"))

    scoped = scene.lines(scope_filter=only_the_first_unit())
    unscoped = scene.lines()

    assert "disagreements 0" in rows_of(scoped)[0]
    assert "disagreements 2" in rows_of(unscoped)[0]


def test_with_a_since_time_the_rows_stay_and_the_panel_is_left_out(make_scene: Callable[..., Scene]) -> None:
    lines = make_scene().lines(since=datetime(2026, 3, 5, 11, 0, tzinfo=UTC))

    assert rows_of(lines) == [TOTALS, WARNING]
    assert VERIFICATION_REPORT_PANEL_HEADING not in lines


OFF = {
    "no-section": {"section": False},
    "disabled-with-tiers": {"enabled": False},
}


@pytest.mark.parametrize("configured", OFF)
def test_with_no_repository_enabled_nothing_is_read_and_the_text_is_that_of_the_report_without_the_feature(
    make_scene: Callable[..., Scene], configured: str
) -> None:
    scene = make_scene(**OFF[configured])

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("a record, a store or a unit's figures were read")

    with (
        mock.patch("devbench.reporting.report.read_store", refuse),
        mock.patch("devbench.reporting.report.report_figures", refuse),
        mock.patch("devbench.reporting.report.RecordStore", refuse),
        mock.patch("devbench.verification.store.RecordStore.keys", refuse),
        mock.patch("devbench.verification.store.RecordStore.read_all", refuse),
        mock.patch("devbench.verification.stats.read_unit_markers", refuse),
    ):
        text = scene.report()

    assert rows_of(text.splitlines()) == []
    assert VERIFICATION_REPORT_PANEL_HEADING not in text
    assert text == scene.report()


def test_with_a_repository_enabled_and_no_data_the_text_is_the_text_without_the_feature(
    make_scene: Callable[..., Scene],
) -> None:
    scene = make_scene(populate=False)

    on = scene.report()
    scene.configure(enabled=False)
    off = scene.report()

    assert on == off


def test_the_text_without_the_feature_does_not_depend_on_what_is_on_disk(make_scene: Callable[..., Scene]) -> None:
    scene = make_scene(populate=False, enabled=False)
    before = scene.report()

    scene.populate()

    assert scene.report() == before


def test_a_key_directory_that_cannot_be_read_and_a_pipe_do_not_end_the_report_and_are_counted(
    make_scene: Callable[..., Scene],
) -> None:
    scene = make_scene()
    broken = scene.prepared.records / key_of("8")
    broken.mkdir()
    (broken / "0001.json").write_text("not a record", encoding="utf-8")
    piped = scene.prepared.records / key_of("9")
    piped.mkdir()
    make_a_pipe(piped / "0001.json")

    with bounded():
        lines = scene.lines()

    assert rows_of(lines)[0] == f"{TOTALS}, unreadable key directories 2"
    assert VERIFICATION_REPORT_PANEL_HEADING in lines


def a_record_text_ending_at(ended_at: str) -> bytes:
    return json.dumps(make_record(key=key_of("8"), ended_at=ended_at).to_document()).encode()


HOSTILE_FILES: dict[str, bytes] = {
    "nested-arrays": b"[" * 100000,
    "nested-arrays-at-the-cap": b"[" * VERIFICATION_RECORD_READ_MAX_BYTES,
    "ended-at-year-1": a_record_text_ending_at("0001-01-01T00:00:00+23:59"),
    "ended-at-year-9999": a_record_text_ending_at("9999-12-31T23:59:59-23:59"),
}


@pytest.mark.parametrize("content", HOSTILE_FILES.values(), ids=HOSTILE_FILES)
def test_a_key_directory_with_hostile_content_is_counted_in_the_totals_and_the_report_goes_on(
    make_scene: Callable[..., Scene], content: bytes
) -> None:
    scene = make_scene()
    broken = scene.prepared.records / key_of("8")
    broken.mkdir()
    (broken / "0001.json").write_bytes(content)

    lines = scene.lines()

    assert rows_of(lines)[0] == f"{TOTALS}, unreadable key directories 1"
    assert VERIFICATION_REPORT_PANEL_HEADING in lines


def test_durations_of_any_size_give_an_entry_in_the_warning_row_and_no_error(make_scene: Callable[..., Scene]) -> None:
    scene = make_scene(populate=False)
    for letter in "ab":
        record = make_record(key=key_of(letter), unit_id=SECOND, duration_seconds=10**306)
        scene.store().write(key_of(letter), 1, record)

    warnings = [row for row in rows_of(scene.lines()) if row.startswith(WARNING_LABEL)]

    assert len(warnings) == 1
    assert warnings[0].startswith(f"{WARNING_LABEL}{SECOND} ")
    assert warnings[0].endswith(" of 10.0 min (limit 50%)")


ACTIVE_STATUSES = {"In Progress", "In Review", "Blocked", "Hold"}


@pytest.mark.parametrize("status", list(WorkUnitStatus), ids=lambda status: status.name.lower())
def test_a_unit_is_in_the_panel_and_the_warning_row_exactly_when_its_status_is_active(
    make_scene: Callable[..., Scene], status: WorkUnitStatus
) -> None:
    unit = "EX-F1-S1-T5"
    scene = make_scene(populate=False)
    add_a_unit(scene.prepared, unit, status=status.value.lower().replace(" ", "-"))
    claim = log_line("2026-03-05T11:50:00Z", unit, "in-progress")
    scene.log.write_text(scene.log.read_text(encoding="utf-8") + claim + "\n", encoding="utf-8")
    scene.store().write(key_of("a"), 1, make_record(key=key_of("a"), unit_id=unit, duration_seconds=1000.0))

    lines = scene.lines()

    in_the_panel = [line for line in lines if line.startswith(f"  - {unit}: full-tier")]
    in_the_warning_row = [row for row in rows_of(lines) if row.startswith(WARNING_LABEL) and unit in row]
    expected = int(status.value in ACTIVE_STATUSES)
    assert (len(in_the_panel), len(in_the_warning_row)) == (expected, expected)


def report_with_the_file_of(scene: Scene, unit_id: str, unreadable: Path) -> list[str]:
    """The lines of the report when the index says that the file of ``unit_id`` is ``unreadable``."""
    parse_index = BacklogParser.parse_index

    def parse_index_with_another_file(parser: BacklogParser) -> list[WorkUnit]:
        return [
            dataclasses.replace(unit, file_path=unreadable) if unit.id == unit_id else unit
            for unit in parse_index(parser)
        ]

    with mock.patch.object(BacklogParser, "parse_index", parse_index_with_another_file):
        return scene.lines()


def test_a_unit_file_that_cannot_be_read_has_no_markers_and_does_not_end_the_report(
    make_scene: Callable[..., Scene],
) -> None:
    scene = make_scene()

    lines = report_with_the_file_of(scene, SECOND, scene.root / "backlog")

    assert f"{TOTALS_LABEL}full-tier runs 5, cache hits 2 of 4 (50%)," in rows_of(lines)[0]
    assert [line for line in lines if line.startswith(f"  - {SECOND}: full-tier")] == [
        f"  - {SECOND}: full-tier runs 1, cache hits 0 of 0, suite wait 1.7 min, saved 0.0 min"
    ]


def test_a_unit_file_that_is_not_text_does_not_end_the_report(make_scene: Callable[..., Scene]) -> None:
    scene = make_scene()
    not_text = scene.root / "not-text.md"
    not_text.write_bytes(b"\xff\xfe")

    lines = report_with_the_file_of(scene, THIRD, not_text)

    assert rows_of(lines) == [TOTALS, WARNING]
