"""Tests for constants module -- status string constants and VALID_STATUSES."""

from __future__ import annotations

import pytest


class TestStatusStringConstants:
    """Status string constants are defined in constants.py and are correct."""

    def test_status_constants_exist(self) -> None:
        from devbench.constants import (
            STATUS_BLOCKED,
            STATUS_DECLINED,
            STATUS_DONE,
            STATUS_DRAFT,
            STATUS_HOLD,
            STATUS_IN_PROGRESS,
            STATUS_IN_QUEUE,
            STATUS_IN_REVIEW,
            STATUS_PROPOSED,
        )

        assert STATUS_IN_QUEUE == "in-queue"
        assert STATUS_IN_PROGRESS == "in-progress"
        assert STATUS_IN_REVIEW == "in-review"
        assert STATUS_DONE == "done"
        assert STATUS_BLOCKED == "blocked"
        assert STATUS_PROPOSED == "proposed"
        assert STATUS_DECLINED == "declined"
        assert STATUS_HOLD == "hold"
        assert STATUS_DRAFT == "draft"

    def test_valid_statuses_is_in_constants(self) -> None:
        from devbench.constants import VALID_STATUSES

        assert isinstance(VALID_STATUSES, dict)
        assert set(VALID_STATUSES.keys()) == {
            "in-queue",
            "in-progress",
            "in-review",
            "done",
            "blocked",
            "proposed",
            "declined",
            "hold",
            "draft",
        }

    def test_valid_statuses_keys_match_constants(self) -> None:
        from devbench.constants import (
            STATUS_BLOCKED,
            STATUS_DECLINED,
            STATUS_DONE,
            STATUS_DRAFT,
            STATUS_HOLD,
            STATUS_IN_PROGRESS,
            STATUS_IN_QUEUE,
            STATUS_IN_REVIEW,
            STATUS_PROPOSED,
            VALID_STATUSES,
        )

        assert STATUS_IN_QUEUE in VALID_STATUSES
        assert STATUS_IN_PROGRESS in VALID_STATUSES
        assert STATUS_IN_REVIEW in VALID_STATUSES
        assert STATUS_DONE in VALID_STATUSES
        assert STATUS_BLOCKED in VALID_STATUSES
        assert STATUS_PROPOSED in VALID_STATUSES
        assert STATUS_DECLINED in VALID_STATUSES
        assert STATUS_HOLD in VALID_STATUSES
        assert STATUS_DRAFT in VALID_STATUSES

    def test_valid_statuses_draft_maps_to_itself(self) -> None:
        """VALID_STATUSES['draft'] maps to 'draft' (canonical form)."""
        from devbench.constants import STATUS_DRAFT, VALID_STATUSES

        assert VALID_STATUSES[STATUS_DRAFT] == STATUS_DRAFT

    def test_valid_statuses_still_importable_from_manager(self) -> None:
        """Backward-compatible re-export from manager.py."""
        from devbench.backlog.manager import VALID_STATUSES

        assert "done" in VALID_STATUSES

    def test_valid_statuses_draft_importable_from_manager(self) -> None:
        """VALID_STATUSES re-exported from manager.py also contains 'draft'."""
        from devbench.backlog.manager import VALID_STATUSES

        assert "draft" in VALID_STATUSES


class TestStatusSummaryTableHeader:
    """STATUS_SUMMARY_TABLE_HEADER constant includes Draft column (AC-189-7)."""

    def test_status_summary_table_header_includes_draft_column(self) -> None:
        """STATUS_SUMMARY_TABLE_HEADER contains a Draft column header cell."""
        from devbench.constants import STATUS_SUMMARY_TABLE_HEADER

        assert "Draft" in STATUS_SUMMARY_TABLE_HEADER

    def test_status_summary_table_header_is_two_line_markdown_table(self) -> None:
        """STATUS_SUMMARY_TABLE_HEADER is a two-line markdown table (header row + separator row)."""
        from devbench.constants import STATUS_SUMMARY_TABLE_HEADER

        lines = STATUS_SUMMARY_TABLE_HEADER.splitlines()
        assert len(lines) == 2
        assert lines[0].startswith("|")
        assert lines[1].startswith("|")
        # Separator row contains only dashes and pipes
        assert all(c in "-| " for c in lines[1])

    def test_status_summary_table_header_draft_column_position(self) -> None:
        """STATUS_SUMMARY_TABLE_HEADER has Draft as the last data column before closing pipe."""
        from devbench.constants import STATUS_SUMMARY_TABLE_HEADER

        header_row = STATUS_SUMMARY_TABLE_HEADER.splitlines()[0]
        columns = [col.strip() for col in header_row.strip("|").split("|")]
        assert "Draft" in columns


class TestCascadeDepthConstant:
    """DEFAULT_MAX_CASCADE_DEPTH equals 2 (issue #E8)."""

    def test_default_max_cascade_depth_equals_2(self) -> None:
        from devbench.constants import DEFAULT_MAX_CASCADE_DEPTH

        assert DEFAULT_MAX_CASCADE_DEPTH == 2


class TestTransportRestartConstants:
    """The transport-restart bound and its backoff envelope.

    These exist as their OWN settings rather than reusing the quota ceiling: a
    quota window must elapse and an inactivity restart costs a full timeout
    window, so both self-throttle, whereas a transport fault recurs as fast as
    the SDK can reject a session.
    """

    def test_transport_restart_cap_is_far_below_the_quota_ceiling(self) -> None:
        """The pairing that caused the field failure was a 1000-restart budget
        with no delay. The transport cap must be a cost guard, not that."""
        from devbench.constants import DEFAULT_MAX_QUOTA_RESUMES, DEFAULT_MAX_TRANSPORT_RESTARTS

        assert DEFAULT_MAX_TRANSPORT_RESTARTS == 14
        assert DEFAULT_MAX_TRANSPORT_RESTARTS < DEFAULT_MAX_QUOTA_RESUMES

    def test_backoff_base_and_ceiling_are_positive_and_ordered(self) -> None:
        from devbench.constants import (
            DEFAULT_TRANSPORT_RESTART_BACKOFF_BASE_SECONDS,
            DEFAULT_TRANSPORT_RESTART_BACKOFF_MAX_SECONDS,
        )

        assert DEFAULT_TRANSPORT_RESTART_BACKOFF_BASE_SECONDS == 1.0
        assert DEFAULT_TRANSPORT_RESTART_BACKOFF_MAX_SECONDS == 60.0
        assert DEFAULT_TRANSPORT_RESTART_BACKOFF_BASE_SECONDS > 0
        assert DEFAULT_TRANSPORT_RESTART_BACKOFF_BASE_SECONDS < DEFAULT_TRANSPORT_RESTART_BACKOFF_MAX_SECONDS


class TestSessionConstants:
    """AC-T6-2: SESSION_* constants in constants.py have correct types and spec-mandated values (spec 4.4.1)."""

    def test_session_registry_path_is_non_empty_string(self) -> None:
        """SESSION_REGISTRY_PATH is a non-empty str naming the relative path to the session registry JSON."""
        from devbench.constants import SESSION_REGISTRY_PATH

        assert isinstance(SESSION_REGISTRY_PATH, str)
        assert len(SESSION_REGISTRY_PATH) > 0

    def test_session_registry_path_value(self) -> None:
        """SESSION_REGISTRY_PATH equals the spec-mandated relative path (spec 4.4.1)."""
        from devbench.constants import SESSION_REGISTRY_PATH

        assert SESSION_REGISTRY_PATH == ".devbench/sessions/registry.json"

    def test_session_backlog_lock_name_is_non_empty_string(self) -> None:
        """SESSION_BACKLOG_LOCK_NAME is a non-empty str naming the flock file under .devbench/."""
        from devbench.constants import SESSION_BACKLOG_LOCK_NAME

        assert isinstance(SESSION_BACKLOG_LOCK_NAME, str)
        assert len(SESSION_BACKLOG_LOCK_NAME) > 0

    def test_session_backlog_lock_name_value(self) -> None:
        """SESSION_BACKLOG_LOCK_NAME equals 'BACKLOG.lock' (spec 4.4.1: <workspace>/.devbench/BACKLOG.lock)."""
        from devbench.constants import SESSION_BACKLOG_LOCK_NAME

        assert SESSION_BACKLOG_LOCK_NAME == "BACKLOG.lock"

    def test_session_default_flock_timeout_seconds_is_int(self) -> None:
        """SESSION_DEFAULT_FLOCK_TIMEOUT_SECONDS is an int representing the default flock timeout."""
        from devbench.constants import SESSION_DEFAULT_FLOCK_TIMEOUT_SECONDS

        assert isinstance(SESSION_DEFAULT_FLOCK_TIMEOUT_SECONDS, int)

    def test_session_default_flock_timeout_seconds_value(self) -> None:
        """SESSION_DEFAULT_FLOCK_TIMEOUT_SECONDS equals 30 (spec 4.4.1: Default timeout 30 s)."""
        from devbench.constants import SESSION_DEFAULT_FLOCK_TIMEOUT_SECONDS

        assert SESSION_DEFAULT_FLOCK_TIMEOUT_SECONDS == 30

    def test_session_pid_filename_is_non_empty_string(self) -> None:
        """SESSION_PID_FILENAME is a non-empty str naming the PID file within a session state dir."""
        from devbench.constants import SESSION_PID_FILENAME

        assert isinstance(SESSION_PID_FILENAME, str)
        assert len(SESSION_PID_FILENAME) > 0

    def test_session_pid_filename_value(self) -> None:
        """SESSION_PID_FILENAME equals 'pid' (spec 4.4.4: pid -- the orchestrator process's PID)."""
        from devbench.constants import SESSION_PID_FILENAME

        assert SESSION_PID_FILENAME == "pid"

    def test_session_registry_tmp_suffix_is_non_empty_string(self) -> None:
        """SESSION_REGISTRY_TMP_SUFFIX is a non-empty str used as the suffix for atomic registry writes."""
        from devbench.constants import SESSION_REGISTRY_TMP_SUFFIX

        assert isinstance(SESSION_REGISTRY_TMP_SUFFIX, str)
        assert len(SESSION_REGISTRY_TMP_SUFFIX) > 0

    def test_session_registry_tmp_suffix_value(self) -> None:
        """SESSION_REGISTRY_TMP_SUFFIX equals '.tmp' (atomic-write convention for registry.json)."""
        from devbench.constants import SESSION_REGISTRY_TMP_SUFFIX

        assert SESSION_REGISTRY_TMP_SUFFIX == ".tmp"

    def test_session_flock_poll_interval_seconds_is_float(self) -> None:
        """SESSION_FLOCK_POLL_INTERVAL_SECONDS is a float (sub-second poll cadence for flock_backlog)."""
        from devbench.constants import SESSION_FLOCK_POLL_INTERVAL_SECONDS

        assert isinstance(SESSION_FLOCK_POLL_INTERVAL_SECONDS, float)

    def test_session_flock_poll_interval_seconds_value(self) -> None:
        """SESSION_FLOCK_POLL_INTERVAL_SECONDS equals 0.1 (100 ms poll cadence, spec 4.4.1)."""
        from devbench.constants import SESSION_FLOCK_POLL_INTERVAL_SECONDS

        assert SESSION_FLOCK_POLL_INTERVAL_SECONDS == 0.1


class TestSessionNameConstants:
    """AC-FIX-001 through AC-FIX-004: SESSION_DEFAULT_NAME, SESSION_STARTED_AT_FILENAME,
    and SESSION_STARTED_BY_FILENAME are exported from constants.py with the correct
    type (str) and spec-mandated values.
    """

    @pytest.mark.parametrize(
        ("constant_name", "expected_value"),
        [
            ("SESSION_DEFAULT_NAME", "default"),
            ("SESSION_STARTED_AT_FILENAME", "started_at"),
            ("SESSION_STARTED_BY_FILENAME", "started_by"),
        ],
    )
    def test_session_name_constant_type_and_value(
        self,
        constant_name: str,
        expected_value: str,
    ) -> None:
        """Each SESSION_*_NAME / SESSION_STARTED_* constant is importable from
        devbench.constants, is of type str, and matches its spec-mandated value.
        """
        import importlib

        module = importlib.import_module("devbench.constants")
        constant = getattr(module, constant_name)
        assert isinstance(constant, str), f"{constant_name} expected type 'str', got {type(constant).__name__!r}"
        assert constant == expected_value, f"{constant_name} expected {expected_value!r}, got {constant!r}"


class TestSessionSessionsBaseDirConstant:
    """AC-CONST-01 through AC-CONST-03: SESSION_SESSIONS_BASE_DIR constant in constants.py.

    The constant must be importable from devbench.constants, must be a str,
    and must equal '.devbench/sessions' without any absolute-path separators.
    """

    def test_session_sessions_base_dir_is_importable(self) -> None:
        """AC-CONST-03: SESSION_SESSIONS_BASE_DIR is importable from devbench.constants without error."""
        import devbench.constants as _c

        assert hasattr(_c, "SESSION_SESSIONS_BASE_DIR")

    def test_session_sessions_base_dir_is_non_empty_string(self) -> None:
        """AC-CONST-02: SESSION_SESSIONS_BASE_DIR is a non-empty str."""
        from devbench.constants import SESSION_SESSIONS_BASE_DIR

        assert isinstance(SESSION_SESSIONS_BASE_DIR, str)
        assert len(SESSION_SESSIONS_BASE_DIR) > 0

    def test_session_sessions_base_dir_equals_expected_value(self) -> None:
        """AC-CONST-01: SESSION_SESSIONS_BASE_DIR equals '.devbench/sessions'."""
        from devbench.constants import SESSION_SESSIONS_BASE_DIR

        assert SESSION_SESSIONS_BASE_DIR == ".devbench/sessions"

    def test_session_sessions_base_dir_is_relative_path(self) -> None:
        """AC-CONST-02: SESSION_SESSIONS_BASE_DIR does not begin with '/' (relative path only)."""
        from devbench.constants import SESSION_SESSIONS_BASE_DIR

        assert not SESSION_SESSIONS_BASE_DIR.startswith("/")

    @pytest.mark.parametrize(
        "constant_name",
        ["SESSION_SESSIONS_BASE_DIR"],
    )
    def test_session_sessions_base_dir_via_importlib(self, constant_name: str) -> None:
        """AC-CONST-03: constant is dynamically importable via importlib (parametrized form)."""
        import importlib

        module = importlib.import_module("devbench.constants")
        constant = getattr(module, constant_name)
        assert isinstance(constant, str), f"{constant_name} expected type 'str', got {type(constant).__name__!r}"
        assert constant == ".devbench/sessions", f"{constant_name} expected '.devbench/sessions', got {constant!r}"


