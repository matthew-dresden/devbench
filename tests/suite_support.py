"""Support code that keeps the test suite fast, shardable and safe to run in parallel.

``tests/conftest.py`` registers this module as a plugin. Run without options it changes nothing: the same ids are
collected in the same order. The options it adds:

* ``--shard I/N`` runs one of N shards, balanced by the seconds in ``tests/durations.json``.
* ``--shuffle-seed N`` shuffles the order, deterministically per seed, module by module and class by class.
* ``--time-budget SECONDS`` prints one summary line at the end and warns, never fails, when the run took longer.
* ``--record-durations PATH`` writes the durations file after a green run of the whole suite.

Every decision depends only on the collected node ids and the options, so each xdist worker makes the same one.
"""

from __future__ import annotations

import json
import logging
import math
import os
import random
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import pytest
from git_identity import ensure_identity

# The state a parent pytest run owns: xdist worker identity, coverage measurement and added command-line options.
# A child pytest that inherited it would believe it is an xdist worker or write to the parent's coverage data.
_PARENT_RUN_PREFIXES = ("PYTEST_XDIST_", "COV_CORE_", "COVERAGE_")
_PARENT_RUN_NAMES = frozenset({"PYTEST_ADDOPTS"})

DURATIONS_FILE: Path = Path(__file__).with_name("durations.json")
DURATIONS_VERSION: Final = 1
# A test that takes less than this is not listed in the durations file and weighs ``default_seconds``.
FLOOR_SECONDS: float = 0.5

_SHARD_PATTERN = re.compile(r"(\d+)/(\d+)", re.ASCII)
_DEFAULT_SECONDS_DIGITS = 6
_LISTED_SECONDS_DIGITS = 3

_SHARD_KEY = pytest.StashKey["Shard | None"]()
_DURATIONS_KEY = pytest.StashKey["Durations"]()
_START_KEY = pytest.StashKey[float]()
_STALE_KEY = pytest.StashKey[int]()


def scrubbed_child_env(environ: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of ``environ`` without the state of the pytest run that is starting a child pytest.

    Every other key is kept unchanged, so no ``GIT_*`` key is read, set or removed here and a hook stays on.
    """
    return {
        name: value
        for name, value in environ.items()
        if not name.startswith(_PARENT_RUN_PREFIXES) and name not in _PARENT_RUN_NAMES
    }


# The variables GNU make reads from its environment or hands to its recipes (the GNU make manual, sections 5.7
# and 6.14), and the variables of the test gate that docs/testing.md names. A make started by a test that
# inherited them would run as a sub-make of the outer run, or sharded and capped as the outer run was.
_MAKE_OWNED_NAMES = frozenset(
    {
        "MAKEFLAGS",
        "GNUMAKEFLAGS",
        "MFLAGS",
        "MAKEOVERRIDES",
        "MAKELEVEL",
        "MAKEFILES",
        "MAKE_TERMOUT",
        "MAKE_TERMERR",
        "MAKE_RESTARTS",
    }
)
_GATE_NAMES = frozenset(
    {"SHARD", "TEST_WORKERS", "TEST_WORKERS_MAX", "TEST_BUDGET_SECONDS", "PYTEST_ARGS", "VALIDATE_JOBS"}
)


def make_env(environ: Mapping[str, str]) -> dict[str, str]:
    """``scrubbed_child_env(environ)`` without the variables make owns and the variables of the test gate."""
    return {
        name: value
        for name, value in scrubbed_child_env(environ).items()
        if name not in _MAKE_OWNED_NAMES | _GATE_NAMES
    }


def available_cpus() -> int:
    """The number of CPUs this process may run on: its affinity set where the platform has one, else all."""
    affinity = getattr(os, "sched_getaffinity", None)
    if affinity is not None:
        return len(affinity(0))
    return os.cpu_count() or 1


@dataclass(frozen=True)
class Shard:
    """Shard ``index`` of ``count``; ``index`` is one-based."""

    index: int
    count: int

    def __str__(self) -> str:
        return f"{self.index}/{self.count}"


def parse_shard(text: str) -> Shard:
    """Read ``I/N`` with ``1 <= I <= N``; raise ``ValueError`` for anything else."""
    match = _SHARD_PATTERN.fullmatch(text)
    if match is None or not 1 <= int(match[1]) <= int(match[2]):
        raise ValueError(f"expected I/N with 1 <= I <= N, got {text!r}")
    return Shard(int(match[1]), int(match[2]))


@dataclass(frozen=True)
class Durations:
    """What the committed durations file says: the floor, the weight of an unlisted test and each listed test."""

    floor_seconds: float
    default_seconds: float
    tests: Mapping[str, float]

    def weight(self, node_id: str) -> float:
        return self.tests.get(node_id, self.default_seconds)


def load_durations(path: Path) -> Durations:
    """Read a durations file; raise ``ValueError`` when it is not a version 1 document."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        if document["version"] != DURATIONS_VERSION:
            raise ValueError(f"version {document['version']!r}")
        durations = Durations(
            floor_seconds=float(document["floor_seconds"]),
            default_seconds=float(document["default_seconds"]),
            tests={str(node_id): float(seconds) for node_id, seconds in document["tests"].items()},
        )
        listed = (durations.floor_seconds, *durations.tests.values())
        if not all(math.isfinite(seconds) and seconds >= 0 for seconds in listed):
            raise ValueError("the floor and every listed weight must be finite and not negative")
        if not (math.isfinite(durations.default_seconds) and durations.default_seconds > 0):
            raise ValueError("default_seconds must be finite and positive")
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError, RecursionError) as error:
        raise ValueError(f"{path} is not a version {DURATIONS_VERSION} durations file: {error!r}") from error
    return durations


