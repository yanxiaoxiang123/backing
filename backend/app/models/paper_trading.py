"""模拟盘持久化模型（规格 v2 决策 21-23；盘中交易设计第 8 节）。

订单/成交/资金流水/公司行为为 append-only 事件（可重放审计）；账户与持仓
为物化投影。所有金融金额使用 ``Numeric(20,4)``/Decimal，禁止二进制浮点。

盘中新增事实：订单人工授权、现金/股份冻结、风险检查、行情证据、公司行为
权益与事件、权益快照、按版本保存的风险设置。旧日线订单回填
``source='agent'`` 与 ``execution_mode='daily_open'``，历史经济事实不重算。
"""

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.sql import func

from app.config import Base

EXECUTION_MODES = "('daily_open', 'intraday_snapshot')"
ORDER_SOURCES = "('agent', 'manual')"
ORDER_TYPES = "('limit')"
ORDER_STATUSES = (
    "('pending_approval', 'approved', 'rejected', 'expired', 'filled', 'cancelled', 'open')"
)
SIDES = "('buy', 'sell')"
ORDER_EVENT_TYPES = (
    "('proposed', 'approved', 'rejected', 'expired', 'cancelled', 'filled', "
    "'opened', 'activated', 'authorization_consumed', 'reservation_released')"
)
CASH_EVENT_TYPES = "('deposit', 'buy', 'sell', 'fee', 'dividend')"
AUTHORIZATION_STATUSES = "('active', 'consumed', 'expired', 'revoked')"
RESERVATION_STATUSES = "('active', 'released')"
RISK_CHECK_STAGES = "('preview', 'propose', 'activation', 'approve', 'pre_fill', 'fill')"
CORPORATE_ACTION_TYPES = "('cash_dividend', 'bonus')"
CORPORATE_ACTION_STAGES = "('entitlement', 'ex_date_receivable', 'cash_settled', 'shares_listed')"
EQUITY_SNAPSHOT_KINDS = "('intraday', 'daily_close')"
RISK_SETTING_SCOPES = "('account', 'security')"

OPEN_INTRADAY_ORDER_PREDICATE = (
    "execution_mode = 'intraday_snapshot' AND status = 'open'"
)


class PaperAccount(Base):
    """模拟盘账户（默认单账户，物化投影；现金可由事件重放重建）。"""

    __tablename__ = "paper_accounts"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(String(32), unique=True, nullable=False, index=True)
    cash = Column(Numeric(20, 4), nullable=False, default=0)
    initial_cash = Column(Numeric(20, 4), nullable=False, default=1_000_000)
    execution_mode = Column(
        String(20), nullable=False, default="daily_open", server_default=text("'daily_open'")
    )
    paused = Column(Boolean, nullable=False, default=False, server_default=text("0"))
    #: Increments only on trading, freeze, settings, mode, pause or equity changes.
    revision = Column(Integer, nullable=False, default=0, server_default=text("0"))
    #: Account-wide monotonic sequence shared by fills and corporate-action stages.
    ledger_seq = Column(Integer, nullable=False, default=0, server_default=text("0"))
    risk_settings_version = Column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    #: Accounting start for the intraday engine; NULL means "legacy only".
    ledger_start_at = Column(DateTime, nullable=True)
    engine_status_json = Column(JSON, nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint(f"execution_mode IN {EXECUTION_MODES}", name="ck_paper_accounts_mode"),
        CheckConstraint("cash >= 0", name="ck_paper_accounts_cash_nonneg"),
        CheckConstraint("initial_cash >= 0", name="ck_paper_accounts_initial_nonneg"),
        CheckConstraint("revision >= 0", name="ck_paper_accounts_revision_nonneg"),
        CheckConstraint("ledger_seq >= 0", name="ck_paper_accounts_ledger_seq_nonneg"),
        CheckConstraint("risk_settings_version >= 0", name="ck_paper_accounts_settings_version_nonneg"),
    )


