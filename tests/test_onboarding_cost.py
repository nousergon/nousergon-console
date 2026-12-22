"""§9.8 onboarding cost (console-policy.md §2.6, §9.8). Target 0.

No registry row declares when its component was onboarded, so §9.8 is
unknown with one fixed reason. It is never a date inferred from git history.
"""
from __future__ import annotations

from pathlib import Path

from console.adapters import yaml_directory
from console.index.onboarding import UNDECLARED_REASON, RegistryRead, compute_onboarding_cost


def _read(*folders: Path, name: str = "fleet") -> list[RegistryRead]:
    """The registry read `build_index` hands §9.8: the adapter's own result."""
    paths = [str(f) for f in folders]
    return [RegistryRead(name, tuple(paths), yaml_directory.fetch({"path": paths}))]


def test_onboarding_is_unknown_until_rows_declare_an_onboarding_date(tmp_path):
    (tmp_path / "comp-new.yaml").write_text("component_id: comp-new\n")
    result = compute_onboarding_cost(_read(tmp_path))
    assert result == {"count": None, "of": 0, "computable": False, "reason": UNDECLARED_REASON}


def test_onboarding_with_one_missing_folder_is_unknown_not_a_figure_over_the_rest(tmp_path):
    (tmp_path / "comp-new.yaml").write_text("component_id: comp-new\n")
    result = compute_onboarding_cost(_read(tmp_path, tmp_path / "gone.d"))
    assert result["computable"] is False
    assert result["count"] is None
    assert "fleet failed this pass" in str(result["reason"])


def test_onboarding_with_no_registry_configured_is_unknown():
    assert compute_onboarding_cost([])["computable"] is False
