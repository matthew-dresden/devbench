"""The figures that the verification records and the markers in the units give, and the listing of them.

Everything here reads plain values and returns plain values, so ``report``, ``verification-runs`` and the warning of
``run-verification`` share one set of functions. Nothing is computed twice, nothing here prints, and no clock is read:
the callers pass ``now``.

A record is exact: it is one attempt, written once, with the unit that made it. A marker is a line in a unit's comments
that ``run-verification`` appends for every answer it gives, so it is the only trace of a cached answer, and of the time
that a caller waited. A marker is a convenience, not evidence, so a line counts only when it matches the marker
template in full, anchored at its start, with numbers that are finite, a time that parses and a key that names exactly
one key directory that holds a record of the marker's tier. Any other line is not counted and raises nothing.
"""

from __future__ import annotations

import json
import math
import re
import string
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property

from devbench.comment_time import audit_timestamp_to_utc
from devbench.config_loader import RuntimeConfig, get_effective_verification
from devbench.constants import (
    COMMENT_AGENT_TEMPLATE,
    COMMENTS_SECTION_HEADER,
    PERCENT_MULTIPLIER,
    SECONDS_PER_MINUTE,
    VERIFICATION_BUDGET_WARNING_TEMPLATE,
    VERIFICATION_COMMIT_CHECK_UNIT_ID,
    VERIFICATION_KEY_DISPLAY_LENGTH,
    VERIFICATION_LISTING_LINE_TEMPLATE,
    VERIFICATION_LISTING_NONE,
    VERIFICATION_LISTING_TIME_FORMAT,
    VERIFICATION_MARKER_TAG,
    VERIFICATION_MARKER_TEMPLATE,
    VERIFICATION_PROVENANCE_ABORTED,
    VERIFICATION_PROVENANCE_CACHED,
    VERIFICATION_PROVENANCE_RAN,
    VERIFICATION_RESULT_ABORTED,
    VERIFICATION_RESULT_FAIL,
    VERIFICATION_RESULT_PASS,
    VERIFICATION_RESULTS,
    VERIFICATION_SEQUENCE_WIDTH,
    VERIFICATION_TIER_FULL,
    VERIFICATION_TIERS,
)
from devbench.verification.store import UNTRUSTED_CONTENT_ERRORS, RecordStore, StoredRecord

_MARKER_AUTHOR = "orchestrator"
_NUMBER = r"\d+(?:\.\d+)?"
_MARKER_FIELDS = {
    "tag": re.escape(VERIFICATION_MARKER_TAG),
    "key": rf"(?P<key>[0-9a-f]{{{VERIFICATION_KEY_DISPLAY_LENGTH}}})",
    "tier": "(?P<tier>" + "|".join(map(re.escape, VERIFICATION_TIERS)) + ")",
    "result": "(?P<result>" + "|".join(map(re.escape, VERIFICATION_RESULTS)) + ")",
    "duration": rf"(?P<duration>{_NUMBER})",
    "cached": "(?P<cached>true|false)",
    "waited": rf"(?P<waited>{_NUMBER})",
}


def _marker_line_pattern() -> re.Pattern[str]:
    """The pattern of one whole comment line that holds a marker, built from the templates that write it."""
    body = "".join(
        re.escape(literal) + (_MARKER_FIELDS[field] if field is not None else "")
        for literal, field, _, _ in string.Formatter().parse(VERIFICATION_MARKER_TEMPLATE)
    )
    line = "".join(
        re.escape(literal)
        + {
            "timestamp": r"(?P<time>\d{4}-\d{2}-\d{2} \d{2}:\d{2}) (?P<zone>[A-Za-z0-9_+\-]+)",
            "name": re.escape(_MARKER_AUTHOR),
            "message": body,
        }.get(field or "", "")
        for literal, field, _, _ in string.Formatter().parse(COMMENT_AGENT_TEMPLATE.rstrip("\n"))
    )
    return re.compile(line)