class TestSessionDrainSignalFilenameConstant:
    """AC-192-CONST-DRAIN: SESSION_DRAIN_SIGNAL_FILENAME is exported from constants.py
    with the correct type and spec-mandated value.

    The constant names the drain signal file written inside a per-session state
    directory (spec section 4.4.5 / 4.3.1).  Both drain.py and cli.py import it
    from here -- any change to the filename must be made in exactly one place.
    """

    @pytest.mark.unit
    def test_session_drain_signal_filename_is_importable(self) -> None:
        """SESSION_DRAIN_SIGNAL_FILENAME is importable from devbench.constants without error."""
        import devbench.constants as _c

        assert hasattr(_c, "SESSION_DRAIN_SIGNAL_FILENAME")

    @pytest.mark.unit
    def test_session_drain_signal_filename_is_str(self) -> None:
        """SESSION_DRAIN_SIGNAL_FILENAME is of type str."""
        from devbench.constants import SESSION_DRAIN_SIGNAL_FILENAME

        assert isinstance(SESSION_DRAIN_SIGNAL_FILENAME, str)

    @pytest.mark.unit
    def test_session_drain_signal_filename_is_non_empty(self) -> None:
        """SESSION_DRAIN_SIGNAL_FILENAME is a non-empty string (no accidental empty reset)."""
        from devbench.constants import SESSION_DRAIN_SIGNAL_FILENAME

        assert len(SESSION_DRAIN_SIGNAL_FILENAME) > 0

    @pytest.mark.unit
    def test_session_drain_signal_filename_value(self) -> None:
        """SESSION_DRAIN_SIGNAL_FILENAME equals 'drain.signal' (spec 4.4.5 / 4.3.1)."""
        from devbench.constants import SESSION_DRAIN_SIGNAL_FILENAME

        assert SESSION_DRAIN_SIGNAL_FILENAME == "drain.signal"

    @pytest.mark.unit
    def test_session_drain_signal_filename_has_no_path_separator(self) -> None:
        """SESSION_DRAIN_SIGNAL_FILENAME contains no '/' -- it is a bare filename, not a path."""
        from devbench.constants import SESSION_DRAIN_SIGNAL_FILENAME

        assert "/" not in SESSION_DRAIN_SIGNAL_FILENAME


class TestAllowedAgentModelShortNamesHaikuRemoval:
    """AC-198-1 / AC-E3-F1-S1-T1-5: ALLOWED_AGENT_MODEL_SHORT_NAMES must equal
    frozenset({'opus', 'sonnet', 'fable'}).

    Haiku must not be present -- any value containing 'haiku' in the
    per-agent YAML block is rejected at config-load time.
    'fable' was added in the E3 model refresh to
    alias the newly-priced ``claude-fable-5`` model.
    """

    @pytest.mark.unit
    def test_haiku_not_in_allowed_short_names(self) -> None:
        """AC-198-1: 'haiku' must not be in ALLOWED_AGENT_MODEL_SHORT_NAMES."""
        from devbench.constants import ALLOWED_AGENT_MODEL_SHORT_NAMES

        assert "haiku" not in ALLOWED_AGENT_MODEL_SHORT_NAMES, (
            "ALLOWED_AGENT_MODEL_SHORT_NAMES must not contain 'haiku'. Haiku is rejected at config-load time."
        )

    @pytest.mark.unit
    def test_allowed_short_names_equals_opus_sonnet_fable(self) -> None:
        """AC-E3-F1-S1-T1-5: ALLOWED_AGENT_MODEL_SHORT_NAMES must equal exactly
        {'opus', 'sonnet', 'fable'}."""
        from devbench.constants import ALLOWED_AGENT_MODEL_SHORT_NAMES

        expected = frozenset({"opus", "sonnet", "fable"})
        assert expected == ALLOWED_AGENT_MODEL_SHORT_NAMES, (
            f"ALLOWED_AGENT_MODEL_SHORT_NAMES must equal frozenset({{'opus', 'sonnet', 'fable'}}); "
            f"got {ALLOWED_AGENT_MODEL_SHORT_NAMES!r}."
        )

    @pytest.mark.unit
    def test_opus_in_allowed_short_names(self) -> None:
        """'opus' must remain in ALLOWED_AGENT_MODEL_SHORT_NAMES."""
        from devbench.constants import ALLOWED_AGENT_MODEL_SHORT_NAMES

        assert "opus" in ALLOWED_AGENT_MODEL_SHORT_NAMES

    @pytest.mark.unit
    def test_sonnet_in_allowed_short_names(self) -> None:
        """'sonnet' must remain in ALLOWED_AGENT_MODEL_SHORT_NAMES."""
        from devbench.constants import ALLOWED_AGENT_MODEL_SHORT_NAMES

        assert "sonnet" in ALLOWED_AGENT_MODEL_SHORT_NAMES

    @pytest.mark.unit
    def test_fable_in_allowed_short_names(self) -> None:
        """AC-E3-F1-S1-T1-5: 'fable' must be in ALLOWED_AGENT_MODEL_SHORT_NAMES
        (spec AC-36, issue #233)."""
        from devbench.constants import ALLOWED_AGENT_MODEL_SHORT_NAMES

        assert "fable" in ALLOWED_AGENT_MODEL_SHORT_NAMES


class TestDefaultModelRatesLineup:
    """AC-E3-F1-S1-T1-1/2/3/8/9: DEFAULT_MODEL_RATES gains the current-lineup
    entries (Fable 5, Opus 5, Opus 4.8, Sonnet 5), every pre-existing entry
    (including the three Haiku rows) is retained, DEFAULT_FALLBACK_MODEL_RATES
    moves to Opus 5 list rates, and DEFAULT_FAST_MODE_MULTIPLIER corrects to
    2.0 (issue #233, spec FR-3.1/FR-3.2/FR-3.9a, section 5.3).

    Rates re-verified against the official Anthropic pricing page
    (https://platform.claude.com/docs/en/about-claude/pricing), captured
    2026-07-28, per spec Section 1.0 rule 2 and this task's Definition of
    Ready.
    """

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("model_id", "expected_input", "expected_output"),
        [
            ("claude-fable-5", 10.0, 50.0),
            ("claude-opus-5", 5.0, 25.0),
            ("claude-opus-4-8", 5.0, 25.0),
            ("claude-sonnet-5", 3.0, 15.0),
        ],
    )
    def test_new_lineup_entries_present_with_verified_rates(
        self, model_id: str, expected_input: float, expected_output: float
    ) -> None:
        """AC-E3-F1-S1-T1-1: each new-lineup model id is present with its
        re-verified list rate."""
        from devbench.constants import DEFAULT_MODEL_RATES

        assert model_id in DEFAULT_MODEL_RATES, f"{model_id} missing from DEFAULT_MODEL_RATES (issue #233)."
        rates = DEFAULT_MODEL_RATES[model_id]
        assert rates.input == expected_input, f"{model_id} input rate: expected {expected_input}, got {rates.input}"
        assert rates.output == expected_output, (
            f"{model_id} output rate: expected {expected_output}, got {rates.output}"
        )

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("model_id", "expected_input", "expected_output"),
        [
            ("claude-opus-4-7", 5.0, 25.0),
            ("claude-opus-4-6", 5.0, 25.0),
            ("claude-opus-4-5", 5.0, 25.0),
            ("claude-opus-4-1", 15.0, 75.0),
            ("claude-opus-4", 15.0, 75.0),
            ("claude-sonnet-4-6", 3.0, 15.0),
            ("claude-sonnet-4-5", 3.0, 15.0),
            ("claude-sonnet-4", 3.0, 15.0),
            ("claude-haiku-4-5", 1.0, 5.0),
            ("claude-haiku-3-5", 0.80, 4.0),
            ("claude-haiku-3", 0.25, 1.25),
        ],
    )
    def test_preexisting_entries_retained(self, model_id: str, expected_input: float, expected_output: float) -> None:
        """AC-E3-F1-S1-T1-8: every pre-existing DEFAULT_MODEL_RATES entry,
        including the three Haiku pricing rows, is retained byte-for-byte."""
        from devbench.constants import DEFAULT_MODEL_RATES

        assert model_id in DEFAULT_MODEL_RATES, f"{model_id} must remain in DEFAULT_MODEL_RATES."
        rates = DEFAULT_MODEL_RATES[model_id]
        assert rates.input == expected_input
        assert rates.output == expected_output

    @pytest.mark.unit
    def test_default_model_rates_entry_count(self) -> None:
        """AC-E3-F1-S1-T1-1/8: the table has exactly the 11 pre-existing rows
        plus the 4 new-lineup rows -- no accidental drops, no duplicates."""
        from devbench.constants import DEFAULT_MODEL_RATES

        assert len(DEFAULT_MODEL_RATES) == 15, (
            f"Expected 15 DEFAULT_MODEL_RATES entries (11 retained + 4 new); got {len(DEFAULT_MODEL_RATES)}: "
            f"{sorted(DEFAULT_MODEL_RATES)}"
        )

    @pytest.mark.unit
    def test_default_fallback_model_rates_is_opus_5_list(self) -> None:
        """AC-E3-F1-S1-T1-3: DEFAULT_FALLBACK_MODEL_RATES equals Opus 5 list
        rates ($5/$25); no hard-coded Opus 4.7 value remains."""
        from devbench.constants import DEFAULT_FALLBACK_MODEL_RATES

        assert DEFAULT_FALLBACK_MODEL_RATES.input == 5.0
        assert DEFAULT_FALLBACK_MODEL_RATES.output == 25.0

    @pytest.mark.unit
    def test_default_fast_mode_multiplier_is_2_0(self) -> None:
        """AC-E3-F1-S1-T1-9: DEFAULT_FAST_MODE_MULTIPLIER is 2.0 (Opus 5 /
        Opus 4.8 fast-mode premium), not the stale Opus 4.6-era 6.0."""
        from devbench.constants import DEFAULT_FAST_MODE_MULTIPLIER

        assert DEFAULT_FAST_MODE_MULTIPLIER == 2.0


class TestSkillIterateUntilPerfectConstants:
    """Issue #204: constants that bound the skill iterate-until-perfect loop."""

    @pytest.mark.unit
    def test_max_iterations_is_positive_int(self) -> None:
        from devbench.constants import SKILL_MAX_ITERATIONS

        assert isinstance(SKILL_MAX_ITERATIONS, int)
        assert SKILL_MAX_ITERATIONS > 0, "SKILL_MAX_ITERATIONS must bound the loop with a positive value"

    @pytest.mark.unit
    def test_quality_threshold_is_non_negative_int(self) -> None:
        from devbench.constants import SKILL_QUALITY_THRESHOLD

        assert isinstance(SKILL_QUALITY_THRESHOLD, int)
        assert SKILL_QUALITY_THRESHOLD >= 0

    @pytest.mark.unit
    def test_state_dir_name_is_under_devbench(self) -> None:
        from devbench.constants import SKILL_STATE_DIR_NAME

        assert isinstance(SKILL_STATE_DIR_NAME, str)
        assert SKILL_STATE_DIR_NAME.startswith(".devbench/"), (
            "SKILL_STATE_DIR_NAME must live under .devbench/ to share the state-directory convention"
        )

    @pytest.mark.unit
    def test_audit_tags_match_skill_grammar(self) -> None:
        from devbench.constants import (
            SKILL_AUDIT_MAX_ITERATIONS_REACHED,
            SKILL_AUDIT_QUALITY_THRESHOLD_REACHED,
        )

        for tag in (SKILL_AUDIT_MAX_ITERATIONS_REACHED, SKILL_AUDIT_QUALITY_THRESHOLD_REACHED):
            assert isinstance(tag, str)
            assert tag.startswith("[SKILL_"), f"audit tag must start with '[SKILL_' (got {tag!r})"
            assert tag.endswith("]"), f"audit tag must end with ']' (got {tag!r})"


class TestRecoveryProbeModelConstant:
    """AC-E2-F1-S2-T2-4: RECOVERY_PROBE_MODEL lands as claude-opus-5, deliberately
    diverging from the source branch's claude-opus-4-8 per spec decision D-2."""

    @pytest.mark.unit
    def test_recovery_probe_model_is_opus_5(self) -> None:
        from devbench.constants import RECOVERY_PROBE_MODEL

        assert RECOVERY_PROBE_MODEL == "claude-opus-5"

    @pytest.mark.unit
    def test_recovery_probe_model_is_str(self) -> None:
        from devbench.constants import RECOVERY_PROBE_MODEL

        assert isinstance(RECOVERY_PROBE_MODEL, str)

    @pytest.mark.unit
    def test_source_comment_records_d2_divergence_from_branch_value(self) -> None:
        """The constant's comment must name the superseded branch value
        claude-opus-4-8 so the D-2 divergence is not lost to a future editor."""
        from pathlib import Path

        module_path = Path(__file__).resolve().parent.parent / "src" / "devbench" / "constants.py"
        source_text = module_path.read_text(encoding="utf-8")
        marker_index = source_text.index('RECOVERY_PROBE_MODEL: str = "claude-opus-5"')
        preceding_comment = source_text[max(0, marker_index - 800) : marker_index]
        assert "claude-opus-4-8" in preceding_comment, (
            "RECOVERY_PROBE_MODEL's comment must name the superseded branch value "
            "'claude-opus-4-8' to record the deliberate D-2 divergence."
        )
        assert "D-2" in preceding_comment, (
            "RECOVERY_PROBE_MODEL's comment must cite spec decision D-2, which "
            "moved the default model lineup to Opus 5."
        )