def partition(weights: Mapping[str, float], count: int) -> dict[str, int]:
    """Assign each node id to one of ``count`` shards (numbered from 1), heaviest first onto the lightest shard.

    Longest-processing-time first, ties broken by node id and then by the lowest shard number, so the result
    depends only on the ids and their weights. No shard ends heavier than the mean plus the heaviest item.
    """
    loads = [0.0] * min(count, len(weights))
    assignment: dict[str, int] = {}
    for node_id in sorted(weights, key=lambda name: (-weights[name], name)):
        lightest = min(range(len(loads)), key=lambda shard: (loads[shard], shard))
        loads[lightest] += weights[node_id]
        assignment[node_id] = lightest + 1
    return assignment


def shuffled(node_ids: Iterable[str], seed: int) -> list[str]:
    """Shuffle node ids module by module, then class by class within a module, then test by test within a class.

    A module and a class each stay in one block, so a module-scoped fixture is built once. The result is a
    function of the set of ids and the seed alone.
    """
    rng = random.Random(seed)
    modules: dict[str, dict[tuple[str, ...], list[str]]] = {}
    for node_id in node_ids:
        module, *within = node_id.split("[", 1)[0].split("::")
        modules.setdefault(module, {}).setdefault(tuple(within[:-1]), []).append(node_id)
    module_order = sorted(modules)
    rng.shuffle(module_order)
    ordered: list[str] = []
    for module in module_order:
        classes = modules[module]
        class_order = sorted(classes)
        rng.shuffle(class_order)
        for path in class_order:
            tests = sorted(classes[path])
            rng.shuffle(tests)
            ordered.extend(tests)
    return ordered


_GIT_DIRECTORY_MARKER = "HEAD"
_OBJECT_DIRECTORY = "objects"
_MAINTENANCE_LOCK = "maintenance.lock"


def without_the_maintenance_lock(directory: str, _names: list[str]) -> set[str]:
    """The names a copy leaves out of ``directory``: ``maintenance.lock`` in the object directory of a git directory.

    ``docs/testing.md`` says why.
    """
    path = Path(directory)
    holds_the_lock = path.name == _OBJECT_DIRECTORY and (path.parent / _GIT_DIRECTORY_MARKER).is_file()
    return {_MAINTENANCE_LOCK} if holds_the_lock else set()


def copy_repository_template(template: Path, destination: Path, *, origin: Path | None = None) -> Path:
    """Copy a template repository to ``destination`` with a plain directory copy, and return ``destination``.

    The copy leaves out one file, ``maintenance.lock`` of a git directory (``docs/testing.md`` says why).
    The only git a copy runs is ``remote set-url``, to point ``origin`` at ``origin`` when it is given, and the
    identity probes of ``ensure_identity`` for a work tree. It runs no init, add, commit, fetch, branch, tag or
    push: those are what the template saves, and the template's own build still runs every commit hook.
    """
    shutil.copytree(template, destination, symlinks=True, ignore=without_the_maintenance_lock)
    if origin is not None:
        subprocess.run(
            ["git", "-C", str(destination), "remote", "set-url", "origin", str(origin)], check=True, capture_output=True
        )
    if (destination / ".git").exists():
        ensure_identity(destination)
    return destination


