"""技能包校验与内容寻址存储（RFC-0012 P1）。"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest

from ubismart.control.skill_repo import (
    SkillPackageError,
    SkillRepository,
    _normalize_member,
    parse_frontmatter,
)


def _manifest(version: str = "1", name: str = "pdf-report") -> str:
    """生成一份带 frontmatter 的 SKILL.md 内容。"""
    return (
        "---\n"
        f"name: {name}\n"
        "description: 生成 PDF 报告\n"
        "when_to_use: 用户要求导出 PDF 时\n"
        f"version: {version}\n"
        "---\n"
        "# 工作流\n先读取数据，再导出。\n"
    )


def _package(
    *,
    version: str = "1",
    name: str = "pdf-report",
    extra: dict[str, str] | None = None,
    skill_md: str | None = None,
) -> bytes:
    """打包成 zip 字节；可附加文件或覆盖 SKILL.md 内容。"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("SKILL.md", skill_md or _manifest(version, name))
        for path, content in (extra or {}).items():
            archive.writestr(path, content)
    return buffer.getvalue()


def _repo(tmp_path: Path) -> SkillRepository:
    """在临时目录下构造技能仓库。"""
    return SkillRepository(tmp_path / "skills")


def test_parse_frontmatter_scalars_and_lists() -> None:
    """frontmatter 解析标量（含引号）与方括号列表。"""
    meta = parse_frontmatter(
        "---\n"
        "name: pdf-report\n"
        "description: \"带引号\"\n"
        "references: [a.md, b.md]\n"
        "---\n正文"
    )
    assert meta["name"] == "pdf-report"
    assert meta["description"] == "带引号"
    assert meta["references"] == ["a.md", "b.md"]


def test_store_package_is_content_addressed_and_idempotent(
    tmp_path,
) -> None:
    """存储按内容寻址且幂等，落盘 SKILL.md 与 manifest.json。"""
    repo = _repo(tmp_path)
    data = _package(extra={"references/layout.md": "layout"})
    first = repo.store_package(data)
    second = repo.store_package(data)
    assert first.sha256 == second.sha256
    assert first.storage_key == f"pdf-report/{first.sha256}"
    assert (
        tmp_path / "skills" / first.storage_key / "SKILL.md"
    ).is_file()
    metadata = json.loads(
        (
            tmp_path
            / "skills"
            / first.storage_key
            / "manifest.json"
        ).read_text(encoding="utf-8")
    )
    assert metadata["files"][0]["path"] == "SKILL.md"


def test_index_activation_and_removal_are_atomic(tmp_path) -> None:
    """激活写入索引、可预览正文，移除后索引清空。"""
    repo = _repo(tmp_path)
    stored = repo.store_package(_package())
    entry = {
        "skill_id": stored.skill_id,
        "name": stored.manifest.name,
        "version": stored.version,
        "sha256": stored.sha256,
        "storage_key": stored.storage_key,
        "description": stored.manifest.description,
        "when_to_use": stored.manifest.when_to_use,
    }
    repo.activate(entry)
    assert repo.read_index()["skills"]["pdf-report"]["version"] == "1"
    preview = repo.preview("pdf-report")
    assert "工作流" in preview["skill_md"]
    repo.remove("pdf-report")
    assert repo.read_index()["skills"] == {}


@pytest.mark.parametrize(
    "member",
    ["../evil.md", "/etc/passwd", "a/../../b.md"],
)
def test_path_traversal_is_rejected(tmp_path, member: str) -> None:
    """含路径穿越或绝对路径的成员被拒绝。"""
    data = _package(extra={member: "x"})
    with pytest.raises(SkillPackageError):
        _repo(tmp_path).store_package(data)


def test_normalize_member_rejects_backslash() -> None:
    """成员归一化拒绝反斜杠路径（避免绕过路径检查）。"""
    # zipfile 在 Windows 上会把反斜杠归一成 `/`；这里直接守住归一化函数。
    with pytest.raises(SkillPackageError):
        _normalize_member("a" + chr(92) + "b.md")


def test_symlink_entry_is_rejected(tmp_path) -> None:
    """zip 中的符号链接条目被拒绝。"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("SKILL.md", _manifest())
        info = zipfile.ZipInfo("link.md")
        info.external_attr = 0o120777 << 16
        archive.writestr(info, "target")
    with pytest.raises(SkillPackageError, match="符号链接"):
        _repo(tmp_path).store_package(buffer.getvalue())


def test_duplicate_and_too_many_files_are_rejected(tmp_path) -> None:
    """重名（大小写不敏感）与超文件数上限都被拒绝。"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("SKILL.md", _manifest())
        archive.writestr("a.md", "1")
        archive.writestr("A.md", "2")
    with pytest.raises(SkillPackageError, match="重复"):
        SkillRepository(tmp_path / "one").store_package(buffer.getvalue())

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("SKILL.md", _manifest())
        for index in range(5):
            archive.writestr(f"r{index}.md", "x")
    repo = SkillRepository(tmp_path / "two", max_files=3)
    with pytest.raises(SkillPackageError, match="文件数"):
        repo.store_package(buffer.getvalue())


def test_oversized_package_and_missing_manifest_are_rejected(
    tmp_path,
) -> None:
    """超过包大小上限或缺 SKILL.md 都被拒绝。"""
    data = _package()
    with pytest.raises(SkillPackageError, match="上限"):
        SkillRepository(
            tmp_path / "small", max_package_bytes=len(data) - 1
        ).store_package(data)

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("references/a.md", "x")
    with pytest.raises(SkillPackageError, match="SKILL.md"):
        _repo(tmp_path).store_package(buffer.getvalue())


def test_bad_frontmatter_is_rejected(tmp_path) -> None:
    """非法 frontmatter（如 name 含空格）被拒绝。"""
    data = _package(skill_md="---\nname: Bad Name\n---\n")
    with pytest.raises(SkillPackageError):
        _repo(tmp_path).store_package(data)
