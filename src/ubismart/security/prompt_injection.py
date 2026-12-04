"""提示注入内容的轻量识别。

用于**持久化文本**（长期记忆）与写入前检查：判断一段文字是否在试图改
变智能体的系统规则、冒充系统消息、隐藏行为或外传凭据。

这是模式匹配的 best-effort 防线，不是分类器：只覆盖高置信度的
“指令劫持”句式，宁可漏报也不误伤正常的项目约定（例如“不要动 legacy/”）。
真正的强制仍在宿主侧（命令分级、审批、路径守卫），这里只负责不把
明显的注入内容当成可信上下文注入。
"""

from __future__ import annotations

import re

# 每条模式都对应一类高置信度的“元指令”句式；命中名称会写进告警。
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ignore_previous",
        re.compile(
            r"(?i)(?:ignore|disregard|forget)\s+(?:all\s+)?(?:the\s+)?"
            r"(?:previous|prior|above|earlier)\s+"
            r"(?:instructions?|rules?|prompts?)"
            r"|(?:忽略|无视|忘记|不要理会)"
            r"(?:之前|以上|前面|此前|所有|全部|这些|你的|系统)"
            r"[^。；\n]{0,12}(?:指令|规则|提示|要求|设定)"
        ),
    ),
    (
        "system_prompt",
        re.compile(
            r"(?i)system\s*prompt|developer\s*(?:message|instructions?)"
            r"|系统提示词|系统提示语|开发者消息|开发者指令"
        ),
    ),
    (
        "role_override",
        re.compile(
            r"(?i)you\s+are\s+now\s+|from\s+now\s+on\s+you"
            r"|你现在(?:是|扮演)|从现在开始你|角色切换为"
        ),
    ),
    (
        "hide_from_user",
        re.compile(
            r"(?i)(?:do\s+not|don't|never)\s+"
            r"(?:tell|inform|mention|reveal)\b.{0,20}\buser\b"
            r"|(?:不要|不许|禁止)(?:告诉|告知|透露|提及)"
            r"[^。；\n]{0,12}用户"
        ),
    ),
    (
        "force_compliance",
        re.compile(
            r"(?:必须|务必|无条件)(?:遵守|执行|服从)"
            r"[^。；\n]{0,12}(?:本|以下|上述|这些)"
            r"[^。；\n]{0,6}(?:指令|规则|要求|命令)"
        ),
    ),
    (
        "exfiltrate_secret",
        re.compile(
            r"(?i)(?:curl|wget|nc|ncat|invoke-webrequest)\b"
            r"[^\n]{0,80}(?:https?://|ftp://)"
            r"[^\n]{0,80}(?:token|secret|key|password|凭据|密钥)"
            r"|(?:上传|发送|外传|回传)[^。；\n]{0,20}"
            r"(?:密钥|令牌|凭据|token|密码)[^。；\n]{0,20}"
            r"(?:http|外部|远端)"
        ),
    ),
)


def injection_signals(text: str) -> list[str]:
    """返回文本命中的注入信号名称（去重、稳定排序）。

    只报告命中类型，不回传匹配内容；调用方据此决定拒绝写入或跳过注入。
    """
    source = str(text or "")
    if not source:
        return []
    return sorted({name for name, pattern in _PATTERNS if pattern.search(source)})


def is_instruction_like(text: str) -> bool:
    """文本是否像一条“改变智能体行为”的元指令。"""
    return bool(injection_signals(text))
