"""技能包仓库：zip 校验、内容寻址存储与 `index.json` 原子切换。

A2 是唯一写入者；A3/A4 只读挂载同一个 `AGENT_SKILLS_REPO`。包字节不进
MySQL，按 `sha256` 存到 `<root>/<skill_id>/<sha256>/`，版本不可变。

这里只负责文件与校验，不碰数据库；四眼审批在 `control/skills.py`。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import tempfile
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from ubismart.platform.filelock import FileLock
from ubismart.protocol.skill_manifest import (
    NAME_RE,
    SkillManifest,
    manifest_from_dict,
    manifest_from_text,
    parse_frontmatter,
)

SKILL_MANIFEST = "SKILL.md"
INDEX_NAME = "index.json"
INDEX_SCHEMA = 1
INDEX_LOCK = ".index.lock"
METADATA_NAME = "manifest.json"

_LOWER_EXTS = {
    ".md",
    ".txt",
    ".json",
    ".yaml",
    ".yml",
    ".csv",
    ".toml",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".svg",
    ".pdf",
    ".sh",
    ".py",
    ".js",
    ".ts",
}
_SYMLINK_MODE = 0o120000


class SkillPackageError(ValueError):
    """包格式、内容或大小不合法。"""


class SkillIndexError(RuntimeError):
    """技能索引缺失或损坏。"""


@dataclass(frozen=True)
class StoredPackage:
    """已校验并落盘的技能包元数据。"""
    skill_id: str
    version: str
    sha256: str
    size_bytes: int
    unpacked_size: int
    file_count: int
    manifest: SkillManifest
    storage_key: str


def _normalize_member(name: str) -> str:
    """把 zip 内条目路径规范化为 POSIX 形式并拒绝穿越。

    拒绝：空名、含 NUL、反斜杠、绝对路径、`..` 或空段；防止 zip-slip
    把文件写到仓库根目录之外。
    """
    text = str(name or "")
    if not text or "\x00" in text or "\\" in text:
        raise SkillPackageError(f"非法文件路径：{name!r}")
    path = PurePosixPath(text)
    if path.is_absolute() or any(part in {"..", ""} for part in path.parts):
        raise SkillPackageError(f"非法文件路径：{name!r}")
    normalized = "/".join(part for part in path.parts if part != ".")
    if not normalized:
        raise SkillPackageError(f"非法文件路径：{name!r}")
    return normalized


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    """通过外部属性里的 Unix mode 判断条目是否为符号链接（链接一律拒绝）。"""
    mode = (info.external_attr >> 16) & 0o170000
    return mode == _SYMLINK_MODE


class SkillRepository:
    """共享只读卷上的技能包存储与索引。"""

    def __init__(
        self,
        root: str | Path,
        *,
        max_package_bytes: int = 5_242_880,
        max_unpacked_bytes: int = 20_971_520,
        max_files: int = 256,
        max_file_bytes: int = 2_097_152,
    ) -> None:
        """检查并创建根目录，保存包大小与文件数限制；根目录为空时抛 ValueError。"""
        text = str(root or "").strip()
        if not text:
            raise ValueError("技能仓库根目录不能为空")
        self.root = Path(text).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.max_package_bytes = max(1, int(max_package_bytes))
        self.max_unpacked_bytes = max(1, int(max_unpacked_bytes))
        self.max_files = max(1, int(max_files))
        self.max_file_bytes = max(1, int(max_file_bytes))

    # ---------------- 包存储 ----------------

    def store_package(self, data: bytes) -> StoredPackage:
        """校验并持久化一个技能 zip，返回 `StoredPackage` 元数据。

        流程：大小/格式校验 → 逐条目校验 → 读 SKILL.md 得 manifest →
        解压到临时目录并按实际字节累计 → 原子 `os.replace` 到
        `<root>/<skill_id>/<sha256>/`。内容寻址使版本不可变：同 sha 已存在
        时直接复用已有目录。任何失败都会清理临时目录，不留下半成品。
        """
        raw = bytes(data)
        if not raw:
            raise SkillPackageError("技能包为空")
        if len(raw) > self.max_package_bytes:
            raise SkillPackageError(
                f"技能包超过上限：{len(raw)} > {self.max_package_bytes} 字节"
            )
        sha = hashlib.sha256(raw).hexdigest()
        try:
            archive = zipfile.ZipFile(io.BytesIO(raw))
        except zipfile.BadZipFile as exc:
            raise SkillPackageError("技能包不是合法的 zip") from exc

        with archive:
            members = self._validate_members(archive)
            manifest_info = members.get(SKILL_MANIFEST)
            if manifest_info is None:
                raise SkillPackageError("技能包根目录缺少 SKILL.md")
            manifest_text = self._read_text(
                archive, manifest_info, self.max_file_bytes
            )
            try:
                manifest = manifest_from_text(manifest_text)
            except ValueError as exc:
                raise SkillPackageError(str(exc)) from exc
            skill_id = manifest.name
            storage_key = f"{skill_id}/{sha}"
            target = self._path_for(storage_key)
            if target.is_dir():
                return self._existing(target, storage_key, skill_id, sha)

            tmp = Path(
                tempfile.mkdtemp(prefix=".tmp-", dir=str(self.root))
            )
            unpacked_total = 0
            try:
                files: list[dict[str, Any]] = []
                for name, info in members.items():
                    dest = (tmp / name).resolve()
                    try:
                        dest.relative_to(tmp.resolve())
                    except ValueError as exc:  # pragma: no cover - 双保险
                        raise SkillPackageError(
                            f"非法文件路径：{name!r}"
                        ) from exc
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    file_sha, size = self._extract(
                        archive, info, dest, self.max_file_bytes
                    )
                    # 不信任 zip 中央目录里的 file_size：按实际写出的字节累计。
                    unpacked_total += size
                    if unpacked_total > self.max_unpacked_bytes:
                        raise SkillPackageError(
                            "解压后大小超过上限："
                            f"{unpacked_total} > {self.max_unpacked_bytes}"
                        )
                    files.append(
                        {"path": name, "sha256": file_sha, "size": size}
                    )
                metadata = {
                    "schema": 1,
                    "skill_id": skill_id,
                    "version": manifest.version,
                    "sha256": sha,
                    "size_bytes": len(raw),
                    "unpacked_size": unpacked_total,
                    "manifest": manifest.to_dict(),
                    "files": files,
                    "stored_at": _now(),
                }
                (tmp / METADATA_NAME).write_text(
                    json.dumps(metadata, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.replace(tmp, target)
                except OSError:
                    if target.is_dir():
                        shutil.rmtree(tmp, ignore_errors=True)
                        return self._existing(
                            target, storage_key, skill_id, sha
                        )
                    raise
            except Exception:
                shutil.rmtree(tmp, ignore_errors=True)
                raise

        return StoredPackage(
            skill_id=skill_id,
            version=manifest.version,
            sha256=sha,
            size_bytes=len(raw),
            unpacked_size=unpacked_total,
            file_count=len(members),
            manifest=manifest,
            storage_key=storage_key,
        )

    def _validate_members(
        self, archive: zipfile.ZipFile
    ) -> dict[str, zipfile.ZipInfo]:
        """逐条目校验：拒绝目录/符号链接/加密/重复路径/超限/非白名单后缀。

        大小按中央目录声明的 `file_size` 预检，真正解压时再按实际写出字节
        二次计数（见 `_extract`），因为中央目录可被伪造。
        """
        members: dict[str, zipfile.ZipInfo] = {}
        seen: set[str] = set()
        total = 0
        count = 0
        for info in archive.infolist():
            if info.is_dir():
                continue
            if _is_symlink(info):
                raise SkillPackageError(
                    f"技能包不允许符号链接：{info.filename!r}"
                )
            if info.flag_bits & 0x1:
                raise SkillPackageError("技能包不允许加密条目")
            name = _normalize_member(info.filename)
            key = name.lower()
            if key in seen:
                raise SkillPackageError(f"技能包存在重复路径：{name!r}")
            seen.add(key)
            if info.file_size > self.max_file_bytes:
                raise SkillPackageError(
                    f"单文件超过上限：{name!r} "
                    f"{info.file_size} > {self.max_file_bytes}"
                )
            if Path(name).suffix.lower() not in _LOWER_EXTS:
                raise SkillPackageError(
                    f"不允许的文件类型：{name!r}"
                )
            total += int(info.file_size)
            count += 1
            if count > self.max_files:
                raise SkillPackageError(
                    f"文件数超过上限：{count} > {self.max_files}"
                )
            if total > self.max_unpacked_bytes:
                raise SkillPackageError(
                    f"解压后大小超过上限：{total} > "
                    f"{self.max_unpacked_bytes}"
                )
            members[name] = info
        if not members:
            raise SkillPackageError("技能包中没有文件")
        return members

    @staticmethod
    def _read_text(
        archive: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int
    ) -> str:
        """读取并校验 SKILL.md：不得超过单文件上限且必须是 UTF-8。"""
        raw = archive.read(info)
        if len(raw) > limit:
            raise SkillPackageError("SKILL.md 超过单文件上限")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SkillPackageError("SKILL.md 必须是 UTF-8 文本") from exc

    @staticmethod
    def _extract(
        archive: zipfile.ZipFile,
        info: zipfile.ZipInfo,
        dest: Path,
        limit: int,
    ) -> tuple[str, int]:
        """分块解压单文件，边写边算 sha256 与实际字节；超限立即中止。"""
        digest = hashlib.sha256()
        written = 0
        with archive.open(info) as source, dest.open("wb") as target:
            while True:
                chunk = source.read(64 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > limit:
                    raise SkillPackageError(
                        f"文件解压后超过上限：{info.filename!r}"
                    )
                digest.update(chunk)
                target.write(chunk)
        return digest.hexdigest(), written

    def _existing(
        self, target: Path, storage_key: str, skill_id: str, sha: str
    ) -> StoredPackage:
        """为已存在的同 sha 版本目录重建 `StoredPackage`；metadata 损坏即报错。"""
        metadata_path = target / METADATA_NAME
        try:
            metadata = json.loads(
                metadata_path.read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError) as exc:
            raise SkillIndexError(
                f"技能版本目录缺少有效 manifest：{storage_key}"
            ) from exc
        manifest = manifest_from_dict(metadata.get("manifest") or {})
        return StoredPackage(
            skill_id=skill_id,
            version=manifest.version,
            sha256=sha,
            size_bytes=int(metadata.get("size_bytes", 0) or 0),
            unpacked_size=sum(
                int(item.get("size", 0) or 0)
                for item in metadata.get("files") or []
            ),
            file_count=len(metadata.get("files") or []),
            manifest=manifest,
            storage_key=storage_key,
        )

    # ---------------- 索引 ----------------

    @property
    def index_path(self) -> Path:
        """返回技能索引 `index.json` 的路径；不检查文件是否存在。"""
        return self.root / INDEX_NAME

    def read_index(self) -> dict[str, Any]:
        """读取 `index.json`；缺失时返回空索引，损坏时抛 `SkillIndexError`。"""
        if not self.index_path.is_file():
            return {"schema": INDEX_SCHEMA, "skills": {}}
        try:
            payload = json.loads(
                self.index_path.read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError) as exc:
            raise SkillIndexError("index.json 无法解析") from exc
        if not isinstance(payload, dict):
            raise SkillIndexError("index.json 格式错误")
        skills = payload.get("skills")
        if not isinstance(skills, dict):
            skills = {}
        return {
            "schema": int(payload.get("schema", INDEX_SCHEMA) or INDEX_SCHEMA),
            "updated_at": str(payload.get("updated_at") or ""),
            "skills": skills,
        }

    def activate(self, entry: dict[str, Any]) -> dict[str, Any]:
        """把某版本写入索引（upsert），返回新索引内容。

        持文件锁 + 临时文件 + `os.replace` 原子切换，A3 读到的要么是旧
        索引要么是新索引，不会看到半写状态；skill_id 必须匹配 NAME_RE。
        """
        skill_id = str(entry.get("skill_id") or "").strip()
        if not NAME_RE.match(skill_id):
            raise SkillIndexError(f"非法技能 id：{skill_id!r}")
        with FileLock(self.root / INDEX_LOCK):
            payload = self.read_index()
            payload["skills"][skill_id] = dict(entry)
            payload["schema"] = INDEX_SCHEMA
            payload["updated_at"] = _now()
            self._write_index(payload)
            return payload

    def remove(self, skill_id: str) -> None:
        """从索引移除某技能（停用/kill switch）；不存在则无操作。

        只改索引，不删版本目录：包字节是不可变内容寻址资产，物理清理走
        维护工具 dry-run + `--confirm`。
        """
        with FileLock(self.root / INDEX_LOCK):
            payload = self.read_index()
            if skill_id in payload["skills"]:
                payload["skills"].pop(skill_id, None)
                payload["updated_at"] = _now()
                self._write_index(payload)

    def _write_index(self, payload: dict[str, Any]) -> None:
        """写临时文件再 `os.replace`，保证索引切换是原子的。"""
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        tmp = self.index_path.with_name(
            f".{INDEX_NAME}.{os.getpid()}.tmp"
        )
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, self.index_path)

    # ---------------- 读取 / 路径 ----------------

    def read_storage(self, storage_key: str) -> dict[str, Any]:
        """按存储键读取任意版本（管理端审阅用，不要求已激活）。"""
        target = self._path_for(storage_key)
        try:
            metadata = json.loads(
                (target / METADATA_NAME).read_text(encoding="utf-8")
            )
            text = (target / SKILL_MANIFEST).read_text(encoding="utf-8")
        except OSError as exc:
            raise SkillIndexError("技能文件缺失") from exc
        return {
            "storage_key": storage_key,
            "version": str(metadata.get("version") or ""),
            "sha256": str(metadata.get("sha256") or ""),
            "manifest": metadata.get("manifest") or {},
            "files": metadata.get("files") or [],
            "skill_md": text[: self.max_file_bytes],
        }

    def preview(self, skill_id: str, version: str = "") -> dict[str, Any]:
        """读取当前激活版本的 manifest 与正文；指定 version 必须与激活版本一致。"""
        payload = self.read_index()
        entry = payload["skills"].get(skill_id)
        if not isinstance(entry, dict):
            raise SkillIndexError(f"技能未激活：{skill_id}")
        if version and str(entry.get("version")) != version:
            raise SkillIndexError("请求的版本不是当前激活版本")
        storage_key = str(entry.get("storage_key") or "")
        if not storage_key:
            raise SkillIndexError("索引缺少 storage_key")
        target = self._path_for(storage_key)
        try:
            manifest = json.loads(
                (target / METADATA_NAME).read_text(encoding="utf-8")
            )
            text = (target / SKILL_MANIFEST).read_text(encoding="utf-8")
        except OSError as exc:
            raise SkillIndexError("技能文件缺失") from exc
        return {
            "skill_id": skill_id,
            "version": str(entry.get("version") or ""),
            "sha256": str(entry.get("sha256") or ""),
            "manifest": manifest.get("manifest") or {},
            "files": manifest.get("files") or [],
            "skill_md": text[: self.max_file_bytes],
        }

    def _path_for(self, storage_key: str) -> Path:
        """把存储键解析为仓库内绝对路径，拒绝 `..`/绝对/反斜杠并做越界复检。"""
        text = str(storage_key or "").strip()
        if not text or ".." in text or text.startswith("/") or "\\" in text:
            raise SkillIndexError(f"非法存储路径：{storage_key!r}")
        target = (self.root / text).resolve()
        try:
            target.relative_to(self.root)
        except ValueError as exc:
            raise SkillIndexError("存储路径越界") from exc
        return target


def _now() -> str:
    """返回秒级 UTC ISO 时间戳。"""
    return datetime.now(UTC).isoformat(timespec="seconds")


__all__ = [
    "SkillIndexError",
    "SkillManifest",
    "SkillPackageError",
    "SkillRepository",
    "StoredPackage",
    "parse_frontmatter",
]
