"""旧日线（``daily_open``）模拟盘黄金路径人工演示（切片 12；US-3.1..3.4）。

研究 → 策略 → 回测 → paper 提议 → 审批 → 撮合 → 归因 → 告警。
通过 HTTP API 驱动 live 后端（X-API-Key 认证），逐段打印证据。

边界（重要）：
- 这是 ``daily_open`` 路径的交互演示，**不是**盘中快照
  （``intraday_snapshot``）验收；盘中账户上运行会被服务端以
  ``paper_mode_conflict`` 拒绝。
- 它只操作本机模拟盘账户，不连接真实券商、不提交真实委托、不修改远端。
- 第一步会创建并内联执行 Agent Run；在配置了 LLM 的环境里这可能产生
  付费调用。因此必须显式设置 ``PAPER_DEMO_ALLOW_LIVE=1`` 与
  ``PAPER_DEMO_ALLOW_LIVE_LLM=1`` 才会运行；Task 14 的自动化验收从不
  调用本脚本。
- 演示可向本机数据库补一条“下一交易日”K 线，仅用于展示；正式回放
  验收请使用只读的 ``scripts/paper_replay_audit.py``。

用法：
    API_KEY=<后端 API_KEY> PAPER_DEMO_ALLOW_LIVE=1 PAPER_DEMO_ALLOW_LIVE_LLM=1 \
        python scripts/paper_e2e_demo.py
"""

from __future__ import annotations

import json
import os
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # backend/ 入路径

BASE = os.environ.get("BACKEND_URL", "http://127.0.0.1:8808/api/v1")
API_KEY = os.environ.get("API_KEY", "")


def _call(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    req = Request(
        f"{BASE}{path}",
        method=method,
        headers={"X-API-Key": API_KEY, "Content-Type": "application/json"},
        data=json.dumps(body or {}).encode() if body is not None else None,
    )
    with urlopen(req) as resp:
        return json.loads(resp.read().decode())


def step(title: str, payload: dict[str, Any]) -> None:
    print(f"\n[{title}]")
    print(json.dumps(payload, ensure_ascii=False, indent=1)[:800])


def ensure_next_day_bar() -> str | None:
    """若审批后下一交易日 bar 缺失（周末/同步滞后），注入演示 bar 并返回日期。"""

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.config import Base, settings
    from app.models.models import DailyKline

    engine = create_engine(settings.DATABASE_URL)
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine)()
    try:
        last = (
            db.query(DailyKline)
            .filter(DailyKline.stock_code == "sh.600000")
            .order_by(DailyKline.date.desc())
            .first()
        )
        if last is None:
            return None
        target = last.date + timedelta(days=1)
        if target <= date.today():
            target = date.today() + timedelta(days=1)  # 下一自然日（演示）
        if (
            db.query(DailyKline)
            .filter(DailyKline.stock_code == "sh.600000", DailyKline.date == target)
            .first()
        ):
            return target.isoformat()
        prev_close = float(last.close)
        db.add(
            DailyKline(
                stock_code="sh.600000",
                date=target,
                open=round(prev_close + 0.05, 2),
                high=round(prev_close + 0.4, 2),
                low=round(prev_close - 0.1, 2),
                close=round(prev_close + 0.25, 2),
                volume=120000,
                amount=(prev_close + 0.25) * 120000,
            )
        )
        db.commit()
        return target.isoformat()
    finally:
        db.close()


def main() -> int:
    if not API_KEY:
        print("缺少 API_KEY 环境变量")
        return 2
    if os.environ.get("PAPER_DEMO_ALLOW_LIVE") != "1":
        print(
            "拒绝运行：这是 live 后端演示。请显式设置 "
            "PAPER_DEMO_ALLOW_LIVE=1；自动化验收请改用只读重放审计。"
        )
        return 2
    if os.environ.get("PAPER_DEMO_ALLOW_LIVE_LLM") != "1":
        print(
            "拒绝运行：演示会内联执行 Agent Run，可能产生付费 LLM 调用。"
            "请显式设置 PAPER_DEMO_ALLOW_LIVE_LLM=1，或使用 fixture 验收。"
        )
        return 2

    mode = _call("GET", "/paper/summary").get("execution_mode")
    if mode != "daily_open":
        print(
            f"拒绝运行：当前账户模式为 {mode!r}；本演示只覆盖 daily_open，"
            "盘中快照请使用 /paper 页面与 Task 14 的闭环测试。"
        )
        return 2

    step("1. 创建 run（策略 + 回测）", {})
    run = _call(
        "POST",
        "/agent-runs",
        {"objective": "生成 ma_cross 策略并回测验证 sh.600000", "execute_inline": True},
    )
    run_id = run["run_id"]
    step("run 已创建", run)

    detail = _call("GET", f"/agent-runs/{run_id}")
    nodes = {s["node"]: s["status"] for s in detail.get("steps", [])}
    step("2. Supervisor 专家执行", {"nodes": nodes})

    approvals = _call("GET", f"/agent-runs/{run_id}/approvals")["approvals"]
    step("3. 模拟盘订单提议（审批卡）", {"approvals": approvals})
    if not approvals:
        print("无审批卡——组合风控未提议订单")
        return 1
    approval_id = approvals[0]["id"]

    decided = _call(
        "POST",
        f"/agent-runs/{run_id}/approvals/{approval_id}/decide",
        {"decision": "approved", "decided_by": "e2e-demo"},
    )
    step("4. 人工审批（一次性窗口）", decided)

    target = ensure_next_day_bar()
    if target:
        print(f"\n[5. 注入演示 bar {target}（下一交易日；周末/同步滞后演示）]")

    summary = _call("POST", "/paper/match")
    step("5. 撮合循环", summary)

    account = _call("GET", "/paper/account")
    step("6. 账户状态（持仓/现金）", account)

    attribution = _call(
        "GET", f"/paper/attribution?start_date={(date.today() - timedelta(days=30)).isoformat()}&end_date={date.today().isoformat()}"
    )
    step("7. 盘后归因", {k: attribution.get(k) for k in ("alpha", "beta", "cost_drag", "benchmark_available")})

    alerts = _call("POST", "/paper/alerts/check")
    step("8. 告警检查", {"created": len(alerts.get("created", []))})

    events = _call("GET", "/paper/events")
    step(
        "9. 事件（append-only，重放审计输入）",
        {
            "order_events": len(events.get("order_events", [])),
            "cash_events": len(events.get("cash_events", [])),
        },
    )
    print("\nE2E 黄金路径完成 ✓")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
