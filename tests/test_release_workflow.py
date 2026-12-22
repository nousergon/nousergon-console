"""Every job that can publish a release holds release.yml's one per-SHA concurrency group.

Two runs that publish the same SHA at once can lock an immutable release with mixed assets (one
run publishes while the other is between its uploads), and that version can then never be
released. GitHub's `concurrency:` is the only control against it, so a publishing job outside
the group, a different group expression or `cancel-in-progress: true` must fail here.
"""

import re
from pathlib import Path
from typing import cast

import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
RELEASE_GROUP = "release-${{ github.event.workflow_run.head_sha }}"
#: The channel's publish subcommand, or a gh call that writes a release or its assets.
PUBLISHES = re.compile(
    r"""(?:nousergon-release-channel|release_channel|\$\{?channel\}?"?)\s+publish\b"""
    r"""|\bgh\s+release\s+(?:create|upload|edit|delete)\b"""
    r"""|--method\s+(?:POST|PATCH|PUT|DELETE)\b[^\n]*/releases"""
)


def mapping(value: object) -> dict[str, object]:
    assert isinstance(value, dict), f"expected a mapping, got {type(value).__name__}"
    return {str(key): item for key, item in cast("dict[object, object]", value).items()}


def step_texts(job: dict[str, object]) -> list[str]:
    steps = job.get("steps", [])
    assert isinstance(steps, list)
    texts: list[str] = []
    for step in cast("list[object]", steps):
        fields = mapping(step)
        texts.append(str(fields.get("run", "")))
        texts.append(str(fields.get("uses", "")))
    return texts


def publishing_jobs() -> list[tuple[str, str, dict[str, object], dict[str, object]]]:
    """(file, job id, job, workflow) for every job whose steps can publish."""
    found: list[tuple[str, str, dict[str, object], dict[str, object]]] = []
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        workflow = mapping(yaml.safe_load(path.read_text(encoding="utf-8")))
        for name, body in mapping(workflow.get("jobs", {})).items():
            job = mapping(body)
            uses = str(job.get("uses", ""))
            assert not uses.startswith("./"), f"{path.name}:{name} calls a local reusable workflow; scan it"
            if any(PUBLISHES.search(text) for text in step_texts(job)):
                found.append((path.name, name, job, workflow))
    return found


def test_a_job_that_can_publish_outside_the_per_sha_group_cannot_overlap_a_publish_of_that_sha() -> None:
    jobs = publishing_jobs()
    assert [(file, name) for file, name, _, _ in jobs] == [("release.yml", "publish")]
    for file, name, job, workflow in jobs:
        block = job.get("concurrency", workflow.get("concurrency"))
        assert block is not None, f"{file}:{name} publishes outside any concurrency group"
        concurrency = mapping(block)
        assert concurrency.get("group") == RELEASE_GROUP, f"{file}:{name} uses another group"
        assert concurrency.get("cancel-in-progress") is False, f"{file}:{name} may cancel a publish mid-upload"