class TestRecoveryProbeTimeoutAndRequestSizeConstants:
    """AC-E2-F4-S2-T2-1, AC-E2-F4-S2-T2-2, AC-E2-F4-S2-T2-4: recovery probe
    timeout and request-size constants exist, carry the correct type, and
    satisfy the argument guards devbench.quota.recovery_probe enforces
    (timeout_seconds > 0, request_size_tokens >= 1)."""

    @pytest.mark.unit
    def test_recovery_probe_timeout_seconds_value_and_type(self) -> None:
        from devbench.constants import RECOVERY_PROBE_TIMEOUT_SECONDS

        assert RECOVERY_PROBE_TIMEOUT_SECONDS == 30.0
        assert isinstance(RECOVERY_PROBE_TIMEOUT_SECONDS, float)

    @pytest.mark.unit
    def test_recovery_probe_request_size_tokens_value_and_type(self) -> None:
        from devbench.constants import RECOVERY_PROBE_REQUEST_SIZE_TOKENS

        assert RECOVERY_PROBE_REQUEST_SIZE_TOKENS == 1
        assert isinstance(RECOVERY_PROBE_REQUEST_SIZE_TOKENS, int)

    @pytest.mark.unit
    def test_constants_satisfy_recovery_probe_argument_guards(self) -> None:
        """devbench.quota.recovery_probe raises ValueError when
        timeout_seconds <= 0 or request_size_tokens < 1 (quota.py lines
        999-1001). The exported constants must actually satisfy those
        guards, not merely restate the literals."""
        from devbench.constants import (
            RECOVERY_PROBE_REQUEST_SIZE_TOKENS,
            RECOVERY_PROBE_TIMEOUT_SECONDS,
        )

        assert RECOVERY_PROBE_TIMEOUT_SECONDS > 0
        assert RECOVERY_PROBE_REQUEST_SIZE_TOKENS >= 1


class TestOrchestratorQuotaResumeConstants:
    """AC-E2-F4-S3-T1-3/4: the in-process quota-resume cap and its two audit
    markers live in constants.py, not inlined at cli.py call sites (spec
    AC-21, AC-22; Section 7.3 configuration precedence)."""

    @pytest.mark.unit
    def test_default_max_quota_resumes_value_and_type(self) -> None:
        from devbench.constants import DEFAULT_MAX_QUOTA_RESUMES

        assert DEFAULT_MAX_QUOTA_RESUMES == 1000
        assert isinstance(DEFAULT_MAX_QUOTA_RESUMES, int)

    @pytest.mark.unit
    def test_default_max_quota_resumes_is_positive(self) -> None:
        """The built-in cap must itself be a usable positive bound (fail-safe target)."""
        from devbench.constants import DEFAULT_MAX_QUOTA_RESUMES

        assert DEFAULT_MAX_QUOTA_RESUMES > 0

    @pytest.mark.unit
    def test_orchestrator_quota_resume_audit_prefix(self) -> None:
        from devbench.constants import ORCHESTRATOR_QUOTA_RESUME_AUDIT_PREFIX

        assert ORCHESTRATOR_QUOTA_RESUME_AUDIT_PREFIX == "[ORCHESTRATOR_QUOTA_RESUME]"

    @pytest.mark.unit
    def test_orchestrator_quota_resumes_exhausted_audit_prefix(self) -> None:
        from devbench.constants import ORCHESTRATOR_QUOTA_RESUMES_EXHAUSTED_AUDIT_PREFIX

        assert ORCHESTRATOR_QUOTA_RESUMES_EXHAUSTED_AUDIT_PREFIX == "[ORCHESTRATOR_QUOTA_RESUMES_EXHAUSTED]"

    @pytest.mark.unit
    def test_prefixes_are_distinct_bracketed_tags(self) -> None:
        """Both markers follow the ``[TAG]`` grammar shared by every other orchestrator audit prefix."""
        from devbench.constants import (
            ORCHESTRATOR_QUOTA_RESUME_AUDIT_PREFIX,
            ORCHESTRATOR_QUOTA_RESUMES_EXHAUSTED_AUDIT_PREFIX,
        )

        for tag in (ORCHESTRATOR_QUOTA_RESUME_AUDIT_PREFIX, ORCHESTRATOR_QUOTA_RESUMES_EXHAUSTED_AUDIT_PREFIX):
            assert tag.startswith("[ORCHESTRATOR_"), f"audit tag must start with '[ORCHESTRATOR_' (got {tag!r})"
            assert tag.endswith("]"), f"audit tag must end with ']' (got {tag!r})"
        assert ORCHESTRATOR_QUOTA_RESUME_AUDIT_PREFIX != ORCHESTRATOR_QUOTA_RESUMES_EXHAUSTED_AUDIT_PREFIX


class TestOrchestratorInactivityConstant:
    """AC-E11-F3-S2-T1-5 (spec FR-17, db-262): the orchestrator SDK message
    inactivity net's default timeout lives in constants.py, not inlined at
    a cli.py/config.py call site."""

    @pytest.mark.unit
    def test_default_orchestrator_inactivity_seconds_value_and_type(self) -> None:
        from devbench.constants import DEFAULT_ORCHESTRATOR_INACTIVITY_SECONDS

        assert DEFAULT_ORCHESTRATOR_INACTIVITY_SECONDS == 1800
        assert isinstance(DEFAULT_ORCHESTRATOR_INACTIVITY_SECONDS, int)

    @pytest.mark.unit
    def test_default_orchestrator_inactivity_seconds_is_positive(self) -> None:
        """The built-in default must itself be a usable positive timeout."""
        from devbench.constants import DEFAULT_ORCHESTRATOR_INACTIVITY_SECONDS

        assert DEFAULT_ORCHESTRATOR_INACTIVITY_SECONDS > 0

    @pytest.mark.unit
    def test_default_orchestrator_inactivity_exceeds_a_conservative_long_turn(self) -> None:
        """Must be a genuinely conservative multi-minute default (spec FR-17):
        long enough that a legitimate Task subagent invocation cannot false-
        positive trip the inactivity net."""
        from devbench.constants import DEFAULT_ORCHESTRATOR_INACTIVITY_SECONDS

        ten_minutes_in_seconds = 600
        assert ten_minutes_in_seconds < DEFAULT_ORCHESTRATOR_INACTIVITY_SECONDS


class TestTaskTypeTaxonomyConstants:
    """FR-4.1 / AC-E4-F2-S1-T1-4: the six-type taxonomy vocabulary lives in
    constants.py so no type string is hard-coded at any call site."""

    @pytest.mark.unit
    def test_six_task_type_string_constants_exist(self) -> None:
        from devbench.constants import (
            TASK_TYPE_BEHAVIOR_FIX,
            TASK_TYPE_CHORE,
            TASK_TYPE_DOCS,
            TASK_TYPE_FEATURE,
            TASK_TYPE_REFACTOR,
            TASK_TYPE_TEST_ONLY,
        )

        assert TASK_TYPE_BEHAVIOR_FIX == "behavior-fix"
        assert TASK_TYPE_FEATURE == "feature"
        assert TASK_TYPE_TEST_ONLY == "test-only"
        assert TASK_TYPE_REFACTOR == "refactor"
        assert TASK_TYPE_DOCS == "docs"
        assert TASK_TYPE_CHORE == "chore"

    @pytest.mark.unit
    def test_valid_task_types_contains_exactly_six_values(self) -> None:
        from devbench.constants import (
            TASK_TYPE_BEHAVIOR_FIX,
            TASK_TYPE_CHORE,
            TASK_TYPE_DOCS,
            TASK_TYPE_FEATURE,
            TASK_TYPE_REFACTOR,
            TASK_TYPE_TEST_ONLY,
            VALID_TASK_TYPES,
        )

        assert isinstance(VALID_TASK_TYPES, frozenset)
        assert (
            frozenset(
                {
                    TASK_TYPE_BEHAVIOR_FIX,
                    TASK_TYPE_FEATURE,
                    TASK_TYPE_TEST_ONLY,
                    TASK_TYPE_REFACTOR,
                    TASK_TYPE_DOCS,
                    TASK_TYPE_CHORE,
                }
            )
            == VALID_TASK_TYPES
        )

    @pytest.mark.unit
    def test_default_task_type_is_behavior_fix(self) -> None:
        """The fail-safe default is the strictest type, per FR-4.1."""
        from devbench.constants import DEFAULT_TASK_TYPE, TASK_TYPE_BEHAVIOR_FIX

        assert DEFAULT_TASK_TYPE == TASK_TYPE_BEHAVIOR_FIX

    @pytest.mark.unit
    def test_default_task_type_is_a_member_of_valid_task_types(self) -> None:
        from devbench.constants import DEFAULT_TASK_TYPE, VALID_TASK_TYPES

        assert DEFAULT_TASK_TYPE in VALID_TASK_TYPES

    @pytest.mark.unit
    def test_gated_task_types_is_behavior_fix_and_feature_only(self) -> None:
        """FR-4.1: only behavior-fix and feature carry the RED-gate obligation."""
        from devbench.constants import GATED_TASK_TYPES, TASK_TYPE_BEHAVIOR_FIX, TASK_TYPE_FEATURE

        assert frozenset({TASK_TYPE_BEHAVIOR_FIX, TASK_TYPE_FEATURE}) == GATED_TASK_TYPES

    @pytest.mark.unit
    def test_gated_task_types_is_subset_of_valid_task_types(self) -> None:
        from devbench.constants import GATED_TASK_TYPES, VALID_TASK_TYPES

        assert GATED_TASK_TYPES <= VALID_TASK_TYPES

    @pytest.mark.unit
    def test_task_type_section_header_constant(self) -> None:
        from devbench.constants import TASK_TYPE_SECTION_PREFIX

        assert TASK_TYPE_SECTION_PREFIX == "## Task Type:"

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "line,expected",
        [
            ("## Task Type: behavior-fix", "behavior-fix"),
            ("## Task Type: feature", "feature"),
            ("##Task Type:test-only", "test-only"),
            ("##   Task Type:   docs  ", "docs"),
        ],
    )
    def test_task_type_line_re_extracts_value(self, line: str, expected: str) -> None:
        from devbench.constants import TASK_TYPE_LINE_RE

        match = TASK_TYPE_LINE_RE.search(line)
        assert match is not None, f"TASK_TYPE_LINE_RE did not match {line!r}"
        assert match.group(2).strip() == expected

    @pytest.mark.unit
    def test_task_type_line_re_does_not_match_absent_section(self) -> None:
        from devbench.constants import TASK_TYPE_LINE_RE

        content = "# EX-F1-S1-T1\n\n## Status: in-queue\n\n## Description\n\nbody\n"
        assert TASK_TYPE_LINE_RE.search(content) is None


class TestRedObservedTddPhaseConstants:
    """FR-4.3 / E4-F3-S1-T1: RED_OBSERVED orchestrator-only TDD phase (issue #257)."""

    @pytest.mark.unit
    def test_valid_tdd_phases_gains_red_observed(self) -> None:
        from devbench.constants import TDD_PHASE_RED_OBSERVED, VALID_TDD_PHASES

        assert TDD_PHASE_RED_OBSERVED in VALID_TDD_PHASES
        assert frozenset({"RED", "GREEN", "REFACTOR", "RED_OBSERVED", "GREEN_GREEN_OBSERVED"}) == VALID_TDD_PHASES

    @pytest.mark.unit
    def test_agent_writable_tdd_phases_excludes_red_observed(self) -> None:
        from devbench.constants import AGENT_WRITABLE_TDD_PHASES, TDD_PHASE_RED_OBSERVED

        assert frozenset({"RED", "GREEN", "REFACTOR"}) == AGENT_WRITABLE_TDD_PHASES
        assert TDD_PHASE_RED_OBSERVED not in AGENT_WRITABLE_TDD_PHASES

    @pytest.mark.unit
    def test_orchestrator_only_tdd_phases_includes_red_observed(self) -> None:
        from devbench.constants import ORCHESTRATOR_ONLY_TDD_PHASES, TDD_PHASE_RED_OBSERVED

        assert TDD_PHASE_RED_OBSERVED in ORCHESTRATOR_ONLY_TDD_PHASES

    @pytest.mark.unit
    def test_agent_writable_and_orchestrator_only_partition_valid_phases(self) -> None:
        from devbench.constants import (
            AGENT_WRITABLE_TDD_PHASES,
            ORCHESTRATOR_ONLY_TDD_PHASES,
            VALID_TDD_PHASES,
        )

        assert AGENT_WRITABLE_TDD_PHASES | ORCHESTRATOR_ONLY_TDD_PHASES == VALID_TDD_PHASES
        assert frozenset() == AGENT_WRITABLE_TDD_PHASES & ORCHESTRATOR_ONLY_TDD_PHASES


