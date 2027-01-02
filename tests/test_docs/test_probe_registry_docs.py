"""The docs say where the probe image comes from and what Docker Hub's anonymous pull limit means for a user.

The startup probe pulls its image from Docker Hub without a registry login. The ``image`` row of the probe table, the
paragraph after it and the sentence in the testing guide say so once each, with the remedy that can work: wait for the
limit to reset. Loading the image into the daemon is not one, because the probe pulls by digest.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
ZERO_TO_READY = "docs/zero-to-ready.md"
TESTING = "docs/testing.md"
PROBE_HEADING = "### What the probe checks"
PROOF_HEADING = "## The Docker proof"
IMAGE_PARAGRAPH_START = "The `image` check pulls the probe image"
NEXT_PARAGRAPH_START = "A check that runs a container can also fail"
PULL_LIMITS_LINK = "https://docs.docker.com/docker-hub/usage/pulls/"
PROBE_CHECKS_LINK = "zero-to-ready.md#what-the-probe-checks"
PINNED_PHRASE = "network access to one image, the probe image"
RETIRED_REMEDY = "load the image into the daemon"
RETIRED_HOST_CLAIM = "no Docker Hub pull limit"


def _read(relative: str) -> str:
    return (REPO_ROOT / relative).read_text(encoding="utf-8")


def _flat(text: str) -> str:
    """The text with every run of whitespace collapsed to one space, so that a sentence that wraps reads as one line."""
    return " ".join(text.split())


def _section(text: str, heading: str) -> str:
    """The text under *heading* (a full heading line) up to the next heading of the same or a higher level."""
    level = len(heading) - len(heading.lstrip("#"))
    start = text.index(heading + "\n") + len(heading)
    following = re.compile(rf"^#{{1,{level}}} ", re.MULTILINE).search(text, start)
    return text[start : following.start() if following else len(text)]


def _the_image_row() -> str:
    (row,) = [line for line in _read(ZERO_TO_READY).splitlines() if line.startswith("| `image` |")]
    return row


def _the_image_paragraph() -> str:
    section = _section(_read(ZERO_TO_READY), PROBE_HEADING)
    blocks = [block for block in section.split("\n\n") if block.startswith(IMAGE_PARAGRAPH_START)]
    assert len(blocks) == 1, (
        f"{ZERO_TO_READY} needs one paragraph that starts with {IMAGE_PARAGRAPH_START!r}, found {len(blocks)}"
    )
    return _flat(blocks[0])


@pytest.mark.unit
class TestTheDocsSayWhereTheProbeImageComesFrom:
    def test_the_image_row_names_docker_hub_and_offers_no_loading_of_the_image(self) -> None:
        row = _the_image_row()
        cells = [cell.strip() for cell in row.strip("|").split("|")]

        assert len(cells) == 3
        assert "Docker Hub" in cells[1]
        assert RETIRED_REMEDY not in row.lower()
        assert "image registry" not in row

    @pytest.mark.parametrize(
        "needle",
        [
            "Docker Hub",
            "without a registry login",
            "100 such pulls per six hours",
            "for each IPv4 address",
            "`toomanyrequests`",
            "does not help",
        ],
    )
    def test_the_paragraph_after_the_table_states_the_fact(self, needle: str) -> None:
        assert needle in _the_image_paragraph()

    def test_the_paragraph_links_the_pull_limits_of_docker_hub(self) -> None:
        assert f"[Docker's pull limits]({PULL_LIMITS_LINK})" in _the_image_paragraph()

    def test_the_paragraph_stands_between_the_table_and_the_note_on_a_container_that_cannot_run(self) -> None:
        section = _section(_read(ZERO_TO_READY), PROBE_HEADING)

        for start in (IMAGE_PARAGRAPH_START, NEXT_PARAGRAPH_START):
            assert start in section, f"{start!r} is missing under {PROBE_HEADING!r} in {ZERO_TO_READY}"
        last_row = max(section.index(line) for line in section.splitlines() if line.startswith("| `"))
        assert last_row < section.index(IMAGE_PARAGRAPH_START) < section.index(NEXT_PARAGRAPH_START)

    @pytest.mark.parametrize("needle", [PINNED_PHRASE, "Docker Hub", PROBE_CHECKS_LINK])
    def test_the_testing_guide_says_where_the_proof_pulls_from_inside_the_docker_proof(self, needle: str) -> None:
        assert needle in _flat(_section(_read(TESTING), PROOF_HEADING))

    @pytest.mark.parametrize(
        "needle",
        ["Docker Hub's pull limit is not applied to its hosted runners", "a self-hosted runner is subject to it"],
    )
    def test_the_testing_guide_says_which_runners_the_pull_limit_reaches(self, needle: str) -> None:
        assert needle in _flat(_section(_read(TESTING), PROOF_HEADING))

    def test_no_page_or_source_says_that_the_probe_image_has_no_docker_hub_pull_limit(self) -> None:
        files = [REPO_ROOT / "README.md", *(REPO_ROOT / "docs").rglob("*.md"), *(REPO_ROOT / "src").rglob("*.py")]

        holding = [
            str(path.relative_to(REPO_ROOT)) for path in files if RETIRED_HOST_CLAIM in _flat(path.read_text("utf-8"))
        ]
        assert holding == []
