"""场景化评测任务的定义完整性（P4）。

不需要 WSL/模型：直接在宿主 Python 上跑 unittest。
每个任务必须满足：种子失败、参考解通过；否则任务本身会制造假阳性/假阴性。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

EVAL_DIR = Path(__file__).resolve().parents[1] / "eval"
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

from tasks_scenario import SCENARIO_TASKS  # noqa: E402

from ubismart.scenarios import profile_ids  # noqa: E402


def _materialize(task, root: Path, *, reference: bool) -> None:
    """把任务源码/测试（可选参考解）写入给定根目录。"""
    files = {**task.sources, **task.tests, **task.hidden_tests}
    if reference:
        files.update(task.reference)
    for relpath, content in files.items():
        target = root / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _run(root: Path) -> subprocess.CompletedProcess[str]:
    """在根目录运行 unittest discover 并返回进程结果。"""
    return subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-v"],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def test_scenario_ids_and_profiles_are_valid() -> None:
    """场景任务 id 唯一、场景合法且带隐藏测试/参考解。"""
    ids = [task.id for task in SCENARIO_TASKS]
    assert len(ids) == len(set(ids))
    valid = set(profile_ids())
    for task in SCENARIO_TASKS:
        assert task.scenario in valid
        assert task.hidden_tests, f"{task.id} 缺少隐藏测试"
        assert task.reference, f"{task.id} 缺少参考解"


@pytest.mark.parametrize(
    "task", SCENARIO_TASKS, ids=[task.id for task in SCENARIO_TASKS]
)
def test_seed_fails_and_reference_passes(task, tmp_path: Path) -> None:
    """种子失败、参考解通过，避免假阳/假阴。"""
    seed_root = tmp_path / "seed"
    seed_root.mkdir()
    _materialize(task, seed_root, reference=False)
    seed = _run(seed_root)
    assert seed.returncode != 0, (
        f"{task.id} 种子状态就通过（假阳性）\n{seed.stdout}\n{seed.stderr}"
    )

    ref_root = tmp_path / "reference"
    ref_root.mkdir()
    _materialize(task, ref_root, reference=True)
    reference = _run(ref_root)
    assert reference.returncode == 0, (
        f"{task.id} 参考解未通过（假阴性）\n{reference.stdout}\n{reference.stderr}"
    )