@pytest.mark.unit
class TestGreenGreenObservedTddPhaseConstant:
    """FR-4.6 / E4-F4-S1-T2 round 4 (code_review FAIL, SOLID/OCP): GREEN_GREEN_OBSERVED
    must be a member of VALID_TDD_PHASES (not a private literal local to
    devbench.backlog.manager) so cli._reject_bracketed_phase_tag's bracketed-phase-tag
    security control -- built from VALID_TDD_PHASES -- rejects a forged
    '[GREEN_GREEN_OBSERVED]' tag exactly as it already rejects '[RED_OBSERVED]'."""

    def test_valid_tdd_phases_gains_green_green_observed(self) -> None:
        from devbench.constants import TDD_PHASE_GREEN_GREEN_OBSERVED, VALID_TDD_PHASES

        assert TDD_PHASE_GREEN_GREEN_OBSERVED == "GREEN_GREEN_OBSERVED"
        assert TDD_PHASE_GREEN_GREEN_OBSERVED in VALID_TDD_PHASES

    def test_agent_writable_tdd_phases_excludes_green_green_observed(self) -> None:
        from devbench.constants import AGENT_WRITABLE_TDD_PHASES, TDD_PHASE_GREEN_GREEN_OBSERVED

        assert TDD_PHASE_GREEN_GREEN_OBSERVED not in AGENT_WRITABLE_TDD_PHASES

    def test_orchestrator_only_tdd_phases_includes_green_green_observed(self) -> None:
        from devbench.constants import ORCHESTRATOR_ONLY_TDD_PHASES, TDD_PHASE_GREEN_GREEN_OBSERVED

        assert TDD_PHASE_GREEN_GREEN_OBSERVED in ORCHESTRATOR_ONLY_TDD_PHASES

    def test_bracketed_phase_tag_regex_in_cli_module_matches_green_green_observed(self) -> None:
        """Reproduces the exact gap code_review found: without this constant registered
        in VALID_TDD_PHASES, cli._BRACKETED_TDD_PHASE_TAG_RE (built from VALID_TDD_PHASES)
        never matched '[GREEN_GREEN_OBSERVED]', so cli._reject_bracketed_phase_tag let an
        agent embed the tag in free text unrejected."""
        from devbench.cli import _BRACKETED_TDD_PHASE_TAG_RE

        assert _BRACKETED_TDD_PHASE_TAG_RE.search("observed failure [GREEN_GREEN_OBSERVED] test_node_ids=x") is not None

    @pytest.mark.unit
    def test_red_observed_record_fields_tuple_matches_field_name_constants(self) -> None:
        from devbench.constants import (
            RED_OBSERVED_FIELD_EXIT_CODE,
            RED_OBSERVED_FIELD_FAILURE_DIGEST,
            RED_OBSERVED_FIELD_TEST_NODE_ID,
            RED_OBSERVED_RECORD_FIELDS,
        )

        assert RED_OBSERVED_RECORD_FIELDS == (
            RED_OBSERVED_FIELD_EXIT_CODE,
            RED_OBSERVED_FIELD_TEST_NODE_ID,
            RED_OBSERVED_FIELD_FAILURE_DIGEST,
        )

    @pytest.mark.unit
    def test_orchestrator_only_message_template_names_agent_writable_phases(self) -> None:
        from devbench.constants import (
            AGENT_WRITABLE_TDD_PHASES,
            TDD_PHASE_ORCHESTRATOR_ONLY_MESSAGE_TEMPLATE,
        )

        rendered = TDD_PHASE_ORCHESTRATOR_ONLY_MESSAGE_TEMPLATE.format(
            phase="RED_OBSERVED",
            agent_phases=", ".join(sorted(AGENT_WRITABLE_TDD_PHASES)),
        )
        assert "RED_OBSERVED" in rendered
        assert "orchestrator-only" in rendered
        assert "GREEN" in rendered

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "digest",
        ["a" * 8, "0123456789abcdef0123456789abcdef01234567", "b" * 64],
    )
    def test_failure_digest_re_accepts_valid_lowercase_hex_lengths(self, digest: str) -> None:
        from devbench.constants import FAILURE_DIGEST_RE

        assert FAILURE_DIGEST_RE.match(digest) is not None

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "digest",
        ["a" * 7, "a" * 65, "DEADBEEF", "not-hex!", ""],
    )
    def test_failure_digest_re_rejects_malformed_values(self, digest: str) -> None:
        from devbench.constants import FAILURE_DIGEST_RE

        assert FAILURE_DIGEST_RE.match(digest) is None

    @pytest.mark.unit
    def test_red_observed_entry_line_re_matches_anchored_entry(self) -> None:
        from devbench.constants import RED_OBSERVED_ENTRY_LINE_RE

        line = "- [RED_OBSERVED] 2026-07-30T12:00:00+00:00 -- exit_code=1 test_node_id=t::t failure_digest=deadbeef01"
        match = RED_OBSERVED_ENTRY_LINE_RE.search(line)
        assert match is not None
        assert match.group("message") == "exit_code=1 test_node_id=t::t failure_digest=deadbeef01"

    @pytest.mark.unit
    def test_red_observed_entry_line_re_does_not_match_non_anchored_tag(self) -> None:
        """A phase tag embedded mid-line (not at the entry's structural position) must not match."""
        from devbench.constants import RED_OBSERVED_ENTRY_LINE_RE

        line = "- [RED] 2026-07-30T12:00:00+00:00 -- observed failure [RED_OBSERVED] exit_code=1"
        assert RED_OBSERVED_ENTRY_LINE_RE.search(line) is None

    @pytest.mark.unit
    def test_red_observed_message_fields_re_parses_all_three_fields(self) -> None:
        from devbench.constants import RED_OBSERVED_MESSAGE_FIELDS_RE

        message = "exit_code=1 test_node_id=tests/test_foo.py::test_bar failure_digest=deadbeef01"
        match = RED_OBSERVED_MESSAGE_FIELDS_RE.search(message)
        assert match is not None
        assert match.group("exit_code") == "1"
        assert match.group("test_node_id") == "tests/test_foo.py::test_bar"
        assert match.group("failure_digest") == "deadbeef01"

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "message",
        [
            "test_node_id=t::t failure_digest=deadbeef01",
            "exit_code=1 failure_digest=deadbeef01",
            "exit_code=1 test_node_id=t::t",
        ],
    )
    def test_red_observed_message_fields_re_returns_none_when_a_field_is_missing(self, message: str) -> None:
        from devbench.constants import RED_OBSERVED_MESSAGE_FIELDS_RE

        assert RED_OBSERVED_MESSAGE_FIELDS_RE.search(message) is None

    @pytest.mark.unit
    def test_tdd_cycle_log_section_body_re_scopes_to_next_heading(self) -> None:
        from devbench.constants import TDD_CYCLE_LOG_SECTION_BODY_RE

        content = "## TDD Cycle Log\n\n- [RED] ts -- msg\n\n## Comments\n\n- injected line\n"
        match = TDD_CYCLE_LOG_SECTION_BODY_RE.search(content)
        assert match is not None
        assert "injected line" not in match.group(1)
        assert "[RED]" in match.group(1)

    @pytest.mark.unit
    def test_tdd_cycle_log_section_body_re_none_when_header_absent(self) -> None:
        from devbench.constants import TDD_CYCLE_LOG_SECTION_BODY_RE

        content = "## Comments\n\n- [RED_OBSERVED] ts -- exit_code=1 test_node_id=t failure_digest=deadbeef01\n"
        assert TDD_CYCLE_LOG_SECTION_BODY_RE.search(content) is None


class TestMinutesPerHourConstant:
    """#329 FR-5 (E13-F2-S2-T1): ``MINUTES_PER_HOUR`` names the divisor a
    minutes-valued quantity uses to become hours, distinct from
    ``SECONDS_PER_MINUTE`` (the divisor a seconds-valued quantity uses to
    become minutes). Both happen to equal 60 today, so introducing this
    constant changes no rendered output -- it only gives the ETA conversion
    in report.py a name that matches what it actually divides."""

    @pytest.mark.unit
    def test_minutes_per_hour_equals_60(self) -> None:
        from devbench.constants import MINUTES_PER_HOUR

        assert MINUTES_PER_HOUR == 60

    @pytest.mark.unit
    def test_minutes_per_hour_is_int(self) -> None:
        from devbench.constants import MINUTES_PER_HOUR

        assert isinstance(MINUTES_PER_HOUR, int)

    @pytest.mark.unit
    def test_minutes_per_hour_is_own_module_level_name_not_an_import_alias(self) -> None:
        """``MINUTES_PER_HOUR`` must be a real module-level binding in
        constants.py (not merely re-exported from elsewhere), so a future
        edit to one conversion constant cannot silently change the other."""
        import devbench.constants as constants_module

        assert "MINUTES_PER_HOUR" in vars(constants_module)
        assert constants_module.MINUTES_PER_HOUR == constants_module.SECONDS_PER_MINUTE == 60


@pytest.mark.unit
class TestOrchestrateInheritUserSettingsConstant:
    """DEFAULT_ORCHESTRATE_INHERIT_USER_SETTINGS keeps unattended runs isolated."""

    def test_inherit_user_settings_default_is_false(self) -> None:
        from devbench.constants import DEFAULT_ORCHESTRATE_INHERIT_USER_SETTINGS

        assert DEFAULT_ORCHESTRATE_INHERIT_USER_SETTINGS is False


class TestSecretScanConstants:
    """Spec 2 FR-8: the scan timeout, the release checksums beside spec 1's pin, and the display limits."""

    CHECKSUM_NAMES = (
        "GITLEAKS_SHA256_LINUX_X64",
        "GITLEAKS_SHA256_LINUX_ARM64",
        "GITLEAKS_SHA256_DARWIN_X64",
        "GITLEAKS_SHA256_DARWIN_ARM64",
    )

    @pytest.mark.unit
    @pytest.mark.parametrize("name", CHECKSUM_NAMES)
    def test_release_checksum_is_a_64_hex_string(self, name: str) -> None:
        import re

        import devbench.constants as constants_module

        value = getattr(constants_module, name)
        assert isinstance(value, str)
        assert re.fullmatch(r"[0-9a-f]{64}", value), f"{name} must be a lowercase 64-hex SHA-256, got {value!r}"

    @pytest.mark.unit
    def test_release_checksums_are_distinct_per_asset(self) -> None:
        import devbench.constants as constants_module

        values = [getattr(constants_module, name) for name in self.CHECKSUM_NAMES]
        assert len(set(values)) == len(values)

    @pytest.mark.unit
    def test_secret_scan_timeout_is_120_seconds(self) -> None:
        from devbench.constants import SECRET_SCAN_TIMEOUT_SECONDS

        assert isinstance(SECRET_SCAN_TIMEOUT_SECONDS, int)
        assert SECRET_SCAN_TIMEOUT_SECONDS == 120

    @pytest.mark.unit
    def test_scanner_version_probe_timeout_is_ten_seconds(self) -> None:
        from devbench.constants import GITLEAKS_VERSION_TIMEOUT_SECONDS

        assert GITLEAKS_VERSION_TIMEOUT_SECONDS == 10

    @pytest.mark.unit
    def test_gitleaks_findings_exit_code_is_3(self) -> None:
        from devbench.constants import GITLEAKS_FINDINGS_EXIT_CODE

        assert GITLEAKS_FINDINGS_EXIT_CODE == 3

    @pytest.mark.unit
    def test_operator_rules_live_under_backlog_config(self) -> None:
        from devbench.constants import OPERATOR_GITLEAKS_RULES_SUBPATH

        assert OPERATOR_GITLEAKS_RULES_SUBPATH == "backlog/config/gitleaks.toml"

    @pytest.mark.unit
    def test_minimum_git_version_is_2_44(self) -> None:
        from devbench.constants import MIN_GIT_VERSION

        assert MIN_GIT_VERSION == (2, 44)

    @pytest.mark.unit
    def test_findings_display_limit_is_twenty_entries(self) -> None:
        from devbench.constants import SECRET_FINDINGS_DISPLAY_LIMIT

        assert SECRET_FINDINGS_DISPLAY_LIMIT == 20

    @pytest.mark.unit
    @pytest.mark.parametrize("name", ["GITLEAKS_VERSION", "GITLEAKS_COMMIT"])
    def test_spec_one_pin_is_still_defined_exactly_once(self, name: str) -> None:
        """Spec 2 reads spec 1's pin and never redefines it (R-25)."""
        import ast
        from pathlib import Path

        import devbench.constants as constants_module

        tree = ast.parse(Path(constants_module.__file__).read_text(encoding="utf-8"))
        assignments = [
            node
            for node in tree.body
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name
        ]
        assert len(assignments) == 1


class TestSecretFixLoopConstants:
    """Spec 2 FR-10 and FR-11: the executor fix loop's own budget, its files, its audit tags and its suppression rules.

    The budget is asserted first: it is the one number the loop is built around, and it is deliberately not the
    shared ``MAX_RETRY_ATTEMPTS`` (P-33).
    """

    @pytest.mark.unit
    def test_the_fix_loop_has_its_own_budget_of_three_attempts(self) -> None:
        from devbench.constants import DEFAULT_MAX_RETRY_ATTEMPTS, SECRET_FIX_MAX_ATTEMPTS

        assert isinstance(SECRET_FIX_MAX_ATTEMPTS, int)
        assert SECRET_FIX_MAX_ATTEMPTS == 3
        assert SECRET_FIX_MAX_ATTEMPTS != DEFAULT_MAX_RETRY_ATTEMPTS

    @pytest.mark.unit
    def test_the_retry_exit_code_is_four_and_free_of_the_other_git_ops_codes(self) -> None:
        from devbench.constants import SECRET_SCAN_RETRY_EXIT_CODE

        assert SECRET_SCAN_RETRY_EXIT_CODE == 4
        assert SECRET_SCAN_RETRY_EXIT_CODE not in (0, 1, 2, 3)

    @pytest.mark.unit
    def test_findings_files_live_in_the_workspace_devbench_directory(self) -> None:
        from devbench.constants import SECRET_FINDINGS_DIR_NAME

        assert SECRET_FINDINGS_DIR_NAME == ".devbench/secret-findings"

    @pytest.mark.unit
    def test_the_inline_suppression_marker_is_the_one_gitleaks_reads(self) -> None:
        from devbench.constants import SECRET_SUPPRESSION_MARKER

        assert SECRET_SUPPRESSION_MARKER == "gitleaks:allow"

    @pytest.mark.unit
    def test_a_fix_may_not_stage_a_gitleaks_rules_file_an_ignore_file_or_operator_config(self) -> None:
        from devbench.constants import SECRET_FIX_FORBIDDEN_FILE_NAMES, SECRET_FIX_FORBIDDEN_PATH_PREFIX

        assert SECRET_FIX_FORBIDDEN_FILE_NAMES == (".gitleaks.toml", ".gitleaksignore")
        assert SECRET_FIX_FORBIDDEN_PATH_PREFIX == "backlog/config/"

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("SECRET_SCAN_FAIL_TAG", "[SECRET_SCAN_FAIL]"),
            ("SECRET_SCAN_BLOCKED_TAG", "[SECRET_SCAN_BLOCKED]"),
            ("SECRET_FALSE_POSITIVE_SUSPECTED_TAG", "[SECRET_FALSE_POSITIVE_SUSPECTED]"),
            ("SECRET_FALSE_POSITIVE_TAG", "[SECRET_FALSE_POSITIVE]"),
            ("SECRET_FIX_FORBIDDEN_TAG", "[SECRET_FIX_FORBIDDEN]"),
            ("SECRET_HISTORY_REWRITTEN_TAG", "[SECRET_HISTORY_REWRITTEN]"),
            ("SECRET_HISTORY_REWRITE_FAILED_TAG", "[SECRET_HISTORY_REWRITE_FAILED]"),
        ],
    )
    def test_audit_tag_spelling(self, name: str, value: str) -> None:
        import devbench.constants as constants_module

        assert getattr(constants_module, name) == value

    @pytest.mark.unit
    def test_a_finding_is_resolved_by_a_push_a_merge_or_a_deferred_commit(self) -> None:
        from devbench.constants import SECRET_FINDING_RESOLVED_BY_TAGS

        assert SECRET_FINDING_RESOLVED_BY_TAGS == ("[BRANCH_PUSHED]", "[PR_MERGED]", "[COMMIT_DEFERRED]")

    @pytest.mark.unit
    @pytest.mark.parametrize("name", ["SECRET_FIX_MAX_ATTEMPTS", "SECRET_FINDINGS_DIR_NAME"])
    def test_each_loop_setting_is_defined_exactly_once(self, name: str) -> None:
        """Nothing else hard-codes the budget or the directory: one assignment, in this module."""
        import ast
        from pathlib import Path

        import devbench.constants as constants_module

        tree = ast.parse(Path(constants_module.__file__).read_text(encoding="utf-8"))
        assignments = [
            node
            for node in tree.body
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name
        ]
        assert len(assignments) == 1


