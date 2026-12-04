"""RFC-0001：项目归档安全解包。

覆盖 zip/tar 的格式识别与正常解包，以及 zip-slip、绝对路径、符号链接/
硬链接、压缩炸弹、文件数与单文件大小上限等恶意或异常输入的拒绝。
"""

from __future__ import annotations

import io
import stat
import tarfile
import zipfile

import pytest

from ubismart.workspace.archive import (
    ArchiveError,
    ExtractLimits,
    detect_format,
    safe_extract,
)


def _zip(path, entries: dict[str, bytes]) -> None:
    """把条目写成 zip 归档。"""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)


def _tar(path, entries: dict[str, bytes]) -> None:
    """把条目写成 tar.gz 归档。"""
    with tarfile.open(path, "w:gz") as archive:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))


def test_detect_format_by_name_and_magic(tmp_path) -> None:
    """有扩展名按扩展名判断，没扩展名时回退到文件魔数；缺失文件报错。"""
    path = tmp_path / "a.zip"
    _zip(path, {"a.txt": b"a"})
    assert detect_format("a.zip", str(path)) == "zip"
    assert detect_format("", str(path)) == "zip"
    with pytest.raises(ArchiveError):
        detect_format("a.bin", str(tmp_path / "missing"))


def test_valid_zip_extracts(tmp_path) -> None:
    """正常 zip 落地并按字节/文件数返回统计。"""
    path = tmp_path / "a.zip"
    _zip(path, {"src/a.txt": b"hello", "README": b"x"})
    dest = tmp_path / "out"
    stats = safe_extract(str(path), str(dest), name="a.zip")
    assert stats == {"bytes": 6, "files": 2}
    assert (dest / "src" / "a.txt").read_bytes() == b"hello"


def test_zip_slip_is_rejected(tmp_path) -> None:
    """含 `../` 的条目越出目标目录，必须拒绝且不留下越界文件。"""
    path = tmp_path / "a.zip"
    _zip(path, {"../evil.txt": b"x"})
    with pytest.raises(ArchiveError):
        safe_extract(str(path), str(tmp_path / "out"), name="a.zip")
    assert not (tmp_path / "evil.txt").exists()


def test_absolute_path_is_rejected(tmp_path) -> None:
    """归档里的绝对路径（如 /etc/passwd）不允许写入。"""
    path = tmp_path / "a.zip"
    _zip(path, {"/etc/passwd": b"x"})
    with pytest.raises(ArchiveError):
        safe_extract(str(path), str(tmp_path / "out"), name="a.zip")


def test_zip_symlink_is_rejected(tmp_path) -> None:
    """zip 中的符号链接条目被拒绝，避免借链接写到目录外。"""
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w") as archive:
        info = zipfile.ZipInfo("link")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(info, "/etc/passwd")
    with pytest.raises(ArchiveError):
        safe_extract(str(path), str(tmp_path / "out"), name="a.zip")


def test_zip_bomb_ratio_is_rejected(tmp_path) -> None:
    """压缩比超过阈值（压缩炸弹）时拒绝解包。"""
    path = tmp_path / "bomb.zip"
    _zip(path, {"zeros.bin": b"\0" * (2 * 1024 * 1024)})
    with pytest.raises(ArchiveError):
        safe_extract(
            str(path),
            str(tmp_path / "out"),
            name="bomb.zip",
            limits=ExtractLimits(max_ratio=2),
        )


def test_file_count_limit(tmp_path) -> None:
    """条目数超过上限时拒绝，防止大量小文件撑爆 inode/耗时。"""
    path = tmp_path / "a.zip"
    _zip(path, {f"f{i}.txt": b"x" for i in range(3)})
    with pytest.raises(ArchiveError):
        safe_extract(
            str(path),
            str(tmp_path / "out"),
            name="a.zip",
            limits=ExtractLimits(max_files=2),
        )


