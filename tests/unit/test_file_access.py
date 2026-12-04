"""FileAccess 协议：只读三工具不直接依赖 WSL 路径。"""

from __future__ import annotations

from types import SimpleNamespace

from ubismart.execution.file_access import FileAccess, SandboxFileAccess


class FakeFs:
    """内存文件系统桩：模拟目录树与只读三工具所需接口。"""

    root = "/ws"

    def __init__(self) -> None:
        """初始化固定的目录树。"""
        self.tree = {
            "/ws": [("d", "src"), ("f", "README.md")],
            "/ws/src": [("f", "main.py"), ("d", "pkg"), ("l", "link")],
            "/ws/src/pkg": [("f", "util.py")],
        }

    def lexical(self, path: str) -> str:
        """把相对路径规范成 /ws 下的绝对路径；空/点归为根。"""
        if path in ("", "."):
            return "/ws"
        if path.startswith("/"):
            return path
        return f"/ws/{path}"

    def stat(self, path: str):
        """返回存在的文件信息桩。"""
        return SimpleNamespace(exists=True, size=1, real_path=path)

    def read_text(self, path: str, *, max_bytes: int) -> str:
        """返回路径与字节上限拼接串，便于断言透传。"""
        return f"{self.lexical(path)}:{max_bytes}"

    def list_dir(self, path: str, *, max_depth: int = 1, limit: int = 200):
        """按目录返回条目并截断到 limit。"""
        return list(self.tree.get(self.lexical(path), []))[:limit]


def test_sandbox_adapter_matches_protocol() -> None:
    """Sandbox 适配器满足 FileAccess 协议，lexical/read/list 透传正确。"""
    access = SandboxFileAccess(FakeFs(), "/ws")
    assert isinstance(access, FileAccess)
    assert access.lexical("src/main.py") == "/ws/src/main.py"
    assert access.read_text("src/main.py", max_bytes=10) == "/ws/src/main.py:10"
    assert access.list_dir("src") == [
        ("f", "main.py"),
        ("d", "pkg"),
        ("l", "link"),
    ]


def test_find_files_does_not_follow_symlinks_and_respects_limit() -> None:
    """find_files 按 glob 匹配、不跟随符号链接并遵守 limit；空模式返回空。"""
    access = SandboxFileAccess(FakeFs(), "/ws")
    assert access.find_files("*.py") == ["src/main.py", "src/pkg/util.py"]
    assert access.find_files("*.py", limit=1) == ["src/main.py"]
    assert access.find_files("README*") == ["README.md"]
    assert access.find_files("") == []
