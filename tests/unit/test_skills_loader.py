"""技能正文读取：路径守卫、哈希校验与脱敏。"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from ubismart.control.skill_repo import SkillRepository
from ubismart.skills.index import load_entries
from ubismart.skills.loader import SkillUnavailable, read_skill


def _content(name: str = "demo", *, extra: str = "") -> str:
    """生成带 frontmatter 的技能正文，可附加脱敏/篡改用例的额外内容。"""
    return (
        "---\n"
        f"name: {name}\n"
        "description: 示例\n"
        "when_to_use: 需要时\n"
        "version: 1\n"
        "---\n"
        "# 流程\n"
        f"{extra}\n"
    )


def _builtin(root: Path) -> Path:
    """在指定根下搭出含正文与 references 的内置技能目录。"""
    directory = root / "demo"
    (directory / "references").mkdir(parents=True)
    (directory / "SKILL.md").write_text(_content(), encoding="utf-8")
    (directory / "references" / "more.md").write_text(
        "更多说明\n", encoding="utf-8"
    )
    return root


def test_builtin_reads_body_and_reference(tmp_path) -> None:
    """内置技能能读到正文与 references 资源，并标记来源为 builtin。"""
    root = _builtin(tmp_path / "builtin")
    entries = load_entries(repo_root=None, builtin_root=root)

    body = read_skill(entries, "demo")
    assert "流程" in body["content"]
    assert body["source"] == "builtin"

    more = read_skill(entries, "demo", "references/more.md")
    assert "更多说明" in more["content"]


@pytest.mark.parametrize(
    "resource",
    ["../evil.md", "/etc/passwd", "assets/a.png", "references/../../x.md"],
)
def test_illegal_resources_are_rejected(tmp_path, resource: str) -> None:
    """越界路径（..、绝对路径、非允许目录）一律拒绝，防止读到技能目录外文件。"""
    root = _builtin(tmp_path / "builtin")
    entries = load_entries(repo_root=None, builtin_root=root)
    with pytest.raises(SkillUnavailable):
        read_skill(entries, "demo", resource)


def test_output_is_redacted(tmp_path) -> None:
    """技能正文里的疑似密钥会被脱敏，不能原样回给模型。"""
    root = tmp_path / "builtin"
    directory = root / "demo"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        _content(extra="key=sk-" + "a" * 24), encoding="utf-8"
    )
    entries = load_entries(repo_root=None, builtin_root=root)
    body = read_skill(entries, "demo")
    assert "sk-" not in body["content"]
    assert "REDACTED" in body["content"]


def test_admin_hash_is_verified_and_tamper_is_rejected(tmp_path) -> None:
    """管理员技能按 sha256 校验；包内容被改动后读取会因哈希不符而失败。"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("SKILL.md", _content())
    repo = SkillRepository(tmp_path / "repo")
    stored = repo.store_package(buffer.getvalue())
    repo.activate(
        {
            "skill_id": stored.skill_id,
            "name": stored.manifest.name,
            "version": stored.version,
            "sha256": stored.sha256,
            "storage_key": stored.storage_key,
            "description": stored.manifest.description,
            "when_to_use": stored.manifest.when_to_use,
        }
    )
    entries = load_entries(repo_root=repo.root, builtin_root=None)
    assert read_skill(entries, "demo")["source"] == "admin"

    target = repo.root / stored.storage_key / "SKILL.md"
    target.write_text(_content(extra="tampered"), encoding="utf-8")
    with pytest.raises(SkillUnavailable, match="哈希"):
        read_skill(entries, "demo")
