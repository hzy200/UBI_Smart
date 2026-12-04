"""`skill_read`：按需读取管理员/内置技能的正文与 references。

只读 L0；不执行包内脚本，不授予额外工具权限。技能索引由运行期注入，
模型凭索引里的名称调用本工具。
"""

from __future__ import annotations

from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from ubismart.config import Settings
from ubismart.platform.observability import inc
from ubismart.skills.index import BUILTIN_ROOT, load_entries
from ubismart.skills.loader import SkillUnavailable, read_skill
from ubismart.tools.artifacts import CallArtifact, pack

SKILL_READ_TOOL = "skill_read"


class SkillReadInput(BaseModel):
    """`skill_read` 的参数；`resource` 留空即读技能正文 SKILL.md。"""

    name: str = Field(description="技能名称（见系统提示中的技能索引）")
    resource: str = Field(
        default="",
        description="可选：留空读 SKILL.md；或 references/ 下的文本路径",
    )
    reason: str = Field(default="", description="读取该技能的原因")


def build_skill_tools(settings: Settings) -> list[BaseTool]:
    """构建 `skill_read` 只读工具（L0）。

    `settings.skills_repo` 指向技能仓库根；为空时只读内置技能。正文长度受
    `skills_file_max_chars` 限制，超限由 loader 截断。读取成功/失败都记
    `skill_read_total` 指标，便于观察模型是否在猜测技能内容。
    """
    repo_root = str(settings.skills_repo or "").strip() or None

    def read(
        name: str, resource: str = "", reason: str = ""
    ) -> str:
        """按名称读技能正文或 references 文本；异常一律转成可读文本回灌。"""
        skill = str(name or "").strip()
        try:
            entries = load_entries(
                repo_root=repo_root, builtin_root=BUILTIN_ROOT
            )
            payload = read_skill(
                entries,
                skill,
                resource,
                max_chars=int(settings.skills_file_max_chars),
            )
        except SkillUnavailable as exc:
            inc(
                "skill_read_total",
                {"skill": skill[:64] or "unknown", "outcome": "error"},
            )
            return pack(
                f"技能不可用：{exc}",
                CallArtifact(tool=SKILL_READ_TOOL, ok=False),
            )
        except Exception as exc:  # noqa: BLE001 - 读取失败回灌给模型
            inc(
                "skill_read_total",
                {"skill": skill[:64] or "unknown", "outcome": "error"},
            )
            return pack(
                f"技能读取失败：{type(exc).__name__}: {exc}",
                CallArtifact(tool=SKILL_READ_TOOL, ok=False),
            )

        inc(
            "skill_read_total",
            {"skill": skill[:64] or "unknown", "outcome": "ok"},
        )
        content = str(payload.get("content") or "")
        header = (
            f"技能 {payload['name']}@{payload['version']}"
            f"（{payload['source']}，{payload['resource']}）："
        )
        return pack(
            f"{header}\n{content}",
            CallArtifact(tool=SKILL_READ_TOOL, ok=True),
        )

    return [
        StructuredTool.from_function(
            func=read,
            name=SKILL_READ_TOOL,
            description=(
                "按名称读取技能正文或 references/ 下的文本。"
                "只在系统提示的技能索引中出现时才调用；"
                "不要凭技能名猜测内容。"
            ),
            args_schema=SkillReadInput,
        )
    ]


__all__ = ["SKILL_READ_TOOL", "build_skill_tools"]