_MARKER_LINE = _marker_line_pattern()


@dataclass(frozen=True)
class StoreContents:
    """What the records directory holds: the records of every key directory that could be read, and what could not.

    Attributes:
        records: The records of each readable key directory, by key, oldest first.
        unreadable_keys: The key directories that were skipped because something in them could not be read.
        root_unreadable: Whether the records directory itself could not be listed, which counts as one unreadable
            directory.
    """

    records: Mapping[str, tuple[StoredRecord, ...]]
    unreadable_keys: tuple[str, ...] = ()
    root_unreadable: bool = False

    @property
    def unreadable(self) -> int:
        return len(self.unreadable_keys) + int(self.root_unreadable)

    @cached_property
    def _keys_by_prefix(self) -> dict[str, list[str]]:
        by_prefix: dict[str, list[str]] = {}
        for key in (*self.records, *self.unreadable_keys):
            by_prefix.setdefault(key[:VERIFICATION_KEY_DISPLAY_LENGTH], []).append(key)
        return by_prefix

    @cached_property
    def _records_by_unit(self) -> dict[str, list[StoredRecord]]:
        by_unit: dict[str, list[StoredRecord]] = {}
        for stored_records in self.records.values():
            for stored in stored_records:
                by_unit.setdefault(stored.record.unit_id, []).append(stored)
        return by_unit

    def records_of(self, unit_id: str) -> list[StoredRecord]:
        """Every record that ``unit_id`` made, in any tier and with any result."""
        return self._records_by_unit.get(unit_id, [])

    def resolve(self, prefix: str, tier: str) -> str | None:
        """The key that ``prefix`` names, when it names exactly one key directory and a record of ``tier`` is in it."""
        candidates = self._keys_by_prefix.get(prefix, [])
        if len(candidates) != 1:
            return None
        key = candidates[0]
        return key if any(stored.record.tier == tier for stored in self.records.get(key, ())) else None


def _ended_at(stored: StoredRecord) -> datetime:
    """The time a record ended, in UTC.

    Raises:
        ValueError: The record's ``ended_at`` is not an ISO 8601 time with a UTC offset.
        OverflowError: The time cannot be converted to UTC.
    """
    ended = datetime.fromisoformat(stored.record.ended_at)
    if ended.utcoffset() is None:
        raise ValueError("ended_at names no UTC offset")
    return ended.astimezone(UTC)


def read_store(store: RecordStore) -> StoreContents:
    """Read every key directory of ``store`` without trusting what a user may have put in it.

    A key directory with a file that is not a regular record, is too large, is corrupt or holds a time that does not
    parse is dropped as a whole and counted; nothing here raises for the content of the directory.
    """
    try:
        names = store.keys()
    except OSError:
        return StoreContents(records={}, root_unreadable=True)
    records: dict[str, tuple[StoredRecord, ...]] = {}
    unreadable: list[str] = []
    for name in names:
        try:
            stored = store.read_all(name, bounded=True)
            for item in stored:
                _ended_at(item)
        except UNTRUSTED_CONTENT_ERRORS:
            unreadable.append(name)
        else:
            records[name] = tuple(stored)
    return StoreContents(records=records, unreadable_keys=tuple(unreadable))


def enabled_repos(runtime_config: RuntimeConfig) -> list[str]:
    """The configured repositories that verification is effectively enabled for, sorted."""
    return [repo for repo in sorted(runtime_config.repos) if get_effective_verification(repo, runtime_config).enabled]


@dataclass(frozen=True)
class Marker:
    """One valid marker of a unit's comments, with the key it names resolved to the whole key."""

    key: str
    tier: str
    result: str
    duration_seconds: float
    cached: bool
    waited_seconds: float
    when: datetime


def _finite(text: str) -> float | None:
    number = float(text)
    return number if math.isfinite(number) else None