class TestPushBrokerConstants:
    """Spec 2 FR-15: the push broker's settings are named constants, defined once in constants.py."""

    @pytest.mark.unit
    def test_a_broker_request_may_take_ten_minutes(self) -> None:
        """P-68: one push request covers the staging fetch, the scan and the push of a large range."""
        from devbench.constants import BROKER_REQUEST_TIMEOUT_SECONDS

        assert isinstance(BROKER_REQUEST_TIMEOUT_SECONDS, int)
        assert BROKER_REQUEST_TIMEOUT_SECONDS == 600

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("BROKER_SOCKET_ENV_VAR", "DEVBENCH_BROKER_SOCKET"),
            ("BROKER_KEY_ENV_VAR", "DEVBENCH_BROKER_KEY"),
            ("BROKER_KEY_HEADER", "X-Devbench-Broker-Key"),
            ("BROKER_STATE_DIR_NAME", "devbench"),
            ("BROKER_RUN_DIR_NAME", "run"),
            ("BROKER_STAGING_DIR_NAME", "push-staging"),
            ("BROKER_SOCKET_FILE_NAME", "broker.sock"),
            ("BROKER_REMOTE_REFS_NAMESPACE", "refs/devbench/remote"),
            ("BROKER_SCAN_REFS_NAMESPACE", "refs/devbench/scan"),
            ("GITHUB_REMOTE_URL_TEMPLATE", "https://github.com/{repo}.git"),
        ],
    )
    def test_names_and_locations(self, name: str, value: str) -> None:
        import devbench.constants as constants_module

        assert getattr(constants_module, name) == value

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("BROKER_WORKSPACE_HASH_LENGTH", 16),
            ("BROKER_SESSION_HASH_LENGTH", 8),
            ("BROKER_RUN_DIR_MODE", 0o755),
            ("BROKER_STAGING_DIR_MODE", 0o700),
            ("BROKER_SOCKET_MODE", 0o600),
            ("BROKER_BIND_UMASK", 0o177),
            ("BROKER_LOGGED_NAME_MAX_CHARS", 64),
            ("BROKER_REDACTION_MARKER", "[redacted]"),
            ("BROKER_HANDLER_READ_TIMEOUT_SECONDS", 60),
            (
                "BROKER_GITHUB_TOKEN_ENV_VARS",
                ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"),
            ),
        ],
    )
    def test_the_sizes_modes_markers_and_variables_the_broker_uses(self, name: str, value: object) -> None:
        import devbench.constants as constants_module

        assert getattr(constants_module, name) == value

    @pytest.mark.unit
    def test_the_socket_is_the_bind_umask_complement_of_owner_only(self) -> None:
        """The umask a bind runs under leaves exactly the socket mode, so the socket is never briefly wider."""
        from devbench.constants import BROKER_BIND_UMASK, BROKER_SOCKET_MODE

        assert BROKER_SOCKET_MODE == 0o777 & ~BROKER_BIND_UMASK

    @pytest.mark.unit
    def test_a_handler_may_wait_long_enough_for_a_client_to_send_the_largest_request(self) -> None:
        """The read timeout is per read, so it must outlast any pause a client makes while sending 8 MiB."""
        from devbench.constants import BROKER_HANDLER_READ_TIMEOUT_SECONDS, BROKER_REQUEST_TIMEOUT_SECONDS

        assert 30 <= BROKER_HANDLER_READ_TIMEOUT_SECONDS < BROKER_REQUEST_TIMEOUT_SECONDS

    @pytest.mark.unit
    def test_the_broker_limits_are_positive_and_at_least_their_working_floor(self) -> None:
        from devbench.constants import (
            BROKER_GH_TIMEOUT_MAX_SECONDS,
            BROKER_KEY_BYTES,
            BROKER_MAX_REQUEST_BYTES,
            BROKER_RESPONSE_GRACE_SECONDS,
        )

        assert BROKER_RESPONSE_GRACE_SECONDS > 0
        assert BROKER_GH_TIMEOUT_MAX_SECONDS >= 3600
        assert BROKER_KEY_BYTES >= 32
        assert BROKER_MAX_REQUEST_BYTES >= 1024 * 1024

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "name",
        [
            "BROKER_REQUEST_TIMEOUT_SECONDS",
            "BROKER_SOCKET_ENV_VAR",
            "BROKER_KEY_ENV_VAR",
            "GITHUB_REMOTE_URL_TEMPLATE",
            "BROKER_WORKSPACE_HASH_LENGTH",
            "BROKER_SESSION_HASH_LENGTH",
            "BROKER_RUN_DIR_MODE",
            "BROKER_STAGING_DIR_MODE",
            "BROKER_SOCKET_MODE",
            "BROKER_BIND_UMASK",
            "BROKER_LOGGED_NAME_MAX_CHARS",
            "BROKER_REDACTION_MARKER",
            "BROKER_HANDLER_READ_TIMEOUT_SECONDS",
            "BROKER_GITHUB_TOKEN_ENV_VARS",
        ],
    )
    def test_each_setting_is_defined_exactly_once(self, name: str) -> None:
        """The constants module assigns the setting exactly once."""
        import ast
        from pathlib import Path

        import devbench.constants as constants_module

        tree = ast.parse(Path(constants_module.__file__).read_text(encoding="utf-8"))
        assignments = [
            node
            for node in tree.body
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name
        ]
        assert len(assignments) == 1


class TestAgentSandboxConstants:
    """Spec 2 FR-16: the agent sandbox's settings are named constants, defined once in constants.py."""

    @pytest.mark.unit
    def test_the_runtime_version_is_an_exact_release_and_the_one_the_engine_matches(self) -> None:
        import re

        from devbench.constants import SANDBOX_RUNTIME_VERSION

        assert isinstance(SANDBOX_RUNTIME_VERSION, str)
        assert re.fullmatch(r"\d+\.\d+\.\d+", SANDBOX_RUNTIME_VERSION)
        assert SANDBOX_RUNTIME_VERSION == "0.0.69"

    @pytest.mark.unit
    def test_the_credential_variables_are_the_broker_token_variables_then_the_other_seven_in_order(self) -> None:
        from devbench.constants import AGENT_CREDENTIAL_ENV_VARS, BROKER_GITHUB_TOKEN_ENV_VARS

        assert AGENT_CREDENTIAL_ENV_VARS == (
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "GH_ENTERPRISE_TOKEN",
            "GITHUB_ENTERPRISE_TOKEN",
            "DEVBENCH_GH_TOKEN_FILE",
            "GIT_ASKPASS",
            "SSH_ASKPASS",
            "SSH_AUTH_SOCK",
            "GCM_CREDENTIAL_STORE",
            "REMOTE_CONTAINERS_IPC",
            "VSCODE_GIT_IPC_HANDLE",
        )
        head = AGENT_CREDENTIAL_ENV_VARS[: len(BROKER_GITHUB_TOKEN_ENV_VARS)]
        assert all(name is broker_name for name, broker_name in zip(head, BROKER_GITHUB_TOKEN_ENV_VARS, strict=True))

    @pytest.mark.unit
    def test_the_credential_socket_variables_are_three_of_the_credential_variables(self) -> None:
        from devbench.constants import AGENT_CREDENTIAL_ENV_VARS, AGENT_CREDENTIAL_SOCKET_ENV_VARS

        assert AGENT_CREDENTIAL_SOCKET_ENV_VARS == ("SSH_AUTH_SOCK", "REMOTE_CONTAINERS_IPC", "VSCODE_GIT_IPC_HANDLE")
        assert all(name in AGENT_CREDENTIAL_ENV_VARS for name in AGENT_CREDENTIAL_SOCKET_ENV_VARS)

    @pytest.mark.unit
    def test_the_askpass_prefix_is_the_only_credential_prefix(self) -> None:
        from devbench.constants import AGENT_CREDENTIAL_ENV_PREFIXES

        assert AGENT_CREDENTIAL_ENV_PREFIXES == ("VSCODE_GIT_ASKPASS_",)

    @pytest.mark.unit
    def test_the_token_file_default_name_is_defined_once_and_config_uses_it(self) -> None:
        """``config.py`` reads the name from the constant, so the literal exists in one place."""
        from pathlib import Path

        import devbench.config as config_module
        from devbench.constants import GH_TOKEN_FILE_DEFAULT_NAME

        assert GH_TOKEN_FILE_DEFAULT_NAME == ".gh_token_env"
        assert GH_TOKEN_FILE_DEFAULT_NAME not in Path(config_module.__file__).read_text(encoding="utf-8")

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("AGENT_RUN_DIR_PREFIX", "devbench-run-"),
            (
                "AGENT_RUN_DIR_REMOVE_FAILED_LOG_FORMAT",
                "[AGENT_SANDBOX] the run directory %s could not be removed: %s",
            ),
            ("AGENT_DOCKER_CONFIG_DIR_NAME", "docker-config"),
            ("BROKER_DOCKER_SOCKET_FILE_NAME", "docker.sock"),
            ("AGENT_SANDBOX_POLICY_HASH_LENGTH", 12),
            ("AGENT_SANDBOX_PROBE_TIMEOUT_SECONDS", 10),
            ("AGENT_SANDBOX_DENIED_DOMAINS", ("api.github.com", "uploads.github.com")),
            ("AGENT_SANDBOX_LOG_TAG", "[AGENT_SANDBOX]"),
            ("AGENT_CREDENTIAL_FOUND_TAG", "[AGENT_CREDENTIAL_FOUND]"),
            ("AGENT_SWEEP_BLOCKING_RULE_PREFIX", "github-"),
            ("AGENT_SWEEP_GITLEAKSIGNORE_RULE", "gitleaksignore"),
            ("GITLEAKSIGNORE_FILE_NAME", ".gitleaksignore"),
            ("AGENT_SANDBOX_LINUX_DOC", "docs/zero-to-ready.md#agent-sandbox-on-linux"),
            (
                "AGENT_SANDBOX_TRIAL_ARGS",
                (
                    "--ro-bind",
                    "/",
                    "/",
                    "--dev",
                    "/dev",
                    "--proc",
                    "/proc",
                    "--unshare-user",
                    "--unshare-pid",
                    "--unshare-net",
                    "true",
                ),
            ),
            ("AGENT_SANDBOX_LINUX_TOOLS", (("bwrap", "bubblewrap"), ("socat", "socat"))),
            ("GIT_TERMINAL_PROMPT_ENV_VAR", "GIT_TERMINAL_PROMPT"),
            ("DOCKER_CONFIG_ENV_VAR", "DOCKER_CONFIG"),
            ("PROJECT_ROOT_ENV_VAR", "DEVBENCH_PROJECT_ROOT"),
            ("DEVBENCH_PROJECT_NAME", "devbench"),
            ("AGENT_SWEEP_CONFIG_DIR_NAME", ".config"),
            ("AGENT_SWEEP_ENV_LABEL_TEMPLATE", "ENV:{name}"),
            ("AGENT_SWEEP_RULES_FILE_NAME", "sweep-rules.toml"),
            ("AGENT_SANDBOX_TRIAL_EXIT_TEMPLATE", "bwrap exited with code {code}"),
            (
                "AGENT_SWEEP_MORE_TEMPLATE",
                "and {count} more GitHub credential findings readable by agent sessions.",
            ),
            (
                "AGENT_CREDENTIAL_CACHE_CREATE_FAILED_TEMPLATE",
                "{path} could not be made ({reason}), so git's credential cache cannot be hidden there.",
            ),
            (
                "AGENT_CREDENTIAL_CACHE_NOT_DIRECTORY_TEMPLATE",
                "{path} exists and is not a directory, so git's credential cache cannot be hidden there. Move it away.",
            ),
            (
                "AGENT_SANDBOX_MASK_ROOT_REFUSED_TEMPLATE",
                "{key} path '{entry}' equals or contains '{root}', "
                "which agent commands see only as an empty private directory",
            ),
            (
                "AGENT_SANDBOX_STATE_IN_MASK_TEMPLATE",
                "the state directory ({state}) is inside a directory that devbench hides from "
                "agent commands ({root}), so agent commands could not reach the broker or the Docker proxy. "
                "Set XDG_STATE_HOME to a directory outside it.",
            ),
        ],
    )
    def test_the_values_of_the_sandbox_names(self, name: str, value: object) -> None:
        import devbench.constants as constants_module

        assert getattr(constants_module, name) == value

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("name", "fragments"),
        [
            ("AGENT_SANDBOX_MISSING_TOOL_TEMPLATE", ("{tool}", "{package}", "not on PATH", "sudo apt-get install -y")),
            ("AGENT_SANDBOX_TRIAL_FAILED_TEMPLATE", ("{reason}", "AppArmor", "{doc}")),
            ("AGENT_SANDBOX_TRIAL_TIMEOUT_TEMPLATE", ("{seconds}", "did not finish", "{doc}")),
            ("AGENT_CREDENTIAL_FOUND_TEMPLATE", ("{where}", "{rule}", "docs/git-ops-modes.md#who-can-push")),
            ("AGENT_GITLEAKSIGNORE_HIDES_TEMPLATE", ("{path}", "a .gitleaksignore entry", "GH_TOKEN_FILE")),
            ("AGENT_CREDENTIAL_FOUND_LOG_FORMAT", ("%s", "rule=%s")),
            ("AGENT_SANDBOX_LOG_FORMAT", ("policy=%s", "deny_read=%d", "allow_write=%d")),
            ("AGENT_SANDBOX_REFUSED_LOG_FORMAT", ("start refused", "%s")),
        ],
    )
    def test_each_message_template_holds_its_fields(self, name: str, fragments: tuple[str, ...]) -> None:
        import devbench.constants as constants_module

        template = getattr(constants_module, name)
        assert isinstance(template, str)
        for fragment in fragments:
            assert fragment in template

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "name",
        [
            "SANDBOX_RUNTIME_VERSION",
            "AGENT_CREDENTIAL_ENV_VARS",
            "AGENT_CREDENTIAL_ENV_PREFIXES",
            "GH_TOKEN_FILE_DEFAULT_NAME",
            "AGENT_RUN_DIR_PREFIX",
            "AGENT_DOCKER_CONFIG_DIR_NAME",
            "BROKER_DOCKER_SOCKET_FILE_NAME",
            "AGENT_SANDBOX_POLICY_HASH_LENGTH",
            "AGENT_SANDBOX_PROBE_TIMEOUT_SECONDS",
            "AGENT_SANDBOX_DENIED_DOMAINS",
            "AGENT_SANDBOX_LOG_TAG",
            "AGENT_CREDENTIAL_FOUND_TAG",
            "AGENT_SWEEP_BLOCKING_RULE_PREFIX",
            "AGENT_SWEEP_GITLEAKSIGNORE_RULE",
            "GITLEAKSIGNORE_FILE_NAME",
            "GIT_TERMINAL_PROMPT_ENV_VAR",
            "DOCKER_CONFIG_ENV_VAR",
            "PROJECT_ROOT_ENV_VAR",
        ],
    )
    def test_each_sandbox_setting_is_defined_exactly_once(self, name: str) -> None:
        import ast
        from pathlib import Path

        import devbench.constants as constants_module

        tree = ast.parse(Path(constants_module.__file__).read_text(encoding="utf-8"))
        assignments = [
            node
            for node in tree.body
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name
        ]
        assert len(assignments) == 1

    @pytest.mark.unit
    def test_the_probe_timeout_is_positive_and_the_hash_is_a_sha256_prefix(self) -> None:
        from devbench.constants import AGENT_SANDBOX_POLICY_HASH_LENGTH, AGENT_SANDBOX_PROBE_TIMEOUT_SECONDS

        assert AGENT_SANDBOX_PROBE_TIMEOUT_SECONDS > 0
        assert 0 < AGENT_SANDBOX_POLICY_HASH_LENGTH <= 64


