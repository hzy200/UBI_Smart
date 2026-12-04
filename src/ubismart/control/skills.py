"""管理员托管技能：版本元数据、四眼审批与仓库联动。

- MySQL 只存 `control_skills` / `control_skill_versions`；
- 包字节由 `SkillRepository` 写入共享只读卷；
- 激活顺序：先原子切换 `index.json`，再提交数据库指针（RFC-0012）。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ubismart.control.schema import ControlSkill, ControlSkillVersion
from ubismart.control.skill_repo import SkillRepository, StoredPackage


class SkillError(RuntimeError):
    """技能管理错误的基类。"""

    pass


class SkillNotFound(SkillError):
    """技能目录或指定版本不存在。"""

    pass


class SkillConflict(SkillError):
    """名称/版本冲突或内容不可复用。"""

    pass


class SkillStateError(SkillError):
    """状态不允许当前操作（如激活未批准版本）。"""

    pass


class SkillSelfApproval(SkillError):
    """上传者不能批准自己的版本。"""


def _now() -> str:
    """返回秒级 UTC ISO 时间戳。"""
    return datetime.now(UTC).isoformat(timespec="seconds")


def _skill_dict(row: ControlSkill) -> dict[str, Any]:
    """把技能行转换为对外字典。"""
    return {
        "skill_id": row.skill_id,
        "name": row.name,
        "description": row.description,
        "status": row.status,
        "current_version": row.current_version,
        "scope": row.scope,
        "created_by": row.created_by,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _version_dict(row: ControlSkillVersion) -> dict[str, Any]:
    """把技能版本行转换为对外字典。"""
    return {
        "skill_id": row.skill_id,
        "version": row.version,
        "sha256": row.sha256,
        "size_bytes": row.size_bytes,
        "unpacked_size": row.unpacked_size,
        "file_count": row.file_count,
        "storage_key": row.storage_key,
        "uploaded_by": row.uploaded_by,
        "uploaded_at": row.uploaded_at,
        "approval_status": row.approval_status,
        "approved_by": row.approved_by,
        "approved_at": row.approved_at,
        "reject_reason": row.reject_reason,
        "state": row.state,
        "activated_at": row.activated_at,
        "superseded_at": row.superseded_at,
    }


class SkillStore:
    """技能目录与版本的数据库侧。"""

    def __init__(self, engine: Engine) -> None:
        """保存数据库引擎。"""
        self.engine = engine

    def create_pending(
        self, stored: StoredPackage, uploaded_by: str
    ) -> dict[str, Any]:
        """登记一个待审批版本；新技能建为 disabled 且不进索引。

        同 `(skill_id, version)` 已存在、或技能已软删时抛 `SkillConflict`，
        版本不可变，禁止覆盖。
        """
        now = _now()
        try:
            with Session(self.engine) as session, session.begin():
                skill = session.get(ControlSkill, stored.skill_id)
                if skill is None:
                    skill = ControlSkill(
                        skill_id=stored.skill_id,
                        name=stored.skill_id,
                        description=stored.manifest.description,
                        # 新技能尚未激活，不进入 index.json。
                        status="disabled",
                        current_version="",
                        scope="global",
                        created_by=uploaded_by,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(skill)
                elif skill.status == "deleted":
                    raise SkillConflict("技能已软删，不能复用同一名称")
                else:
                    skill.description = stored.manifest.description
                    skill.updated_at = now

                existing = session.get(
                    ControlSkillVersion,
                    (stored.skill_id, stored.version),
                )
                if existing is not None:
                    raise SkillConflict(
                        f"版本已存在：{stored.skill_id}@{stored.version}"
                    )
                row = ControlSkillVersion(
                    skill_id=stored.skill_id,
                    version=stored.version,
                    sha256=stored.sha256,
                    size_bytes=stored.size_bytes,
                    unpacked_size=stored.unpacked_size,
                    file_count=stored.file_count,
                    manifest_json=_json(stored.manifest.to_dict()),
                    storage_key=stored.storage_key,
                    uploaded_by=uploaded_by,
                    uploaded_at=now,
                    approval_status="pending",
                    state="inactive",
                )
                session.add(row)
                session.flush()
                return _version_dict(row)
        except IntegrityError as exc:
            raise SkillConflict("技能名称或版本冲突") from exc

    def approve(
        self,
        skill_id: str,
        version: str,
        *,
        approver: str,
        approved: bool,
        reason: str = "",
        require_four_eyes: bool = True,
    ) -> dict[str, Any]:
        """审批一个 pending 版本（approve/reject）。

        四眼约束：`require_four_eyes=True` 时批准者不能是上传者，否则抛
        `SkillSelfApproval`。只允许对 pending 版本作出决定，重放报状态错误。
        """
        with Session(self.engine) as session, session.begin():
            row = session.get(ControlSkillVersion, (skill_id, version))
            if row is None:
                raise SkillNotFound(f"版本不存在：{skill_id}@{version}")
            if row.approval_status != "pending":
                raise SkillStateError(
                    f"版本已处理过：{row.approval_status}"
                )
            if require_four_eyes and str(approver) == str(row.uploaded_by):
                raise SkillSelfApproval("上传者不能批准自己的版本")
            row.approval_status = "approved" if approved else "rejected"
            row.approved_by = str(approver or "")
            row.approved_at = _now()
            row.reject_reason = "" if approved else str(reason or "")[:500]
            session.flush()
            return _version_dict(row)

    def activation_entry(self, skill_id: str, version: str) -> dict[str, Any]:
        """构造要写入 `index.json` 的激活条目；只有 approved 版本允许，其余报错。"""
        with Session(self.engine) as session:
            skill = session.get(ControlSkill, skill_id)
            row = session.get(ControlSkillVersion, (skill_id, version))
            if skill is None or row is None:
                raise SkillNotFound(f"版本不存在：{skill_id}@{version}")
            if skill.status == "deleted":
                raise SkillStateError("技能已软删")
            if row.approval_status != "approved":
                raise SkillStateError(
                    "只有已批准版本可以激活"
                )
            manifest = _load_json(row.manifest_json)
            return {
                "skill_id": skill_id,
                "name": skill.name,
                "version": row.version,
                "sha256": row.sha256,
                "storage_key": row.storage_key,
                "description": skill.description,
                "when_to_use": str(manifest.get("when_to_use") or ""),
                "approved_by": row.approved_by,
                "uploaded_by": row.uploaded_by,
                "activated_at": _now(),
            }

    def commit_activation(self, skill_id: str, version: str) -> None:
        """提交激活的数据库侧：本版本 active，同技能其余 active 转 superseded。

        必须在 `SkillRepository.activate` 切换索引之后调用；两者顺序保证
        A3 先看到新版本，再由 DB 指针确认，避免索引与 DB 不一致。
        """
        now = _now()
        with Session(self.engine) as session, session.begin():
            skill = session.get(ControlSkill, skill_id)
            row = session.get(ControlSkillVersion, (skill_id, version))
            if skill is None or row is None:
                raise SkillNotFound(f"版本不存在：{skill_id}@{version}")
            if row.approval_status != "approved":
                raise SkillStateError("只有已批准版本可以激活")
            session.execute(
                update(ControlSkillVersion)
                .where(
                    ControlSkillVersion.skill_id == skill_id,
                    ControlSkillVersion.state == "active",
                    ControlSkillVersion.version != version,
                )
                .values(state="superseded", superseded_at=now)
            )
            row.state = "active"
            row.activated_at = now
            row.superseded_at = ""
            skill.current_version = version
            skill.status = "active"
            skill.updated_at = now

    def disable(self, skill_id: str) -> dict[str, Any]:
        """停用技能：其 active 版本全部置 superseded，current_version 清空。

        停用是立即生效的 kill switch；版本目录与审批记录仍保留。
        """
        now = _now()
        with Session(self.engine) as session, session.begin():
            skill = session.get(ControlSkill, skill_id)
            if skill is None:
                raise SkillNotFound(f"技能不存在：{skill_id}")
            session.execute(
                update(ControlSkillVersion)
                .where(
                    ControlSkillVersion.skill_id == skill_id,
                    ControlSkillVersion.state == "active",
                )
                .values(state="superseded", superseded_at=now)
            )
            skill.status = "disabled"
            skill.current_version = ""
            skill.updated_at = now
            session.flush()
            return _skill_dict(skill)

    def soft_delete(self, skill_id: str) -> dict[str, Any]:
        """软删：置 `status=deleted` 并撤销 active 版本，不删行/版本/审批记录。"""
        now = _now()
        with Session(self.engine) as session, session.begin():
            skill = session.get(ControlSkill, skill_id)
            if skill is None:
                raise SkillNotFound(f"技能不存在：{skill_id}")
            session.execute(
                update(ControlSkillVersion)
                .where(
                    ControlSkillVersion.skill_id == skill_id,
                    ControlSkillVersion.state == "active",
                )
                .values(state="superseded", superseded_at=now)
            )
            skill.status = "deleted"
            skill.current_version = ""
            skill.updated_at = now
            session.flush()
            return _skill_dict(skill)

    def list_skills(self) -> list[dict[str, Any]]:
        """按名称列出全部技能目录（含 disabled/deleted，管理端需要）。"""
        with Session(self.engine) as session:
            rows = session.scalars(
                select(ControlSkill).order_by(ControlSkill.name)
            ).all()
            return [_skill_dict(row) for row in rows]

    def list_versions(self, skill_id: str) -> list[dict[str, Any]]:
        """列出某技能的全部版本元数据，按上传时间倒序。"""
        with Session(self.engine) as session:
            rows = session.scalars(
                select(ControlSkillVersion)
                .where(ControlSkillVersion.skill_id == skill_id)
                .order_by(ControlSkillVersion.uploaded_at.desc())
            ).all()
            return [_version_dict(row) for row in rows]

    def get_version(self, skill_id: str, version: str) -> dict[str, Any]:
        """读取单个版本元数据；不存在抛 `SkillNotFound`。"""
        with Session(self.engine) as session:
            row = session.get(ControlSkillVersion, (skill_id, version))
            if row is None:
                raise SkillNotFound(f"版本不存在：{skill_id}@{version}")
            return _version_dict(row)


class SkillService:
    """管理员技能的上传、审批、激活与分发联动。"""

    def __init__(
        self,
        engine: Engine,
        repo_root: str,
        *,
        require_four_eyes: bool = True,
        max_package_bytes: int = 5_242_880,
        max_unpacked_bytes: int = 20_971_520,
        max_files: int = 256,
        max_file_bytes: int = 2_097_152,
    ) -> None:
        """组装技能存储、包仓库与限制参数。"""
        self.store = SkillStore(engine)
        self.repo = SkillRepository(
            repo_root,
            max_package_bytes=max_package_bytes,
            max_unpacked_bytes=max_unpacked_bytes,
            max_files=max_files,
            max_file_bytes=max_file_bytes,
        )
        self.require_four_eyes = bool(require_four_eyes)

    def upload(self, data: bytes, uploaded_by: str) -> dict[str, Any]:
        """校验并落盘包字节，再登记为待审批版本；包内脚本绝不在此执行。"""
        stored = self.repo.store_package(data)
        result = self.store.create_pending(stored, uploaded_by)
        result.update(
            {
                "name": stored.manifest.name,
                "description": stored.manifest.description,
                "when_to_use": stored.manifest.when_to_use,
            }
        )
        return result

    def approve(
        self,
        skill_id: str,
        version: str,
        *,
        approver: str,
        approved: bool,
        reason: str = "",
    ) -> dict[str, Any]:
        """审批入口；四眼开关由构造参数决定，透传给 `SkillStore.approve`。"""
        return self.store.approve(
            skill_id,
            version,
            approver=approver,
            approved=approved,
            reason=reason,
            require_four_eyes=self.require_four_eyes,
        )

    def activate(self, skill_id: str, version: str) -> dict[str, Any]:
        """激活 approved 版本：先切索引再提交 DB 指针（顺序不可颠倒）。"""
        entry = self.store.activation_entry(skill_id, version)
        # 先切索引：A3 立即看到新版本；随后提交 DB 指针。
        self.repo.activate(entry)
        self.store.commit_activation(skill_id, version)
        return entry

    def disable(self, skill_id: str) -> dict[str, Any]:
        """停用：先从索引移除（立即对 A3 生效），再改数据库状态。"""
        self.repo.remove(skill_id)
        return self.store.disable(skill_id)

    def soft_delete(self, skill_id: str) -> dict[str, Any]:
        """软删：先撤索引，再写 tombstone；版本目录与审批记录保留。"""
        self.repo.remove(skill_id)
        return self.store.soft_delete(skill_id)

    def preview(self, skill_id: str, version: str) -> dict[str, Any]:
        """管理端审阅：读取任意版本内容（不要求已激活）并附审批元数据。"""
        row = self.store.get_version(skill_id, version)
        data = self.repo.read_storage(str(row["storage_key"]))
        data["approval_status"] = row["approval_status"]
        data["uploaded_by"] = row["uploaded_by"]
        return data

    def list_skills(self) -> list[dict[str, Any]]:
        """管理端列表：每个技能附带其全部版本。"""
        skills = []
        for item in self.store.list_skills():
            item = dict(item)
            item["versions"] = self.store.list_versions(item["skill_id"])
            skills.append(item)
        return skills


def _json(payload: dict[str, Any]) -> str:
    """序列化 manifest 为 JSON（保留中文，便于审阅）。"""
    return json.dumps(payload, ensure_ascii=False)


def _load_json(text: str) -> dict[str, Any]:
    """解析 manifest JSON；损坏或非对象时降级为空 dict。"""
    try:
        payload = json.loads(text or "{}")
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


__all__ = [
    "SkillConflict",
    "SkillError",
    "SkillNotFound",
    "SkillSelfApproval",
    "SkillService",
    "SkillStateError",
    "SkillStore",
]
