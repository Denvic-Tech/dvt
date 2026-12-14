import pytest

from src.modules.agent_skills.domain.entities import Skill, SkillSource
from src.modules.agent_skills.domain.policies import (
    is_dvt_version_compatible,
    select_active_skills,
)


def _skill(
    version: str,
    source: SkillSource = SkillSource.IMPORTED,
    dvt_version: str | None = ">=1.24,<1.25",
    skill_id: str = "alpha",
) -> Skill:
    return Skill(
        id=skill_id,
        description="Does things.",
        version=version,
        source=source,
        documents=(),
        dvt_version=dvt_version,
    )


@pytest.mark.parametrize(
    ("dvt_version", "running", "expected"),
    [
        (">=1.24,<1.25", "1.24.0", True),
        (">=1.24,<1.25", "1.24.7", True),
        (">=1.24,<1.25", "1.25.0", False),
        (">=1.25,<1.26", "1.25.0rc1", True),
        (">=1.25,<1.26", "1.25.0.dev3", True),
        (">=1.25,<1.26", "1.24.9", False),
        ("not a range", "1.24.0", False),
        ("", "1.24.0", False),
        (None, "1.24.0", False),
        (">=1.24", "not a version", False),
    ],
)
def test_dvt_version_compatibility(dvt_version, running, expected) -> None:
    assert is_dvt_version_compatible(dvt_version, running) is expected


def test_highest_compatible_version_wins() -> None:
    bundled = _skill("1.0.0", SkillSource.BUNDLED, dvt_version=None)
    imported = _skill("1.2.0")

    assert select_active_skills([bundled, imported], "1.24.0")["alpha"] is imported


def test_versions_compare_as_versions_not_strings() -> None:
    bundled = _skill("1.10.0", SkillSource.BUNDLED, dvt_version=None)
    imported = _skill("1.9.0")

    assert select_active_skills([imported, bundled], "1.24.0")["alpha"] is bundled


def test_equal_versions_go_to_the_bundled_copy() -> None:
    bundled = _skill("1.2.0", SkillSource.BUNDLED, dvt_version=None)
    imported = _skill("1.2")

    assert select_active_skills([imported, bundled], "1.24.0")["alpha"] is bundled


def test_after_an_upgrade_an_imported_bundle_for_the_old_version_drops_out() -> None:
    bundled = _skill("1.0.0", SkillSource.BUNDLED, dvt_version=None)
    imported = _skill("9.0.0", dvt_version=">=1.24,<1.25")

    assert select_active_skills([bundled, imported], "1.25.0")["alpha"] is bundled


def test_bundled_copy_is_always_compatible() -> None:
    bundled = _skill("1.0.0", SkillSource.BUNDLED, dvt_version=">=9.0")

    assert select_active_skills([bundled], "1.24.0")["alpha"] is bundled


def test_imported_skill_with_unparsable_range_is_not_served() -> None:
    imported = _skill("2.0.0", dvt_version="soon")

    assert select_active_skills([imported], "1.24.0") == {}


def test_each_skill_id_is_selected_separately() -> None:
    alpha = _skill("1.0.0", SkillSource.BUNDLED, dvt_version=None)
    beta = _skill("1.0.0", skill_id="beta")

    assert select_active_skills([alpha, beta], "1.24.0") == {"alpha": alpha, "beta": beta}


def test_equal_versions_follow_the_source_order_bundled_imported_fetched() -> None:
    bundled = _skill("1.2.0", SkillSource.BUNDLED, dvt_version=None)
    imported = _skill("1.2.0", SkillSource.IMPORTED)
    fetched = _skill("1.2.0", SkillSource.FETCHED)

    assert select_active_skills([fetched, imported, bundled], "1.24.0")["alpha"] is bundled
    assert select_active_skills([fetched, imported], "1.24.0")["alpha"] is imported
    assert select_active_skills([imported, fetched], "1.24.0")["alpha"] is imported


def test_a_higher_fetched_version_wins_over_the_other_sources() -> None:
    bundled = _skill("1.0.0", SkillSource.BUNDLED, dvt_version=None)
    imported = _skill("1.1.0", SkillSource.IMPORTED)
    fetched = _skill("1.2.0", SkillSource.FETCHED)

    assert select_active_skills([bundled, imported, fetched], "1.24.0")["alpha"] is fetched