class PaperPosition(Base):
    """模拟盘持仓：已上市数量、待上市送转股份与统一成本池。"""

    __tablename__ = "paper_positions"

    id = Column(Integer, primary_key=True, index=True)
    stock_code = Column(String(32), unique=True, nullable=False, index=True)
    quantity = Column(Integer, nullable=False, default=0)
    pending_quantity = Column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    avg_cost = Column(Numeric(20, 4), nullable=False, default=0)
    total_cost = Column(Numeric(20, 4), nullable=False, default=0, server_default=text("0"))
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint("quantity >= 0", name="ck_paper_positions_qty_nonneg"),
        CheckConstraint("pending_quantity >= 0", name="ck_paper_positions_pending_nonneg"),
        CheckConstraint("avg_cost >= 0", name="ck_paper_positions_avg_cost_nonneg"),
        CheckConstraint("total_cost >= 0", name="ck_paper_positions_total_cost_nonneg"),
    )


class PaperOrder(Base):
    """模拟盘订单（生命周期由 paper_order_events 记录，本表为当前状态）。"""

    __tablename__ = "paper_orders"

    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(String(64), unique=True, nullable=False, index=True)
    run_id = Column(
        String(64),
        ForeignKey("agent_runs.run_id", name="fk_paper_orders_run_id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    approval_id = Column(
        Integer,
        ForeignKey("approvals.id", name="fk_paper_orders_approval_id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    risk_artifact_id = Column(
        Integer,
        ForeignKey("artifacts.id", name="fk_paper_order_risk_artifact", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    stock_code = Column(String(32), nullable=False, index=True)
    side = Column(String(10), nullable=False)
    quantity = Column(Integer, nullable=False)
    limit_price = Column(Numeric(20, 4), nullable=True)
    status = Column(String(20), nullable=False, default="pending_approval")
    target_trade_date = Column(String(10), nullable=True)  # 撮合窗口（审批后下一交易日）
    trigger_note = Column(Text, nullable=True)
    #: manual orders carry no run; agent orders must reference a real Run.
    source = Column(String(10), nullable=False, default="agent", server_default=text("'agent'"))
    execution_mode = Column(
        String(20), nullable=False, default="daily_open", server_default=text("'daily_open'")
    )
    order_type = Column(
        String(10), nullable=False, default="limit", server_default=text("'limit'")
    )
    activated_at = Column(DateTime, nullable=True)
    expires_at = Column(DateTime, nullable=True)
    trade_date = Column(String(10), nullable=True)
    idempotency_principal = Column(String(100), nullable=True)
    idempotency_operation = Column(String(50), nullable=True)
    idempotency_key = Column(String(128), nullable=True)
    request_fingerprint = Column(String(64), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint(f"side IN {SIDES}", name="ck_paper_orders_side"),
        CheckConstraint(f"status IN {ORDER_STATUSES}", name="ck_paper_orders_status"),
        CheckConstraint(f"source IN {ORDER_SOURCES}", name="ck_paper_orders_source"),
        CheckConstraint(f"execution_mode IN {EXECUTION_MODES}", name="ck_paper_orders_mode"),
        CheckConstraint(f"order_type IN {ORDER_TYPES}", name="ck_paper_orders_type"),
        CheckConstraint("quantity > 0", name="ck_paper_orders_qty_pos"),
        CheckConstraint(
            "limit_price IS NULL OR limit_price > 0", name="ck_paper_orders_limit_price_pos"
        ),
        CheckConstraint(
            "source = 'manual' OR run_id IS NOT NULL", name="ck_paper_orders_agent_run"
        ),
        CheckConstraint(
            "(idempotency_principal IS NULL AND idempotency_operation IS NULL "
            "AND idempotency_key IS NULL) OR "
            "(idempotency_principal IS NOT NULL AND idempotency_operation IS NOT NULL "
            "AND idempotency_key IS NOT NULL)",
            name="ck_paper_orders_idempotency_complete",
        ),
        UniqueConstraint(
            "idempotency_principal",
            "idempotency_operation",
            "idempotency_key",
            name="uq_paper_orders_idempotency",
        ),
        # 首版同一证券同时只允许一个 open 盘中委托。
        Index(
            "uq_paper_orders_open_intraday_stock",
            "stock_code",
            unique=True,
            sqlite_where=text(OPEN_INTRADAY_ORDER_PREDICATE),
            postgresql_where=text(OPEN_INTRADAY_ORDER_PREDICATE),
        ),
    )


class PaperOrderEvent(Base):
    """订单生命周期 append-only 事件。"""

    __tablename__ = "paper_order_events"

    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(
        String(64),
        ForeignKey("paper_orders.order_id", name="fk_order_events_order_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    seq = Column(Integer, nullable=False)
    # ``authorization_consumed`` is 22 characters; MySQL strict mode rejects
    # VARCHAR(20) even though SQLite silently accepts it.
    event_type = Column(String(32), nullable=False)
    detail_json = Column(JSON, nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("order_id", "seq", name="uq_order_events_order_seq"),
        CheckConstraint(f"event_type IN {ORDER_EVENT_TYPES}", name="ck_order_events_type"),
    )


class PaperQuoteEvidence(Base):
    """参与执行的规范化行情快照及来源指纹（审计引用，不依赖进程缓存）。"""

    __tablename__ = "paper_quote_evidence"

    id = Column(Integer, primary_key=True, index=True)
    evidence_id = Column(String(64), unique=True, nullable=False, index=True)
    stock_code = Column(String(32), nullable=False, index=True)
    last_price = Column(Numeric(20, 4), nullable=False)
    previous_close = Column(Numeric(20, 4), nullable=False)
    volume_shares = Column(BigInteger, nullable=False)
    market_at = Column(DateTime, nullable=False)
    received_at = Column(DateTime, nullable=False)
    source_id = Column(String(128), nullable=False)
    vendor = Column(String(64), nullable=False)
    fingerprint = Column(String(64), unique=True, nullable=False)
    status = Column(String(20), nullable=False, default="ok")
    cache_age_ms = Column(Integer, nullable=True)
    stale = Column(Boolean, nullable=False, default=False, server_default=text("0"))
    payload_json = Column(JSON, nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        Index("ix_paper_quote_evidence_stock_market", "stock_code", "market_at"),
        CheckConstraint("last_price > 0", name="ck_paper_quote_last_pos"),
        CheckConstraint("previous_close > 0", name="ck_paper_quote_prev_close_pos"),
        CheckConstraint("volume_shares >= 0", name="ck_paper_quote_volume_nonneg"),
    )


class PaperOrderAuthorization(Base):
    """每单一份人工授权事实（manual 订单无需 Run，agent 仍引用审批）。"""

    __tablename__ = "paper_order_authorizations"

    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(
        String(64),
        ForeignKey("paper_orders.order_id", name="fk_order_auth_order_id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
        index=True,
    )
    authenticated_by = Column(String(100), nullable=False)
    authorized_at = Column(DateTime, nullable=False)
    params_fingerprint = Column(String(64), nullable=False)
    source = Column(String(10), nullable=False, default="manual")
    approval_id = Column(
        Integer,
        ForeignKey("approvals.id", name="fk_order_auth_approval_id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    expires_at = Column(DateTime, nullable=True)
    status = Column(String(20), nullable=False, default="active")
    evidence_json = Column(JSON, nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        CheckConstraint(f"source IN {ORDER_SOURCES}", name="ck_order_auth_source"),
        CheckConstraint(
            f"status IN {AUTHORIZATION_STATUSES}", name="ck_order_auth_status"
        ),
    )


class PaperOrderReservation(Base):
    """每单现金/股份冻结的当前投影；建立/释放由订单事件审计。"""

    __tablename__ = "paper_order_reservations"

    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(
        String(64),
        ForeignKey("paper_orders.order_id", name="fk_order_reservation_order_id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
        index=True,
    )
    cash_reserved = Column(Numeric(20, 4), nullable=False, default=0)
    shares_reserved = Column(Integer, nullable=False, default=0)
    status = Column(String(20), nullable=False, default="active")
    released_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint(
            f"status IN {RESERVATION_STATUSES}", name="ck_order_reservation_status"
        ),
        CheckConstraint("cash_reserved >= 0", name="ck_order_reservation_cash_nonneg"),
        CheckConstraint("shares_reserved >= 0", name="ck_order_reservation_shares_nonneg"),
    )


class PaperRiskCheck(Base):
    """预检、激活、成交前证据与结论（预检可暂不关联订单）。"""

    __tablename__ = "paper_risk_checks"

    id = Column(Integer, primary_key=True, index=True)
    check_id = Column(String(64), unique=True, nullable=False, index=True)
    account_id = Column(
        String(32),
        ForeignKey("paper_accounts.account_id", name="fk_risk_checks_account", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    order_id = Column(
        String(64),
        ForeignKey("paper_orders.order_id", name="fk_risk_checks_order_id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    run_id = Column(
        String(64),
        ForeignKey("agent_runs.run_id", name="fk_risk_checks_run_id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    stage = Column(String(20), nullable=False)
    allowed = Column(Boolean, nullable=False)
    reason_code = Column(String(64), nullable=True)
    input_json = Column(JSON, nullable=False)
    input_fingerprint = Column(String(64), nullable=False)
    account_revision = Column(Integer, nullable=False, default=0)
    rules_version = Column(String(40), nullable=False)
    engine_version = Column(String(40), nullable=False)
    policy_version = Column(String(40), nullable=False)
    settings_version = Column(Integer, nullable=False, default=0)
    checksum = Column(String(64), nullable=False)
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        CheckConstraint(f"stage IN {RISK_CHECK_STAGES}", name="ck_risk_checks_stage"),
        CheckConstraint("account_revision >= 0", name="ck_risk_checks_revision_nonneg"),
        CheckConstraint("settings_version >= 0", name="ck_risk_checks_settings_nonneg"),
    )


class PaperRiskSettings(Base):
    """按账户/证券、按版本追加保存的止损距离设置。"""

    __tablename__ = "paper_risk_settings"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(
        String(32),
        ForeignKey("paper_accounts.account_id", name="fk_risk_settings_account", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    scope = Column(String(10), nullable=False, default="security")
    stock_code = Column(String(32), nullable=True, index=True)
    version = Column(Integer, nullable=False, default=0)
    stop_loss_pct = Column(Numeric(20, 4), nullable=False)
    authenticated_by = Column(String(100), nullable=False)
    effective_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        UniqueConstraint(
            "account_id", "scope", "stock_code", "version", name="uq_risk_settings_version"
        ),
        # SQLite/PostgreSQL cannot enforce the four-column UNIQUE for account
        # scope because stock_code IS NULL; this partial index closes that hole.
        Index(
            "uq_paper_risk_settings_account_version",
            "account_id",
            "version",
            unique=True,
            sqlite_where=text("scope = 'account'"),
            postgresql_where=text("scope = 'account'"),
        ),
        CheckConstraint(f"scope IN {RISK_SETTING_SCOPES}", name="ck_risk_settings_scope"),
        CheckConstraint(
            "(scope = 'account' AND stock_code IS NULL) OR "
            "(scope = 'security' AND stock_code IS NOT NULL)",
            name="ck_risk_settings_scope_code",
        ),
        CheckConstraint(
            "stop_loss_pct > 0 AND stop_loss_pct <= 1", name="ck_risk_settings_stop_range"
        ),
        CheckConstraint("version >= 0", name="ck_risk_settings_version_nonneg"),
    )


class PaperCorporateEntitlement(Base):
    """公司行为条款快照、权益登记与分阶段处理投影。"""

    __tablename__ = "paper_corporate_entitlements"

    id = Column(Integer, primary_key=True, index=True)
    business_key = Column(String(128), unique=True, nullable=False, index=True)
    stock_code = Column(String(32), nullable=False, index=True)
    action_type = Column(String(20), nullable=False)
    record_date = Column(Date, nullable=False)
    ex_date = Column(Date, nullable=False)
    pay_date = Column(Date, nullable=True)
    listing_date = Column(Date, nullable=True)
    cash_per_share = Column(Numeric(20, 4), nullable=False, default=0)
    bonus_ratio = Column(Numeric(20, 4), nullable=False, default=0)
    eligible_quantity = Column(Integer, nullable=False, default=0)
    receivable_cash = Column(Numeric(20, 4), nullable=False, default=0)
    pending_shares = Column(Integer, nullable=False, default=0)
    tax_rate = Column(Numeric(20, 4), nullable=False, default=0)
    implemented = Column(Boolean, nullable=False, default=False, server_default=text("0"))
    status = Column(String(20), nullable=False, default="pending")
    source_id = Column(String(128), nullable=False)
    vendor = Column(String(64), nullable=False)
    announced_at = Column(DateTime, nullable=True)
    observed_at = Column(DateTime, nullable=True)
    terms_checksum = Column(String(64), nullable=False)
    detail_json = Column(JSON, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint(
            f"action_type IN {CORPORATE_ACTION_TYPES}", name="ck_corporate_entitlement_type"
        ),
        CheckConstraint("cash_per_share >= 0", name="ck_corporate_entitlement_cash_nonneg"),
        CheckConstraint("bonus_ratio >= 0", name="ck_corporate_entitlement_bonus_nonneg"),
        CheckConstraint("eligible_quantity >= 0", name="ck_corporate_entitlement_qty_nonneg"),
        CheckConstraint("receivable_cash >= 0", name="ck_corporate_entitlement_receivable_nonneg"),
        CheckConstraint("pending_shares >= 0", name="ck_corporate_entitlement_pending_nonneg"),
        CheckConstraint("tax_rate >= 0", name="ck_corporate_entitlement_tax_nonneg"),
    )


class PaperCorporateActionEvent(Base):
    """权益登记、除权应收、现金到账、股份上市的分阶段事实。"""

    __tablename__ = "paper_corporate_action_events"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(
        String(32),
        ForeignKey("paper_accounts.account_id", name="fk_corporate_event_account", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    business_key = Column(
        String(128),
        ForeignKey(
            "paper_corporate_entitlements.business_key",
            name="fk_corporate_event_business_key",
            ondelete="RESTRICT",
        ),
        nullable=False,
        index=True,
    )
    stage = Column(String(20), nullable=False)
    ledger_seq = Column(Integer, nullable=False)
    effective_date = Column(Date, nullable=False)
    recorded_at = Column(DateTime, nullable=False)
    cash_amount = Column(Numeric(20, 4), nullable=False, default=0)
    shares_delta = Column(Integer, nullable=False, default=0)
    cash_event_id = Column(
        Integer,
        ForeignKey("paper_cash_events.id", name="fk_corporate_event_cash_event", ondelete="RESTRICT"),
        nullable=True,
    )
    detail_json = Column(JSON, nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("account_id", "ledger_seq", name="uq_corporate_event_ledger_seq"),
        UniqueConstraint("business_key", "stage", name="uq_corporate_event_business_stage"),
        CheckConstraint(f"stage IN {CORPORATE_ACTION_STAGES}", name="ck_corporate_event_stage"),
        CheckConstraint("ledger_seq > 0", name="ck_corporate_event_ledger_seq_pos"),
        CheckConstraint("cash_amount >= 0", name="ck_corporate_event_cash_nonneg"),
        CheckConstraint("shares_delta >= 0", name="ck_corporate_event_shares_nonneg"),
    )


class PaperEquitySnapshot(Base):
    """五分钟展示权益观测及每日收盘基准。"""

    __tablename__ = "paper_equity_snapshots"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(
        String(32),
        ForeignKey("paper_accounts.account_id", name="fk_equity_snapshot_account", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    kind = Column(String(20), nullable=False)
    observed_at = Column(DateTime, nullable=False)
    valuation_at = Column(DateTime, nullable=True)
    cash = Column(Numeric(20, 4), nullable=False)
    receivable = Column(Numeric(20, 4), nullable=False, default=0)
    market_value = Column(Numeric(20, 4), nullable=False)
    total_equity = Column(Numeric(20, 4), nullable=False)
    complete = Column(Boolean, nullable=False, default=True)
    valuation_source = Column(String(100), nullable=False)
    missing_reason = Column(Text, nullable=True)
    source_ids_json = Column(JSON, nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("account_id", "kind", "observed_at", name="uq_equity_snapshot_point"),
        Index("ix_paper_equity_snapshots_account_kind", "account_id", "kind", "observed_at"),
        CheckConstraint(f"kind IN {EQUITY_SNAPSHOT_KINDS}", name="ck_equity_snapshot_kind"),
        CheckConstraint("cash >= 0", name="ck_equity_snapshot_cash_nonneg"),
        CheckConstraint("receivable >= 0", name="ck_equity_snapshot_receivable_nonneg"),
        CheckConstraint("market_value >= 0", name="ck_equity_snapshot_market_nonneg"),
        CheckConstraint("total_equity >= 0", name="ck_equity_snapshot_equity_nonneg"),
    )


class PaperFill(Base):
    """模拟盘成交（append-only；与订单、授权、风险及行情证据关联）。"""

    __tablename__ = "paper_fills"

    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(
        String(64),
        ForeignKey("paper_orders.order_id", name="fk_fills_order_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    fill_seq = Column(Integer, nullable=False)
    trade_date = Column(String(10), nullable=False)
    price = Column(Numeric(20, 4), nullable=False)
    quantity = Column(Integer, nullable=False)
    commission = Column(Numeric(20, 4), nullable=False, default=0)
    stamp_tax = Column(Numeric(20, 4), nullable=False, default=0)
    transfer_fee = Column(Numeric(20, 4), nullable=False, default=0)
    #: Shared account ledger ordering; legacy fills are backfilled deterministically.
    ledger_seq = Column(Integer, nullable=True)
    authorization_id = Column(
        Integer,
        ForeignKey("paper_order_authorizations.id", name="fk_fills_authorization", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    risk_check_id = Column(
        Integer,
        ForeignKey("paper_risk_checks.id", name="fk_fills_risk_check", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    quote_evidence_id = Column(
        Integer,
        ForeignKey("paper_quote_evidence.id", name="fk_fills_quote_evidence", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("order_id", "fill_seq", name="uq_fills_order_seq"),
        UniqueConstraint("ledger_seq", name="uq_paper_fills_ledger_seq"),
        CheckConstraint("quantity > 0", name="ck_fills_qty_pos"),
        CheckConstraint("price > 0", name="ck_fills_price_pos"),
        CheckConstraint("commission >= 0", name="ck_fills_commission_nonneg"),
        CheckConstraint("stamp_tax >= 0", name="ck_fills_stamp_nonneg"),
        CheckConstraint("transfer_fee >= 0", name="ck_fills_transfer_nonneg"),
    )


class PaperCashEvent(Base):
    """模拟盘资金流水（append-only；net 变动：买入为负、卖出/入金为正）。"""

    __tablename__ = "paper_cash_events"

    id = Column(Integer, primary_key=True, index=True)
    seq = Column(Integer, nullable=False)
    event_type = Column(String(20), nullable=False)
    amount = Column(Numeric(20, 4), nullable=False)
    order_id = Column(String(64), nullable=True, index=True)
    detail_json = Column(JSON, nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("seq", name="uq_cash_events_seq"),
        CheckConstraint(f"event_type IN {CASH_EVENT_TYPES}", name="ck_cash_events_type"),
    )