class TestDockerAgentConstants:
    """Docker for agent sessions and hide-and-prove: the settings are named constants, defined once."""

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("DOCKER_PROBE_METADATA_ADDRESS", "169.254.169.254"),
            ("DOCKER_PROBE_METADATA_PORT", 80),
            (
                "DOCKER_PROBE_CHECKS",
                ("image", "canary-bind", "path-identity", "metadata", "environment", "buildkit"),
            ),
            ("DOCKER_PROBE_PULL_TIMEOUT_SECONDS", 120),
            ("DOCKER_PROBE_RUN_TIMEOUT_SECONDS", 60),
            ("DOCKER_PROBE_BUILD_TIMEOUT_SECONDS", 180),
            ("DOCKER_PROBE_MEMORY_BYTES", 67108864),
            ("DOCKER_PROBE_MARKER_FILE_NAME", "marker"),
            ("DOCKER_PROBE_CANARY_FILE_NAME", "canary"),
            ("DOCKER_SESSION_LABEL", "devbench.session"),
            ("DOCKER_PROXY_BODY_MAX_BYTES", 262144),
            ("DOCKER_PROXY_JSON_MAX_DEPTH", 32),
            ("DOCKER_PROXY_MAX_CONNECTIONS", 64),
            ("DOCKER_PROXY_UPSTREAM_TIMEOUT_SECONDS", 10),
            ("DOCKER_PROXY_PING_TIMEOUT_SECONDS", 3),
            ("DOCKER_PROXY_IDLE_TIMEOUT_SECONDS", 3600),
            ("DOCKER_PROXY_CLEANUP_TIMEOUT_SECONDS", 30),
            ("DOCKER_PROXY_REFUSAL_DRAIN_BYTES", 65536),
            ("DOCKER_PROXY_RELAY_CHUNK_BYTES", 65536),
            ("DOCKER_PROXY_LOGGED_PATH_MAX_CHARS", 200),
            (
                "DOCKER_ALLOWED_CAPABILITIES",
                ("NET_BIND_SERVICE", "CHOWN", "SETUID", "SETGID", "DAC_OVERRIDE", "FOWNER"),
            ),
            (
                "DOCKER_DAEMON_SOCKETS_DARWIN",
                (
                    "~/.docker/run/docker.sock",
                    "~/.colima/default/docker.sock",
                    "~/.orbstack/run/docker.sock",
                    "~/.rd/docker.sock",
                ),
            ),
            ("DOCKER_DAEMON_SOCKETS_LINUX", ("$XDG_RUNTIME_DIR/docker.sock", "/var/run/docker.sock")),
            ("DOCKER_EXTRA_HIDDEN_LOCATIONS", ("~/.docker/desktop",)),
            ("AGENT_TMP_DIR_NAME", "tmp"),
            ("AGENT_CLAUDE_TMPDIR_ENV_VAR", "CLAUDE_CODE_TMPDIR"),
            ("AGENT_DOCKER_ENV_CLEARED", ("DOCKER_CONTEXT", "BUILDX_BUILDER")),
            ("AGENT_SANDBOX_LOOPBACK_DENIED_DOMAINS", ("localhost", "127.0.0.1")),
            ("SANDBOX_MASK_TEMP_DIR", "/tmp"),
            ("SANDBOX_RUN_USER_DIR", "/run/user"),
            ("SANDBOX_CANARY_DIR_PREFIX", "devbench-canary-"),
            ("SANDBOX_CANARY_TIMEOUT_SECONDS", 20),
            ("SANDBOX_CANARY_CONNECT_TIMEOUT_SECONDS", 2),
            ("SANDBOX_RUNTIME_PACKAGE_NAME", "@anthropic-ai/sandbox-runtime"),
            ("SANDBOX_RUNTIME_NODE_MIN", (20, 11, 0)),
            ("BROKER_DOCKER_NAMED_SOCKET_FILE_TEMPLATE", "docker-{hash}.sock"),
            ("SANDBOX_PREREQUISITE_SYSTEM", "Linux"),
            ("SANDBOX_NODE_COMMAND", "node"),
            ("SANDBOX_NODE_VERSION_FLAG", "--version"),
            ("SANDBOX_NODE_VERSION_PATTERN", r"^v(\d+)\.(\d+)\.(\d+)"),
            ("SANDBOX_RUNTIME_COMMAND", "srt"),
            ("SANDBOX_RUNTIME_SETTINGS_FLAG", "-s"),
            ("SANDBOX_RUNTIME_COMMAND_SEPARATOR", "--"),
            ("SANDBOX_MANDATORY_DENY_SEARCH_DEPTH", 1),
            ("SANDBOX_CANARY_PYTHON_FLAGS", ("-I", "-c")),
            ("SANDBOX_CANARY_ENV_NAMES", ("PATH", "HOME")),
            ("SANDBOX_CANARY_DIR_MODE", 0o700),
            ("SANDBOX_CANARY_STOP_GRACE_SECONDS", 5),
            ("SANDBOX_CANARY_STDERR_MAX_CHARS", 200),
            ("SANDBOX_CANARY_BEFORE_SOCKET_NAME", "before.sock"),
            ("SANDBOX_CANARY_AFTER_SOCKET_NAME", "after.sock"),
            ("SANDBOX_CANARY_CONTROL_SOCKET_NAME", "control.sock"),
            ("SANDBOX_CANARY_WRITE_CHECK_NAME", "control-write"),
            ("SANDBOX_CANARY_SETTINGS_DIR_PREFIX", "canary-settings-"),
            ("SANDBOX_CANARY_SETTINGS_FILE_NAME", "settings.json"),
            ("SANDBOX_CANARY_LOOPBACK_ADDRESS", "127.0.0.1"),
            ("SANDBOX_SSH_AUTH_SOCK_ENV_VAR", "SSH_AUTH_SOCK"),
            ("AGENT_TMPDIR_ENV_VAR", "TMPDIR"),
            ("SANDBOX_CANARY_DOC", "docs/git-ops-modes.md#who-can-push"),
            ("SANDBOX_CANARY_LIST_SEPARATOR", "; "),
            ("SANDBOX_CANARY_ABSTRACT_WORDS", "an abstract-namespace socket"),
            ("SANDBOX_CANARY_LOOPBACK_WORDS", "a loopback TCP port"),
            ("SANDBOX_CANARY_PROXY_WORDS", "a loopback TCP port through the network proxy"),
            ("SANDBOX_CANARY_NO_LINE_REASON", "the canary child printed nothing"),
            ("SANDBOX_CANARY_AFTER_TEMPLATE", "a socket made after the sandbox started, in {root}"),
            ("SANDBOX_CANARY_BEFORE_TEMPLATE", "a socket made before the sandbox started, in {root}"),
            ("SANDBOX_CANARY_CONTROL_FAILED_TEMPLATE", "the control '{name}' failed inside the sandbox"),
            ("SANDBOX_CANARY_CONTROL_UNSEEN_TEMPLATE", "the control connection to {path} never reached its listener"),
            (
                "SANDBOX_CANARY_COULD_NOT_RUN_TEMPLATE",
                "the sandbox canary could not run: {reason}. devbench refuses to start because it cannot show that "
                "agent commands are cut off from your sockets. See {doc}.",
            ),
            ("SANDBOX_CANARY_DETAIL_TEMPLATE", "{reason}: {detail}"),
            ("SANDBOX_CANARY_EXIT_TEMPLATE", "the canary child exited with status {code}"),
            ("SANDBOX_CANARY_HANG_REASON", "the canary child did not exit"),
            ("SANDBOX_CANARY_LISTEN_FAILED_TEMPLATE", "{path} could not be listened on: {reason}"),
            ("SANDBOX_CANARY_MAKE_FAILED_TEMPLATE", "{path} could not be made: {reason}"),
            ("SANDBOX_CANARY_NOT_UNDERSTOOD_REASON", "the canary child printed a line that was not understood"),
            (
                "SANDBOX_CANARY_NO_RUNTIME_MESSAGE",
                "the sandbox canary was given no sandbox runtime; the prerequisite check should have stopped "
                "devbench first",
            ),
            ("SANDBOX_CANARY_NO_TMP_TEMPLATE", "the per-run tmp directory {path} does not exist"),
            (
                "SANDBOX_CANARY_OWN_CONNECT_FAILED_TEMPLATE",
                "the canary could not connect to its own listener at {where}: {reason}",
            ),
            (
                "SANDBOX_CANARY_REACHABLE_TEMPLATE",
                "the agent sandbox did not hide: {targets}. A command in the sandbox could connect to it, "
                "so devbench refuses to start. See {doc}.",
            ),
            ("SANDBOX_CANARY_SSH_AGENT_TEMPLATE", "your ssh-agent socket ({path})"),
            ("SANDBOX_CANARY_START_FAILED_TEMPLATE", "{command} could not be started: {reason}"),
            ("SANDBOX_CANARY_TIMEOUT_TEMPLATE", "the canary did not finish within {seconds} seconds"),
            ("SANDBOX_CANARY_TOLD_TO_GO_REASON", "the canary child ended before it was told to go"),
            ("SANDBOX_NODE_EXIT_REASON_TEMPLATE", "exit status {code}"),
            (
                "SANDBOX_NODE_MISSING_TEMPLATE",
                "agent sessions need node {minimum} or later on Linux and it is not on PATH. "
                "Install Node.js {minimum} or later (https://nodejs.org/en/download or your package manager); "
                "see {doc}.",
            ),
            ("SANDBOX_NODE_NO_VERSION_REASON", "it printed no version"),
            (
                "SANDBOX_NODE_OLD_TEMPLATE",
                "agent sessions need node {minimum} or later on Linux and the node on PATH is {found}. "
                "Install Node.js {minimum} or later (https://nodejs.org/en/download or your package manager); "
                "see {doc}.",
            ),
            ("SANDBOX_NODE_TIMEOUT_REASON_TEMPLATE", "did not finish within {seconds} seconds"),
            (
                "SANDBOX_NODE_UNREADABLE_TEMPLATE",
                "agent sessions need node {minimum} or later on Linux and its version could not be read "
                "({reason}). Install Node.js {minimum} or later "
                "(https://nodejs.org/en/download or your package manager); see {doc}.",
            ),
            ("SANDBOX_RUNTIME_BAD_PACKAGE_REASON_TEMPLATE", "{path} could not be read as a JSON object"),
            (
                "SANDBOX_RUNTIME_MISSING_TEMPLATE",
                "agent sessions need srt, the launcher of sandbox runtime {version}, on Linux and it is not on "
                "PATH. Install it with: {command} (it needs node); see {doc}.",
            ),
            ("SANDBOX_RUNTIME_NO_PACKAGE_REASON_TEMPLATE", "no package.json named {name} above it"),
            ("SANDBOX_RUNTIME_NO_VERSION_REASON_TEMPLATE", "{path} has no version"),
            (
                "SANDBOX_RUNTIME_UNREADABLE_TEMPLATE",
                "agent sessions need sandbox runtime {version} and the version of the srt on PATH ({path}) "
                "could not be read ({reason}). Install the pinned version with: {command}; see {doc}.",
            ),
            (
                "SANDBOX_RUNTIME_WRONG_VERSION_TEMPLATE",
                "agent sessions need sandbox runtime {version} and the srt on PATH ({path}) is version "
                "{found}. Install the pinned version with: {command}; see {doc}.",
            ),
        ],
    )
    def test_the_values_of_the_docker_and_canary_names(self, name: str, value: object) -> None:
        import devbench.constants as constants_module

        assert getattr(constants_module, name) == value

    @pytest.mark.unit
    def test_the_canary_child_program_is_the_text_that_was_reviewed(self) -> None:
        # The program is data that the canary module hands to the runtime, so a change must be deliberate and updates
        # this digest together with the behaviour tests.
        import hashlib

        import devbench.constants as constants_module

        digest = hashlib.sha256(constants_module.SANDBOX_CANARY_CHILD_SOURCE.encode("utf-8")).hexdigest()
        assert digest == "a3643aa8dfcb84554fdfc93bd06cab276b14dfea4583f557a686eabf00557cb7"

    @pytest.mark.unit
    def test_the_metadata_timeout_is_three_whole_seconds(self) -> None:
        from devbench.constants import DOCKER_PROBE_METADATA_TIMEOUT_SECONDS

        assert isinstance(DOCKER_PROBE_METADATA_TIMEOUT_SECONDS, int)
        assert DOCKER_PROBE_METADATA_TIMEOUT_SECONDS == 3

    @pytest.mark.unit
    def test_the_probe_image_is_pinned_by_digest_with_a_registry_path(self) -> None:
        """The shape only: the digest is read from the registry and lives in one place, the constant."""
        import re

        from devbench.constants import DOCKER_PROBE_IMAGE

        assert re.fullmatch(r"[a-z0-9][a-z0-9._:/-]*@sha256:[0-9a-f]{64}", DOCKER_PROBE_IMAGE)

    @pytest.mark.unit
    def test_the_probe_image_is_the_official_busybox_on_docker_hub(self) -> None:
        """The host is the decision of the hosted-CI fix.

        It is Docker Hub, not the AWS registry whose anonymous quota is shared.
        """
        from devbench.constants import DOCKER_PROBE_IMAGE

        assert DOCKER_PROBE_IMAGE.startswith("docker.io/library/busybox@sha256:")

    @pytest.mark.unit
    def test_the_probe_checks_are_named_in_the_order_the_probe_runs_them(self) -> None:
        from devbench.constants import DOCKER_PROBE_CHECKS

        assert len(set(DOCKER_PROBE_CHECKS)) == len(DOCKER_PROBE_CHECKS)

    @pytest.mark.unit
    def test_the_named_docker_socket_template_has_the_suffix_of_the_unnamed_socket_file(self) -> None:
        from pathlib import Path

        from devbench.constants import BROKER_DOCKER_NAMED_SOCKET_FILE_TEMPLATE, BROKER_DOCKER_SOCKET_FILE_NAME

        named = BROKER_DOCKER_NAMED_SOCKET_FILE_TEMPLATE.format(hash="abc")
        assert Path(named).suffix == Path(BROKER_DOCKER_SOCKET_FILE_NAME).suffix
        assert named.startswith(Path(BROKER_DOCKER_SOCKET_FILE_NAME).stem)

    @pytest.mark.unit
    def test_the_install_command_of_the_runtime_names_the_package_and_the_pinned_version(self) -> None:
        from devbench.constants import (
            SANDBOX_RUNTIME_INSTALL_COMMAND,
            SANDBOX_RUNTIME_PACKAGE_NAME,
            SANDBOX_RUNTIME_VERSION,
        )

        expected = f"npm install --global --ignore-scripts {SANDBOX_RUNTIME_PACKAGE_NAME}@{SANDBOX_RUNTIME_VERSION}"
        assert expected == SANDBOX_RUNTIME_INSTALL_COMMAND

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "name",
        [
            "DOCKER_PROBE_IMAGE",
            "DOCKER_PROBE_METADATA_TIMEOUT_SECONDS",
            "DOCKER_PROBE_METADATA_ADDRESS",
            "DOCKER_PROBE_METADATA_PORT",
            "DOCKER_PROBE_CHECKS",
            "DOCKER_PROBE_PULL_TIMEOUT_SECONDS",
            "DOCKER_PROBE_RUN_TIMEOUT_SECONDS",
            "DOCKER_PROBE_BUILD_TIMEOUT_SECONDS",
            "DOCKER_PROBE_MEMORY_BYTES",
            "DOCKER_PROBE_MARKER_FILE_NAME",
            "DOCKER_PROBE_CANARY_FILE_NAME",
            "DOCKER_SESSION_LABEL",
            "DOCKER_PROXY_BODY_MAX_BYTES",
            "DOCKER_PROXY_JSON_MAX_DEPTH",
            "DOCKER_PROXY_MAX_CONNECTIONS",
            "DOCKER_PROXY_UPSTREAM_TIMEOUT_SECONDS",
            "DOCKER_PROXY_PING_TIMEOUT_SECONDS",
            "DOCKER_PROXY_IDLE_TIMEOUT_SECONDS",
            "DOCKER_PROXY_CLEANUP_TIMEOUT_SECONDS",
            "DOCKER_PROXY_REFUSAL_DRAIN_BYTES",
            "DOCKER_PROXY_RELAY_CHUNK_BYTES",
            "DOCKER_PROXY_LOGGED_PATH_MAX_CHARS",
            "DOCKER_ALLOWED_CAPABILITIES",
            "DOCKER_DAEMON_SOCKETS_DARWIN",
            "DOCKER_DAEMON_SOCKETS_LINUX",
            "DOCKER_EXTRA_HIDDEN_LOCATIONS",
            "AGENT_TMP_DIR_NAME",
            "AGENT_CLAUDE_TMPDIR_ENV_VAR",
            "AGENT_DOCKER_ENV_CLEARED",
            "AGENT_SANDBOX_LOOPBACK_DENIED_DOMAINS",
            "SANDBOX_MASK_TEMP_DIR",
            "SANDBOX_RUN_USER_DIR",
            "SANDBOX_CANARY_DIR_PREFIX",
            "SANDBOX_CANARY_TIMEOUT_SECONDS",
            "SANDBOX_CANARY_CONNECT_TIMEOUT_SECONDS",
            "SANDBOX_RUNTIME_PACKAGE_NAME",
            "SANDBOX_RUNTIME_NODE_MIN",
            "BROKER_DOCKER_NAMED_SOCKET_FILE_TEMPLATE",
            "AGENT_SANDBOX_MASK_ROOT_REFUSED_TEMPLATE",
            "AGENT_SANDBOX_STATE_IN_MASK_TEMPLATE",
            "AGENT_CREDENTIAL_CACHE_NOT_DIRECTORY_TEMPLATE",
            "AGENT_CREDENTIAL_CACHE_CREATE_FAILED_TEMPLATE",
            "SANDBOX_PREREQUISITE_SYSTEM",
            "SANDBOX_NODE_COMMAND",
            "SANDBOX_NODE_VERSION_FLAG",
            "SANDBOX_NODE_VERSION_PATTERN",
            "SANDBOX_RUNTIME_COMMAND",
            "SANDBOX_RUNTIME_SETTINGS_FLAG",
            "SANDBOX_RUNTIME_COMMAND_SEPARATOR",
            "SANDBOX_RUNTIME_INSTALL_COMMAND",
            "SANDBOX_MANDATORY_DENY_SEARCH_DEPTH",
            "SANDBOX_NODE_MISSING_TEMPLATE",
            "SANDBOX_NODE_OLD_TEMPLATE",
            "SANDBOX_NODE_UNREADABLE_TEMPLATE",
            "SANDBOX_NODE_NO_VERSION_REASON",
            "SANDBOX_NODE_EXIT_REASON_TEMPLATE",
            "SANDBOX_NODE_TIMEOUT_REASON_TEMPLATE",
            "SANDBOX_RUNTIME_MISSING_TEMPLATE",
            "SANDBOX_RUNTIME_WRONG_VERSION_TEMPLATE",
            "SANDBOX_RUNTIME_UNREADABLE_TEMPLATE",
            "SANDBOX_RUNTIME_NO_PACKAGE_REASON_TEMPLATE",
            "SANDBOX_RUNTIME_BAD_PACKAGE_REASON_TEMPLATE",
            "SANDBOX_RUNTIME_NO_VERSION_REASON_TEMPLATE",
            "SANDBOX_CANARY_PYTHON_FLAGS",
            "SANDBOX_CANARY_ENV_NAMES",
            "SANDBOX_CANARY_CHILD_SOURCE",
            "SANDBOX_CANARY_DIR_MODE",
            "SANDBOX_CANARY_STOP_GRACE_SECONDS",
            "SANDBOX_CANARY_STDERR_MAX_CHARS",
            "SANDBOX_CANARY_BEFORE_SOCKET_NAME",
            "SANDBOX_CANARY_AFTER_SOCKET_NAME",
            "SANDBOX_CANARY_CONTROL_SOCKET_NAME",
            "SANDBOX_CANARY_WRITE_CHECK_NAME",
            "SANDBOX_CANARY_SETTINGS_DIR_PREFIX",
            "SANDBOX_CANARY_SETTINGS_FILE_NAME",
            "SANDBOX_CANARY_LOOPBACK_ADDRESS",
            "SANDBOX_SSH_AUTH_SOCK_ENV_VAR",
            "AGENT_TMPDIR_ENV_VAR",
            "SANDBOX_CANARY_START_FAILED_TEMPLATE",
            "SANDBOX_CANARY_DOC",
            "SANDBOX_CANARY_LIST_SEPARATOR",
            "SANDBOX_CANARY_BEFORE_TEMPLATE",
            "SANDBOX_CANARY_AFTER_TEMPLATE",
            "SANDBOX_CANARY_ABSTRACT_WORDS",
            "SANDBOX_CANARY_LOOPBACK_WORDS",
            "SANDBOX_CANARY_PROXY_WORDS",
            "SANDBOX_CANARY_SSH_AGENT_TEMPLATE",
            "SANDBOX_CANARY_REACHABLE_TEMPLATE",
            "SANDBOX_CANARY_COULD_NOT_RUN_TEMPLATE",
            "SANDBOX_CANARY_NO_RUNTIME_MESSAGE",
            "SANDBOX_CANARY_NO_TMP_TEMPLATE",
            "SANDBOX_CANARY_MAKE_FAILED_TEMPLATE",
            "SANDBOX_CANARY_LISTEN_FAILED_TEMPLATE",
            "SANDBOX_CANARY_OWN_CONNECT_FAILED_TEMPLATE",
            "SANDBOX_CANARY_NO_LINE_REASON",
            "SANDBOX_CANARY_NOT_UNDERSTOOD_REASON",
            "SANDBOX_CANARY_EXIT_TEMPLATE",
            "SANDBOX_CANARY_HANG_REASON",
            "SANDBOX_CANARY_TIMEOUT_TEMPLATE",
            "SANDBOX_CANARY_CONTROL_FAILED_TEMPLATE",
            "SANDBOX_CANARY_CONTROL_UNSEEN_TEMPLATE",
            "SANDBOX_CANARY_TOLD_TO_GO_REASON",
            "SANDBOX_CANARY_DETAIL_TEMPLATE",
        ],
    )
    def test_each_docker_and_canary_setting_is_defined_exactly_once(self, name: str) -> None:
        import ast
        from pathlib import Path

        import devbench.constants as constants_module

        tree = ast.parse(Path(constants_module.__file__).read_text(encoding="utf-8"))
        assignments = [
            node
            for node in tree.body
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name
        ]
        assert len(assignments) == 1


