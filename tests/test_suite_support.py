"""Tests for ``tests/suite_support.py``, the plugin and helpers behind the sharded, parallel test gate.

The plugin adds ``--shard I/N``, ``--shuffle-seed N``, ``--time-budget SECONDS`` and ``--record-durations PATH``.
Pure functions get unit tests; the options get a few pytester runs, one of them under ``-n 2``. A run without
any option must collect the same ids in the same order as a run without the plugin.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import textwrap
import types
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import git_identity
import pytest
import suite_support
from git_identity import ensure_identity
from test_integration.conftest import empty_origin_clone, git, make_bare_origin

pytest_plugins = ["pytester"]

TESTS_ROOT = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# No test joins a literal file name onto the shared system temp root
# ---------------------------------------------------------------------------

# Built from fragments so the sample lines below never match the patterns that scan this file.
_TEMP_ROOT = "/" + "tmp"
_TEMP_ROOT_PATH = 'Path("' + _TEMP_ROOT + '")'
_TEMP_ROOT_CALL = "tempfile." + "gettempdir()"

SHARED_TEMP_JOIN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"""Path\(\s*["']/tmp["']\s*\)\s*/\s*["']"""),
    re.compile(r"""gettempdir\(\)\s*\)?\s*/\s*["']"""),
    re.compile(r"""os\.path\.join\(\s*(?:["']/tmp["']|(?:tempfile\.)?gettempdir\(\))\s*,\s*["']"""),
)


