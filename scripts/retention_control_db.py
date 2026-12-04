"""控制面保留期清理：默认只预览，必须显式 --confirm 才删除。

    python scripts/retention_control_db.py --dry-run
    python scripts/retention_control_db.py --confirm

只处理**可再生的运维索引/汇总**：

- `control_usage_events` 超过 N 天的每次 run 快照；
- `control_auth_events` 超过 N 天的认证事件；
- `control_audit_index` 超过 N 天的审计索引（原始 JSONL 审计不动）；
- 每个租户保留最近 M 条站内通知，其余才删除。

不触碰 `control_users`、`control_sessions`、`control_runs`、工作区、
审计原始文件或任何账号记录。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from sqlalchemy import text  # noqa: E402

from ubismart.control.store import ControlStore  # noqa: E402
from ubismart.control.write_guard import confirmed_writes  # noqa: E402


def _cutoff(days: int) -> str:
    """计算 N 天前的 UTC 截止时间（ISO 秒级），作为删除分界。"""
    return (
        datetime.now(UTC) - timedelta(days=max(0, int(days)))
    ).isoformat(timespec="seconds")


def _counts(conn, *, usage_cutoff: str, auth_cutoff: str, audit_cutoff: str) -> dict:
    """只读统计三类可回收索引在截止时间之前的行数（dry-run 用）。"""
    return {
        "usage_events": int(
            conn.execute(
                text(
                    "SELECT COUNT(*) FROM control_usage_events "
                    "WHERE ts < :cutoff"
                ),
                {"cutoff": usage_cutoff},
            ).scalar()
            or 0
        ),
        "auth_events": int(
            conn.execute(
                text(
                    "SELECT COUNT(*) FROM control_auth_events "
                    "WHERE ts < :cutoff"
                ),
                {"cutoff": auth_cutoff},
            ).scalar()
            or 0
        ),
        "audit_index": int(
            conn.execute(
                text(
                    "SELECT COUNT(*) FROM control_audit_index "
                    "WHERE ts < :cutoff"
                ),
                {"cutoff": audit_cutoff},
            ).scalar()
            or 0
        ),
    }


def _notification_count(conn, keep: int) -> int:
    """统计每租户超过 `keep` 条的通知数（按创建时间倒序排名）。"""
    return int(
        conn.execute(
            text(
                "SELECT COUNT(*) FROM ("
                "  SELECT ROW_NUMBER() OVER ("
                "    PARTITION BY tenant "
                "    ORDER BY created_at DESC, id DESC"
                "  ) AS rn FROM control_notifications"
                ") ranked WHERE rn > :keep"
            ),
            {"keep": max(0, int(keep))},
        ).scalar()
        or 0
    )


def _apply(conn, *, usage_cutoff: str, auth_cutoff: str, audit_cutoff: str, keep: int) -> dict:
    """执行删除并返回各表删除行数；只碰可再生索引与超额通知。"""
    deleted = {}
    for table, cutoff in (
        ("control_usage_events", usage_cutoff),
        ("control_auth_events", auth_cutoff),
        ("control_audit_index", audit_cutoff),
    ):
        deleted[table] = int(
            conn.execute(
                text(f"DELETE FROM `{table}` WHERE ts < :cutoff"),
                {"cutoff": cutoff},
            ).rowcount
            or 0
        )
    deleted["control_notifications"] = int(
        conn.execute(
            text(
                "DELETE FROM control_notifications WHERE id IN ("
                "  SELECT id FROM ("
                "    SELECT id, ROW_NUMBER() OVER ("
                "      PARTITION BY tenant "
                "      ORDER BY created_at DESC, id DESC"
                "    ) AS rn FROM control_notifications"
                "  ) ranked WHERE rn > :keep"
                ")"
            ),
            {"keep": max(0, int(keep))},
        ).rowcount
        or 0
    )
    return deleted


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：默认 dry-run 只预览；`--confirm` 才删除。

    退出码：0 成功；2 参数冲突或缺少 URL。
    """
    parser = argparse.ArgumentParser(description="控制面保留期清理")
    parser.add_argument(
        "--url", default=os.environ.get("AGENT_CONTROL_DB_URL", "")
    )
    parser.add_argument("--usage-days", type=int, default=180)
    parser.add_argument("--auth-days", type=int, default=180)
    parser.add_argument("--audit-days", type=int, default=365)
    parser.add_argument("--notifications-keep", type=int, default=200)
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="真正执行删除；没有该参数时只预览",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="显式预览（默认行为；不能与 --confirm 同用）",
    )
    args = parser.parse_args(argv)
    if args.dry_run and args.confirm:
        print("--dry-run 与 --confirm 不能同时使用", file=sys.stderr)
        return 2
    url = str(args.url or "").strip()
    if not url:
        print("必须提供 --url 或设置 AGENT_CONTROL_DB_URL", file=sys.stderr)
        return 2

    usage_cutoff = _cutoff(args.usage_days)
    auth_cutoff = _cutoff(args.auth_days)
    audit_cutoff = _cutoff(args.audit_days)
    store = ControlStore(url, auto_create=False)
    try:
        with store.engine.connect() as conn:
            counts = _counts(
                conn,
                usage_cutoff=usage_cutoff,
                auth_cutoff=auth_cutoff,
                audit_cutoff=audit_cutoff,
            )
            counts["notifications"] = _notification_count(
                conn, args.notifications_keep
            )
        if not args.confirm:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "dry_run": True,
                        "cutoffs": {
                            "usage": usage_cutoff,
                            "auth": auth_cutoff,
                            "audit": audit_cutoff,
                        },
                        "counts": counts,
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        with confirmed_writes(
            actor="retention-control-db",
            action="apply retention",
            source="cli",
        ):
            with store.engine.begin() as conn:
                deleted = _apply(
                    conn,
                    usage_cutoff=usage_cutoff,
                    auth_cutoff=auth_cutoff,
                    audit_cutoff=audit_cutoff,
                    keep=args.notifications_keep,
                )
    finally:
        store.close()
    print(
        json.dumps(
            {"ok": True, "dry_run": False, "deleted": deleted},
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