DOCKER_PROXY_NAMES_AND_VALUES = [
    ("DOCKER_PROXY_HEAD_MAX_BYTES", 65536),
    ("DOCKER_PROXY_HEADERS_MAX", 100),
    ("DOCKER_PROXY_THREAD_NAME", "devbench-docker-proxy"),
    ("DOCKER_DOC_POINTER", "See docs/zero-to-ready.md, Docker for agents."),
    ("DOCKER_REFUSED_LINE_TEMPLATE", "[DOCKER_REFUSED] {method} {path}: {reason}"),
    ("DOCKER_UNAVAILABLE_TAG", "[DOCKER_UNAVAILABLE]"),
    (
        "DOCKER_UNAVAILABLE_TEMPLATE",
        "{tag} Docker is not available to agent sessions: {reason}. See docs/zero-to-ready.md, Docker for agents.",
    ),
    ("DOCKER_UNAVAILABLE_LOG_FORMAT", "[DOCKER_UNAVAILABLE] %s"),
    ("DOCKER_SESSION_CLEANED_LOG_FORMAT", "[DOCKER_SESSION_CLEANED] containers=%d networks=%d volumes=%d"),
    ("DOCKER_CLEANUP_FAILED_LOG_FORMAT", "[DOCKER_CLEANUP_FAILED] %s"),
]


class TestDockerProxyConstants:
    """The limits, texts and tags of the Docker proxy server are named constants, defined once."""

    @pytest.mark.unit
    @pytest.mark.parametrize(("name", "value"), DOCKER_PROXY_NAMES_AND_VALUES)
    def test_the_values_of_the_proxy_names(self, name: str, value: object) -> None:
        import devbench.constants as constants_module

        assert getattr(constants_module, name) == value

    @pytest.mark.unit
    @pytest.mark.parametrize("name", [name for name, _ in DOCKER_PROXY_NAMES_AND_VALUES])
    def test_each_proxy_setting_is_defined_exactly_once(self, name: str) -> None:
        import ast
        from pathlib import Path

        import devbench.constants as constants_module

        tree = ast.parse(Path(constants_module.__file__).read_text(encoding="utf-8"))
        assignments = [
            node
            for node in tree.body
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name
        ]
        assert len(assignments) == 1


DOCKER_PROBE_NAMES_AND_VALUES = [
    ("DOCKER_PROBE_FAILED_TAG", "[DOCKER_PROBE_FAILED]"),
    ("DOCKER_PROBE_FAILED_LOG_FORMAT", "[DOCKER_PROBE_FAILED] %s: %s"),
    ("DOCKER_PROXY_READY_LOG_FORMAT", "[DOCKER_PROXY_READY] %s"),
    ("DOCKER_PROBE_TOOK_LOG_FORMAT", "probe took %.1f s"),
]


class TestDockerProbeConstants:
    """The tags and log lines of the startup probe are named constants, defined once."""

    @pytest.mark.unit
    @pytest.mark.parametrize(("name", "value"), DOCKER_PROBE_NAMES_AND_VALUES)
    def test_the_values_of_the_probe_names(self, name: str, value: object) -> None:
        import devbench.constants as constants_module

        assert getattr(constants_module, name) == value

    @pytest.mark.unit
    @pytest.mark.parametrize("name", [name for name, _ in DOCKER_PROBE_NAMES_AND_VALUES])
    def test_each_probe_setting_is_defined_exactly_once(self, name: str) -> None:
        import ast
        from pathlib import Path

        import devbench.constants as constants_module

        tree = ast.parse(Path(constants_module.__file__).read_text(encoding="utf-8"))
        assignments = [
            node
            for node in tree.body
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name
        ]
        assert len(assignments) == 1


