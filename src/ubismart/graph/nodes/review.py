"""review 节点：一步做完、验证通过后，对本次改动做一遍代码审查。

为什么在 verify 之后
--------------------

`verify` 跑的是项目自己的测试，它回答的是「行为对不对」。但**测试通过 ≠ 代码正确**
（原 IMPROVEMENT_PLAN 的 P1-6；文件已归档，去向见 `docs/archive/README.md`）：
调试残留、被改弱的断言、语法坏掉的分支、
往 `.agent/` 里写东西，这些都可以让测试全绿。所以质量需要第二道关 —— 这就是它。

与 verify 的关系是**串行**，不是替代：verify 失败先走 repair/replan，通过了才轮到
审查。两者共用同一份修复预算（`retry`），额度耗尽一律去 replan「换一种做法」。
共用而不是各给一份，是因为独立计数器会让 `estimate_recursion_limit` 多一层乘积 ——
而那个公式历史上已经算歪过三次（见 `graph/build.py`）。代价写在下面的取舍里。

取舍：共用预算意味着 review 会与 verify 争额度
----------------------------------------------

最坏情形是 verify 连失败 3 次吃光预算，随后通过、却又被 review 拦下 —— 这时本步
已经没有修复额度，直接进 replan。这不是漏网：`replan` 认识 review 的阻断
（见 `nodes/replan.py::_blocking_failure`），会带着审查发现去换做法，而它自己也有
硬性上限，所以环仍然收敛。反过来「review 占满额度后 verify 再失败」同理。

代价是明确的：**一个步骤里，验证与审查共享同一份修复机会**。要各给一份，
就得重推 `estimate_recursion_limit` 并同步它那条独立复算的测试。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from langchain_core.runnables import RunnableConfig

from ubismart.graph.state import AgentState
from ubismart.sandbox.wsl_exec import WslSandbox, resolve_workspace
from ubismart.tools.review import (
    WARNING,
    ReviewFinding,
    ReviewResult,
    run_review,
)


def findings_signature(findings: list[dict[str, Any]]) -> str:
    """把 blocking findings 压成稳定签名，用于「同一问题反复出现」检测。

    只取结构字段（rule/location/message），排序后拼接；message 里可能带
    文件路径但不含时间戳，足以区分「同一个问题」与「换了一个问题」。
    """
    parts = sorted(
        f"{item.get('rule', '')}|{item.get('location', '')}|"
        f"{item.get('message', '')}"
        for item in findings
        if str(item.get("severity", "")) == "blocking"
    )
    return "\n".join(parts)[:2_000]


def make_review_node(
    sandbox: WslSandbox,
    root: str | None = None,
) -> Callable[[AgentState, RunnableConfig], dict[str, Any]]:
    """root 的传法与 verify 完全一致：工作区由**本次运行的 settings** 决定，
    沙箱自己那份未必带 `--workspace` 覆盖，让它自己推会退回 $HOME。
    """
    root = root or resolve_workspace(sandbox.settings, sandbox)

    def review(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
        """图节点入口：跑确定性审查并把结果、水位线与失败签名写回状态。

        读 `dirty`、`review_watermark`、`shell_mutated_paths`；写 `review`、
        `review_watermark`、`review_failure_signature` 与
        `review_same_failure_count`。环境异常记 `warned` 且不推进水位线；
        shell 改过但无快照的文件追加可见告警。
        """
        # 没改动就没什么可审的。与 verify 的短路条件一致，但多一层开关：
        # 审查是"第二道关"，关掉它不影响主流程的正确性。
        if not sandbox.settings.review_enabled or not state.get("dirty"):
            return {"review": {}}

        watermark = str(state.get("review_watermark") or "")
        try:
            result = run_review(
                sandbox,
                root,
                watermark=watermark,
                lint_blocking=sandbox.settings.review_lint_blocking,
            )
        except Exception as exc:  # noqa: BLE001 - 审查环境异常不拖垮整轮
            # 不推进水位线：下次还能重审这批文件。用 warned 而不是 clean，
            # 与「审查没跑起来 ≠ 审查通过」保持一致。
            result = ReviewResult(
                status="warned",
                findings=[
                    ReviewFinding(
                        severity=WARNING,
                        rule="review-environment",
                        message=(
                            f"审查未执行：{type(exc).__name__}: {exc}"
                        ),
                    )
                ],
                watermark=watermark,
                summary="审查环境异常，本次没有完成代码审查。",
            )
        shell_paths = [
            str(path)
            for path in (state.get("shell_mutated_paths") or [])
            if str(path)
        ]
        if shell_paths:
            result.findings.append(
                ReviewFinding(
                    severity=WARNING,
                    rule="shell-mutation-unreviewed",
                    location=", ".join(shell_paths[:10]),
                    message=(
                        f"{len(shell_paths)} 个文件由 shell 修改，"
                        "没有快照可供逐行审查；请人工确认 git diff。"
                    ),
                )
            )
            if result.status == "clean":
                result.status = "warned"
            result.summary = (
                result.summary + "；另含经 shell 修改、未纳入快照审查的文件"
            ).strip("；")
        payload = result.model_dump()
        signature = (
            findings_signature(payload.get("findings") or [])
            if result.blocked
            else ""
        )
        previous = str(state.get("review_failure_signature") or "")
        if signature and signature == previous:
            count = int(state.get("review_same_failure_count", 0)) + 1
        elif signature:
            count = 1
        else:
            count = 0
        return {
            "review": payload,
            "review_watermark": result.watermark,
            "review_failure_signature": signature,
            "review_same_failure_count": count,
        }

    return review
