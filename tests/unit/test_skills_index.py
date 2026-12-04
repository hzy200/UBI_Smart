"""技能索引：内置 + 管理员合并、预算裁剪与损坏回退（REQ-278）。"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

from ubismart.control.skill_repo import SkillRepository
from ubismart.skills.index import (
    load_entries,
    render_index,
    select_entries,
    skill_index,
)


def _manifest(name: str, description: str = "示例技能") -> str:
    """生成带 YAML front matter 的 SKILL.md 文本。"""
    return (
        "---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        "when_to_use: 需要时\n"
        "version: 1\n"
        "---\n"
        f"# {name}\n正文\n"
    )


def _builtin(root: Path, name: str, description: str = "内置技能") -> None:
    """在 root 下写入一个内置技能目录及其 SKILL.md。"""
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        _manifest(name, description), encoding="utf-8"
    )


def _package(name: str, description: str) -> bytes:
    """把技能打包成 zip 字节内容。"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("SKILL.md", _manifest(name, description))
    return buffer.getvalue()


def _admin_repo(tmp_path: Path, name: str, description: str):
    """在临时仓库中存包并激活技能，返回仓库与索引条目。"""
    repo = SkillRepository(tmp_path / "repo")
    stored = repo.store_package(_package(name, description))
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
    return repo, entry


def test_admin_overrides_builtin_and_is_loaded(tmp_path) -> None:
    """同名管理员技能覆盖内置技能，最终索引只保留一条且来源为 admin。"""
    builtin = tmp_path / "builtin"
    _builtin(builtin, "demo", "内置描述")
    repo, _entry = _admin_repo(tmp_path, "demo", "管理员描述")

    entries = load_entries(
        repo_root=repo.root, builtin_root=builtin
    )

    assert len(entries) == 1
    assert entries[0].source == "admin"
    assert entries[0].description == "管理员描述"


def test_corrupt_or_hash_mismatched_index_falls_back_to_builtin(
    tmp_path,
) -> None:
    """索引损坏或内容哈希对不上时丢弃管理员技能，回退到内置技能。"""
    builtin = tmp_path / "builtin"
    _builtin(builtin, "demo")

    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "index.json").write_text("{not json", encoding="utf-8")
    entries = load_entries(repo_root=bad, builtin_root=builtin)
    assert [item.skill_id for item in entries] == ["demo"]

    repo, entry = _admin_repo(tmp_path, "admin-demo", "管理员")
    payload = json.loads(
        (repo.root / "index.json").read_text(encoding="utf-8")
    )
    payload["skills"]["admin-demo"]["sha256"] = "0" * 64
    (repo.root / "index.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )
    entries = load_entries(repo_root=repo.root, builtin_root=builtin)
    assert entry["skill_id"] not in [
        item.skill_id for item in entries
    ]
    assert [item.skill_id for item in entries] == ["demo"]


def test_index_selection_and_render_budget(tmp_path) -> None:
    """按相关度选出有限技能；渲染受字符预算约束并提示有未展示条目。"""
    builtin = tmp_path / "builtin"
    for index in range(5):
        _builtin(builtin, f"skill-{index}", f"描述 {index}")
    entries = load_entries(repo_root=None, builtin_root=builtin)

    selected = select_entries(
        entries, query="skill-3 描述", max_skills=2
    )
    assert len(selected) == 2
    text = render_index(entries, max_chars=60)
    assert "可用技能" in text
    assert "未展示" in text

    full = skill_index(
        repo_root=None,
        builtin_root=builtin,
        query="skill-0",
        max_skills=1,
        max_chars=200,
    )
    assert "skill-0" in full