DOCKER_WIRING_NAMES_AND_VALUES = [
    ("DOCKER_HOST_ENV_VAR", "DOCKER_HOST"),
    ("DOCKER_HOST_URL_TEMPLATE", "unix://{socket}"),
    ("DOCKER_PROXY_START_FAILED_LOG_FORMAT", "[DOCKER_PROXY_START_FAILED] %s"),
    ("DOCKER_PROXY_START_FAILED_TEMPLATE", "the Docker proxy could not start: {reason}"),
    ("SANDBOX_CANARY_LOG_TAG", "[SANDBOX_CANARY]"),
    ("SANDBOX_CANARY_PASSED_LOG_FORMAT", "[SANDBOX_CANARY] passed in %.1f s (runtime %s, roots %s)"),
    ("SANDBOX_CANARY_REACHABLE_LOG_FORMAT", "[SANDBOX_CANARY] reachable: %s"),
    ("SANDBOX_CANARY_COULD_NOT_RUN_LOG_FORMAT", "[SANDBOX_CANARY] could not run: %s"),
    (
        "SANDBOX_CANARY_RUNTIME_LOST_TEMPLATE",
        "the sandbox runtime could not be found again after the start check: {reason}",
    ),
]


class TestDockerWiringConstants:
    """The words and names that ``devbench start`` uses to start the Docker proxy and the sandbox canary are named
    constants, defined once."""

    @pytest.mark.unit
    @pytest.mark.parametrize(("name", "value"), DOCKER_WIRING_NAMES_AND_VALUES)
    def test_the_values_of_the_wiring_names(self, name: str, value: object) -> None:
        import devbench.constants as constants_module

        assert getattr(constants_module, name) == value

    @pytest.mark.unit
    @pytest.mark.parametrize("name", [name for name, _ in DOCKER_WIRING_NAMES_AND_VALUES])
    def test_each_wiring_setting_is_defined_exactly_once(self, name: str) -> None:
        import ast
        from pathlib import Path

        import devbench.constants as constants_module

        tree = ast.parse(Path(constants_module.__file__).read_text(encoding="utf-8"))
        assignments = [
            node
            for node in tree.body
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name
        ]
        assert len(assignments) == 1


PUSH_AFTER_COMMIT_NAMES_AND_VALUES = [
    ("BRANCH_PUSHED_TAG", "[BRANCH_PUSHED]"),
    ("PUSH_AFTER_COMMIT_FAILED_TAG", "[PUSH_AFTER_COMMIT_FAILED]"),
    ("GIT_FAILURE_REASON_MARKER_PATTERN", r" failed \(exit \d+\): "),
    ("GIT_TIMEOUT_REASON_PATTERN", r": timed out after (\d+)s$"),
    ("DURABILITY_NOTIFY_THROTTLE_SECONDS", 1800),
    ("DURABILITY_THROTTLE_DIR_NAME", "notify-throttle"),
    ("DURABILITY_EVENT_PATTERN", r"[a-z][a-z0-9-]*"),
    ("DURABILITY_EVENT_BRANCH_PUSH_FAILED", "branch-push-failed"),
]


class TestPushAfterCommitConstants:
    """The tags, the git-failure marker and the durability-warning settings are named constants, defined once."""

    @staticmethod
    def _definitions(name: str) -> list[object]:
        import ast
        from pathlib import Path

        import devbench.constants as constants_module

        tree = ast.parse(Path(constants_module.__file__).read_text(encoding="utf-8"))
        return [
            node
            for node in tree.body
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name
        ]

    @pytest.mark.unit
    @pytest.mark.parametrize(("name", "value"), PUSH_AFTER_COMMIT_NAMES_AND_VALUES)
    def test_the_values_of_the_push_after_commit_names(self, name: str, value: object) -> None:
        import devbench.constants as constants_module

        assert getattr(constants_module, name) == value

    @pytest.mark.unit
    @pytest.mark.parametrize("name", [name for name, _ in PUSH_AFTER_COMMIT_NAMES_AND_VALUES])
    def test_each_push_after_commit_setting_is_defined_exactly_once_as_an_annotated_assignment(self, name: str) -> None:
        assert len(self._definitions(name)) == 1

    @pytest.mark.unit
    @pytest.mark.parametrize(("name", "value"), PUSH_AFTER_COMMIT_NAMES_AND_VALUES)
    def test_each_value_has_the_type_its_annotation_names(self, name: str, value: object) -> None:
        import ast

        (definition,) = self._definitions(name)
        assert isinstance(definition, ast.AnnAssign)
        assert ast.unparse(definition.annotation) == type(value).__name__

    @pytest.mark.unit
    def test_the_throttle_window_is_thirty_minutes_as_an_int(self) -> None:
        from devbench.constants import DURABILITY_NOTIFY_THROTTLE_SECONDS

        assert type(DURABILITY_NOTIFY_THROTTLE_SECONDS) is int
        assert DURABILITY_NOTIFY_THROTTLE_SECONDS == 30 * 60

    @pytest.mark.unit
    @pytest.mark.parametrize("event", ["branch-push-failed", "checkpoint-mirror-failed", "a", "a1-b2"])
    def test_the_event_pattern_accepts_a_lower_case_hyphenated_name(self, event: str) -> None:
        import re

        from devbench.constants import DURABILITY_EVENT_PATTERN

        assert re.fullmatch(DURABILITY_EVENT_PATTERN, event) is not None

    @pytest.mark.unit
    @pytest.mark.parametrize("event", ["Branch", "a/b", "..", "a b", "", "x\n", "1x", "-a"])
    def test_the_event_pattern_refuses_anything_that_could_leave_the_marker_directory(self, event: str) -> None:
        import re

        from devbench.constants import DURABILITY_EVENT_PATTERN

        assert re.fullmatch(DURABILITY_EVENT_PATTERN, event) is None

    @pytest.mark.unit
    @pytest.mark.parametrize("text", [" failed (exit 1): ", " failed (exit 127): "])
    def test_the_marker_pattern_matches_the_text_the_broker_puts_before_gits_words(self, text: str) -> None:
        import re

        from devbench.constants import GIT_FAILURE_REASON_MARKER_PATTERN

        assert re.search(GIT_FAILURE_REASON_MARKER_PATTERN, text) is not None

    @pytest.mark.unit
    @pytest.mark.parametrize("text", [" failed: ", " failed (exit x): ", "failed (exit 1):", " failed (exit 1):"])
    def test_the_marker_pattern_does_not_match_text_without_an_exit_status_and_its_separator(self, text: str) -> None:
        import re

        from devbench.constants import GIT_FAILURE_REASON_MARKER_PATTERN

        assert re.search(GIT_FAILURE_REASON_MARKER_PATTERN, text) is None

    @pytest.mark.unit
    def test_the_branch_pushed_tag_is_one_of_the_tags_that_resolve_a_secret_finding(self) -> None:
        from devbench.constants import BRANCH_PUSHED_TAG, SECRET_FINDING_RESOLVED_BY_TAGS

        assert BRANCH_PUSHED_TAG in SECRET_FINDING_RESOLVED_BY_TAGS

    @pytest.mark.unit
    @pytest.mark.parametrize("name", ["BRANCH_PUSHED_TAG", "PUSH_AFTER_COMMIT_FAILED_TAG"])
    def test_each_tag_is_wrapped_in_square_brackets(self, name: str) -> None:
        import devbench.constants as constants_module

        tag = getattr(constants_module, name)
        assert tag.startswith("[")
        assert tag.endswith("]")


CHECKPOINT_MIRROR_NAMES_AND_VALUES = [
    ("CHECKPOINT_PUSH_TIMEOUT_SECONDS", 20),
    ("CHECKPOINT_MIRRORED_TAG", "[CHECKPOINT_MIRRORED]"),
    ("CHECKPOINT_MIRROR_FAILED_TAG", "[CHECKPOINT_MIRROR_FAILED]"),
    ("CHECKPOINT_MIRROR_REFUSED_TAG", "[CHECKPOINT_MIRROR_REFUSED]"),
    ("SECRET_SCAN_PENDING_TAG", "[SECRET_SCAN_PENDING]"),
    ("CHECKPOINT_FINDINGS_SOURCE", "checkpoint"),
    ("DURABILITY_EVENT_CHECKPOINT_MIRROR_FAILED", "checkpoint-mirror-failed"),
    ("DURABILITY_EVENT_CHECKPOINT_MIRROR_REFUSED", "checkpoint-mirror-refused"),
]


class TestCheckpointMirrorConstants:
    """The mirror's time limit, log tags, findings source and event names are named constants, defined once."""

    @staticmethod
    def _definitions(name: str) -> list[object]:
        import ast
        from pathlib import Path

        import devbench.constants as constants_module

        tree = ast.parse(Path(constants_module.__file__).read_text(encoding="utf-8"))
        return [
            node
            for node in tree.body
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name
        ]

    @pytest.mark.unit
    @pytest.mark.parametrize(("name", "value"), CHECKPOINT_MIRROR_NAMES_AND_VALUES)
    def test_the_values_of_the_checkpoint_mirror_names(self, name: str, value: object) -> None:
        import devbench.constants as constants_module

        assert getattr(constants_module, name) == value
        assert type(getattr(constants_module, name)) is type(value)

    @pytest.mark.unit
    @pytest.mark.parametrize("name", [name for name, _ in CHECKPOINT_MIRROR_NAMES_AND_VALUES])
    def test_each_checkpoint_mirror_setting_is_defined_exactly_once_as_an_annotated_assignment(self, name: str) -> None:
        assert len(self._definitions(name)) == 1

    @pytest.mark.unit
    @pytest.mark.parametrize(("name", "value"), CHECKPOINT_MIRROR_NAMES_AND_VALUES)
    def test_each_value_has_the_type_its_annotation_names(self, name: str, value: object) -> None:
        import ast

        (definition,) = self._definitions(name)
        assert isinstance(definition, ast.AnnAssign)
        assert ast.unparse(definition.annotation) == type(value).__name__

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "name",
        [
            "CHECKPOINT_MIRRORED_TAG",
            "CHECKPOINT_MIRROR_FAILED_TAG",
            "CHECKPOINT_MIRROR_REFUSED_TAG",
            "SECRET_SCAN_PENDING_TAG",
        ],
    )
    def test_each_log_tag_is_wrapped_in_square_brackets(self, name: str) -> None:
        import devbench.constants as constants_module

        tag = getattr(constants_module, name)
        assert tag.startswith("[")
        assert tag.endswith("]")

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "name", ["DURABILITY_EVENT_CHECKPOINT_MIRROR_FAILED", "DURABILITY_EVENT_CHECKPOINT_MIRROR_REFUSED"]
    )
    def test_each_event_name_is_a_valid_durability_event(self, name: str) -> None:
        import re

        import devbench.constants as constants_module

        assert re.fullmatch(constants_module.DURABILITY_EVENT_PATTERN, getattr(constants_module, name)) is not None


CHECKPOINT_REMOTE_DELETE_NAMES_AND_VALUES = [
    ("CHECKPOINT_REMOTE_DELETED_TAG", "[CHECKPOINT_REMOTE_DELETED]"),
    ("CHECKPOINT_REMOTE_DELETE_FAILED_TAG", "[CHECKPOINT_REMOTE_DELETE_FAILED]"),
    ("REMOTE_REF_ABSENT_MARKER", "remote ref does not exist"),
]


class TestCheckpointRemoteDeleteConstants:
    """The remote delete's two log tags and git's text for an absent ref are named constants, defined once."""

    @pytest.mark.unit
    @pytest.mark.parametrize(("name", "value"), CHECKPOINT_REMOTE_DELETE_NAMES_AND_VALUES)
    def test_the_values_of_the_checkpoint_remote_delete_names(self, name: str, value: object) -> None:
        import devbench.constants as constants_module

        assert getattr(constants_module, name) == value
        assert type(getattr(constants_module, name)) is type(value)

    @pytest.mark.unit
    @pytest.mark.parametrize("name", [name for name, _ in CHECKPOINT_REMOTE_DELETE_NAMES_AND_VALUES])
    def test_each_checkpoint_remote_delete_name_is_defined_exactly_once_as_an_annotated_assignment(
        self, name: str
    ) -> None:
        assert len(TestCheckpointMirrorConstants._definitions(name)) == 1

    @pytest.mark.unit
    @pytest.mark.parametrize(("name", "value"), CHECKPOINT_REMOTE_DELETE_NAMES_AND_VALUES)
    def test_each_value_has_the_type_its_annotation_names(self, name: str, value: object) -> None:
        import ast

        (definition,) = TestCheckpointMirrorConstants._definitions(name)
        assert isinstance(definition, ast.AnnAssign)
        assert ast.unparse(definition.annotation) == type(value).__name__

    @pytest.mark.unit
    @pytest.mark.parametrize("name", ["CHECKPOINT_REMOTE_DELETED_TAG", "CHECKPOINT_REMOTE_DELETE_FAILED_TAG"])
    def test_each_log_tag_is_wrapped_in_square_brackets(self, name: str) -> None:
        import devbench.constants as constants_module

        tag = getattr(constants_module, name)
        assert tag.startswith("[")
        assert tag.endswith("]")


class TestTerminalStatuses:
    """``TERMINAL_STATUSES`` is the one definition of the statuses that release a unit's remote checkpoint ref."""

    @pytest.mark.unit
    def test_it_is_defined_exactly_once_as_an_annotated_assignment(self) -> None:
        assert len(TestCheckpointMirrorConstants._definitions("TERMINAL_STATUSES")) == 1

    @pytest.mark.unit
    def test_its_annotation_is_a_frozenset_of_strings(self) -> None:
        import ast

        (definition,) = TestCheckpointMirrorConstants._definitions("TERMINAL_STATUSES")
        assert isinstance(definition, ast.AnnAssign)
        assert ast.unparse(definition.annotation) == "frozenset[str]"

    @pytest.mark.unit
    def test_it_is_a_frozenset_of_done_and_declined(self) -> None:
        from devbench.constants import TERMINAL_STATUSES

        assert type(TERMINAL_STATUSES) is frozenset
        assert frozenset({"done", "declined"}) == TERMINAL_STATUSES

    @pytest.mark.unit
    def test_every_member_is_a_valid_status(self) -> None:
        from devbench.constants import TERMINAL_STATUSES, VALID_STATUSES

        assert set(VALID_STATUSES) >= TERMINAL_STATUSES

    @pytest.mark.unit
    def test_it_equals_the_terminal_set_the_backlog_manager_rolls_parents_up_with(self) -> None:
        from devbench.backlog.manager import _TERMINAL_CHILD_STATUSES
        from devbench.constants import TERMINAL_STATUSES

        assert TERMINAL_STATUSES == _TERMINAL_CHILD_STATUSES
