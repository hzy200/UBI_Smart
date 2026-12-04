"""R2 守卫自测：非 WSL 用例不得真的执行沙箱命令。

`tests/conftest.py` 的 autouse fixture 会把 `WslSandbox._exec` 换成抛错，
这样"本不该碰 WSL 的用例碰了 WSL"会在任何平台当场暴露（而不是只在 Linux CI 上）。
"""

from __future__ import annotations

import pytest

from ubismart.config import Settings
from ubismart.sandbox.wsl_exec import WslSandbox


def test_non_wsl_test_cannot_execute_real_sandbox_command() -> None:
    """未标注 `wsl` 的用例直接调用沙箱执行必须立刻报错。

    守卫 fixture 把 `_exec` 换成抛 `AssertionError` 的实现；断言匹配报错文案，
    证明拦截来自守卫而非其它异常，避免真实 WSL 调用在 CI 外悄悄发生。
    """
    sandbox = WslSandbox(Settings(_env_file=None, wsl_workspace="/ws"))
    with pytest.raises(AssertionError, match="非 WSL 用例"):
        sandbox.run("true")
