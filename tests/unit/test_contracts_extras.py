"""dependencies.md 的 extras 必须与 pyproject 完全一致（防硬编码漏列）。"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _pyproject_extras() -> set[str]:
    """从 pyproject.toml 读取可选依赖 extras 的键集合。"""
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return set((data["project"].get("optional-dependencies") or {}).keys())


def _doc_extras() -> set[str]:
    """从 dependencies.md 的 extras 表读取声明的 extra 名称集合。"""
    text = (ROOT / "docs" / "contracts" / "dependencies.md").read_text(
        encoding="utf-8"
    )
    section = text.split("## 可选 extras", 1)[1]
    return set(re.findall(r"^\| `([^`]+)` \|", section, re.MULTILINE))


def test_dependencies_doc_lists_every_pyproject_extra() -> None:
    """文档 extras 与 pyproject 的 optional-dependencies 键集合必须完全相等。

    两个方向都比对：漏列说明文档过时，多列说明文档写了不存在的 extra，
    两者都会让依据文档安装依赖的人踩坑。
    """
    assert _doc_extras() == _pyproject_extras()