def read_unit_markers(text: str, contents: StoreContents) -> list[Marker]:
    """The valid markers in the comments of a unit file whose text is ``text``, in file order.

    Only the lines after the line ``## Comments`` are read, and a line counts when it matches the template in full.
    """
    if VERIFICATION_MARKER_TAG not in text:
        return []
    lines = text.split("\n")
    if COMMENTS_SECTION_HEADER not in lines:
        return []
    markers = []
    for line in lines[lines.index(COMMENTS_SECTION_HEADER) + 1 :]:
        if (match := _MARKER_LINE.fullmatch(line)) is None:
            continue
        duration, waited = _finite(match["duration"]), _finite(match["waited"])
        try:
            when = audit_timestamp_to_utc(match["time"], match["zone"])
        except (ValueError, OverflowError):
            continue
        key = contents.resolve(match["key"], match["tier"])
        if duration is None or waited is None or key is None:
            continue
        markers.append(Marker(key, match["tier"], match["result"], duration, match["cached"] == "true", waited, when))
    return markers


@dataclass(frozen=True)
class UnitFigures:
    """The figures of one unit, from its records and its markers.

    Attributes:
        runs: The full-tier records the unit made, aborted ones included: each is one attempt.
        hits: The valid markers of the full tier that say the answer was cached.
        answered: The valid markers of the full tier, cached or not.
        wait_seconds: The records' durations in any tier plus the waits of the markers in any tier: consumer-seconds,
            so callers that wait at the same time each count in full.
        saved_seconds: The durations that the cached full-tier markers served.
        records: How many records of any tier the unit made.
        markers: How many valid markers the unit holds.
    """

    runs: int
    hits: int
    answered: int
    wait_seconds: float
    saved_seconds: float
    records: int
    markers: int

    @property
    def wait_minutes(self) -> float:
        return self.wait_seconds / SECONDS_PER_MINUTE

    @property
    def saved_minutes(self) -> float:
        return self.saved_seconds / SECONDS_PER_MINUTE

    @property
    def has_evidence(self) -> bool:
        return bool(self.records or self.markers)


def unit_figures(unit_id: str, contents: StoreContents, markers: Sequence[Marker]) -> UnitFigures:
    """The figures of ``unit_id``: ``markers`` are the valid markers of its own file."""
    made = contents.records_of(unit_id)
    full_markers = [marker for marker in markers if marker.tier == VERIFICATION_TIER_FULL]
    cached = [marker for marker in full_markers if marker.cached]
    return UnitFigures(
        runs=sum(1 for stored in made if stored.record.tier == VERIFICATION_TIER_FULL),
        hits=len(cached),
        answered=len(full_markers),
        wait_seconds=sum(float(stored.record.duration_seconds) for stored in made)
        + sum(marker.waited_seconds for marker in markers),
        saved_seconds=sum(marker.duration_seconds for marker in cached),
        records=len(made),
        markers=len(markers),
    )


def hit_percent(hits: int, answered: int) -> int | None:
    """The share of the answers that were cached, as a whole percent; ``None`` when nothing was answered."""
    return round(PERCENT_MULTIPLIER * hits / answered) if answered else None


def disagreeing_sequences(records: Sequence[StoredRecord]) -> frozenset[int]:
    """The sequences of the failing records of one key that come after a passing record of the same key.

    A key is the same repository, tier, tree, commands, key files, exclude and selection, so a pass and a later fail
    mean that the same code state gave two answers. An aborted record is never one side of it.
    """
    passed = [stored.sequence for stored in records if stored.record.result == VERIFICATION_RESULT_PASS]
    if not passed:
        return frozenset()
    first_pass = min(passed)
    return frozenset(
        stored.sequence
        for stored in records
        if stored.record.result == VERIFICATION_RESULT_FAIL and stored.sequence > first_pass
    )


def elapsed_seconds(first_claim: datetime | None, until: datetime) -> float | None:
    """The seconds from the first claim of a unit to ``until``; ``None`` without a claim or when it is not above 0."""
    if first_claim is None:
        return None
    seconds = (until - first_claim).total_seconds()
    return seconds if seconds > 0 else None


