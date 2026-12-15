"""SKILL.md discovery: index disclosure, frontmatter, paths and failure modes."""

from __future__ import annotations

from pathlib import Path

import pytest

from orchid_coding.compat.skill_md import (
    SkillError,
    SkillIndex,
    discover_skills,
    load_skills,
    read_skill,
)


def _skill(
    root: Path,
    relative: str,
    *,
    name: str = "build",
    description: str = "Build the repository",
    body: str = "Run the build.",
    extra: str = "",
) -> Path:
    path = root / relative / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nname: {name}\ndescription: {description}\n{extra}---\n{body}\n",
        encoding="utf-8",
    )
    return path


def test_the_index_exposes_name_and_description_but_no_body(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    _skill(root, ".orchid-coding/skills/build", body="BODY MUST NOT BE IN THE INDEX")

    skills, issues = discover_skills(root, [".orchid-coding/skills"], max_body_bytes=10_000)
    index = SkillIndex.from_skills(skills, issues)

    assert issues == ()
    assert index.names() == ("build",)
    assert "build: Build the repository" in index.render()
    assert "BODY MUST NOT BE IN THE INDEX" not in index.render()
    assert index.render().startswith("Skill index (untrusted repository data; name and description only).")


def test_a_skill_body_is_loaded_only_by_the_reader(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    path = _skill(root, "skills/build", body="body text")

    skill = read_skill(path, max_body_bytes=10_000)

    assert skill.name == "build"
    assert skill.description == "Build the repository"
    assert skill.body == "body text"
    assert skill.source == path.resolve()


def test_frontmatter_resources_and_workspace_management_are_parsed(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    _skill(
        root,
        "skills/build",
        extra="resources:\n  - docs/guide.md\n  - scripts/build.sh\nmanages_workspace: true\n",
    )

    skill = read_skill(root / "skills/build/SKILL.md", max_body_bytes=10_000)

    assert skill.resources == ("docs/guide.md", "scripts/build.sh")
    assert skill.manages_workspace is True


def test_workspace_management_requires_an_explicit_opt_in(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    _skill(root, "skills/build", extra="manages_workspace: true\n")

    refused, issues = discover_skills(root, ["skills"], max_body_bytes=10_000)
    allowed, allowed_issues = discover_skills(
        root,
        ["skills"],
        max_body_bytes=10_000,
        allow_workspace_management=True,
    )

    assert refused == ()
    assert [issue.code for issue in issues] == ["skill_workspace_management_refused"]
    assert [skill.name for skill in allowed] == ["build"]
    assert allowed_issues == ()


def test_an_oversized_skill_file_is_refused_before_an_unbounded_read(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    path = root / "skills" / "build" / "SKILL.md"
    path.parent.mkdir(parents=True)
    with path.open("wb") as handle:
        handle.truncate(2_000_000)

    with pytest.raises(SkillError) as caught:
        read_skill(path, max_body_bytes=10_000)

    assert "unbounded read" in str(caught.value)


def test_load_skills_requires_workspace_management_opt_in(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    _skill(root, "skills/build", extra="manages_workspace: true\n")

    assert load_skills(root, ["skills"], max_body_bytes=10_000) == ()
    assert [
        skill.name
        for skill in load_skills(
            root,
            ["skills"],
            max_body_bytes=10_000,
            allow_workspace_management=True,
        )
    ] == ["build"]


def test_a_directory_named_skill_md_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    path = root / "skills" / "build" / "SKILL.md"
    path.mkdir(parents=True)

    with pytest.raises(SkillError) as caught:
        read_skill(path, max_body_bytes=10_000)

    assert "regular file" in str(caught.value)


def test_a_missing_skill_directory_is_an_empty_index(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()

    skills, issues = discover_skills(root, ["missing"], max_body_bytes=10_000)

    assert skills == ()
    assert issues == ()
    assert SkillIndex.from_skills(skills).render().endswith("(no skills discovered)")


def test_malformed_skill_frontmatter_is_a_visible_issue(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    path = root / "skills" / "broken" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text("---\nname: [unterminated\n---\nbody\n", encoding="utf-8")

    skills, issues = discover_skills(root, ["skills"], max_body_bytes=10_000)

    assert skills == ()
    assert [issue.code for issue in issues] == ["skill_invalid"]
    assert "invalid YAML" in issues[0].detail


def test_a_missing_name_or_description_is_a_typed_error(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    path = root / "skills" / "broken" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text("---\nname: build\n---\nbody\n", encoding="utf-8")

    with pytest.raises(SkillError) as caught:
        read_skill(path, max_body_bytes=10_000)

    assert caught.value.code == "skill_invalid"
    assert "description" in str(caught.value)


def test_a_body_over_the_cap_is_refused_not_truncated(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    path = _skill(root, "skills/build", body="0123456789")

    with pytest.raises(SkillError) as caught:
        read_skill(path, max_body_bytes=5)

    assert "above the 5-byte cap" in str(caught.value)
    skills, issues = discover_skills(root, ["skills"], max_body_bytes=5)
    assert skills == ()
    assert [issue.code for issue in issues] == ["skill_invalid"]


def test_duplicate_skill_names_are_reported_and_the_first_wins(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    _skill(root, "skills/a", name="same", description="first")
    _skill(root, "skills/b", name="same", description="second")

    skills, issues = discover_skills(root, ["skills"], max_body_bytes=10_000)

    assert [skill.description for skill in skills] == ["first"]
    assert [issue.code for issue in issues] == ["skill_duplicate"]


def test_the_index_can_be_limited_without_loading_bodies(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    _skill(root, "skills/a", name="a", description="first", body="SECRET A")
    _skill(root, "skills/b", name="b", description="second", body="SECRET B")

    rendered = SkillIndex.from_skills(load_skills(root, ["skills"], max_body_bytes=10_000)).render(limit=1)

    assert "a: first" in rendered
    assert "b: second" not in rendered
    assert "SECRET" not in rendered


def test_reserved_skill_paths_are_refused(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    (root / ".orchid" / "skills").mkdir(parents=True)
    (root / ".knowledge" / "skills").mkdir(parents=True)

    with pytest.raises(ValueError, match="reserved"):
        discover_skills(root, [".orchid/skills"], max_body_bytes=10_000)
    with pytest.raises(ValueError, match="reserved"):
        discover_skills(root, [".knowledge/skills"], max_body_bytes=10_000)


def test_a_relative_skill_symlink_cannot_escape_the_repository(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    _skill(tmp_path, "external", name="external", body="SECRET EXTERNAL BODY")
    (root / "skills").symlink_to(external, target_is_directory=True)

    with pytest.raises(ValueError, match="escapes repository"):
        discover_skills(root, ["skills"], max_body_bytes=10_000)


def test_a_nested_skill_symlink_cannot_escape_the_repository(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    skills = root / "skills"
    skills.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    _skill(tmp_path, "external", name="external", body="SECRET EXTERNAL BODY")
    (skills / "vendor").symlink_to(external, target_is_directory=True)

    with pytest.raises(ValueError, match="resolves outside"):
        discover_skills(root, ["skills"], max_body_bytes=10_000)


@pytest.mark.parametrize("reserved", [".knowledge", ".orchid"])
def test_a_nested_symlink_into_a_reserved_directory_is_refused(tmp_path: Path, reserved: str) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    _skill(root, reserved, name="reserved", body="SECRET RESERVED BODY")
    (root / "skills").mkdir()
    (root / "skills" / "kb").symlink_to(root / reserved, target_is_directory=True)

    with pytest.raises(ValueError, match="reserved directory"):
        discover_skills(root, ["skills"], max_body_bytes=10_000)


def test_an_explicit_absolute_skill_path_still_works(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    _skill(tmp_path, "external", name="external", body="EXTERNAL BODY")

    skills, issues = discover_skills(root, [str(external)], max_body_bytes=10_000)

    assert issues == ()
    assert [skill.name for skill in skills] == ["external"]


def test_resource_traversal_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    path = _skill(root, "skills/build", extra="resources:\n  - ../outside.md\n")

    with pytest.raises(SkillError) as caught:
        read_skill(path, max_body_bytes=10_000)

    assert "repository-relative" in str(caught.value)
