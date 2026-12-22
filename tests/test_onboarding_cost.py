"""§9.8 onboarding cost (console-policy.md §2.6, §9.8). Target 0.

For every component that entered the registry in the trailing 90 days, the
number of edits to `console/` and to the console's configuration required to
make it appear. Mirrors nous-ergon-ops/scripts/authority_surface.py's
discover-then-compare SHAPE (not its harness, which clones the whole fleet
and is time-dependent — see the issue's own gotcha).

Without a real fleet registry (alpha-engine-config-I6115, tracked
separately) this is exercised against a throwaway git repo built entirely in
the test, so it is deterministic and never depends on nousergon-console's own
history.
"""
from __future__ import annotations

import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from console.adapters import yaml_directory
from console.index.onboarding import RegistryRead, compute_onboarding_cost

NOW = datetime(2026, 8, 10, 12, 0, 0, tzinfo=timezone.utc)


def _git(repo: Path, *args: str, env: dict | None = None) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True,
                   env=env)


def _commit(repo: Path, message: str, when: datetime) -> None:
    stamp = when.isoformat()
    env = {
        "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp,
        "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.com",
        "PATH": __import__("os").environ.get("PATH", ""),
    }
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message, env=env)


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "test")
    (root / "console").mkdir()
    (root / "console" / "__init__.py").write_text("# seed\n")
    (root / "config.example.yaml").write_text("console: {}\n")
    reg = root / "example" / "registry.d"
    reg.mkdir(parents=True)
    _commit(root, "seed", NOW - timedelta(days=400))
    return root


def _read(*folders: Path, name: str = "fleet") -> list[RegistryRead]:
    """The registry read `build_index` hands §9.8: the adapter's own result."""
    paths = [str(f) for f in folders]
    return [RegistryRead(name, tuple(paths), yaml_directory.fetch({"path": paths}))]


def _reg(repo: Path) -> Path:
    return repo / "example" / "registry.d"


def _write_component(repo: Path, cid: str, when: datetime) -> None:
    reg = repo / "example" / "registry.d"
    with open(reg / f"{cid}.yaml", "w") as fh:
        yaml.safe_dump({"component_id": cid, "lifecycle": "in-service"}, fh)
    _commit(repo, f"add registry row for {cid}", when)


def test_a_component_added_long_ago_is_outside_the_trailing_window(repo):
    _write_component(repo, "comp-old", NOW - timedelta(days=200))
    result = compute_onboarding_cost(str(repo), _read(_reg(repo)), now=NOW)
    assert result["computable"] is True
    assert result["of"] == 0
    assert result["count"] == 0


def test_a_component_added_this_week_with_no_console_edits_costs_zero(repo):
    _write_component(repo, "comp-new", NOW - timedelta(days=3))
    result = compute_onboarding_cost(str(repo), _read(_reg(repo)), now=NOW)
    assert result["computable"] is True
    assert result["of"] == 1
    assert result["count"] == 0
    assert result["components"][0]["component_id"] == "comp-new"


def test_a_console_edit_bundled_into_the_onboarding_commit_is_counted(repo):
    """A same-commit console edit is the one signal that is unambiguously
    caused by onboarding — bundle a `console/` change into the SAME commit
    that adds the registry row, as a squash-merged onboarding PR would."""
    reg = repo / "example" / "registry.d"
    with open(reg / "comp-costly.yaml", "w") as fh:
        yaml.safe_dump({"component_id": "comp-costly", "lifecycle": "in-service"}, fh)
    (repo / "console" / "extra.py").write_text("# a change forced by onboarding\n")
    _commit(repo, "onboard comp-costly, and had to touch console/",
           NOW - timedelta(days=2))
    result = compute_onboarding_cost(str(repo), _read(_reg(repo)), now=NOW)
    assert result["count"] == 1
    row = result["components"][0]
    assert row["component_id"] == "comp-costly" and row["edits"] == 1


def test_console_development_AFTER_onboarding_is_never_attributed_to_it(repo):
    """The defect the same-commit design replaces: an open-ended "anything
    touching console/ since the addition date" window measured two orders of
    magnitude of unrelated LATER feature work as this component's cost, on
    nousergon-console's own history. A clean onboarding commit followed by
    ordinary, unrelated console development must cost 0."""
    _write_component(repo, "comp-clean", NOW - timedelta(days=3))
    (repo / "console" / "later_feature.py").write_text("# unrelated later work\n")
    _commit(repo, "console: an unrelated feature merged after comp-clean onboarded",
           NOW - timedelta(days=1))
    result = compute_onboarding_cost(str(repo), _read(_reg(repo)), now=NOW)
    assert result["count"] == 0
    assert result["components"][0]["edits"] == 0


def test_a_console_edit_unrelated_to_onboarding_before_the_addition_does_not_count(repo):
    (repo / "console" / "unrelated.py").write_text("# unrelated earlier work\n")
    _commit(repo, "console: unrelated change", NOW - timedelta(days=10))
    _write_component(repo, "comp-clean", NOW - timedelta(days=3))
    result = compute_onboarding_cost(str(repo), _read(_reg(repo)), now=NOW)
    assert result["count"] == 0