def is_over_share(wait_seconds: float, elapsed: float | None, limit: float) -> bool:
    """Whether the wait is strictly more than ``limit`` of ``elapsed``; with no elapsed time it never is."""
    return elapsed is not None and wait_seconds > limit * elapsed


def budget_warning(unit_id: str, wait_seconds: float, elapsed: float | None, limit: float) -> str | None:
    """The warning line of a unit whose suite wait is over its share, or ``None``."""
    if elapsed is None or not is_over_share(wait_seconds, elapsed, limit):
        return None
    return VERIFICATION_BUDGET_WARNING_TEMPLATE.format(
        unit_id=unit_id,
        share_percent=PERCENT_MULTIPLIER * wait_seconds / elapsed,
        wait_minutes=wait_seconds / SECONDS_PER_MINUTE,
        elapsed_minutes=elapsed / SECONDS_PER_MINUTE,
        limit_percent=PERCENT_MULTIPLIER * limit,
    )


@dataclass(frozen=True)
class ReportUnit:
    """What a report knows of one unit that it shows: its id, whether it is active, its file and its first claim."""

    unit_id: str
    active: bool
    text: str | None
    first_claim: datetime | None


@dataclass(frozen=True)
class OverShare:
    """An active unit whose suite wait is over the share, with the numbers of its report entry."""

    unit_id: str
    share_percent: float
    elapsed_minutes: float
    limit_percent: float


@dataclass(frozen=True)
class ReportFigures:
    """Everything the report rows and panel say, as numbers.

    Attributes:
        runs: Full-tier runs of the shown units.
        hits: Cached answers of the shown units, from their markers.
        answered: All answers of the shown units, from their markers.
        saved_minutes: Minutes that the cached answers saved.
        disagreements: Keys with a record of a shown unit (or, unscoped, of the commit label) that disagree.
        unreadable: Key directories that could not be read.
        commit_runs: Full-tier records of the commit check, or ``None`` in a scoped report.
        panel: The active units that have a record or a marker, in the order given, with their figures.
        over: The active units whose suite wait is over the share, in the order given.
    """

    runs: int
    hits: int
    answered: int
    saved_minutes: float
    disagreements: int
    unreadable: int
    commit_runs: int | None
    panel: tuple[tuple[str, UnitFigures], ...]
    over: tuple[OverShare, ...]


def report_figures(
    units: Iterable[ReportUnit],
    contents: StoreContents,
    *,
    unscoped: bool,
    share_limit: float | None,
    now: datetime,
) -> ReportFigures:
    """The figures of a report over ``units``; ``unscoped`` adds the commit label's runs and records."""
    runs = hits = answered = 0
    saved = 0.0
    keys: set[str] = set()
    panel: list[tuple[str, UnitFigures]] = []
    over: list[OverShare] = []
    for unit in units:
        markers = [] if unit.text is None else read_unit_markers(unit.text, contents)
        figures = unit_figures(unit.unit_id, contents, markers)
        runs, hits, answered = runs + figures.runs, hits + figures.hits, answered + figures.answered
        saved += figures.saved_minutes
        keys.update(stored.record.key for stored in contents.records_of(unit.unit_id))
        if not unit.active:
            continue
        if figures.has_evidence:
            panel.append((unit.unit_id, figures))
        elapsed = elapsed_seconds(unit.first_claim, now)
        if (
            share_limit is not None
            and elapsed is not None
            and is_over_share(figures.wait_seconds, elapsed, share_limit)
        ):
            over.append(
                OverShare(
                    unit.unit_id,
                    PERCENT_MULTIPLIER * figures.wait_seconds / elapsed,
                    elapsed / SECONDS_PER_MINUTE,
                    PERCENT_MULTIPLIER * share_limit,
                )
            )
    commit_records = contents.records_of(VERIFICATION_COMMIT_CHECK_UNIT_ID) if unscoped else []
    keys.update(stored.record.key for stored in commit_records)
    return ReportFigures(
        runs=runs,
        hits=hits,
        answered=answered,
        saved_minutes=saved,
        disagreements=sum(1 for key in keys if disagreeing_sequences(contents.records.get(key, ()))),
        unreadable=contents.unreadable,
        commit_runs=(
            sum(1 for stored in commit_records if stored.record.tier == VERIFICATION_TIER_FULL) if unscoped else None
        ),
        panel=tuple(panel),
        over=tuple(over),
    )


