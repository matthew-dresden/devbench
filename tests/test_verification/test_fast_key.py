"""The key of a request for the fast tier, and the state that is computed once and handed on.

A request that ran a selector adds the digests of the selector and of what it printed to the key; every other request
has the document it had before, apart from the version. The state is computed by whoever needs it first and passed on,
so a fast request that runs pays for two states (before the run, and the drift check after it) and one that a record
answers pays for one.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from test_verification.conftest import FIRST_UNIT, SECOND_UNIT, make_request

from devbench import constants
from devbench.verification import key, service
from devbench.verification.key import KeyComponents, compute_key, describe_selection
from devbench.verification.service import ensure_record, keyed_state
from devbench.verification.state import CodeState, compute_code_state
from devbench.verification.store import RecordStore

STATE = CodeState(staged_tree="1" * 40, worktree_tree="2" * 40)
SELECTOR = "list-affected --changed"
LINES = ["tests/test_one.py", "tests/test_two.py::test_a b"]
FAST_COMMANDS = ("lint-tool", "check-tool tests/test_one.py 'tests/test_two.py::test_a b'")


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_sha(value: object) -> str:
    return sha(json.dumps(value, sort_keys=True, separators=(",", ":")))


def key_of(toplevel: Path, version: int = constants.VERIFICATION_KEY_VERSION, **changes: Any) -> key.VerificationKey:
    arguments: dict[str, Any] = {
        "repo": "org/repo",
        "tier": "fast",
        "state": STATE,
        "toplevel": toplevel,
        "commands": FAST_COMMANDS,
        "key_files": (),
        "exclude": (),
        **changes,
    }
    with mock.patch.object(key, "VERIFICATION_KEY_VERSION", version):
        return compute_key(**arguments)


def document_for(*, version: int, tier: str, commands: tuple[str, ...], **extra: str) -> dict[str, Any]:
    """The key document as it is specified, written out again here and not taken from the code."""
    return {
        "key_version": version,
        "repo": "org/repo",
        "tier": tier,
        "state_tree": STATE.worktree_tree,
        "commands": canonical_sha(list(commands)),
        "key_files": [],
        "exclude": canonical_sha([]),
        **extra,
    }


def test_the_key_version_is_two() -> None:
    assert constants.VERIFICATION_KEY_VERSION == 2


def test_a_request_without_a_selection_has_the_document_it_had_before_with_the_new_version(tmp_path: Path) -> None:
    for tier in ("full", "fast"):
        document = document_for(version=2, tier=tier, commands=FAST_COMMANDS)

        assert key_of(tmp_path, tier=tier).digest == canonical_sha(document)
        assert "select" not in document
    earlier = document_for(version=1, tier="full", commands=FAST_COMMANDS)
    assert key_of(tmp_path, version=1, tier="full").digest == canonical_sha(earlier)
    assert key_of(tmp_path, version=1).digest != key_of(tmp_path, version=2).digest


def test_a_request_that_ran_a_selector_adds_select_and_selected_and_nothing_else(tmp_path: Path) -> None:
    selection = describe_selection(SELECTOR, LINES)

    document = document_for(
        version=2,
        tier="fast",
        commands=FAST_COMMANDS,
        select=sha(SELECTOR),
        selected=canonical_sha(LINES),
    )

    assert key_of(tmp_path, selection=selection).digest == canonical_sha(document)
    assert key_of(tmp_path, selection=selection).digest != key_of(tmp_path).digest


def test_the_digests_of_a_selection_are_those_of_the_declared_text_and_of_the_lines_as_a_json_array() -> None:
    selection = describe_selection(SELECTOR, LINES)

    assert (selection.select_sha256, selection.selected_sha256) == (sha(SELECTOR), canonical_sha(LINES))


def test_the_components_hold_the_two_digests_when_there_is_a_selection_and_do_not_name_them_otherwise(
    tmp_path: Path,
) -> None:
    plain = key_of(tmp_path).components
    selected = key_of(tmp_path, selection=describe_selection(SELECTOR, LINES)).components

    assert (plain.select_sha256, plain.selected_sha256) == (None, None)
    assert "select_sha256" not in plain.to_document()
    assert "selected_sha256" not in plain.to_document()
    assert selected.to_document()["select_sha256"] == sha(SELECTOR)
    assert selected.to_document()["selected_sha256"] == canonical_sha(LINES)
    assert {name: value for name, value in selected.to_document().items() if not name.startswith("select")} == (
        plain.to_document()
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"commands": ("lint-tool",)},
        {"selection": describe_selection(SELECTOR + " --other", LINES)},
        {"selection": describe_selection(SELECTOR, LINES[:1])},
        {"selection": describe_selection(SELECTOR, list(reversed(LINES)))},
        {"selection": describe_selection(SELECTOR, [*LINES, "tests/test_three.py"])},
        {"tier": "full"},
    ],
    ids=["other-commands", "other-selector-text", "other-output", "other-order", "more-output", "other-tier"],
)
def test_a_different_selector_text_output_or_command_list_is_a_different_key(
    tmp_path: Path, changes: dict[str, Any]
) -> None:
    base = key_of(tmp_path, selection=describe_selection(SELECTOR, LINES))

    assert key_of(tmp_path, **{"selection": describe_selection(SELECTOR, LINES), **changes}).digest != base.digest


def test_the_same_selection_and_commands_make_the_same_key(tmp_path: Path) -> None:
    first = key_of(tmp_path, selection=describe_selection(SELECTOR, LINES))
    second = key_of(tmp_path, selection=describe_selection(SELECTOR, list(LINES)), commands=list(FAST_COMMANDS))

    assert first.digest == second.digest


def test_two_task_types_that_keep_different_commands_have_different_keys_on_the_same_tree(tmp_path: Path) -> None:
    docs_only = key_of(tmp_path, commands=("lint-tool",))
    everything = key_of(tmp_path, commands=("lint-tool", "check-tool {selected}"))

    assert docs_only.digest != everything.digest


def test_the_unit_that_asks_is_not_in_the_key(tmp_repo_dir: Path) -> None:
    first = keyed_state(make_request(tmp_repo_dir, ["true"], tier="fast", unit_id=FIRST_UNIT)).key.digest
    second = keyed_state(make_request(tmp_repo_dir, ["true"], tier="fast", unit_id=SECOND_UNIT)).key.digest

    assert first == second


def test_a_selection_is_part_of_the_key_a_request_computes(tmp_repo_dir: Path) -> None:
    plain = make_request(tmp_repo_dir, ["true"], tier="fast")
    selected = make_request(tmp_repo_dir, ["true"], tier="fast", selection=describe_selection(SELECTOR, LINES))

    assert keyed_state(plain).key.digest != keyed_state(selected).key.digest
    assert keyed_state(selected).key.components.select_sha256 == sha(SELECTOR)


def test_a_record_that_names_the_selection_in_its_components_is_stored_and_read_back(
    tmp_repo_dir: Path, record_store: RecordStore
) -> None:
    request = make_request(tmp_repo_dir, ["true"], tier="fast", selection=describe_selection(SELECTOR, LINES))

    outcome = ensure_record(request, record_store)

    assert outcome.stored is not None
    (read_back,) = record_store.read_all(outcome.key)
    components = read_back.record.key_components
    assert components["select_sha256"] == sha(SELECTOR)
    assert components["selected_sha256"] == canonical_sha(LINES)
    assert {field.name for field in dataclasses.fields(KeyComponents)} >= {"select_sha256", "selected_sha256"}


@pytest.fixture
def counted_states() -> Iterator[mock.MagicMock]:
    """Counts the calls that compute a code state, which run ``git add -A`` on a private copy of the index."""
    with mock.patch.object(service, "compute_code_state", wraps=service.compute_code_state) as counter:
        yield counter


def test_a_run_computes_the_state_twice_and_a_record_that_answers_computes_it_once(
    tmp_repo_dir: Path, record_store: RecordStore, counted_states: mock.MagicMock
) -> None:
    request = make_request(tmp_repo_dir, ["true"])

    ran = ensure_record(request, record_store)
    ran_calls = counted_states.call_count
    counted_states.reset_mock()
    served = ensure_record(request, record_store)

    assert (ran.cached, ran_calls) == (False, 2)
    assert (served.cached, counted_states.call_count) == (True, 1)


def test_a_state_that_is_passed_on_is_not_computed_again_before_the_run(
    tmp_repo_dir: Path, record_store: RecordStore, counted_states: mock.MagicMock
) -> None:
    request = make_request(tmp_repo_dir, ["true"])
    state = compute_code_state(tmp_repo_dir, [])

    ran = ensure_record(request, record_store, state=state)
    ran_calls = counted_states.call_count
    counted_states.reset_mock()
    served = ensure_record(request, record_store, state=state)

    assert (ran.cached, ran_calls) == (False, 1)
    assert (served.cached, counted_states.call_count) == (True, 0)
    assert ran.key == served.key == keyed_state(request).key.digest


def test_keyed_state_computes_no_state_when_it_is_given_one_and_keys_the_state_it_is_given(
    tmp_repo_dir: Path, counted_states: mock.MagicMock
) -> None:
    request = make_request(tmp_repo_dir, ["true"])
    computed = keyed_state(request)
    counted_states.reset_mock()

    again = keyed_state(request, computed.state)
    elsewhere = keyed_state(request, CodeState(staged_tree="3" * 40, worktree_tree="4" * 40))

    assert counted_states.call_count == 0
    assert again == computed
    assert elsewhere.state.worktree_tree == "4" * 40
    assert elsewhere.key.digest != computed.key.digest
    assert elsewhere.pathspecs == computed.pathspecs
