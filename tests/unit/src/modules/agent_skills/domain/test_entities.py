import pytest

from src.modules.agent_skills.domain.entities import Skill, SkillDocument, SkillSource


def _skill(*paths: str) -> Skill:
    return Skill(
        id="alpha",
        description="Does things.",
        version="1.0.0",
        source=SkillSource.BUNDLED,
        documents=tuple(SkillDocument(path=path, content=path) for path in paths),
    )


@pytest.mark.parametrize(
    ("requested", "resolved"),
    [
        ("SKILL.md", "SKILL.md"),
        ("references/build-graph.md", "references/build-graph.md"),
        ("build-graph.md", "references/build-graph.md"),
    ],
)
def test_document_resolves_by_exact_path_or_unique_bare_name(requested, resolved) -> None:
    skill = _skill("SKILL.md", "references/build-graph.md")

    assert skill.resolve_document(requested).path == resolved


def test_exact_path_wins_over_a_bare_name_match() -> None:
    skill = _skill("SKILL.md", "notes.md", "references/notes.md")

    assert skill.resolve_document("notes.md").path == "notes.md"


@pytest.mark.parametrize(
    "requested",
    [
        "notes.md",  # ambiguous: two documents share the base name
        "missing.md",
        "other/notes.md",
        "../SKILL.md",
        "/SKILL.md",
    ],
)
def test_ambiguous_or_unknown_document_does_not_resolve(requested) -> None:
    skill = _skill("SKILL.md", "references/notes.md", "examples/notes.md")

    assert skill.resolve_document(requested) is None
