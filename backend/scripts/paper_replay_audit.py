"""模拟盘只读重放审计工具（设计第 8/9 节；US-3.5）。

从 append-only 事件重建账户，并与物化投影比对：
- 现金只由 cash events 重建；
- 已上市/待上市股数、成本池及应收由 fill 与公司行为事件按统一
  ``ledger_seq`` 重建；
- 冻结由订单事件重建；
- 差异超过 0.01 元或股数/成本/冻结/应收不符即失败。

同时回放每个订单的生命周期事件链。通过即输出 PASS。旧日线订单（
``daily_open``）与盘中快照订单（``intraday_snapshot``）共用同一账本和
同一重放逻辑；本工具**只读**，不访问行情供应商，也不会修复、调账或
写入任何行。若输出 FAIL，先停止新的盘中执行并保留数据库，不要用本
工具或任何“修正”脚本直接改账。

用法（在 backend/ 下）：
    python scripts/paper_replay_audit.py
    python scripts/paper_replay_audit.py --database-url sqlite:///D:/tmp/copy.db

``--database-url`` 只应指向临时副本；演练时绝不升级或审计生产库的
未备份副本。退出码 0 = PASS，1 = FAIL/阻碍。
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # backend/ 入路径

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.agent_runtime.paper.ledger import (
    audit_paper_ledger,
    read_account_facts,
    replay_paper_ledger,
)
from app.config import SessionLocal
from app.models.paper_trading import PaperOrderEvent

#: 首事件：旧日线订单从 proposed 开始；盘中订单从 opened/activated 开始。
START_EVENTS = {"proposed", "opened", "activated"}
#: 终态事件；撤单/到期/成交后仍可能追加冻结释放，因此扫描全程。
TERMINAL_EVENTS = {"filled", "rejected", "expired", "cancelled"}
#: ``approved`` is the legacy daily order waiting for its next session;
#: it is in flight, not a broken chain.
IN_FLIGHT_EVENTS = {"proposed", "opened", "activated", "approved"}


def _lifecycle_chains(db) -> tuple[bool, list[tuple[str, str]]]:
    events = db.query(PaperOrderEvent).order_by(PaperOrderEvent.id.asc()).all()
    chains: dict[str, list[PaperOrderEvent]] = {}
    for event in events:
        chains.setdefault(event.order_id, []).append(event)
    broken: list[tuple[str, str]] = []
    for order_id, rows in chains.items():
        seqs = [int(row.seq) for row in rows]
        if seqs != list(range(1, len(seqs) + 1)):
            broken.append((order_id, f"seq 不连续: {seqs}"))
            continue
        names = [row.event_type for row in rows]
        if names[0] not in START_EVENTS:
            broken.append((order_id, f"首事件异常: {names[0]}"))
            continue
        if not (TERMINAL_EVENTS & set(names)) and names[-1] not in IN_FLIGHT_EVENTS:
            broken.append((order_id, f"终态/在途异常: {names[-1]}"))
        print(f"  {order_id}: {' → '.join(names)}")
    return not broken, broken


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only paper-ledger replay audit (never repairs or writes)."
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="Audit an explicit database (normally a temporary copy).",
    )
    args = parser.parse_args(argv)

    engine = None
    if args.database_url:
        engine = create_engine(args.database_url)
        db = sessionmaker(bind=engine, autoflush=False)()
    else:
        db = SessionLocal()
    try:
        replay_ok = True
        try:
            state = replay_paper_ledger(db)
        except Exception as exc:
            # Replay failure (e.g. an unsequenced fill) is an audit failure;
            # never continue with a fabricated state.
            replay_ok = False
            state = None
            print(f"事件重放失败: {exc}")
        try:
            from sqlalchemy import text

            mode = db.execute(
                text(
                    "SELECT execution_mode FROM paper_accounts "
                    "WHERE account_id = 'default'"
                )
            ).scalar()
        except Exception:
            mode = None
        print(f"账户执行模式: {mode or '未知/旧模式'}")
        audit = audit_paper_ledger(db)
        if state is not None:
            print(f"事件重放现金: {state.cash}")
            print(f"事件重放序号: {state.last_ledger_seq}")
            print(f"事件重放应收: {state.receivable}")
            print(f"事件重放冻结: {state.reservations}")
            print(
                "事件重放持仓: "
                f"{state.listed_quantities} pending={state.pending_quantities} "
                f"cost={state.total_costs}"
            )

        facts_ok = True
        try:
            facts = read_account_facts(db, now=datetime.now(timezone.utc))
            print(f"物化现金: {facts.cash} revision={facts.revision}")
        except Exception as exc:  # missing account is reported, never guessed
            # Unreadable account facts are an evidence failure: the run must
            # not report PASS while part of the audit could not be performed.
            facts_ok = False
            print(f"账户事实读取失败: {exc}")

        for difference in audit.differences:
            print(f"  差异: {difference}")
        for blocker in audit.blockers:
            print(f"  阻碍: {blocker}")

        lifecycle_ok, broken = _lifecycle_chains(db)
        print(f"生命周期链完整: {lifecycle_ok}" + (f" 异常: {broken}" if broken else ""))

        all_ok = audit.ok and lifecycle_ok and facts_ok and replay_ok
        print("\n重放审计:", "PASS" if all_ok else "FAIL")
        return 0 if all_ok else 1
    finally:
        db.close()
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