def find_shared_temp_joins(root: Path) -> list[str]:
    """Return ``path:line`` for each line under ``root`` that joins a literal file name onto the system temp root."""
    hits: list[str] = []
    for path in sorted(root.rglob("*.py")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if any(pattern.search(line) for pattern in SHARED_TEMP_JOIN_PATTERNS):
                hits.append(f"{path.relative_to(root).as_posix()}:{number}")
    return hits


class TestNoTestJoinsALiteralFileNameOntoTheSharedTempRoot:
    """Two workers, or two pytest sessions on one machine, would interleave a write and a read of one fixed file."""

    def test_no_file_under_tests_does(self) -> None:
        assert find_shared_temp_joins(TESTS_ROOT) == []

    @pytest.mark.parametrize(
        "line",
        [
            pytest.param(_TEMP_ROOT_PATH + ' / "notif-test.yaml"', id="path-double-quotes"),
            pytest.param(_TEMP_ROOT_PATH.replace('"', "'") + " / 'x.txt'", id="path-single-quotes"),
            pytest.param("Path(" + _TEMP_ROOT_CALL + ') / "x.txt"', id="path-of-gettempdir"),
            pytest.param("os.path.join(" + '"' + _TEMP_ROOT + '", "x.txt")', id="os-path-join-literal-root"),
            pytest.param("os.path.join(" + _TEMP_ROOT_CALL + ', "x.txt")', id="os-path-join-gettempdir"),
        ],
    )
    def test_the_scan_finds_a_join(self, tmp_path: Path, line: str) -> None:
        (tmp_path / "test_generated.py").write_text(f"x = 1\n{line}\n", encoding="utf-8")

        assert find_shared_temp_joins(tmp_path) == ["test_generated.py:2"]

    @pytest.mark.parametrize(
        "line",
        [
            pytest.param(_TEMP_ROOT_PATH, id="the-root-alone"),
            pytest.param('tmp_path / "notif-test.yaml"', id="a-private-directory"),
            pytest.param('Path("' + _TEMP_ROOT + '/B.md")', id="one-literal-path"),
            pytest.param("Path(" + _TEMP_ROOT_CALL + ").resolve()", id="the-root-resolved"),
            pytest.param(_TEMP_ROOT_PATH + " / name", id="a-computed-name"),
        ],
    )
    def test_the_scan_ignores_everything_else(self, tmp_path: Path, line: str) -> None:
        (tmp_path / "test_generated.py").write_text(f"{line}\n", encoding="utf-8")

        assert find_shared_temp_joins(tmp_path) == []


# ---------------------------------------------------------------------------
# The child pytest of the isolation tests starts without xdist or coverage state
# ---------------------------------------------------------------------------

SCRUBBED_NAMES = (
    "PYTEST_XDIST_WORKER",
    "PYTEST_XDIST_WORKER_COUNT",
    "PYTEST_XDIST_TESTRUNUID",
    "COV_CORE_SOURCE",
    "COV_CORE_CONFIG",
    "COV_CORE_DATAFILE",
    "COVERAGE_FILE",
    "COVERAGE_PROCESS_START",
    "PYTEST_ADDOPTS",
)
KEPT_ENVIRONMENT: Mapping[str, str] = {
    "PATH": "/usr/bin",
    "HOME": "/home/example",
    "GIT_PAGER": "cat",
    "DEVBENCH_WORKSPACE_ROOT": "/workspace",
    "MY_COVERAGE_FILE": "not-a-prefix",
    "XDIST_PYTEST_WORKER": "not-a-prefix",
}


class TestScrubbedChildEnv:
    @pytest.mark.parametrize("name", SCRUBBED_NAMES)
    def test_drops_the_name(self, name: str) -> None:
        scrubbed = suite_support.scrubbed_child_env({**KEPT_ENVIRONMENT, name: "value"})

        assert name not in scrubbed

    def test_keeps_every_other_key_unchanged_including_a_git_key(self) -> None:
        hostile = dict.fromkeys(SCRUBBED_NAMES, "value")

        scrubbed = suite_support.scrubbed_child_env({**KEPT_ENVIRONMENT, **hostile})

        assert scrubbed == dict(KEPT_ENVIRONMENT)

    def test_leaves_its_argument_alone(self) -> None:
        original = {**KEPT_ENVIRONMENT, "PYTEST_XDIST_WORKER": "gw9"}

        suite_support.scrubbed_child_env(original)

        assert original == {**KEPT_ENVIRONMENT, "PYTEST_XDIST_WORKER": "gw9"}


# ---------------------------------------------------------------------------
# The available-CPU helper
# ---------------------------------------------------------------------------


class TestAvailableCpus:
    def test_it_counts_the_cpus_the_process_may_use_not_the_cpus_the_machine_has(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {0, 2, 5}, raising=False)
        monkeypatch.setattr(os, "cpu_count", lambda: 99)

        assert suite_support.available_cpus() == 3

    def test_without_an_affinity_call_it_counts_the_logical_cpus(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delattr(os, "sched_getaffinity", raising=False)
        monkeypatch.setattr(os, "cpu_count", lambda: 7)

        assert suite_support.available_cpus() == 7

    def test_when_the_count_is_unknown_it_is_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delattr(os, "sched_getaffinity", raising=False)
        monkeypatch.setattr(os, "cpu_count", lambda: None)

        assert suite_support.available_cpus() == 1


# The variables GNU make reads from its environment or hands to its recipes (the GNU make manual, sections 5.7
# and 6.14), and the variables of the test gate (docs/testing.md). A make started by a test must not inherit them.
MAKE_OWNED_NAMES = (
    "MAKEFLAGS",
    "GNUMAKEFLAGS",
    "MFLAGS",
    "MAKEOVERRIDES",
    "MAKELEVEL",
    "MAKEFILES",
    "MAKE_TERMOUT",
    "MAKE_TERMERR",
    "MAKE_RESTARTS",
)
GATE_NAMES = ("SHARD", "TEST_WORKERS", "TEST_WORKERS_MAX", "TEST_BUDGET_SECONDS", "PYTEST_ARGS", "VALIDATE_JOBS")


class TestMakeEnv:
    @pytest.mark.parametrize("name", [*MAKE_OWNED_NAMES, *GATE_NAMES, "COVERAGE_FILE", "PYTEST_ADDOPTS"])
    def test_drops_the_name(self, name: str) -> None:
        assert name not in suite_support.make_env({**KEPT_ENVIRONMENT, name: "value"})

    def test_keeps_every_other_key_unchanged(self) -> None:
        hostile = dict.fromkeys([*MAKE_OWNED_NAMES, *GATE_NAMES, *SCRUBBED_NAMES], "value")

        assert suite_support.make_env({**KEPT_ENVIRONMENT, **hostile}) == dict(KEPT_ENVIRONMENT)

    def test_the_names_make_owns_are_the_same_in_the_plugin_here_and_in_the_release_workflow_tests(self) -> None:
        from unit.test_release_workflows import MAKE_OWNED_VARIABLES

        assert set(MAKE_OWNED_NAMES) == set(suite_support._MAKE_OWNED_NAMES) == set(MAKE_OWNED_VARIABLES)

    def test_the_names_of_the_gate_are_the_same_in_the_plugin_and_here(self) -> None:
        assert set(GATE_NAMES) == set(suite_support._GATE_NAMES) == set(gate_settings())


# ---------------------------------------------------------------------------
# --shard I/N
# ---------------------------------------------------------------------------


class TestParseShard:
    @pytest.mark.parametrize(
        ("text", "index", "count"), [("1/4", 1, 4), ("4/4", 4, 4), ("1/1", 1, 1), ("12/30", 12, 30)]
    )
    def test_reads_a_one_based_index_and_a_count(self, text: str, index: int, count: int) -> None:
        assert suite_support.parse_shard(text) == suite_support.Shard(index, count)

    @pytest.mark.parametrize("text", ["0/4", "5/4", "a/b", "1/0", "1", "1/2/3", "-1/4", "1/ 4", "", "/4", "1/"])
    def test_a_malformed_or_out_of_range_value_is_an_error(self, text: str) -> None:
        with pytest.raises(ValueError, match="I/N"):
            suite_support.parse_shard(text)

    def test_a_shard_prints_as_it_was_written(self) -> None:
        assert str(suite_support.Shard(2, 4)) == "2/4"

    def test_digits_of_another_script_are_an_error(self) -> None:
        arabic_indic = "\u0661/\u0664"

        assert all(part.isdigit() and int(part) for part in arabic_indic.split("/"))
        with pytest.raises(ValueError, match="I/N"):
            suite_support.parse_shard(arabic_indic)


def _synthetic_weights(size: int) -> dict[str, float]:
    return {f"tests/test_module_{n % 13}.py::test_case_{n:04d}": 0.01 + ((n * 37) % 101) / 10 for n in range(size)}


class TestPartition:
    @pytest.mark.parametrize("count", [1, 2, 3, 4, 7, 16])
    def test_every_item_lands_in_exactly_one_shard(self, count: int) -> None:
        weights = _synthetic_weights(300)

        assignment = suite_support.partition(weights, count)

        assert set(assignment) == set(weights)
        assert set(assignment.values()) <= set(range(1, count + 1))

    @pytest.mark.parametrize("count", [2, 3, 4, 8])
    def test_the_heaviest_shard_is_at_most_the_mean_plus_the_largest_item(self, count: int) -> None:
        weights = _synthetic_weights(300)

        assignment = suite_support.partition(weights, count)

        loads: defaultdict[int, float] = defaultdict(float)
        for node_id, shard in assignment.items():
            loads[shard] += weights[node_id]
        mean = sum(weights.values()) / count
        assert max(loads.values()) <= mean + max(weights.values())

    def test_the_assignment_does_not_depend_on_the_order_the_items_arrive_in(self) -> None:
        weights = _synthetic_weights(120)
        reversed_weights = dict(reversed(list(weights.items())))

        assert suite_support.partition(weights, 5) == suite_support.partition(reversed_weights, 5)

    def test_equal_weights_are_dealt_out_in_node_id_order_starting_at_shard_one(self) -> None:
        weights = dict.fromkeys(["f::e", "f::a", "f::d", "f::b", "f::f", "f::c"], 1.0)

        assignment = suite_support.partition(weights, 3)

        assert [assignment[node_id] for node_id in sorted(weights)] == [1, 2, 3, 1, 2, 3]

    def test_the_heaviest_item_goes_first_and_alone_when_it_outweighs_the_rest(self) -> None:
        weights = {"f::big": 10.0, "f::s1": 1.0, "f::s2": 1.0, "f::s3": 1.0}

        assignment = suite_support.partition(weights, 2)

        assert assignment == {"f::big": 1, "f::s1": 2, "f::s2": 2, "f::s3": 2}

    def test_more_shards_than_items_leaves_the_last_shards_empty(self) -> None:
        assert suite_support.partition({"f::a": 1.0, "f::b": 1.0}, 4) == {"f::a": 1, "f::b": 2}

    def test_a_huge_shard_count_is_answered_at_once_and_never_allocates_a_load_per_shard(self) -> None:
        count = 10**17

        assert suite_support.partition({"f::only": 3.0}, count) == {"f::only": 1}
        assert suite_support.partition({"f::a": 2.0, "f::b": 1.0}, count) == {"f::a": 1, "f::b": 2}


def _durations_document(**overrides: object) -> dict[str, object]:
    document: dict[str, object] = {
        "version": 1,
        "floor_seconds": 0.5,
        "default_seconds": 0.02,
        "tests": {"tests/test_a.py::test_slow": 3.5, "tests/test_a.py::test_gone": 0.75},
    }
    document.update(overrides)
    return document


def _raw_durations(*, floor: str = "0.5", default: str = "0.01", weight: str = "1.0") -> str:
    """A durations file as text, so a number JSON allows but a float cannot hold (NaN, Infinity) can be written."""
    return f'{{"version": 1, "floor_seconds": {floor}, "default_seconds": {default}, "tests": {{"t::a": {weight}}}}}'


NESTING_DEPTH = 100000
# An integer of 310 or more digits (or above about 1.8e308) does not fit a float: ``float()`` raises ``OverflowError``.
HUGE_INTEGER = "1" + "0" * 400
UNUSABLE_DURATIONS = [
    pytest.param(_raw_durations(weight="NaN"), id="weight-nan"),
    pytest.param(_raw_durations(weight="Infinity"), id="weight-infinity"),
    pytest.param(_raw_durations(weight="1e999"), id="weight-too-large-for-a-float"),
    pytest.param(_raw_durations(weight="-1"), id="weight-negative"),
    pytest.param(_raw_durations(default="NaN"), id="default-nan"),
    pytest.param(_raw_durations(default="Infinity"), id="default-infinity"),
    pytest.param(_raw_durations(default="0"), id="default-zero"),
    pytest.param(_raw_durations(floor="-0.5"), id="floor-negative"),
    pytest.param(_raw_durations(floor="Infinity"), id="floor-infinity"),
    pytest.param(_raw_durations(weight=HUGE_INTEGER), id="weight-integer-too-large-for-a-float"),
    pytest.param(_raw_durations(default=HUGE_INTEGER), id="default-integer-too-large-for-a-float"),
    pytest.param(_raw_durations(floor=HUGE_INTEGER), id="floor-integer-too-large-for-a-float"),
    pytest.param("[" * NESTING_DEPTH + "]" * NESTING_DEPTH, id="nested-too-deeply-to-parse"),
]


class TestLoadDurations:
    def test_reads_the_floor_the_default_and_the_listed_tests(self, tmp_path: Path) -> None:
        path = tmp_path / "durations.json"
        path.write_text(json.dumps(_durations_document()), encoding="utf-8")

        durations = suite_support.load_durations(path)

        assert durations.floor_seconds == 0.5
        assert durations.default_seconds == 0.02
        assert durations.tests == {"tests/test_a.py::test_slow": 3.5, "tests/test_a.py::test_gone": 0.75}

    def test_a_listed_test_weighs_its_listed_seconds_and_any_other_the_default(self, tmp_path: Path) -> None:
        path = tmp_path / "durations.json"
        path.write_text(json.dumps(_durations_document()), encoding="utf-8")

        durations = suite_support.load_durations(path)

        assert durations.weight("tests/test_a.py::test_slow") == 3.5
        assert durations.weight("tests/test_a.py::test_new") == 0.02

    @pytest.mark.parametrize(
        "document",
        [
            pytest.param(_durations_document(version=2), id="another-version"),
            pytest.param({"version": 1, "floor_seconds": 0.5, "tests": {}}, id="no-default"),
            pytest.param(_durations_document(tests=["not", "a", "mapping"]), id="tests-not-a-mapping"),
            pytest.param(_durations_document(floor_seconds="slow"), id="floor-not-a-number"),
            pytest.param(_durations_document(default_seconds=0), id="default-not-positive"),
            pytest.param(["not", "an", "object"], id="not-an-object"),
        ],
    )
    def test_a_file_that_is_not_a_version_one_document_is_an_error(self, tmp_path: Path, document: object) -> None:
        path = tmp_path / "durations.json"
        path.write_text(json.dumps(document), encoding="utf-8")

        with pytest.raises(ValueError, match="durations file"):
            suite_support.load_durations(path)

    def test_text_that_is_not_json_is_an_error(self, tmp_path: Path) -> None:
        path = tmp_path / "durations.json"
        path.write_text("{", encoding="utf-8")

        with pytest.raises(ValueError, match="durations file"):
            suite_support.load_durations(path)

    @pytest.mark.parametrize("text", UNUSABLE_DURATIONS)
    def test_seconds_that_two_processes_could_read_differently_are_an_error(self, tmp_path: Path, text: str) -> None:
        path = tmp_path / "durations.json"
        path.write_text(text, encoding="utf-8")

        with pytest.raises(ValueError, match="durations file"):
            suite_support.load_durations(path)

    def test_a_file_with_a_floor_of_zero_and_a_weight_of_zero_is_read(self, tmp_path: Path) -> None:
        path = tmp_path / "durations.json"
        path.write_text(_raw_durations(floor="0", default="0.01", weight="0"), encoding="utf-8")

        durations = suite_support.load_durations(path)

        assert durations.floor_seconds == 0
        assert durations.weight("t::a") == 0


# ---------------------------------------------------------------------------
# --shuffle-seed N
# ---------------------------------------------------------------------------


def _shuffle_input() -> list[str]:
    ids: list[str] = []
    for module in range(8):
        for klass in ("TestOne", "TestTwo", ""):
            prefix = f"tests/test_m{module}.py::{klass}::" if klass else f"tests/test_m{module}.py::"
            ids.extend(f"{prefix}test_{n}" for n in range(6))
    ids.append("tests/test_m0.py::TestOne::test_param[a::b]")
    return ids


def _blocks(values: Sequence[str]) -> list[str]:
    """The values with each run of equal neighbours collapsed to one entry."""
    return [value for index, value in enumerate(values) if index == 0 or values[index - 1] != value]


class TestShuffled:
    def test_it_is_a_permutation_of_its_input(self) -> None:
        ids = _shuffle_input()

        assert sorted(suite_support.shuffled(ids, 11)) == sorted(ids)

    def test_the_same_seed_gives_the_same_order_and_another_seed_another(self) -> None:
        ids = _shuffle_input()

        assert suite_support.shuffled(ids, 11) == suite_support.shuffled(ids, 11)
        assert suite_support.shuffled(ids, 11) != suite_support.shuffled(ids, 23)

    def test_the_order_does_not_depend_on_the_order_the_ids_arrive_in(self) -> None:
        ids = _shuffle_input()

        assert suite_support.shuffled(ids, 37) == suite_support.shuffled(list(reversed(ids)), 37)

    def test_a_seed_reorders_the_ids(self) -> None:
        ids = _shuffle_input()

        assert suite_support.shuffled(ids, 41) != ids

    def test_each_module_stays_in_one_block_so_a_module_fixture_is_built_once(self) -> None:
        order = suite_support.shuffled(_shuffle_input(), 59)

        modules = [node_id.split("::")[0] for node_id in order]
        assert len(_blocks(modules)) == len(set(modules))

    def test_each_class_stays_in_one_block_inside_its_module(self) -> None:
        order = suite_support.shuffled(_shuffle_input(), 59)

        groups = [tuple(node_id.split("[")[0].split("::")[:-1]) for node_id in order]
        assert len(_blocks([repr(group) for group in groups])) == len(set(groups))

    def test_the_tests_of_a_class_are_reordered_among_themselves(self) -> None:
        ids = _shuffle_input()
        prefix = "tests/test_m3.py::TestTwo::"

        orders = [
            [node_id for node_id in suite_support.shuffled(ids, seed) if node_id.startswith(prefix)]
            for seed in (11, 23, 37, 41, 59, 61)
        ]

        assert any(order != sorted(order) for order in orders)
        assert all(len(order) == 6 for order in orders)

    @pytest.mark.parametrize("seed", [5, 11, 23, 37, 41, 59])
    def test_a_bracketed_parameter_with_a_separator_does_not_split_its_group(self, seed: int) -> None:
        order = suite_support.shuffled(_shuffle_input(), seed)
        class_ids = [node_id for node_id in order if node_id.startswith("tests/test_m0.py::TestOne::")]

        assert "tests/test_m0.py::TestOne::test_param[a::b]" in class_ids
        assert len(class_ids) == 7
        first = order.index(class_ids[0])
        assert order[first : first + 7] == class_ids


# ---------------------------------------------------------------------------
# --time-budget SECONDS and the end-of-run lines
# ---------------------------------------------------------------------------


class TestSummaryLine:
    def test_it_names_the_seconds_the_budget_the_workers_the_cpus_the_shard_and_the_seed(self) -> None:
        line = suite_support.summary_line(
            seconds=123.456, budget=300.0, workers=8, cpus=48, shard=suite_support.Shard(2, 4), seed=11
        )

        assert line == "test suite: 123.5 s of a 300 s budget, workers 8, CPUs 48, shard 2/4, shuffle seed 11"

    def test_an_unsharded_unshuffled_run_says_none(self) -> None:
        line = suite_support.summary_line(seconds=9.0, budget=2.5, workers=0, cpus=4, shard=None, seed=None)

        assert line == "test suite: 9.0 s of a 2.5 s budget, workers 0, CPUs 4, shard none, shuffle seed none"

    def test_the_over_budget_message_names_both_figures(self) -> None:
        assert suite_support.over_budget_message(350.04, 300.0) == "test suite took 350.0 s, over the 300 s budget"


class TestShardLine:
    def test_it_names_the_shard_and_the_stale_entries(self) -> None:
        assert suite_support.shard_line(suite_support.Shard(1, 3), 4) == "shard 1/3: 4 stale duration entries ignored"

    def test_one_stale_entry_is_singular(self) -> None:
        assert suite_support.shard_line(suite_support.Shard(1, 3), 1) == "shard 1/3: 1 stale duration entry ignored"


# ---------------------------------------------------------------------------
# The plugin, through pytester
# ---------------------------------------------------------------------------

SAMPLE_PROJECT = {
    "test_alpha.py": """
        class TestOne:
            def test_a(self):
                pass

            def test_b(self):
                pass


        class TestTwo:
            def test_c(self):
                pass


        def test_top():
            pass
    """,
    "test_beta.py": """
        import pytest


        @pytest.mark.parametrize("n", range(4))
        def test_param(n):
            pass


        def test_x():
            pass
    """,
    "test_gamma.py": """
        def test_g1():
            pass


        def test_g2():
            pass


        def test_g3():
            pass
    """,
}
SAMPLE_SIZE = 12
GITHUB_VARIABLES = ("GITHUB_ACTIONS", "GITHUB_STEP_SUMMARY")


@pytest.fixture
def sample(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> pytest.Pytester:
    """A synthetic project of 12 tests in 3 modules, run with the plugin and without the runner's CI variables."""
    pytester.makepyfile(**{name: textwrap.dedent(source) for name, source in SAMPLE_PROJECT.items()})
    for name in GITHUB_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    return pytester


def _collected(result: pytest.RunResult) -> list[str]:
    return [line for line in result.outlines if "::" in line and not line.startswith(("=", "-"))]


def _collect(pytester: pytest.Pytester, *args: str, plugin: bool = True) -> list[str]:
    plugin_args = ("-p", "suite_support") if plugin else ()
    return _collected(pytester.runpytest("--collect-only", "-q", "-p", "no:cacheprovider", *plugin_args, *args))


def _write_durations(path: Path, tests: Mapping[str, float], default: float = 0.01) -> Path:
    path.write_text(json.dumps(_durations_document(default_seconds=default, tests=dict(tests))), encoding="utf-8")
    return path


class TestWithoutAnyOption:
    def test_the_plugin_collects_the_same_ids_in_the_same_order_as_a_run_without_it(
        self, sample: pytest.Pytester
    ) -> None:
        without = _collect(sample, plugin=False)

        assert len(without) == SAMPLE_SIZE
        assert _collect(sample) == without

    def test_it_prints_nothing_of_its_own(self, sample: pytest.Pytester) -> None:
        result = sample.runpytest("-p", "suite_support", "-p", "no:cacheprovider")

        assert result.ret == 0
        assert "test suite:" not in result.stdout.str()
        assert "shard" not in result.stdout.str()
        assert "shuffle seed" not in result.stdout.str()


class TestShardOption:
    @pytest.fixture(autouse=True)
    def _weights(self, sample: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
        listed = {"test_gamma.py::test_g1": 50.0, "test_gamma.py::test_g2": 40.0, "test_beta.py::test_x": 30.0}
        monkeypatch.setattr(suite_support, "DURATIONS_FILE", _write_durations(sample.path / "durations.json", listed))

    @pytest.mark.parametrize("count", [1, 2, 3, 5])
    def test_the_shards_are_disjoint_and_their_union_is_every_test(self, sample: pytest.Pytester, count: int) -> None:
        everything = _collect(sample)

        shards = [_collect(sample, "--shard", f"{index}/{count}") for index in range(1, count + 1)]

        assert sorted(node_id for shard in shards for node_id in shard) == sorted(everything)
        assert sum(len(shard) for shard in shards) == len(everything)

    def test_the_heavy_tests_are_spread_by_their_listed_seconds(self, sample: pytest.Pytester) -> None:
        heavy = ["test_gamma.py::test_g1", "test_gamma.py::test_g2", "test_beta.py::test_x"]

        shards = [_collect(sample, "--shard", f"{index}/3") for index in (1, 2, 3)]

        assert [[node_id for node_id in shard if node_id in heavy] for shard in shards] == [[node] for node in heavy]

    def test_only_the_tests_of_the_shard_run_and_the_others_count_as_deselected(self, sample: pytest.Pytester) -> None:
        expected = _collect(sample, "--shard", "2/3")

        result = sample.runpytest("-p", "suite_support", "-p", "no:cacheprovider", "--shard", "2/3")

        result.assert_outcomes(passed=len(expected), deselected=SAMPLE_SIZE - len(expected))

    def test_the_shards_split_the_tests_a_keyword_selected_and_not_the_whole_run(
        self, sample: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Of all 12 tests, 1/2 holds both g1 and g3 (50 and 20 seconds), so a partition made before ``-k`` would
        # give one shard both selected tests and the other none.
        listed = {
            "test_gamma.py::test_g1": 50.0,
            "test_gamma.py::test_g2": 40.0,
            "test_beta.py::test_x": 30.0,
            "test_gamma.py::test_g3": 20.0,
        }
        monkeypatch.setattr(suite_support, "DURATIONS_FILE", _write_durations(sample.path / "keyword.json", listed))
        selected = ["-k", "test_g1 or test_g3"]
        assert {"test_gamma.py::test_g1", "test_gamma.py::test_g3"} <= set(_collect(sample, "--shard", "1/2"))

        first = _collect(sample, "--shard", "1/2", *selected)
        second = _collect(sample, "--shard", "2/2", *selected)

        assert first == ["test_gamma.py::test_g1"]
        assert second == ["test_gamma.py::test_g3"]

    def test_the_header_names_the_shard(self, sample: pytest.Pytester) -> None:
        result = sample.runpytest("-p", "suite_support", "-p", "no:cacheprovider", "--shard", "2/3")

        assert "shard: 2/3" in result.stdout.str()

    def test_entries_for_tests_that_no_longer_exist_are_counted_and_never_an_error(
        self, sample: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        listed = {"test_gamma.py::test_g1": 50.0, "test_gone.py::test_a": 9.0, "test_gone.py::test_b": 8.0}
        monkeypatch.setattr(suite_support, "DURATIONS_FILE", _write_durations(sample.path / "stale.json", listed))

        result = sample.runpytest("-p", "suite_support", "-p", "no:cacheprovider", "--shard", "1/2")

        assert result.ret == 0
        assert "shard 1/2: 2 stale duration entries ignored" in result.stdout.str()

    @pytest.mark.parametrize("value", ["0/4", "5/4", "a/b", "1"])
    def test_a_bad_value_is_a_usage_error(self, sample: pytest.Pytester, value: str) -> None:
        result = sample.runpytest("-p", "suite_support", "-p", "no:cacheprovider", "--shard", value)

        assert result.ret == pytest.ExitCode.USAGE_ERROR
        assert "I/N" in result.stderr.str()

    def test_a_missing_durations_file_is_a_usage_error(
        self, sample: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(suite_support, "DURATIONS_FILE", sample.path / "absent.json")

        result = sample.runpytest("-p", "suite_support", "-p", "no:cacheprovider", "--shard", "1/2")

        assert result.ret == pytest.ExitCode.USAGE_ERROR
        assert "absent.json" in result.stderr.str()

    @pytest.mark.parametrize("text", UNUSABLE_DURATIONS)
    def test_a_durations_file_with_unusable_seconds_is_a_usage_error_and_never_a_traceback(
        self, sample: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, text: str
    ) -> None:
        (sample.path / "unusable.json").write_text(text, encoding="utf-8")
        monkeypatch.setattr(suite_support, "DURATIONS_FILE", sample.path / "unusable.json")

        result = sample.runpytest("-p", "suite_support", "-p", "no:cacheprovider", "--shard", "1/2")

        assert result.ret == pytest.ExitCode.USAGE_ERROR
        assert "unusable.json is not a version 1 durations file" in result.stderr.str()
        assert "Traceback" not in result.stderr.str() + result.stdout.str()

    def test_a_shard_number_in_digits_of_another_script_is_a_usage_error(self, sample: pytest.Pytester) -> None:
        result = sample.runpytest("-p", "suite_support", "-p", "no:cacheprovider", "--shard", "\u0661/\u0664")

        assert result.ret == pytest.ExitCode.USAGE_ERROR
        assert "I/N" in result.stderr.str()

    def test_a_shard_count_far_larger_than_the_run_is_answered_and_never_ends_in_memory_error(
        self, sample: pytest.Pytester
    ) -> None:
        sample.makepyfile(test_only="def test_only():\n    pass\n\n\ndef test_other():\n    pass\n")

        result = sample.runpytest(
            "-p", "suite_support", "-p", "no:cacheprovider", "--shard", "1/99999999999999999", "test_only.py"
        )

        assert result.ret == 0
        result.assert_outcomes(passed=1, deselected=1)
        assert "MemoryError" not in result.stdout.str() + result.stderr.str()


class TestShuffleOption:
    def test_the_order_is_the_one_shuffled_returns_for_the_seed(self, sample: pytest.Pytester) -> None:
        natural = _collect(sample)

        assert _collect(sample, "--shuffle-seed", "11") == suite_support.shuffled(natural, 11)
        assert _collect(sample, "--shuffle-seed", "23") == suite_support.shuffled(natural, 23)
        assert _collect(sample, "--shuffle-seed", "11") != _collect(sample, "--shuffle-seed", "23")

    def test_the_same_seed_runs_the_same_order_twice(self, sample: pytest.Pytester) -> None:
        first = _collect(sample, "--shuffle-seed", "37")

        assert _collect(sample, "--shuffle-seed", "37") == first

    def test_the_run_header_prints_the_seed(self, sample: pytest.Pytester) -> None:
        result = sample.runpytest("-p", "suite_support", "-p", "no:cacheprovider", "--shuffle-seed", "41")

        assert result.ret == 0
        assert "shuffle seed: 41" in result.stdout.str()

    def test_a_seed_that_is_not_an_integer_is_a_usage_error(self, sample: pytest.Pytester) -> None:
        result = sample.runpytest("-p", "suite_support", "--shuffle-seed", "abc")

        assert result.ret == pytest.ExitCode.USAGE_ERROR

    def test_shard_and_seed_together_run_only_the_shard_in_the_shuffled_order(
        self, sample: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(suite_support, "DURATIONS_FILE", _write_durations(sample.path / "d.json", {}))
        shard = _collect(sample, "--shard", "1/2")

        assert _collect(sample, "--shard", "1/2", "--shuffle-seed", "59") == suite_support.shuffled(shard, 59)


class TestTimeBudgetOption:
    def _run(self, sample: pytest.Pytester, budget: str, *args: str) -> pytest.RunResult:
        return sample.runpytest("-p", "suite_support", "-p", "no:cacheprovider", "--time-budget", budget, *args)

    def test_under_budget_it_prints_one_line_and_no_warning(self, sample: pytest.Pytester) -> None:
        result = self._run(sample, "100000")

        output = result.stdout.str()
        assert result.ret == 0
        assert len(re.findall(r"^test suite: ", output, re.MULTILINE)) == 1
        assert "of a 100000 s budget, workers 0, CPUs " in output
        assert "shard none, shuffle seed none" in output
        assert "WARNING" not in output
        assert "::warning::" not in output

    def test_the_line_names_the_cpus_available_to_the_process(
        self, sample: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {0, 1, 2}, raising=False)

        assert "CPUs 3" in self._run(sample, "100000").stdout.str()

    def test_over_budget_it_adds_a_warning_and_leaves_the_exit_status_alone(self, sample: pytest.Pytester) -> None:
        result = self._run(sample, "0")

        assert result.ret == 0
        assert re.search(r"^WARNING: test suite took [\d.]+ s, over the 0 s budget$", result.stdout.str(), re.MULTILINE)
        assert "::warning::" not in result.stdout.str()

    def test_over_budget_a_failing_run_keeps_its_own_failing_status(self, sample: pytest.Pytester) -> None:
        sample.makepyfile(test_red="def test_red():\n    assert False\n")

        result = self._run(sample, "0")

        assert result.ret == pytest.ExitCode.TESTS_FAILED
        assert "WARNING: test suite took" in result.stdout.str()

    def test_under_budget_a_failing_run_keeps_its_own_failing_status(self, sample: pytest.Pytester) -> None:
        sample.makepyfile(test_red="def test_red():\n    assert False\n")

        assert self._run(sample, "100000").ret == pytest.ExitCode.TESTS_FAILED

    def test_on_github_actions_over_budget_it_adds_an_annotation(
        self, sample: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")

        output = self._run(sample, "0").stdout.str()

        assert re.search(r"^::warning::test suite took [\d.]+ s, over the 0 s budget$", output, re.MULTILINE)

    def test_the_annotation_needs_github_actions_to_be_true(
        self, sample: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "false")

        assert "::warning::" not in self._run(sample, "0").stdout.str()

    def test_over_budget_it_appends_a_line_to_the_step_summary_file(
        self, sample: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        summary = tmp_path / "step-summary.md"
        summary.write_text("earlier line\n", encoding="utf-8")
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

        self._run(sample, "0")

        lines = summary.read_text(encoding="utf-8").splitlines()
        assert lines[0] == "earlier line"
        assert len(lines) == 2
        assert re.fullmatch(r"test suite took [\d.]+ s, over the 0 s budget \(workers 0, CPUs \d+\)", lines[1])

    @pytest.mark.parametrize("where", ["a-missing-folder/summary.md", "a-directory"])
    def test_over_budget_a_step_summary_that_cannot_be_written_is_a_warning_and_never_a_failure(
        self, sample: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, where: str
    ) -> None:
        (tmp_path / "a-directory").mkdir()
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / where))
        monkeypatch.setenv("GITHUB_ACTIONS", "true")

        result = self._run(sample, "0")

        lines = result.stdout.str().splitlines()
        (summary_warning,) = [
            line for line in lines if line.startswith("WARNING: could not append to GITHUB_STEP_SUMMARY: ")
        ]
        assert result.ret == 0
        assert lines.index(summary_warning) > max(
            index for index, line in enumerate(lines) if line.startswith(("WARNING: test suite took", "::warning::"))
        )
        assert "INTERNALERROR" not in result.stdout.str() + result.stderr.str()

    def test_over_budget_a_step_summary_that_can_be_written_gets_no_warning(
        self, sample: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))

        result = self._run(sample, "0")

        assert result.ret == 0
        assert "could not append" not in result.stdout.str()

    def test_under_budget_the_step_summary_file_is_left_alone(
        self, sample: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        summary = tmp_path / "step-summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

        self._run(sample, "100000")

        assert not summary.exists()

    def test_the_line_names_the_shard_and_the_seed(
        self, sample: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(suite_support, "DURATIONS_FILE", _write_durations(sample.path / "d.json", {}))

        output = self._run(sample, "100000", "--shard", "2/3", "--shuffle-seed", "7").stdout.str()

        assert "shard 2/3, shuffle seed 7" in output

    def test_a_budget_that_is_not_a_number_is_a_usage_error(self, sample: pytest.Pytester) -> None:
        assert self._run(sample, "soon").ret == pytest.ExitCode.USAGE_ERROR


# A conftest for the sample project of the recorder tests: every phase of every test reports the seconds named
# here, whatever the machine is doing, so no assertion depends on real elapsed time. A test not named costs
# TRIVIAL_SECONDS in total (setup, call and teardown) and the slow one costs SLOW_SECONDS in total.
TRIVIAL_PHASES = {"setup": 0.0001, "call": 0.001, "teardown": 0.0002345678}
SLOW_PHASES = {"setup": 0.001, "call": 0.12, "teardown": 0.0004567}
TRIVIAL_SECONDS = 0.001335  # the sum of TRIVIAL_PHASES, as the recorder writes it: six digits
SLOW_SECONDS = 0.121  # the sum of SLOW_PHASES, as the recorder writes it: three digits
CONTROLLED_DURATIONS_CONFTEST = f"""
import pytest

PHASES = {{"test_slow.py::test_slow": {SLOW_PHASES!r}}}
TRIVIAL = {TRIVIAL_PHASES!r}


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    report.duration = PHASES.get(item.nodeid, TRIVIAL)[call.when]
    return report
"""


class TestDurationsDocument:
    """What ``durations_document`` writes for synthetic seconds: no run, no clock."""

    def test_it_lists_each_test_at_or_above_the_floor_in_sorted_order_and_no_other(self) -> None:
        floor = suite_support.FLOOR_SECONDS

        document = suite_support.durations_document(
            {"t::z": 2.0, "t::at": floor, "t::below": floor - 0.001, "t::a": floor + 1, "t::small": 0.01}
        )

        assert document["version"] == suite_support.DURATIONS_VERSION
        assert document["floor_seconds"] == floor
        assert document["tests"] == {"t::a": floor + 1, "t::at": floor, "t::z": 2.0}
        assert list(document["tests"]) == ["t::a", "t::at", "t::z"]

    def test_a_test_below_the_floor_weighs_the_median_not_the_mean_and_not_the_minimum(self) -> None:
        seconds = {"t::a": 0.001, "t::b": 0.002, "t::c": 0.003, "t::d": 0.5, "t::e": 9.0}

        document = suite_support.durations_document(seconds)

        assert document["default_seconds"] == 0.003
        assert 0.003 not in (min(seconds.values()), sum(seconds.values()) / len(seconds))

    def test_the_median_of_an_even_count_is_the_mean_of_the_two_in_the_middle(self) -> None:
        assert suite_support.durations_document({"t::a": 0.001, "t::b": 0.003})["default_seconds"] == 0.002

    def test_the_default_is_rounded_to_six_digits_and_a_listed_weight_to_three(self) -> None:
        document = suite_support.durations_document({"t::x": 0.0, "t::y": 0.0123456789, "t::z": 2.3456789})

        assert document["default_seconds"] == 0.012346
        assert document["tests"] == {"t::z": 2.346}


class _Terminal:
    """The one method of pytest's terminal reporter that the recorder uses."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def write_line(self, line: str) -> None:
        self.lines.append(line)


def _report(node_id: str, when: str, seconds: float) -> Any:
    return types.SimpleNamespace(nodeid=node_id, when=when, duration=seconds)


class TestDurationRecorder:
    """The recorder fed the reports of a run by hand: the seconds are given, never measured."""

    def test_it_records_the_sum_of_the_setup_call_and_teardown_seconds_of_each_test(self, tmp_path: Path) -> None:
        path = tmp_path / "recorded.json"
        recorder = suite_support._DurationRecorder(path)
        # Each phase is under the floor and the three together are over it.
        for when, seconds in (("setup", 0.1), ("call", 0.2), ("teardown", 0.3)):
            recorder.pytest_runtest_logreport(_report("t.py::slow", when, seconds))
        recorder.pytest_runtest_logreport(_report("t.py::quick", "call", 0.05))
        terminal = _Terminal()

        recorder.pytest_terminal_summary(terminal, exitstatus=0)

        document = json.loads(path.read_text(encoding="utf-8"))
        assert document["tests"] == {"t.py::slow": 0.6}
        assert terminal.lines == [f"durations recorded in {path}: 1 of 2 tests at or above 0.5 s"]

    def test_a_red_run_writes_nothing_and_says_why(self, tmp_path: Path) -> None:
        path = tmp_path / "recorded.json"
        recorder = suite_support._DurationRecorder(path)
        recorder.pytest_runtest_logreport(_report("t.py::slow", "call", 3.0))
        terminal = _Terminal()

        recorder.pytest_terminal_summary(terminal, exitstatus=1)

        assert not path.exists()
        assert terminal.lines == ["durations not recorded: the run exited with status 1"]


class TestRecordDurationsOption:
    @pytest.fixture(autouse=True)
    def _low_floor(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(suite_support, "FLOOR_SECONDS", 0.05)

    def _record(self, sample: pytest.Pytester, *args: str) -> pytest.RunResult:
        sample.makepyfile(test_slow="def test_slow():\n    pass\n")
        sample.makeconftest(CONTROLLED_DURATIONS_CONFTEST)
        return sample.runpytest(
            "-p", "suite_support", "-p", "no:cacheprovider", "--record-durations", "recorded.json", *args
        )

    def test_a_green_run_writes_the_tests_at_or_above_the_floor_with_sorted_keys(self, sample: pytest.Pytester) -> None:
        result = self._record(sample)

        document = json.loads((sample.path / "recorded.json").read_text(encoding="utf-8"))
        assert result.ret == 0
        assert document["version"] == 1
        assert document["floor_seconds"] == 0.05
        assert document["tests"] == {"test_slow.py::test_slow": SLOW_SECONDS}
        assert document["default_seconds"] == TRIVIAL_SECONDS
        assert list(document) == sorted(document)

    def test_the_recorded_file_loads_back_as_a_durations_file(self, sample: pytest.Pytester) -> None:
        self._record(sample)

        durations = suite_support.load_durations(sample.path / "recorded.json")

        assert durations.weight("test_slow.py::test_slow") == SLOW_SECONDS
        assert durations.weight("test_alpha.py::test_top") == TRIVIAL_SECONDS

    def test_a_failed_run_writes_nothing_and_leaves_the_old_file_alone(self, sample: pytest.Pytester) -> None:
        (sample.path / "recorded.json").write_text("old\n", encoding="utf-8")
        sample.makepyfile(test_red="def test_red():\n    assert False\n")

        result = self._record(sample)

        assert result.ret == pytest.ExitCode.TESTS_FAILED
        assert (sample.path / "recorded.json").read_text(encoding="utf-8") == "old\n"
        assert "durations not recorded: the run exited with status 1" in result.stdout.str()

    def test_a_green_run_says_where_it_wrote(self, sample: pytest.Pytester) -> None:
        output = self._record(sample).stdout.str()

        assert "durations recorded in recorded.json: 1 of 13 tests at or above 0.05 s" in output

    @pytest.mark.parametrize(
        ("args", "flag"),
        [
            (("--shard", "1/2"), "--shard"),
            (("-k", "test_a"), "-k"),
            (("-m", "unit"), "-m"),
            (("--deselect", "test_alpha.py::test_top"), "--deselect"),
        ],
    )
    def test_a_run_that_deselects_anything_is_refused_before_it_starts(
        self, sample: pytest.Pytester, args: tuple[str, ...], flag: str
    ) -> None:
        result = self._record(sample, *args)

        assert result.ret == pytest.ExitCode.USAGE_ERROR
        assert f"--record-durations needs a run with nothing deselected, so it cannot be combined with {flag}" in (
            result.stderr.str()
        )
        assert not (sample.path / "recorded.json").exists()

    def test_a_last_failed_run_is_refused_before_it_starts(self, sample: pytest.Pytester) -> None:
        # ``--lf`` is an option of the cache provider, so this is the one refusal that needs it on.
        result = sample.runpytest("-p", "suite_support", "--record-durations", "recorded.json", "--lf")

        assert result.ret == pytest.ExitCode.USAGE_ERROR
        assert "--record-durations needs a run with nothing deselected, so it cannot be combined with --lf" in (
            result.stderr.str()
        )
        assert not (sample.path / "recorded.json").exists()

    def test_a_folder_that_does_not_exist_is_refused_before_any_test_runs(self, sample: pytest.Pytester) -> None:
        result = sample.runpytest(
            "-p", "suite_support", "-p", "no:cacheprovider", "--record-durations", "no-such-folder/recorded.json"
        )

        assert result.ret == pytest.ExitCode.USAGE_ERROR
        assert "no-such-folder" in result.stderr.str()
        assert "does not exist" in result.stderr.str()
        assert "passed" not in result.stdout.str()
        assert not (sample.path / "no-such-folder").exists()

    # The empty path stays apart from a-directory: Path("") is Path("."), which the folder check let through.
    @pytest.mark.parametrize("target", ["a-directory", ""], ids=["an-existing-directory", "the-empty-path"])
    def test_a_path_that_is_a_directory_is_refused_before_any_test_runs(
        self, sample: pytest.Pytester, target: str
    ) -> None:
        (sample.path / "a-directory").mkdir()
        before = sorted(path.relative_to(sample.path) for path in sample.path.rglob("*"))

        result = sample.runpytest("-p", "suite_support", "-p", "no:cacheprovider", "--record-durations", target)

        assert result.ret == pytest.ExitCode.USAGE_ERROR
        assert f"--record-durations {target!r}: " in result.stderr.str()
        assert "is a directory" in result.stderr.str()
        assert "passed" not in result.stdout.str()
        assert sorted(path.relative_to(sample.path) for path in sample.path.rglob("*")) == before

    def test_the_recorder_is_off_without_its_option(self, sample: pytest.Pytester) -> None:
        sample.runpytest("-p", "suite_support", "-p", "no:cacheprovider")

        assert not (sample.path / "recorded.json").exists()


@pytest.fixture
def child_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run a pytester subprocess as a fresh pytest: no xdist or coverage state, and the plugin importable."""
    for name in os.environ.keys() - suite_support.scrubbed_child_env(os.environ).keys():
        monkeypatch.delenv(name)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [str(TESTS_ROOT), os.environ.get("PYTHONPATH")])))


@pytest.mark.usefixtures("child_environment")
class TestUnderXdist:
    """Two workers collect the same shard in the same shuffled order, and only the controller reports."""

    @pytest.fixture(autouse=True)
    def _project_durations(self, sample: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
        """Point the plugin at a durations file of the project, in the parent run and in every child process.

        A child process cannot see a monkeypatch, so the project's conftest sets the path in the controller and
        in each worker. The patch below only registers the parent's value for restoring: an in-process run
        loads that conftest too and would otherwise leave the path set for every later test.
        """
        monkeypatch.setattr(suite_support, "DURATIONS_FILE", suite_support.DURATIONS_FILE)
        _write_durations(sample.path / "durations.json", {"test_gone.py::test_a": 9.0, "test_gone.py::test_b": 8.0})
        sample.makeconftest(
            textwrap.dedent(
                """
                from pathlib import Path

                import suite_support

                suite_support.DURATIONS_FILE = Path(__file__).with_name("durations.json")
                """
            )
        )

    def _run(self, sample: pytest.Pytester, *args: str) -> pytest.RunResult:
        return sample.runpytest_subprocess(
            "-n", "2", "-p", "suite_support", "-p", "no:cacheprovider", "--time-budget", "100000", *args
        )

    def test_every_worker_selects_the_same_shard_and_only_the_controller_prints_the_summary(
        self, sample: pytest.Pytester
    ) -> None:
        expected = _collect(sample, "--shard", "1/2", "--shuffle-seed", "7")

        result = self._run(sample, "--shard", "1/2", "--shuffle-seed", "7")

        output = result.stdout.str()
        assert result.ret == 0
        result.assert_outcomes(passed=len(expected))
        assert len(re.findall(r"^test suite: ", output, re.MULTILINE)) == 1
        assert "workers 2" in output
        assert "shard 1/2, shuffle seed 7" in output

    def test_the_controller_counts_the_stale_entries_the_workers_saw(self, sample: pytest.Pytester) -> None:
        output = self._run(sample, "--shard", "1/2").stdout.str()

        assert len(re.findall(r"^shard 1/2: 2 stale duration entries ignored$", output, re.MULTILINE)) == 1


# ---------------------------------------------------------------------------
# Template repositories: built once per worker, copied per test, hooks never switched off
# ---------------------------------------------------------------------------

# The git subcommands a copy of a template must never run: they are what the template exists to save.
FORBIDDEN_SUBCOMMANDS = frozenset({"init", "add", "commit", "fetch", "branch", "tag", "push"})


@pytest.fixture
def git_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Record every argument list ``subprocess.run`` is given, and still run it."""
    calls: list[list[str]] = []
    real_run = subprocess.run

    def recording_run(argv: list[str], *args: Any, **kwargs: Any) -> Any:
        calls.append(list(argv))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", recording_run)
    return calls


def _subcommands(calls: list[list[str]]) -> list[str]:
    """The git subcommand of each recorded call, in order; ``git -C <dir> remote ...`` is ``remote``."""
    subcommands = []
    for argv in calls:
        assert argv[0] == "git", f"a template copy started {argv[0]}"
        rest = argv[3:] if argv[1] == "-C" else argv[1:]
        subcommands.append(rest[0])
    return subcommands


@pytest.fixture(scope="module")
def committed_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A real repository with one commit and an ``origin``, built once for this module."""
    repo = tmp_path_factory.mktemp("committed-template") / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    ensure_identity(repo)
    (repo / "README.md").write_text("# template\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-q", "-m", "template commit")
    git(repo, "remote", "add", "origin", str(repo))
    return repo


class TestCopyRepositoryTemplate:
    def test_the_copy_has_the_templates_history_and_returns_its_destination(
        self, committed_template: Path, tmp_path: Path
    ) -> None:
        copy = tmp_path / "copy"

        returned = suite_support.copy_repository_template(committed_template, copy)

        assert returned == copy
        assert git(copy, "rev-parse", "HEAD") == git(committed_template, "rev-parse", "HEAD")
        assert (copy / "README.md").read_text(encoding="utf-8") == "# template\n"

    def test_the_copy_points_origin_at_the_place_it_is_given(self, committed_template: Path, tmp_path: Path) -> None:
        copy = tmp_path / "copy"

        suite_support.copy_repository_template(committed_template, copy, origin=copy)

        assert git(copy, "remote", "get-url", "origin") == str(copy)

    def test_the_copy_is_a_repository_of_its_own_and_the_template_is_left_alone(
        self, committed_template: Path, tmp_path: Path
    ) -> None:
        copy = tmp_path / "copy"
        suite_support.copy_repository_template(committed_template, copy, origin=copy)

        git(copy, "branch", "only-in-the-copy")

        assert "only-in-the-copy" not in git(committed_template, "branch", "--list")
        assert git(committed_template, "remote", "get-url", "origin") == str(committed_template)

    def test_a_copy_with_an_origin_runs_the_remote_rewrite_and_the_two_identity_probes_and_nothing_else(
        self, committed_template: Path, tmp_path: Path, git_calls: list[list[str]]
    ) -> None:
        copy = tmp_path / "copy"

        suite_support.copy_repository_template(committed_template, copy, origin=copy)

        assert _subcommands(git_calls) == ["remote", "config", "config"]
        assert not set(_subcommands(git_calls)) & FORBIDDEN_SUBCOMMANDS

    def test_a_copy_without_an_origin_runs_only_the_identity_probes(
        self, committed_template: Path, tmp_path: Path, git_calls: list[list[str]]
    ) -> None:
        suite_support.copy_repository_template(committed_template, tmp_path / "copy")

        assert _subcommands(git_calls) == ["config", "config"]

    def test_a_symlink_in_the_template_is_copied_as_a_symlink(self, tmp_path: Path) -> None:
        template = tmp_path / "template"
        template.mkdir()
        (template / "target.txt").write_text("target\n", encoding="utf-8")
        (template / "link.txt").symlink_to("target.txt")

        copy = suite_support.copy_repository_template(template, tmp_path / "copy")

        assert (copy / "link.txt").is_symlink()
        assert (copy / "link.txt").readlink() == Path("target.txt")

    def test_a_template_with_no_origin_to_rewrite_is_an_error_and_not_ignored(self, tmp_path: Path) -> None:
        template = tmp_path / "template"
        template.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(template)], check=True)

        with pytest.raises(subprocess.CalledProcessError):
            suite_support.copy_repository_template(template, tmp_path / "copy", origin=tmp_path / "copy")

    def test_a_bare_template_is_copied_with_no_git_call_at_all(
        self, tmp_path: Path, git_calls: list[list[str]]
    ) -> None:
        bare = tmp_path / "template.git"
        bare.mkdir()
        (bare / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        git_calls.clear()

        suite_support.copy_repository_template(bare, tmp_path / "copy.git")

        assert git_calls == []
        assert (tmp_path / "copy.git" / "HEAD").read_text(encoding="utf-8") == "ref: refs/heads/main\n"


# A git directory is a work tree's ``.git`` or a bare repository.
WORK_TREE_OBJECTS = ".git/objects"
BARE_OBJECTS = "objects"
LOCK_LAYOUTS = pytest.mark.parametrize("objects", [WORK_TREE_OBJECTS, BARE_OBJECTS], ids=["work-tree", "bare"])


def _template_with_a_lock(root: Path, objects: str) -> tuple[Path, Path]:
    """A repository git made, whose object directory holds the lock git leaves during maintenance: (template, lock).

    Git made it so that git accepts it: a copy of a work tree runs git in it, which a hand-built ``.git`` fails.
    """
    template = root / "template"
    bare = ["--bare"] if objects == BARE_OBJECTS else []
    subprocess.run(["git", "init", "-q", "-b", "main", *bare, str(template)], check=True)
    lock = template / objects / "maintenance.lock"
    lock.write_text("", encoding="utf-8")
    return template, lock


def _file_vanishes_after_its_directory_is_listed(monkeypatch: pytest.MonkeyPatch, file: Path) -> None:
    """Remove ``file`` between the moment a copy lists its directory and the moment it reaches the file.

    It relies on ``shutil.copytree`` listing a directory with ``os.scandir`` (Python 3.12, 3.13 and 3.14 do).
    """
    real_scandir = os.scandir

    def scandir(path: Any) -> Any:
        listing = real_scandir(path)
        if not isinstance(path, str | os.PathLike) or Path(path) != file.parent:
            return listing
        with listing:
            entries = list(listing)
        file.unlink(missing_ok=True)
        return contextlib.nullcontext(iter(entries))

    monkeypatch.setattr(os, "scandir", scandir)


@pytest.fixture
def no_identity_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    """Git resolves no identity, as on a CI runner, so a copy of a work tree writes the fallback into its own config."""

    def unresolved(repo: Path, key: str, env: Mapping[str, str] | None) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="")

    monkeypatch.setattr(git_identity, "_git_config_get", unresolved)


@pytest.mark.usefixtures("no_identity_resolves")
class TestACopyLeavesOutTheLockOfGitsMaintenance:
    """A lock belongs to the process that holds it: it is no part of the repository, and it can vanish at any moment."""

    @LOCK_LAYOUTS
    def test_a_lock_that_is_gone_once_the_copy_has_listed_it_does_not_fail_the_copy(
        self, objects: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        template, lock = _template_with_a_lock(tmp_path, objects)
        _file_vanishes_after_its_directory_is_listed(monkeypatch, lock)

        copy = suite_support.copy_repository_template(template, tmp_path / "copy")

        assert not lock.exists(), (
            "the lock was never removed: shutil.copytree no longer lists a directory with os.scandir"
        )
        assert (copy / objects / "pack").is_dir()

    @LOCK_LAYOUTS
    def test_a_lock_that_stays_is_not_copied(self, objects: str, tmp_path: Path) -> None:
        template, lock = _template_with_a_lock(tmp_path, objects)

        copy = suite_support.copy_repository_template(template, tmp_path / "copy")

        assert lock.exists()
        assert not (copy / objects / "maintenance.lock").exists()
        assert (copy / objects / "pack").is_dir()

    def test_a_copy_of_a_work_tree_is_given_the_fallback_identity_when_git_resolves_none(self, tmp_path: Path) -> None:
        template, _ = _template_with_a_lock(tmp_path, WORK_TREE_OBJECTS)

        copy = suite_support.copy_repository_template(template, tmp_path / "copy")

        fallbacks = (git_identity.FALLBACK_NAME, git_identity.FALLBACK_EMAIL)
        written = {key: git(copy, "config", "--local", "--get", key) for key in git_identity.IDENTITY_KEYS}
        assert written == dict(zip(git_identity.IDENTITY_KEYS, fallbacks, strict=True))

    def test_a_real_repository_with_the_lock_is_copied_whole_but_for_it(
        self, committed_template: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        template = suite_support.copy_repository_template(committed_template, tmp_path / "template")
        lock = template / ".git" / "objects" / "maintenance.lock"
        lock.write_text("", encoding="utf-8")
        _file_vanishes_after_its_directory_is_listed(monkeypatch, lock)

        copy = suite_support.copy_repository_template(template, tmp_path / "copy")

        assert not (copy / ".git" / "objects" / "maintenance.lock").exists()
        assert git(copy, "rev-parse", "HEAD") == git(committed_template, "rev-parse", "HEAD")
        assert git(copy, "fsck", "--no-progress") == ""

    def test_any_other_file_that_vanishes_during_the_copy_still_fails_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        template, _ = _template_with_a_lock(tmp_path, BARE_OBJECTS)
        other = template / "objects" / "other.lock"
        other.write_text("other\n", encoding="utf-8")
        _file_vanishes_after_its_directory_is_listed(monkeypatch, other)

        with pytest.raises(shutil.Error, match=re.escape("other.lock")):
            suite_support.copy_repository_template(template, tmp_path / "copy")

    def test_only_that_lock_in_a_git_object_directory_is_left_out(self, tmp_path: Path) -> None:
        template, _ = _template_with_a_lock(tmp_path, BARE_OBJECTS)
        (template / "objects" / "other.lock").write_text("other\n", encoding="utf-8")
        (template / "uv.lock").write_text("tracked\n", encoding="utf-8")
        (template / "refs" / "maintenance.lock").write_text("a ref\n", encoding="utf-8")
        (template / "src" / "objects").mkdir(parents=True)
        (template / "src" / "objects" / "maintenance.lock").write_text("tracked\n", encoding="utf-8")
        # Only ``HEAD`` marks a git directory: every other file of the template root also sits in ``src``.
        for entry in template.iterdir():
            if entry.is_file() and entry.name != "HEAD":
                (template / "src" / entry.name).write_text("tracked\n", encoding="utf-8")

        copy = suite_support.copy_repository_template(template, tmp_path / "copy")

        assert (copy / "objects" / "other.lock").read_text(encoding="utf-8") == "other\n"
        assert (copy / "uv.lock").read_text(encoding="utf-8") == "tracked\n"
        assert (copy / "refs" / "maintenance.lock").read_text(encoding="utf-8") == "a ref\n"
        assert (copy / "src" / "objects" / "maintenance.lock").read_text(encoding="utf-8") == "tracked\n"
        assert not (copy / "objects" / "maintenance.lock").exists()


class TestTemplateStore:
    def test_a_template_is_built_once_per_name(self) -> None:
        store = suite_support.TemplateStore()
        built: list[Path] = []

        def build(directory: Path) -> None:
            built.append(directory)
            (directory / "marker").write_text("built", encoding="utf-8")

        try:
            first = store.get("first", build)
            again = store.get("first", build)
            other = store.get("other", build)

            assert again == first
            assert other != first
            assert built == [first, other]
            assert (first / "marker").read_text(encoding="utf-8") == "built"
        finally:
            store.discard()

    def test_discard_removes_every_template_and_the_next_request_builds_again(self) -> None:
        store = suite_support.TemplateStore()
        built: list[Path] = []
        first = store.get("name", built.append)

        store.discard()

        assert not first.exists()
        assert store.get("name", built.append) == built[1]
        store.discard()
        assert len(built) == 2

    def test_discard_with_nothing_built_is_a_no_op(self) -> None:
        suite_support.TemplateStore().discard()

    def test_discard_removes_the_folder_of_every_template_not_only_the_first(self) -> None:
        store = suite_support.TemplateStore()

        def build(directory: Path) -> None:
            (directory / "marker").write_text("built", encoding="utf-8")

        first = store.get("first", build)
        second = store.get("second", build)

        store.discard()

        assert not first.exists()
        assert not second.exists()
        assert not first.parent.exists()

    def test_a_build_that_failed_leaves_nothing_that_blocks_the_retry_and_the_first_error_is_the_builders(
        self,
    ) -> None:
        store = suite_support.TemplateStore()

        def broken(directory: Path) -> None:
            (directory / "half-built").write_text("x", encoding="utf-8")
            raise RuntimeError("the builder broke")

        try:
            with pytest.raises(RuntimeError, match="the builder broke"):
                store.get("name", broken)
            with pytest.raises(RuntimeError, match="the builder broke"):
                store.get("name", broken)
        finally:
            store.discard()

    def test_a_retry_with_a_builder_that_works_builds_the_template_once(self) -> None:
        store = suite_support.TemplateStore()
        built: list[Path] = []

        def broken(directory: Path) -> None:
            raise RuntimeError("the builder broke")

        def working(directory: Path) -> None:
            built.append(directory)
            (directory / "marker").write_text("ok", encoding="utf-8")

        try:
            with pytest.raises(RuntimeError, match="the builder broke"):
                store.get("name", broken)

            template = store.get("name", working)

            assert (template / "marker").read_text(encoding="utf-8") == "ok"
            assert store.get("name", working) == template
            assert built == [template]
        finally:
            store.discard()


class TestTheSessionDiscardsTheTemplates:
    """``tests/conftest.py`` removes the templates a process built when its session ends."""

    @pytest.mark.usefixtures("child_environment")
    def test_a_template_built_during_a_session_is_gone_after_it(
        self, pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scratch = pytester.path / "scratch"
        scratch.mkdir()
        monkeypatch.setenv("TMPDIR", str(scratch))
        # The fixture under test is the real one: the child's conftest loads tests/conftest.py and exposes it.
        pytester.makeconftest(
            f"""
            import importlib.util

            spec = importlib.util.spec_from_file_location("suite_conftest", {str(TESTS_ROOT / "conftest.py")!r})
            suite_conftest = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(suite_conftest)
            _discard_template_repositories = suite_conftest._discard_template_repositories
            """
        )
        pytester.makepyfile(
            test_build=f"""
            from pathlib import Path

            import suite_support


            def test_build():
                template = suite_support.TEMPLATES.get("session", lambda directory: None)
                Path({str(pytester.path / "built.txt")!r}).write_text(str(template), encoding="utf-8")
            """
        )

        result = pytester.runpytest_subprocess("-p", "no:cacheprovider")

        result.assert_outcomes(passed=1)
        template = Path((pytester.path / "built.txt").read_text(encoding="utf-8"))
        assert scratch in template.parents
        assert not template.exists()
        assert not template.parent.exists()


class TestTmpRepoDir:
    """The fixture hands every test a repository that looks exactly as it did before it was copied from a template."""

    def test_it_is_a_repository_on_main_with_one_commit_and_an_origin_that_is_itself(self, tmp_repo_dir: Path) -> None:
        assert git(tmp_repo_dir, "rev-parse", "--abbrev-ref", "HEAD") == "main"
        assert git(tmp_repo_dir, "log", "--format=%s") == "Initial commit"
        assert (tmp_repo_dir / "README.md").read_text(encoding="utf-8") == "# Test Repo\n"
        assert git(tmp_repo_dir, "remote", "get-url", "origin") == tmp_repo_dir.as_posix()

    def test_origin_main_and_origin_head_resolve(self, tmp_repo_dir: Path) -> None:
        assert git(tmp_repo_dir, "rev-parse", "origin/main") == git(tmp_repo_dir, "rev-parse", "HEAD")
        assert git(tmp_repo_dir, "symbolic-ref", "refs/remotes/origin/HEAD") == "refs/remotes/origin/main"

    def test_each_test_has_its_own_directory(self, tmp_repo_dir: Path, tmp_path: Path) -> None:
        assert tmp_repo_dir == tmp_path / "repo"
        assert git(tmp_repo_dir, "status", "--porcelain") == ""


class TestOriginPairs:
    """``make_bare_origin`` and ``empty_origin_clone`` give what they always gave, from copies of two templates."""

    def test_the_baseline_pair_has_a_pushed_main_the_clone_tracks(self, tmp_path: Path) -> None:
        origin = make_bare_origin(tmp_path)

        assert origin.bare == tmp_path / "origin.git"
        assert origin.clone == tmp_path / "clone"
        assert git(origin.clone, "rev-parse", "HEAD") == origin.base
        assert git(origin.bare, "rev-parse", "main") == origin.base
        assert git(origin.clone, "remote", "get-url", "origin") == str(origin.bare)
        assert git(origin.clone, "rev-parse", "origin/main") == origin.base
        assert git(origin.clone, "config", "commit.gpgsign") == "false"

    def test_the_empty_pair_has_nothing_committed_and_nothing_pushed(self, tmp_path: Path) -> None:
        bare, clone = empty_origin_clone(tmp_path)

        assert subprocess.run(["git", "ls-remote", str(bare)], capture_output=True, text=True, check=True).stdout == ""
        assert (
            subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"], capture_output=True, check=False).returncode
            != 0
        )
        assert git(clone, "symbolic-ref", "--short", "HEAD") == "main"
        assert git(clone, "remote", "get-url", "origin") == str(bare)

    def test_the_names_are_the_callers(self, tmp_path: Path) -> None:
        origin = make_bare_origin(tmp_path, origin_name="other.git", clone_name="other-clone")

        assert origin.bare == tmp_path / "other.git"
        assert origin.clone == tmp_path / "other-clone"
        assert git(origin.clone, "remote", "get-url", "origin") == str(origin.bare)

    def test_two_pairs_in_one_directory_are_independent(self, tmp_path: Path) -> None:
        first = make_bare_origin(tmp_path)
        second = make_bare_origin(tmp_path, origin_name="second.git", clone_name="second")

        git(first.clone, "push", "-q", "origin", "main:refs/heads/only-in-first")

        assert "only-in-first" in git(first.bare, "branch", "--list")
        assert "only-in-first" not in git(second.bare, "branch", "--list")

    def test_a_pair_costs_the_remote_rewrite_and_the_identity_probes_and_no_commit_or_push(
        self, tmp_path: Path, git_calls: list[list[str]]
    ) -> None:
        # The first pair a worker makes also builds the template, so it is made first and left out of the count.
        make_bare_origin(tmp_path / "first")
        git_calls.clear()

        make_bare_origin(tmp_path)

        assert _subcommands(git_calls) == ["remote", "config", "config"]

    def test_an_empty_pair_costs_the_same_three_calls(self, tmp_path: Path, git_calls: list[list[str]]) -> None:
        empty_origin_clone(tmp_path / "first")
        git_calls.clear()

        empty_origin_clone(tmp_path)

        assert _subcommands(git_calls) == ["remote", "config", "config"]


# ---------------------------------------------------------------------------
# docs/testing.md names only what exists, and names everything that exists
# ---------------------------------------------------------------------------

REPO_ROOT = TESTS_ROOT.parent
TESTING_DOC = REPO_ROOT / "docs" / "testing.md"
MAKEFILE = REPO_ROOT / "Makefile"
README = REPO_ROOT / "README.md"
PLUGIN_SOURCE = TESTS_ROOT / "suite_support.py"
SETTINGS_BLOCK_OPENING = "# Test gate settings"
FOREIGN_NAMES = frozenset({"PYTEST_XDIST_AUTO_NUM_WORKERS"})
"""The one name the page uses that nothing in this repository defines: pytest-xdist reads it."""

_SETTING_NAME = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b|\bSHARD\b")
_LONG_OPTION = re.compile(r"(?<![\w-])--[a-z][a-z-]*")
_MAKE_TARGET = re.compile(r"\bmake\s+([a-z][a-z-]*)")
_MARKDOWN_LINK = re.compile(r"\]\(([^)\s]+)\)")
_FENCE = re.compile(r"^```.*?^```", re.MULTILINE | re.DOTALL)
_INLINE_CODE = re.compile(r"`([^`\n]+)`")


def gate_settings() -> dict[str, str]:
    """The Make variables of the settings block of the Makefile, each with its default ("" when it is empty).

    The block is the run of lines after the comment that opens it, up to the first blank line.
    """
    makefile = MAKEFILE.read_text(encoding="utf-8")
    block = makefile.split(SETTINGS_BLOCK_OPENING, 1)[1].split("\n\n", 1)[0]
    return dict(re.findall(r"^([A-Z][A-Z_]*) (?:\?=|:=) ?(.*)$", block, flags=re.MULTILINE))


def gate_variables() -> list[str]:
    return list(gate_settings())


def names_variable(page: str, variable: str) -> bool:
    """Whether the page names ``variable`` as code."""
    return re.search(rf"`{variable}\b", page) is not None


def default_in_table(page: str, variable: str) -> str | None:
    """The default the page's variable table gives for ``variable``, without its code quotes; None when no row."""
    row = re.search(rf"^\| `{variable}` \| (?P<default>[^|]*?) \|", page, flags=re.MULTILINE)
    return row["default"].strip("`") if row else None


def make_targets() -> set[str]:
    return set(re.findall(r"^([a-z][a-z-]*):", MAKEFILE.read_text(encoding="utf-8"), flags=re.MULTILINE))


def code_in(markdown: str) -> str:
    """The inline code spans and the fenced blocks of ``markdown``, the places a command or an option is written."""
    return "\n".join([*_INLINE_CODE.findall(markdown), *_FENCE.findall(markdown)])


def heading_slugs(markdown: str) -> set[str]:
    headings = re.findall(r"^#{1,6} (.+)$", markdown, flags=re.MULTILINE)
    return {re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-") for heading in headings}


class TestTestingPage:
    @pytest.fixture(scope="class")
    def page(self) -> str:
        return TESTING_DOC.read_text(encoding="utf-8")

    def test_the_makefile_has_gate_variables_to_check(self) -> None:
        assert len(gate_variables()) >= 6

    @pytest.mark.parametrize("variable", gate_variables())
    def test_every_gate_variable_of_the_makefile_is_named_in_the_page(self, variable: str, page: str) -> None:
        assert names_variable(page, variable), f"docs/testing.md does not name {variable}"

    @pytest.mark.parametrize("variable", gate_variables())
    def test_the_default_the_page_gives_is_the_default_of_the_makefile(self, variable: str, page: str) -> None:
        assert default_in_table(page, variable) == (gate_settings()[variable] or "empty")

    def test_the_budget_line_the_page_shows_is_the_line_the_plugin_prints(self, page: str) -> None:
        shown = re.findall(r"^test suite: .*$", page, flags=re.MULTILINE)

        assert shown == [
            suite_support.summary_line(seconds=123.4, budget=300, workers=8, cpus=48, shard=None, seed=None)
        ]

    def test_every_setting_name_the_page_uses_exists_in_the_makefile_or_the_plugin(self, page: str) -> None:
        corpus = MAKEFILE.read_text(encoding="utf-8") + PLUGIN_SOURCE.read_text(encoding="utf-8")
        named = set(_SETTING_NAME.findall(page)) - FOREIGN_NAMES

        unknown = sorted(name for name in named if not re.search(rf"\b{name}\b", corpus))

        assert unknown == []

    def test_every_long_option_the_page_names_exists_in_the_makefile_or_the_plugin(self, page: str) -> None:
        corpus = MAKEFILE.read_text(encoding="utf-8") + PLUGIN_SOURCE.read_text(encoding="utf-8")
        named = set(_LONG_OPTION.findall(code_in(page)))

        unknown = sorted(option for option in named if option not in corpus)

        assert named
        assert unknown == []

    def test_every_make_target_the_page_names_exists(self, page: str) -> None:
        named = set(_MAKE_TARGET.findall(code_in(page)))

        assert named
        assert sorted(named - make_targets()) == []

    def test_every_link_resolves_to_a_file_or_a_heading(self, page: str) -> None:
        slugs = heading_slugs(page)
        broken = []
        for target in _MARKDOWN_LINK.findall(page):
            path, _, fragment = target.partition("#")
            if (path and not (TESTING_DOC.parent / path).exists()) or (not path and fragment not in slugs):
                broken.append(target)

        assert broken == []

    def test_the_page_has_no_em_dash(self, page: str) -> None:
        assert chr(0x2014) not in page

    def test_the_page_gives_the_benchmark_commands(self, page: str) -> None:
        assert "taskset -c <list> make validate" in page
        assert "make validate TEST_WORKERS_MAX=" in page

    def test_the_readme_links_the_page_exactly_once(self) -> None:
        assert README.read_text(encoding="utf-8").count("](docs/testing.md)") == 1

    def test_the_readme_make_targets_block_lists_the_combine_target(self) -> None:
        assert "make test-coverage-combine" in README.read_text(encoding="utf-8")


class TestTestingPageChecks:
    """The checks above can fail: each one is run on a page that breaks it."""

    def test_a_variable_missing_from_the_page_is_found(self) -> None:
        page = "`TEST_WORKERS` is the only one named"

        assert names_variable(page, "TEST_WORKERS")
        assert not names_variable(page, "TEST_WORKERS_MAX")

    def test_a_default_that_differs_is_found_and_a_missing_row_is_none(self) -> None:
        page = "| Make variable | Default |\n|---|---|\n| `TEST_WORKERS` | `auto` | x |\n| `SHARD` | empty | y |\n"

        assert default_in_table(page, "TEST_WORKERS") == "auto"
        assert default_in_table(page, "SHARD") == "empty"
        assert default_in_table(page, "TEST_WORKERS_MAX") is None

    def test_the_settings_block_is_read_up_to_its_first_blank_line(self) -> None:
        assert {"TEST_WORKERS": "auto", "SHARD": ""}.items() <= gate_settings().items()
        assert "PYTEST_PARALLEL" not in gate_settings()

    def test_a_setting_name_in_prose_and_in_code_is_found(self) -> None:
        text = "Set `TEST_WORKERS` or SHARD; PYTEST_XDIST_AUTO_NUM_WORKERS overrides."

        assert set(_SETTING_NAME.findall(text)) == {"TEST_WORKERS", "SHARD", "PYTEST_XDIST_AUTO_NUM_WORKERS"}

    def test_prose_that_says_make_is_not_a_target(self) -> None:
        text = "Where make can, it groups output.\n\n`make validate` and `make test-unit`\n"

        assert set(_MAKE_TARGET.findall(code_in(text))) == {"validate", "test-unit"}

    def test_a_fenced_block_is_read_as_code(self) -> None:
        text = "```bash\nmake test-coverage SHARD=1/2 --foo-bar\n```\n"

        assert _MAKE_TARGET.findall(code_in(text)) == ["test-coverage"]
        assert set(_LONG_OPTION.findall(code_in(text))) == {"--foo-bar"}

    def test_a_heading_becomes_the_anchor_github_makes(self) -> None:
        assert heading_slugs("# Running one shard, and all of them\n## make validate\n") == {
            "running-one-shard-and-all-of-them",
            "make-validate",
        }


# ---------------------------------------------------------------------------
# tests/durations.json, the file --shard reads
# ---------------------------------------------------------------------------


class TestTheCommittedDurationsFile:
    @pytest.fixture(scope="class")
    def text(self) -> str:
        return suite_support.DURATIONS_FILE.read_text(encoding="utf-8")

    @pytest.fixture(scope="class")
    def durations(self) -> suite_support.Durations:
        return suite_support.load_durations(suite_support.DURATIONS_FILE)

    def test_it_is_a_version_one_file_with_tests_listed(self, durations: suite_support.Durations) -> None:
        assert durations.tests
        assert durations.default_seconds > 0

    def test_it_is_in_the_form_the_recorder_writes(self, text: str) -> None:
        document = json.loads(text)

        assert text == json.dumps(document, indent=1, sort_keys=True) + "\n"

    def test_its_listed_tests_are_in_sorted_order(self, text: str) -> None:
        listed = list(json.loads(text)["tests"])

        assert listed == sorted(listed)

    def test_its_floor_is_the_floor_the_recorder_uses(self, durations: suite_support.Durations) -> None:
        assert durations.floor_seconds == suite_support.FLOOR_SECONDS

    def test_every_listed_test_is_at_or_above_the_floor(self, durations: suite_support.Durations) -> None:
        below = sorted(node_id for node_id, seconds in durations.tests.items() if seconds < durations.floor_seconds)

        assert below == []

    def test_every_listed_test_is_in_a_file_that_exists(self, durations: suite_support.Durations) -> None:
        files = {node_id.split("::")[0] for node_id in durations.tests}

        assert sorted(name for name in files if not (REPO_ROOT / name).is_file()) == []

    @pytest.mark.parametrize("count", [2, 3, 4, 8])
    def test_the_listed_weights_split_into_shards_within_the_bound(
        self, durations: suite_support.Durations, count: int
    ) -> None:
        assignment = suite_support.partition(durations.tests, count)
        loads = [0.0] * count
        for node_id, shard in assignment.items():
            loads[shard - 1] += durations.tests[node_id]

        assert min(loads) > 0
        assert max(loads) <= sum(loads) / count + max(durations.tests.values())


# ---------------------------------------------------------------------------
# Logging that a test configured does not outlive the test
# ---------------------------------------------------------------------------


def _logging_sample(pytester: pytest.Pytester, source: str) -> pytest.RunResult:
    pytester.makepyfile(textwrap.dedent(source))
    return pytester.runpytest("-p", "suite_support", "-p", "no:cacheprovider")


@contextlib.contextmanager
def _root_logger_at(level: int) -> Iterator[None]:
    """Hold the root logger at ``level`` for the block, so a sample run starts from a known level, then undo it."""
    root = logging.getLogger()
    original = root.level
    root.setLevel(level)
    try:
        yield
    finally:
        root.setLevel(original)


class TestLoggingATestConfiguredDoesNotOutliveIt:
    """``setup_logging`` binds a handler to the ``sys.stderr`` of the test that first calls it.

    That stream is closed when the test ends, so every later log record in the worker printed a "Logging error"
    traceback into the stderr of whichever test ran next, and a test that asserts a clean stderr failed.

    It also sets the level of the root logger. At DEBUG that level made ``caplog`` capture the DEBUG records of the
    code under test in the next test on the worker, so a test that asserts a value is absent from the log failed.
    """

    def test_a_handler_on_a_stream_that_has_closed_is_gone_for_the_next_test(self, pytester: pytest.Pytester) -> None:
        result = _logging_sample(
            pytester,
            """
            import logging
            import sys

            def test_first(capsys):
                logging.getLogger().addHandler(logging.StreamHandler(sys.stderr))

            def test_second():
                closed = [
                    handler
                    for handler in logging.getLogger().handlers
                    if isinstance(handler, logging.StreamHandler) and getattr(handler.stream, "closed", False)
                ]
                assert closed == []
            """,
        )

        result.assert_outcomes(passed=2)

    def test_a_file_handler_a_test_left_is_removed_and_closed(self, pytester: pytest.Pytester) -> None:
        result = _logging_sample(
            pytester,
            """
            import logging

            LEFT = []

            def test_first(tmp_path):
                handler = logging.FileHandler(tmp_path / "x.log")
                LEFT.append(handler)
                logging.getLogger().addHandler(handler)

            def test_second():
                assert LEFT[0] not in logging.getLogger().handlers
                assert LEFT[0].stream is None
            """,
        )

        result.assert_outcomes(passed=2)

    def test_a_handler_that_was_in_place_before_the_test_is_kept(self, pytester: pytest.Pytester) -> None:
        result = _logging_sample(
            pytester,
            """
            import logging

            KEEP = logging.StreamHandler()
            logging.getLogger().addHandler(KEEP)

            def test_first():
                pass

            def test_second():
                assert KEEP in logging.getLogger().handlers
                logging.getLogger().removeHandler(KEEP)
            """,
        )

        result.assert_outcomes(passed=2)

    def test_a_handler_of_a_subclass_is_kept_because_pytest_captures_logs_with_one(
        self, pytester: pytest.Pytester
    ) -> None:
        result = _logging_sample(
            pytester,
            """
            import logging

            class Capture(logging.StreamHandler):
                pass

            CAPTURE = Capture()

            def test_first():
                logging.getLogger().addHandler(CAPTURE)

            def test_second():
                assert CAPTURE in logging.getLogger().handlers
                logging.getLogger().removeHandler(CAPTURE)
            """,
        )

        result.assert_outcomes(passed=2)

    def test_the_once_per_process_flag_of_setup_logging_is_reset(
        self, pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub = types.SimpleNamespace(_state=[True])
        monkeypatch.setitem(sys.modules, "devbench.log_setup", stub)

        result = _logging_sample(pytester, "def test_it():\n    pass\n")

        result.assert_outcomes(passed=1)
        assert stub._state == [False]

    @pytest.mark.parametrize(
        ("level_before", "level_configured"),
        [(logging.WARNING, "DEBUG"), (logging.DEBUG, "ERROR")],
        ids=["lowered-from-warning", "raised-from-debug"],
    )
    def test_the_root_level_a_test_configured_is_put_back_for_the_next_test(
        self, pytester: pytest.Pytester, level_before: int, level_configured: str
    ) -> None:
        with _root_logger_at(level_before):
            result = _logging_sample(
                pytester,
                f"""
                import logging

                from devbench import log_setup

                BEFORE = []

                def test_first(monkeypatch, tmp_path):
                    BEFORE.append(logging.getLogger().level)
                    monkeypatch.setenv("DEVBENCH_LOG_FILE", str(tmp_path / "x.log"))
                    monkeypatch.setenv("DEVBENCH_LOG_LEVEL", "{level_configured}")
                    log_setup.setup_logging()
                    assert logging.getLogger().level != BEFORE[0]

                def test_second():
                    assert logging.getLogger().level == BEFORE[0]
                """,
            )

        result.assert_outcomes(passed=2)
