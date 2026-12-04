"""秘密文件读保护。

写保护（write_policy）解决“不要覆盖密钥”；这里解决“不要把密钥读进模型
上下文”。默认拒绝 `.env`、私钥与证书；`.env.example` 等模板放行，因为
它们本来就是给人看的。

这是模式匹配的 best-effort 防线，不是内核级隔离。shell 的越界/变量升级
仍由 `sandbox/policy.py` 负责。
"""

from __future__ import annotations

import fnmatch
import posixpath

from ubismart.config import DEFAULT_READ_DENY_GLOBS

_ALLOWED_OVERRIDES = (
    ".env.example",
    ".env.sample",
    ".env.template",
)


def _normalize(path: str) -> str:
    """统一成 POSIX 相对路径：反斜杠转 `/`、去 `./` 前缀、normpath 归一。

    归一化只用于**匹配**，不改变真实读取路径；目的是让 Windows/WSL
    两种写法与默认 glob 在同一坐标系下比较。
    """
    text = str(path).strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return posixpath.normpath(text).lstrip("/")


def _matches(path: str, glob: str) -> bool:
    """按 glob 匹配；含 `/` 的规则匹配整条路径，否则只匹配 basename。

    这样 `.env` 这类 basename 规则能命中任意目录下的同名文件，而
    `**/.aws/**` 这类路径规则仍按相对路径整体比较。
    """
    # fnmatch 的 `*` 本身就能跨 `/`；`**/x` 与 `x/**` 因此都能直接匹配。
    # 不再对 `/**` 做字面前缀特判 —— 那会让 `**/.aws/**` 这类规则永远失效。
    if "/" in glob:
        return fnmatch.fnmatch(path, glob)
    return fnmatch.fnmatch(path.rsplit("/", 1)[-1], glob)


def _globs(extra_globs: str = "") -> list[str]:
    """合并默认与用户追加的读拒绝 glob，按逗号拆分并去空白。

    默认值只能收紧不能放宽（见 security/AGENTS.md），额外规则来自
    `AGENT_READ_DENY_GLOBS`，两者取并集。
    """
    values = [
        item.strip()
        for item in str(DEFAULT_READ_DENY_GLOBS).split(",")
        if item.strip()
    ]
    values.extend(
        item.strip()
        for item in str(extra_globs or "").split(",")
        if item.strip()
    )
    return values


def protected_read_reason(
    path: str, extra_globs: str = ""
) -> str | None:
    """判断路径是否属于秘密文件读保护，命中时返回可读原因。

    在把文件内容交给模型前调用：命中即应拒绝读取或改为人工确认，
    避免把密钥送进模型上下文。模板文件（`.env.example` 等）放行，
    因为它们本来就是给人看的。

    参数:
        path: 待读取路径，允许 Windows 或 POSIX 写法。
        extra_globs: 逗号分隔的额外拒绝 glob（来自配置）。

    返回:
        命中时返回含规则名的中文原因；否则返回 None。
    """
    normalized = _normalize(path)
    if not normalized:
        return None
    basename = normalized.rsplit("/", 1)[-1]
    if basename in _ALLOWED_OVERRIDES:
        return None
    for glob in _globs(extra_globs):
        if _matches(normalized, glob):
            return (
                f"{normalized} 命中秘密文件读保护（{glob}）。"
                "如需检查配置，请读取对应的 .example/.sample 模板，"
                "或由管理员调整 AGENT_READ_DENY_GLOBS。"
            )
    return None


def is_protected_read_path(path: str, extra_globs: str = "") -> bool:
    """`protected_read_reason` 的布尔封装，供只需判断是否拒绝的调用方使用。"""
    return protected_read_reason(path, extra_globs) is not None


# 用词法提示兜住「glob 形状」的读取：`cat .env*` / `cat *.key` 的参数没有
# 精确命中某个受保护 glob（因为 `*` 是 shell 展开前的字面量），但显然在
# 指向秘密文件。这里只做保守提示，命中后由策略升级为人工确认，不直接拒绝。
_SECRET_HINTS = (
    ".env",
    ".key",
    ".pem",
    ".p12",
    ".pfx",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "credentials",
    "service-account",
    "service_account",
    ".tfstate",
    ".jks",
    ".keystore",
    ".gpg",
    ".aws",
    ".kube",
    "gcloud",
)


def might_reference_secret(path: str) -> bool:
    """字面量或通配符形状是否**可能**指向秘密文件。

    仅用于 shell 命令参数的升级判断：`cat .env*`、`cat *.key` 这类写法
    在 shell 展开前无法精确匹配，但前缀/扩展名已经暴露了意图。
    模板文件（`.env.example` 等）仍然放行。
    """
    normalized = _normalize(path)
    if not normalized:
        return False
    if normalized.rsplit("/", 1)[-1] in _ALLOWED_OVERRIDES:
        return False
    return any(hint in normalized for hint in _SECRET_HINTS)