def test_single_file_limit(tmp_path) -> None:
    """单个条目超过大小上限时拒绝。"""
    path = tmp_path / "a.zip"
    _zip(path, {"a.txt": b"0123456789"})
    with pytest.raises(ArchiveError):
        safe_extract(
            str(path),
            str(tmp_path / "out"),
            name="a.zip",
            limits=ExtractLimits(max_single_bytes=5),
        )


def test_git_and_agent_entries_are_skipped(tmp_path) -> None:
    """`.git` 与 `.agent` 目录默认跳过：导入项目不该带进版本库或代理状态。"""
    path = tmp_path / "a.zip"
    _zip(
        path,
        {
            ".git/config": b"[core]",
            ".agent/audit/x.jsonl": b"{}",
            "keep.txt": b"ok",
        },
    )
    dest = tmp_path / "out"
    safe_extract(str(path), str(dest), name="a.zip")
    assert not (dest / ".git").exists()
    assert not (dest / ".agent").exists()
    assert (dest / "keep.txt").read_bytes() == b"ok"


def test_skip_names_can_be_relaxed_for_restore(tmp_path) -> None:
    """归档恢复时传空 skip_names，允许把 `.git` 等原本跳过的内容还原回来。"""
    path = tmp_path / "a.zip"
    _zip(path, {".git/config": b"[core]", "keep.txt": b"ok"})
    dest = tmp_path / "out"
    safe_extract(
        str(path),
        str(dest),
        name="a.zip",
        skip_names=frozenset(),
    )
    assert (dest / ".git" / "config").read_bytes() == b"[core]"
    assert (dest / "keep.txt").read_bytes() == b"ok"


def test_safe_extract_reports_progress(tmp_path) -> None:
    """进度回调按累计字节与文件数递增，最后一次达到总量。"""
    path = tmp_path / "a.zip"
    _zip(path, {"a.txt": b"hello", "b.txt": b"world!"})
    seen: list[tuple[int, int, int]] = []
    safe_extract(
        str(path),
        str(tmp_path / "out"),
        name="a.zip",
        on_progress=lambda done, total, files: seen.append(
            (done, total, files)
        ),
    )
    assert seen
    assert seen[-1] == (11, 11, 2)
    assert all(total == 11 for _done, total, _files in seen)


def test_valid_tar_extracts(tmp_path) -> None:
    """正常 tar.gz 能正确解包并返回统计。"""
    path = tmp_path / "a.tar.gz"
    _tar(path, {"pkg/x.txt": b"1234"})
    dest = tmp_path / "out"
    stats = safe_extract(str(path), str(dest), name="a.tar.gz")
    assert stats == {"bytes": 4, "files": 1}
    assert (dest / "pkg" / "x.txt").read_bytes() == b"1234"


def test_tar_symlink_is_rejected(tmp_path) -> None:
    """tar 中的符号链接条目被拒绝。"""
    path = tmp_path / "a.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        info = tarfile.TarInfo("link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        archive.addfile(info)
    with pytest.raises(ArchiveError):
        safe_extract(str(path), str(tmp_path / "out"), name="a.tar.gz")


def test_tar_hardlink_is_rejected(tmp_path) -> None:
    """tar 中的硬链接条目同样被拒绝。"""
    path = tmp_path / "a.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        info = tarfile.TarInfo("hard")
        info.type = tarfile.LNKTYPE
        info.linkname = "target"
        archive.addfile(info)
    with pytest.raises(ArchiveError):
        safe_extract(str(path), str(tmp_path / "out"), name="a.tar.gz")


def test_failure_cleans_destination(tmp_path) -> None:
    """解包中途失败时清掉已建的目标目录，避免留下半成品。"""
    path = tmp_path / "a.zip"
    _zip(path, {"ok.txt": b"x", "../evil": b"y"})
    dest = tmp_path / "out"
    with pytest.raises(ArchiveError):
        safe_extract(str(path), str(dest), name="a.zip")
    assert not dest.exists()