class TemplateStore:
    """Template repositories, each built the first time a test asks for it and removed together by ``discard``."""

    def __init__(self) -> None:
        self._root: Path | None = None
        self._built: dict[str, Path] = {}

    def get(self, name: str, build: Callable[[Path], None]) -> Path:
        """The directory of the template called ``name``; ``build(directory)`` fills it on the first request."""
        if name not in self._built:
            if self._root is None:
                self._root = Path(tempfile.mkdtemp(prefix="devbench-test-templates-"))
            directory = Path(tempfile.mkdtemp(dir=self._root))
            build(directory)
            self._built[name] = directory
        return self._built[name]

    def discard(self) -> None:
        if self._root is not None:
            shutil.rmtree(self._root)
        self._root = None
        self._built.clear()


# One store per process, so each xdist worker builds each template once. ``tests/conftest.py`` discards it.
TEMPLATES = TemplateStore()


def over_budget_message(seconds: float, budget: float) -> str:
    return f"test suite took {seconds:.1f} s, over the {budget:g} s budget"


def summary_line(
    *, seconds: float, budget: float, workers: int, cpus: int, shard: Shard | None, seed: int | None
) -> str:
    """The one line every run prints at the end: time against budget, workers, CPUs, shard and seed."""
    return (
        f"test suite: {seconds:.1f} s of a {budget:g} s budget, workers {workers}, CPUs {cpus}, "
        f"shard {shard if shard is not None else 'none'}, shuffle seed {seed if seed is not None else 'none'}"
    )


def shard_line(shard: Shard, stale: int) -> str:
    noun = "entry" if stale == 1 else "entries"
    return f"shard {shard}: {stale} stale duration {noun} ignored"


def durations_document(durations: Mapping[str, float]) -> dict[str, Any]:
    """The durations file for a run: tests at or above the floor listed, every other test weighs the median."""
    return {
        "version": DURATIONS_VERSION,
        "floor_seconds": FLOOR_SECONDS,
        "default_seconds": round(statistics.median(durations.values()), _DEFAULT_SECONDS_DIGITS),
        "tests": {
            node_id: round(seconds, _LISTED_SECONDS_DIGITS)
            for node_id, seconds in sorted(durations.items())
            if seconds >= FLOOR_SECONDS
        },
    }


@pytest.fixture(autouse=True)
def _logging_a_test_configured_does_not_outlive_it() -> Iterator[None]:
    """Undo, after each test, the logging that ``devbench.log_setup.setup_logging`` configured during it.

    ``setup_logging`` runs once per process and binds a ``StreamHandler`` to the ``sys.stderr`` of the test that
    first calls it, often under ``capsys``, whose stream is closed when that test ends. Every later record then
    printed a "Logging error" traceback into the stderr of whichever test ran next. Which test ran first depends on
    the order of the run, so a worker, a shard or a shuffle seed could expose it. Only the exact handler types that
    ``setup_logging`` adds are removed; pytest's own capture handlers are subclasses and stay.

    ``setup_logging`` also sets the level of the root logger. Left at DEBUG, it made ``caplog`` capture the DEBUG
    records of the code under test in the next test on the worker, so the level the root logger had before the test
    is put back.
    """
    root = logging.getLogger()
    handlers_before = list(root.handlers)
    level_before = root.level
    yield
    for handler in list(root.handlers):
        if handler not in handlers_before and type(handler) in (logging.StreamHandler, logging.FileHandler):
            root.removeHandler(handler)
            handler.close()
    root.setLevel(level_before)
    log_setup = sys.modules.get("devbench.log_setup")
    if log_setup is not None:
        log_setup._state[0] = False


def _is_worker(config: pytest.Config) -> bool:
    return hasattr(config, "workerinput")


def _workers(config: pytest.Config) -> int:
    return len(config.getoption("tx", default=None) or [])


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("suite", "devbench test suite")
    group.addoption("--shard", metavar="I/N", help="run shard I of N, balanced by tests/durations.json")
    group.addoption("--shuffle-seed", type=int, metavar="N", help="shuffle the test order with this seed")
    group.addoption("--time-budget", type=float, metavar="SECONDS", help="warn, never fail, when the run is slower")
    group.addoption("--record-durations", metavar="PATH", help="after a green run of the whole suite, write PATH")


def pytest_configure(config: pytest.Config) -> None:
    shard = None
    if (text := config.getoption("shard")) is not None:
        try:
            shard = parse_shard(text)
            config.stash[_DURATIONS_KEY] = load_durations(DURATIONS_FILE)
        except (OSError, ValueError) as error:
            raise pytest.UsageError(f"--shard {text}: {error}") from error
    config.stash[_SHARD_KEY] = shard
    if (record := config.getoption("record_durations")) is not None and not _is_worker(config):
        _refuse_when_anything_is_deselected(config)
        path = Path(record)
        if path.is_dir():
            raise pytest.UsageError(f"--record-durations {record!r}: {path} is a directory, not a file")
        if not path.parent.is_dir():
            raise pytest.UsageError(f"--record-durations {record}: the folder {path.parent} does not exist")
        config.pluginmanager.register(_DurationRecorder(path))