def test_uncomputable_on_a_shallow_clone(repo, tmp_path):
    """`actions/checkout`'s default `fetch-depth: 1` truncates history at the
    fetch boundary — trusting `git log --follow` past it would misattribute
    an addition to whatever commit happens to be the shallow tip. Degrading
    honestly here is what makes `.github/workflows/test.yml` needing
    `fetch-depth: 0` a real requirement."""
    _write_component(repo, "comp-new", NOW - timedelta(days=3))
    shallow = tmp_path / "shallow-clone"
    _git(tmp_path, "clone", "--depth", "1", f"file://{repo}", str(shallow))
    result = compute_onboarding_cost(str(shallow), _read(_reg(shallow)), now=NOW)
    assert result["computable"] is False
    assert result["count"] is None


def test_uncomputable_when_the_path_has_no_git_history(tmp_path):
    root = tmp_path / "not-a-repo"
    (root / "example" / "registry.d").mkdir(parents=True)
    (_reg(root) / "comp-x.yaml").write_text("component_id: comp-x\n")
    result = compute_onboarding_cost(str(root), _read(_reg(root)), now=NOW)
    assert result["computable"] is False
    assert result["count"] is None
    assert result["reason"]


def test_uncomputable_with_no_registry_paths_configured(repo):
    """This test's NAME was right and its assertions were not: it enshrined
    `computable: True` over an empty population, which is §5.3's forbidden
    aggregate and renders identically to §9.8's target of 0 being met."""
    result = compute_onboarding_cost(str(repo), [], now=NOW)
    assert result["computable"] is False
    assert result["count"] is None
    assert result["of"] == 0
    assert result["reason"]


def test_uncomputable_when_the_registry_rows_are_not_git_tracked(repo):
    """The fleet's own deployment: the console runs from a checkout of this
    repository whose `registry.d/` is delivered out of band from S3 and is
    untracked (`git status --porcelain` on `i-09b539c844515d549` →
    `?? registry.d/`). Every row therefore produces no `git log` line, and
    §9.8 published `{computable: true, count: 0, of: 0}` on 2026-09-04 while
    291 rows sat in that directory — a measurement of nothing, rendered as
    the target being met."""
    reg = repo / "example" / "registry.d"
    for cid in ("untracked-a", "untracked-b"):
        with open(reg / f"{cid}.yaml", "w") as fh:
            yaml.safe_dump({"component_id": cid, "lifecycle": "in-service"}, fh)
    # deliberately NOT committed
    result = compute_onboarding_cost(str(repo), _read(_reg(repo)), now=NOW)
    assert result["computable"] is False
    assert result["count"] is None
    assert result["of"] == 0
    assert "2 of 2 registry row(s)" in result["reason"]
    assert "have no git history" in result["reason"]


def test_onboarding_with_one_missing_folder_is_unknown_not_a_figure_over_the_rest(repo):
    """The registry read refuses a list with a missing folder. §9.8 must not
    publish 0-of-1 over the folder that survived, as though it were all."""
    _write_component(repo, "comp-new", NOW - timedelta(days=3))
    reads = _read(_reg(repo), repo / "example" / "gone.d")
    result = compute_onboarding_cost(str(repo), reads, now=NOW)
    assert result["computable"] is False
    assert result["count"] is None
    assert "fleet failed this pass" in result["reason"]


def test_rows_in_swapped_files_are_attributed_by_the_file_they_came_from(repo):
    """`alpha.yaml` declares beta and was added long ago; `beta.yaml` declares
    alpha and was added this week. A path rebuilt from the id would date each
    row by the other's file; the read's own path dates alpha as the new one."""
    reg = _reg(repo)
    with open(reg / "alpha.yaml", "w") as fh:
        yaml.safe_dump({"component_id": "beta"}, fh)
    _commit(repo, "add the file alpha.yaml, declaring beta", NOW - timedelta(days=100))
    with open(reg / "beta.yaml", "w") as fh:
        yaml.safe_dump({"component_id": "alpha"}, fh)
    _commit(repo, "add the file beta.yaml, declaring alpha", NOW - timedelta(days=2))
    result = compute_onboarding_cost(str(repo), _read(reg), now=NOW)
    assert result["computable"] is True
    assert [c["component_id"] for c in result["components"]] == ["alpha"]


def test_one_row_without_git_history_makes_the_number_unknown_not_a_partial_figure(repo):
    """The box reads a published copy with no git history. One such row among
    tracked ones must give unknown, never a date or a count over the rest."""
    _write_component(repo, "comp-tracked", NOW - timedelta(days=3))
    with open(_reg(repo) / "comp-untracked.yaml", "w") as fh:
        yaml.safe_dump({"component_id": "comp-untracked"}, fh)
    result = compute_onboarding_cost(str(repo), _read(_reg(repo)), now=NOW)
    assert result["computable"] is False
    assert result["count"] is None
    assert "1 of 2 registry row(s)" in result["reason"]