def _quoted(value: str) -> str:
    """``value`` as a JSON string with ASCII only: a unit or a repository is free text in a record."""
    return json.dumps(value)


def _listing_line(
    when: datetime,
    provenance: str,
    *,
    tier: str,
    result: str,
    key: str,
    sequence: str,
    duration: float,
    abort_reason: str,
    disagreement: str,
    unit: str,
    repo: str,
) -> str:
    return VERIFICATION_LISTING_LINE_TEMPLATE.format(
        when=when.strftime(VERIFICATION_LISTING_TIME_FORMAT),
        provenance=provenance,
        tier=tier,
        result=result,
        key=key[:VERIFICATION_KEY_DISPLAY_LENGTH],
        sequence=sequence,
        duration=duration,
        abort_reason=abort_reason,
        disagreement=disagreement,
        unit=_quoted(unit),
        repo=_quoted(repo),
    )


def listing_lines(
    contents: StoreContents,
    markers_by_unit: Mapping[str, Sequence[Marker]],
    *,
    repo: str | None = None,
    unit: str | None = None,
) -> list[str]:
    """One line per record and one per valid cached marker, oldest first by the UTC minute.

    Within a minute the records come before the cached answers, then by key, sequence and unit. ``repo`` and ``unit``
    keep the lines whose repository or unit equals them exactly. A cached line names the unit of the file that holds
    its marker, and takes its repository from the records of the key it names.
    """
    entries: list[tuple[tuple[datetime, int, str, int, str], str]] = []
    for key, stored_records in contents.records.items():
        disagreeing = disagreeing_sequences(stored_records)
        for stored in stored_records:
            record = stored.record
            if (repo is not None and record.repo != repo) or (unit is not None and record.unit_id != unit):
                continue
            minute = _ended_at(stored).replace(second=0, microsecond=0)
            line = _listing_line(
                minute,
                VERIFICATION_PROVENANCE_ABORTED
                if record.result == VERIFICATION_RESULT_ABORTED
                else VERIFICATION_PROVENANCE_RAN,
                tier=record.tier,
                result=record.result,
                key=key,
                sequence=f"{stored.sequence:0{VERIFICATION_SEQUENCE_WIDTH}d}",
                duration=record.duration_seconds,
                abort_reason=record.abort_reason or VERIFICATION_LISTING_NONE,
                disagreement=str(stored.sequence in disagreeing).lower(),
                unit=record.unit_id,
                repo=record.repo,
            )
            entries.append(((minute, 0, key, stored.sequence, record.unit_id), line))
    for unit_id, markers in markers_by_unit.items():
        if unit is not None and unit_id != unit:
            continue
        for marker in markers:
            if not marker.cached:
                continue
            marker_repo = contents.records[marker.key][0].record.repo
            if repo is not None and marker_repo != repo:
                continue
            minute = marker.when.replace(second=0, microsecond=0)
            line = _listing_line(
                minute,
                VERIFICATION_PROVENANCE_CACHED,
                tier=marker.tier,
                result=marker.result,
                key=marker.key,
                sequence=VERIFICATION_LISTING_NONE,
                duration=marker.duration_seconds,
                abort_reason=VERIFICATION_LISTING_NONE,
                disagreement=VERIFICATION_LISTING_NONE,
                unit=unit_id,
                repo=marker_repo,
            )
            entries.append(((minute, 1, marker.key, 0, unit_id), line))
    return [line for _, line in sorted(entries, key=lambda entry: entry[0])]