def _refuse_when_anything_is_deselected(config: pytest.Config) -> None:
    deselecting = {
        "--shard": config.getoption("shard"),
        "-k": config.getoption("keyword"),
        "-m": config.getoption("markexpr"),
        "--deselect": config.getoption("deselect"),
        "--lf": config.getoption("lf", default=False),
    }
    for flag, value in deselecting.items():
        if value:
            raise pytest.UsageError(
                f"--record-durations needs a run with nothing deselected, so it cannot be combined with {flag}"
            )


def pytest_report_header(config: pytest.Config) -> list[str]:
    lines: list[str] = []
    if (shard := config.stash[_SHARD_KEY]) is not None:
        lines.append(f"shard: {shard}")
    if (seed := config.getoption("shuffle_seed")) is not None:
        lines.append(f"shuffle seed: {seed}")
    return lines


def pytest_sessionstart(session: pytest.Session) -> None:
    session.config.stash[_START_KEY] = time.monotonic()


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if (shard := config.stash[_SHARD_KEY]) is not None:
        durations = config.stash[_DURATIONS_KEY]
        assignment = partition({item.nodeid: durations.weight(item.nodeid) for item in items}, shard.count)
        stale = len(durations.tests.keys() - assignment.keys())
        config.stash[_STALE_KEY] = stale
        if _is_worker(config):
            config.workeroutput["stale_duration_entries"] = stale  # type: ignore[attr-defined]
        deselected = [item for item in items if assignment[item.nodeid] != shard.index]
        config.hook.pytest_deselected(items=deselected)
        items[:] = [item for item in items if assignment[item.nodeid] == shard.index]
    if (seed := config.getoption("shuffle_seed")) is not None:
        by_id = {item.nodeid: item for item in items}
        items[:] = [by_id[node_id] for node_id in shuffled(by_id, seed)]


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any, error: object) -> None:
    """Take the stale-entry count from the first xdist worker that reports it; every worker counts the same."""
    stale = getattr(node, "workeroutput", {}).get("stale_duration_entries")
    if stale is not None:
        node.config.stash.setdefault(_STALE_KEY, stale)


def pytest_terminal_summary(terminalreporter: Any, config: pytest.Config) -> None:
    if (shard := config.stash[_SHARD_KEY]) is not None:
        terminalreporter.write_line(shard_line(shard, config.stash.get(_STALE_KEY, 0)))
    if (budget := config.getoption("time_budget")) is not None:
        _report_budget(terminalreporter, config, budget, shard)


def _report_budget(terminalreporter: Any, config: pytest.Config, budget: float, shard: Shard | None) -> None:
    seconds = time.monotonic() - config.stash[_START_KEY]
    workers = _workers(config)
    cpus = available_cpus()
    terminalreporter.write_line(
        summary_line(
            seconds=seconds,
            budget=budget,
            workers=workers,
            cpus=cpus,
            shard=shard,
            seed=config.getoption("shuffle_seed"),
        )
    )
    if seconds <= budget:
        return
    message = over_budget_message(seconds, budget)
    terminalreporter.write_line(f"WARNING: {message}", yellow=True)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        terminalreporter.write_line(f"::warning::{message}")
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        try:
            with Path(summary_path).open("a", encoding="utf-8") as handle:
                handle.write(f"{message} (workers {workers}, CPUs {cpus})\n")
        except OSError as error:
            terminalreporter.write_line(f"WARNING: could not append to GITHUB_STEP_SUMMARY: {error}", yellow=True)


class _DurationRecorder:
    """Add up the seconds each test spent in setup, call and teardown and write them after a green run."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._seconds: dict[str, float] = {}

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        self._seconds[report.nodeid] = self._seconds.get(report.nodeid, 0.0) + report.duration

    def pytest_terminal_summary(self, terminalreporter: Any, exitstatus: int) -> None:
        if exitstatus != 0:
            terminalreporter.write_line(f"durations not recorded: the run exited with status {exitstatus}")
            return
        document = durations_document(self._seconds)
        self._path.write_text(json.dumps(document, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        terminalreporter.write_line(
            f"durations recorded in {self._path}: {len(document['tests'])} of {len(self._seconds)} tests "
            f"at or above {FLOOR_SECONDS:g} s"
        )
