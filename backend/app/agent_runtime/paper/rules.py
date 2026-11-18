"""模拟盘确定性规则（规格 v2 决策 21-22；US-3.1/3.2）。

全部为纯函数：给定订单/行情/持仓输入，输出成交决策与费用明细。
无随机、无实时行情、无外部 IO，可确定性重放（US-3.5）。

A 股规则（2023-08-28 后费率）：
- 撮合：日线粒度，审批通过后下一交易日开盘价成交（限价约束）
- T+1：当日买入份额当日不可卖
- 整手：买入必须为 100 股整数倍；卖出允许一次性清仓零股
- 一字板：开=高=低=涨跌停价时不成交（买盘在涨停、卖盘在跌停）
- 涨跌停幅度：主板 10%；创业板(300/301)/科创板(688/689) 20%；主板 ST/*ST
  在 2026-07-06 前为 5%，此后为 10%（按撮合日期重放）
- 费用：佣金 0.025%（最低 5 元，双边）+ 卖出印花税 0.05% + 过户费 0.001%（双边）
- 审批一次性窗口：仅对下一个撮合窗口有效，窗口过即失效
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from app.agent_runtime.paper.money import estimate_fees

# A 股费用常量（2023-08-28 后费率）。盘中执行使用 money.estimate_fees
# 的 Decimal 版本；以下 float 常量保留给历史日线兼容入口。
COMMISSION_RATE = 0.00025  # 佣金 0.025%
MIN_COMMISSION = 5.0  # 最低佣金 5 元
STAMP_TAX_RATE = 0.0005  # 印花税 0.05%（仅卖出）
TRANSFER_FEE_RATE = 0.00001  # 过户费 0.001%（双边）

LOT_SIZE = 100  # 一手 100 股


@dataclass(frozen=True)
class Fees:
    commission: float
    stamp_tax: float
    transfer_fee: float

    @property
    def total(self) -> float:
        return round(self.commission + self.stamp_tax + self.transfer_fee, 4)


@dataclass(frozen=True)
class Bar:
    date: str
    open: float
    high: float
    low: float
    close: float
    volume: float | None = None
    suspended: bool = False
    is_st: bool | None = None


@dataclass(frozen=True)
class MatchDecision:
    fill: bool
    reason: str
    fill_price: float | None = None
    fees: Fees | None = None


RISK_WARNING_MAIN_BOARD_10_PCT_FROM = date(2026, 7, 6)


def price_limit_pct(
    stock_code: str,
    stock_name: str | None = None,
    *,
    as_of: date | None = None,
) -> float:
    """返回指定时点的 A 股涨跌停幅度。

    2026-07-06 起，上交所/深交所主板风险警示股票（ST/*ST）由 5% 调整为
    10%；创业板、科创板仍按 20% 板块规则执行。显式传入 ``as_of`` 才能
    对历史回测重放当时的规则，未传入时使用当前日期。
    """
    name = (stock_name or "").upper()
    code = stock_code.split(".")[-1]
    if code.startswith(("300", "301", "688", "689")):
        return 0.20
    if "ST" in name:
        effective_date = as_of or date.today()
        return 0.10 if effective_date >= RISK_WARNING_MAIN_BOARD_10_PCT_FROM else 0.05
    return 0.10


def compute_fees(side: str, notional: float) -> Fees:
    """旧日线费用入口：在兼容边界把 float 归一为 Decimal 后转回 float。

    新的盘中执行路径必须直接使用 ``money.estimate_fees`` 并保持 Decimal；
    这里只服务既有调用方，转换结果不得回流到资金计算。
    """
    if notional <= 0:
        # Historical entry tolerated a zero notional; keep the old shape.
        return Fees(
            commission=MIN_COMMISSION,
            stamp_tax=0.0,
            transfer_fee=0.0,
        )
    precision = estimate_fees(side, Decimal(str(notional)), 1)
    return Fees(
        commission=float(precision.commission),
        stamp_tax=float(precision.stamp_tax),
        transfer_fee=float(precision.transfer_fee),
    )


def validate_order(side: str, quantity: int) -> str | None:
    """订单合法性。返回错误信息；None 表示合法。

    买入必须为 100 股整数倍；卖出必须为正（允许一次性清仓零股）。
    """
    if quantity <= 0:
        return "数量必须为正"
    if side == "buy" and quantity % LOT_SIZE != 0:
        return f"买入数量必须为 {LOT_SIZE} 的整数倍"
    return None


def available_to_sell(position_quantity: int, bought_today_quantity: int) -> int:
    """T+1：当日买入的份额当日不可卖。"""
    return max(0, position_quantity - bought_today_quantity)


def match_order(
    *,
    side: str,
    quantity: int,
    limit_price: float | None,
    bar: Bar,
    prev_close: float,
    limit_pct: float,
) -> MatchDecision:
    """对下一交易日开盘撮合。返回成交或拒绝决策（含原因与费用）。

    - 一字板（开=高=低=涨跌停价）：买盘在涨停不成交、卖盘在跌停不成交
    - 限价约束：买单开盘价 ≤ 限价；卖单开盘价 ≥ 限价
    """
    if bar.suspended or bar.volume == 0:
        return MatchDecision(fill=False, reason="停牌或无成交量，禁止成交")
    limit_up = round(prev_close * (1 + limit_pct), 4)
    limit_down = round(prev_close * (1 - limit_pct), 4)
    one_word = bar.open == bar.high == bar.low
    if side == "buy" and one_word and bar.open >= limit_up:
        return MatchDecision(fill=False, reason="一字涨停，买单无法成交")
    if side == "sell" and one_word and bar.open <= limit_down:
        return MatchDecision(fill=False, reason="一字跌停，卖单无法成交")
    if side == "buy" and limit_price is not None and bar.open > limit_price:
        return MatchDecision(
            fill=False, reason=f"开盘价高于限价（{bar.open} > {limit_price}）"
        )
    if side == "sell" and limit_price is not None and bar.open < limit_price:
        return MatchDecision(
            fill=False, reason=f"开盘价低于限价（{bar.open} < {limit_price}）"
        )
    fill_price = round(bar.open, 4)
    notional = round(fill_price * quantity, 4)
    fees = compute_fees(side, notional)
    return MatchDecision(fill=True, reason="成交", fill_price=fill_price, fees=fees)


def window_expired(approval_date: str, trade_date: str) -> bool:
    """一次性撮合窗口：仅当 trade_date 严格晚于审批日才有效。

    窗口过后（含同日）订单过期；停牌/节假日不成交也不延长有效期。
    """
    return trade_date <= approval_date