def test_a_registry_outside_the_git_repository_is_unknown(repo, tmp_path):
    """The box's shape: the console's checkout is a repository, the registry
    folder it reads is a copy outside its history."""
    published = tmp_path / "published"
    published.mkdir()
    (published / "comp-x.yaml").write_text("component_id: comp-x\n")
    result = compute_onboarding_cost(str(repo), _read(published), now=NOW)
    assert result["computable"] is False
    assert "have no git history" in result["reason"]


def test_a_row_enrolled_through_a_tracked_symlink_is_dated_by_the_symlink(repo):
    """An old standalone file, enrolled two days ago through a tracked
    symlink in the registry folder. Following the link would date the row by
    the target's 100-day-old history and miss the recent addition."""
    (repo / "standalone").mkdir()
    with open(repo / "standalone" / "alpha.yaml", "w") as fh:
        yaml.safe_dump({"component_id": "alpha"}, fh)
    _commit(repo, "a standalone file, not yet enrolled", NOW - timedelta(days=100))
    (_reg(repo) / "alpha.yaml").symlink_to("../../standalone/alpha.yaml")
    _commit(repo, "enrol alpha through a symlink", NOW - timedelta(days=2))
    result = compute_onboarding_cost(str(repo), _read(_reg(repo)), now=NOW)
    assert result["computable"] is True
    assert [c["component_id"] for c in result["components"]] == ["alpha"]


def test_a_symlinked_registry_folder_is_unknown_never_the_targets_date(repo):
    """The folder itself is a link: its rows are not git entries of their
    own, so the only honest answer is unknown, never the target's old date."""
    (repo / "real.d").mkdir()
    with open(repo / "real.d" / "comp-x.yaml", "w") as fh:
        yaml.safe_dump({"component_id": "comp-x"}, fh)
    _commit(repo, "rows in a real folder", NOW - timedelta(days=100))
    (repo / "linked.d").symlink_to("real.d")
    _commit(repo, "a symlinked registry folder", NOW - timedelta(days=2))
    result = compute_onboarding_cost(str(repo), _read(repo / "linked.d"), now=NOW)
    assert result["computable"] is False
    assert result["count"] is None


_ROW = """component_id: {cid}
owning_repo: example-repo
substrate: lambda
origin: aws:lambda:{cid}
owner: example-owner
lifecycle: in-service
authority_tier: unknown
authority_tier_reason: an example row
log_location: unknown
log_location_reason: an example row writes no logs
alert_channel: unknown
alert_channel_reason: an example row raises no alerts
"""


def test_a_new_row_similar_to_an_old_one_is_dated_by_its_own_add_not_a_copy(repo):
    """Copy detection would pair `comp-new.yaml` with the older, mostly
    identical `comp-keep.yaml` and date the new row 100 days back."""
    (_reg(repo) / "comp-keep.yaml").write_text(_ROW.format(cid="comp-keep"))
    _commit(repo, "an existing row", NOW - timedelta(days=100))
    (_reg(repo) / "comp-new.yaml").write_text(_ROW.format(cid="comp-new"))
    _commit(repo, "a new row, mostly a copy of the old one", NOW - timedelta(days=2))
    result = compute_onboarding_cost(str(repo), _read(_reg(repo)), now=NOW)
    assert result["computable"] is True
    assert [c["component_id"] for c in result["components"]] == ["comp-new"]


def test_a_file_name_with_glob_characters_is_dated_as_that_file_not_a_pattern(repo):
    """`comp[x].yaml` as a pattern matches `compx.yaml`; the older bracketed
    row must not take the newer row's add date."""
    with open(_reg(repo) / "comp[x].yaml", "w") as fh:
        yaml.safe_dump({"component_id": "comp-glob"}, fh)
    _commit(repo, "a row whose file name has glob characters", NOW - timedelta(days=100))
    with open(_reg(repo) / "compx.yaml", "w") as fh:
        yaml.safe_dump({"component_id": "comp-plain"}, fh)
    _commit(repo, "a row the pattern would match", NOW - timedelta(days=2))
    result = compute_onboarding_cost(str(repo), _read(_reg(repo)), now=NOW)
    assert result["computable"] is True
    assert [c["component_id"] for c in result["components"]] == ["comp-plain"]


def test_a_loader_path_with_a_dot_dot_segment_is_unknown(repo):
    """`abspath` collapses `<symlink>/..` lexically, before the link would be
    followed, so the entry asked about could be another file."""
    _write_component(repo, "comp-new", NOW - timedelta(days=3))
    result = compute_onboarding_cost(
        str(repo), _read(_reg(repo) / ".." / "registry.d"), now=NOW,
    )
    assert result["computable"] is False
    assert result["count"] is None
