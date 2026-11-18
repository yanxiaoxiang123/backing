"""intraday paper ledger: precise Numeric money, evidence and authorizations

Revision ID: 20261117_01
Revises: 20261031_01
Create Date: 2026-11-17

Design sections 8/9:

- all legacy paper money columns become ``Numeric(20,4)``; existing decimal
  values are normalised to four places and never economically recomputed;
- legacy orders are backfilled as ``agent``/``daily_open``; manual orders may
  omit a Run, agent orders may not;
- Run/approval/artifact/evidence references become retention-safe (RESTRICT);
- new evidence, authorization, reservation, risk-check, corporate-action and
  equity-snapshot tables are created;
- legacy fills receive a deterministic ``ledger_seq`` in replay order;
- the same stock may only have one open intraday order (partial unique index).

Downgrade refuses explicitly when new ledger data would be lost; it never
deletes account facts.
"""

import logging
from decimal import ROUND_HALF_UP, Decimal

import sqlalchemy as sa
from alembic import op

logger = logging.getLogger("alembic.runtime.migration")

revision = "20261117_01"
down_revision = "20261031_01"
branch_labels = None
depends_on = None

Q4 = sa.Numeric(20, 4)

LEGACY_ORDER_STATUSES = (
    "('pending_approval', 'approved', 'rejected', 'expired', 'filled', 'cancelled')"
)
NEW_ORDER_STATUSES = (
    "('pending_approval', 'approved', 'rejected', 'expired', 'filled', 'cancelled', 'open')"
)
LEGACY_EVENT_TYPES = (
    "('proposed', 'approved', 'rejected', 'expired', 'cancelled', 'filled')"
)
NEW_EVENT_TYPES = (
    "('proposed', 'approved', 'rejected', 'expired', 'cancelled', 'filled', "
    "'opened', 'activated', 'authorization_consumed', 'reservation_released')"
)
LEGACY_CASH_EVENT_TYPES = "('deposit', 'buy', 'sell', 'fee')"
NEW_CASH_EVENT_TYPES = "('deposit', 'buy', 'sell', 'fee', 'dividend')"

NEW_TABLE_NAMES = (
    "paper_quote_evidence",
    "paper_order_authorizations",
    "paper_order_reservations",
    "paper_risk_checks",
    "paper_risk_settings",
    "paper_corporate_entitlements",
    "paper_corporate_action_events",
    "paper_equity_snapshots",
)

OPEN_ORDER_INDEX = "uq_paper_orders_open_intraday_stock"
OPEN_ORDER_PREDICATE = "execution_mode = 'intraday_snapshot' AND status = 'open'"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _tables(bind) -> set[str]:
    return set(sa.inspect(bind).get_table_names())


def _indexes(bind, table: str) -> set[str]:
    if table not in _tables(bind):
        return set()
    return {index["name"] for index in sa.inspect(bind).get_indexes(table)}


def _normalise_numeric(bind, table: str, columns: tuple[str, ...]) -> None:
    """Normalise existing values through ``Decimal(str(value))`` to four places."""
    rows = bind.exec_driver_sql(
        f"SELECT id, {', '.join(columns)} FROM {table} ORDER BY id"
    ).fetchall()
    for row in rows:
        assignments: dict[str, object] = {}
        for column, value in zip(columns, row[1:]):
            if value is None:
                continue
            decimal_value = Decimal(str(value)).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
            assignments[column] = format(decimal_value, "f")
        if not assignments:
            continue
        set_clause = ", ".join(f"{column} = :{column}" for column in assignments)
        bind.execute(
            sa.text(f"UPDATE {table} SET {set_clause} WHERE id = :row_id"),
            {**assignments, "row_id": row[0]},
        )


def _replay_position_costs(bind) -> dict[str, Decimal]:
    """Derive each position's cost pool from its historical fills.

    This is a derived representation only: cash, quantities, fees, cash events
    and fill rows are never rewritten.  Fills are replayed in deterministic
    ``id`` order, matching the order used for the ledger_seq backfill and the
    proportional cost allocation in ``paper.ledger`` (listed-only here because
    ``pending_quantity`` is introduced as zero by this migration).
    """
    rows = bind.exec_driver_sql(
        "SELECT f.id, o.stock_code, o.side, f.price, f.quantity "
        "FROM paper_fills AS f "
        "JOIN paper_orders AS o ON o.order_id = f.order_id "
        "ORDER BY f.id ASC"
    ).fetchall()
    listed: dict[str, int] = {}
    costs: dict[str, Decimal] = {}
    for _fill_id, stock_code, side, price, quantity in rows:
        qty = int(quantity or 0)
        if qty <= 0:
            continue
        unit = Decimal(str(price or 0))
        current_cost = costs.get(stock_code, Decimal("0.0000"))
        current_listed = listed.get(stock_code, 0)
        if side == "buy":
            listed[stock_code] = current_listed + qty
            costs[stock_code] = (current_cost + unit * qty).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
            continue
        sold_cost = (
            current_cost
            if current_listed <= 0 or qty >= current_listed
            else (current_cost * qty / current_listed).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
        )
        remaining_listed = max(0, current_listed - qty)
        remaining_cost = max(
            Decimal("0.0000"),
            (current_cost - sold_cost).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            ),
        )
        if remaining_listed <= 0:
            listed.pop(stock_code, None)
            costs.pop(stock_code, None)
        else:
            listed[stock_code] = remaining_listed
            costs[stock_code] = remaining_cost
    return costs


def _preflight(bind) -> None:
    existing = _tables(bind)
    required = {
        "agent_runs",
        "approvals",
        "artifacts",
        "paper_accounts",
        "paper_positions",
        "paper_orders",
        "paper_order_events",
        "paper_fills",
        "paper_cash_events",
    }
    missing = sorted(required - existing)
    if missing:
        raise RuntimeError(f"Cannot apply intraday paper ledger: missing tables {missing}")
    conflicts = sorted(set(NEW_TABLE_NAMES) & existing)
    if conflicts:
        raise RuntimeError(
            "Cannot apply intraday paper ledger: schema already contains "
            f"{conflicts}. Restore a pre-migration copy instead of forcing."
        )


# ---------------------------------------------------------------------------
# upgrade: new tables
# ---------------------------------------------------------------------------


def _create_new_tables(state: dict) -> None:
    op.create_table(
        "paper_quote_evidence",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("evidence_id", sa.String(64), nullable=False),
        sa.Column("stock_code", sa.String(32), nullable=False),
        sa.Column("last_price", Q4, nullable=False),
        sa.Column("previous_close", Q4, nullable=False),
        sa.Column("volume_shares", sa.BigInteger(), nullable=False),
        sa.Column("market_at", sa.DateTime(), nullable=False),
        sa.Column("received_at", sa.DateTime(), nullable=False),
        sa.Column("source_id", sa.String(128), nullable=False),
        sa.Column("vendor", sa.String(64), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False, unique=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("cache_age_ms", sa.Integer(), nullable=True),
        sa.Column("stale", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("payload_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.CheckConstraint("last_price > 0", name="ck_paper_quote_last_pos"),
        sa.CheckConstraint("previous_close > 0", name="ck_paper_quote_prev_close_pos"),
        sa.CheckConstraint("volume_shares >= 0", name="ck_paper_quote_volume_nonneg"),
    )
    state["tables"].append("paper_quote_evidence")
    op.create_index("ix_paper_quote_evidence_id", "paper_quote_evidence", ["id"])
    op.create_index(
        "ix_paper_quote_evidence_evidence_id",
        "paper_quote_evidence",
        ["evidence_id"],
        unique=True,
    )
    op.create_index(
        "ix_paper_quote_evidence_stock_code", "paper_quote_evidence", ["stock_code"]
    )
    op.create_index(
        "ix_paper_quote_evidence_stock_market",
        "paper_quote_evidence",
        ["stock_code", "market_at"],
    )

    op.create_table(
        "paper_order_authorizations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "order_id",
            sa.String(64),
            sa.ForeignKey(
                "paper_orders.order_id",
                name="fk_order_auth_order_id",
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        sa.Column("authenticated_by", sa.String(100), nullable=False),
        sa.Column("authorized_at", sa.DateTime(), nullable=False),
        sa.Column("params_fingerprint", sa.String(64), nullable=False),
        sa.Column("source", sa.String(10), nullable=False),
        sa.Column(
            "approval_id",
            sa.Integer(),
            sa.ForeignKey(
                "approvals.id", name="fk_order_auth_approval_id", ondelete="RESTRICT"
            ),
            nullable=True,
        ),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("evidence_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.CheckConstraint("source IN ('agent', 'manual')", name="ck_order_auth_source"),
        sa.CheckConstraint(
            "status IN ('active', 'consumed', 'expired', 'revoked')",
            name="ck_order_auth_status",
        ),
    )
    state["tables"].append("paper_order_authorizations")
    op.create_index("ix_paper_order_authorizations_id", "paper_order_authorizations", ["id"])
    op.create_index(
        "ix_paper_order_authorizations_order_id",
        "paper_order_authorizations",
        ["order_id"],
        unique=True,
    )
    op.create_index(
        "ix_paper_order_authorizations_approval_id",
        "paper_order_authorizations",
        ["approval_id"],
    )

    op.create_table(
        "paper_order_reservations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "order_id",
            sa.String(64),
            sa.ForeignKey(
                "paper_orders.order_id",
                name="fk_order_reservation_order_id",
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        sa.Column("cash_reserved", Q4, nullable=False),
        sa.Column("shares_reserved", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("released_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.Column(
            "updated_at", sa.DateTime(), server_default=sa.func.now(),
            onupdate=sa.func.now(),
        ),
        sa.CheckConstraint(
            "status IN ('active', 'released')", name="ck_order_reservation_status"
        ),
        sa.CheckConstraint("cash_reserved >= 0", name="ck_order_reservation_cash_nonneg"),
        sa.CheckConstraint("shares_reserved >= 0", name="ck_order_reservation_shares_nonneg"),
    )
    state["tables"].append("paper_order_reservations")
    op.create_index("ix_paper_order_reservations_id", "paper_order_reservations", ["id"])
    op.create_index(
        "ix_paper_order_reservations_order_id",
        "paper_order_reservations",
        ["order_id"],
        unique=True,
    )

    op.create_table(
        "paper_risk_checks",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("check_id", sa.String(64), nullable=False),
        sa.Column(
            "account_id",
            sa.String(32),
            sa.ForeignKey(
                "paper_accounts.account_id",
                name="fk_risk_checks_account",
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        sa.Column(
            "order_id",
            sa.String(64),
            sa.ForeignKey(
                "paper_orders.order_id",
                name="fk_risk_checks_order_id",
                ondelete="RESTRICT",
            ),
            nullable=True,
        ),
        sa.Column(
            "run_id",
            sa.String(64),
            sa.ForeignKey(
                "agent_runs.run_id", name="fk_risk_checks_run_id", ondelete="RESTRICT"
            ),
            nullable=True,
        ),
        sa.Column("stage", sa.String(20), nullable=False),
        sa.Column("allowed", sa.Boolean(), nullable=False),
        sa.Column("reason_code", sa.String(64), nullable=True),
        sa.Column("input_json", sa.JSON(), nullable=False),
        sa.Column("input_fingerprint", sa.String(64), nullable=False),
        sa.Column("account_revision", sa.Integer(), nullable=False),
        sa.Column("rules_version", sa.String(40), nullable=False),
        sa.Column("engine_version", sa.String(40), nullable=False),
        sa.Column("policy_version", sa.String(40), nullable=False),
        sa.Column("settings_version", sa.Integer(), nullable=False),
        sa.Column("checksum", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.CheckConstraint(
            "stage IN ('preview', 'propose', 'activation', 'approve', 'pre_fill', 'fill')",
            name="ck_risk_checks_stage",
        ),
        sa.CheckConstraint("account_revision >= 0", name="ck_risk_checks_revision_nonneg"),
        sa.CheckConstraint("settings_version >= 0", name="ck_risk_checks_settings_nonneg"),
    )
    state["tables"].append("paper_risk_checks")
    op.create_index("ix_paper_risk_checks_id", "paper_risk_checks", ["id"])
    op.create_index(
        "ix_paper_risk_checks_check_id", "paper_risk_checks", ["check_id"], unique=True
    )
    op.create_index("ix_paper_risk_checks_account_id", "paper_risk_checks", ["account_id"])
    op.create_index("ix_paper_risk_checks_order_id", "paper_risk_checks", ["order_id"])
    op.create_index("ix_paper_risk_checks_run_id", "paper_risk_checks", ["run_id"])

    op.create_table(
        "paper_risk_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "account_id",
            sa.String(32),
            sa.ForeignKey(
                "paper_accounts.account_id",
                name="fk_risk_settings_account",
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        sa.Column("scope", sa.String(10), nullable=False),
        sa.Column("stock_code", sa.String(32), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("stop_loss_pct", Q4, nullable=False),
        sa.Column("authenticated_by", sa.String(100), nullable=False),
        sa.Column("effective_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.UniqueConstraint(
            "account_id", "scope", "stock_code", "version", name="uq_risk_settings_version"
        ),
        sa.CheckConstraint(
            "scope IN ('account', 'security')", name="ck_risk_settings_scope"
        ),
        sa.CheckConstraint(
            "(scope = 'account' AND stock_code IS NULL) OR "
            "(scope = 'security' AND stock_code IS NOT NULL)",
            name="ck_risk_settings_scope_code",
        ),
        sa.CheckConstraint(
            "stop_loss_pct > 0 AND stop_loss_pct <= 1", name="ck_risk_settings_stop_range"
        ),
        sa.CheckConstraint("version >= 0", name="ck_risk_settings_version_nonneg"),
    )
    state["tables"].append("paper_risk_settings")
    op.create_index("ix_paper_risk_settings_id", "paper_risk_settings", ["id"])
    op.create_index("ix_paper_risk_settings_account_id", "paper_risk_settings", ["account_id"])
    op.create_index("ix_paper_risk_settings_stock_code", "paper_risk_settings", ["stock_code"])
    _create_risk_settings_account_uniqueness()

    op.create_table(
        "paper_corporate_entitlements",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("business_key", sa.String(128), nullable=False),
        sa.Column("stock_code", sa.String(32), nullable=False),
        sa.Column("action_type", sa.String(20), nullable=False),
        sa.Column("record_date", sa.Date(), nullable=False),
        sa.Column("ex_date", sa.Date(), nullable=False),
        sa.Column("pay_date", sa.Date(), nullable=True),
        sa.Column("listing_date", sa.Date(), nullable=True),
        sa.Column("cash_per_share", Q4, nullable=False),
        sa.Column("bonus_ratio", Q4, nullable=False),
        sa.Column("eligible_quantity", sa.Integer(), nullable=False),
        sa.Column("receivable_cash", Q4, nullable=False),
        sa.Column("pending_shares", sa.Integer(), nullable=False),
        sa.Column("tax_rate", Q4, nullable=False),
        sa.Column("implemented", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("source_id", sa.String(128), nullable=False),
        sa.Column("vendor", sa.String(64), nullable=False),
        sa.Column("announced_at", sa.DateTime(), nullable=True),
        sa.Column("observed_at", sa.DateTime(), nullable=True),
        sa.Column("terms_checksum", sa.String(64), nullable=False),
        sa.Column("detail_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.Column(
            "updated_at", sa.DateTime(), server_default=sa.func.now(),
            onupdate=sa.func.now(),
        ),
        sa.CheckConstraint(
            "action_type IN ('cash_dividend', 'bonus')", name="ck_corporate_entitlement_type"
        ),
        sa.CheckConstraint("cash_per_share >= 0", name="ck_corporate_entitlement_cash_nonneg"),
        sa.CheckConstraint("bonus_ratio >= 0", name="ck_corporate_entitlement_bonus_nonneg"),
        sa.CheckConstraint("eligible_quantity >= 0", name="ck_corporate_entitlement_qty_nonneg"),
        sa.CheckConstraint(
            "receivable_cash >= 0", name="ck_corporate_entitlement_receivable_nonneg"
        ),
        sa.CheckConstraint("pending_shares >= 0", name="ck_corporate_entitlement_pending_nonneg"),
        sa.CheckConstraint("tax_rate >= 0", name="ck_corporate_entitlement_tax_nonneg"),
    )
    state["tables"].append("paper_corporate_entitlements")
    op.create_index(
        "ix_paper_corporate_entitlements_id", "paper_corporate_entitlements", ["id"]
    )
    op.create_index(
        "ix_paper_corporate_entitlements_business_key",
        "paper_corporate_entitlements",
        ["business_key"],
        unique=True,
    )
    op.create_index(
        "ix_paper_corporate_entitlements_stock_code",
        "paper_corporate_entitlements",
        ["stock_code"],
    )

    op.create_table(
        "paper_corporate_action_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "account_id",
            sa.String(32),
            sa.ForeignKey(
                "paper_accounts.account_id",
                name="fk_corporate_event_account",
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        sa.Column(
            "business_key",
            sa.String(128),
            sa.ForeignKey(
                "paper_corporate_entitlements.business_key",
                name="fk_corporate_event_business_key",
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        sa.Column("stage", sa.String(20), nullable=False),
        sa.Column("ledger_seq", sa.Integer(), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column("recorded_at", sa.DateTime(), nullable=False),
        sa.Column("cash_amount", Q4, nullable=False),
        sa.Column("shares_delta", sa.Integer(), nullable=False),
        sa.Column(
            "cash_event_id",
            sa.Integer(),
            sa.ForeignKey(
                "paper_cash_events.id",
                name="fk_corporate_event_cash_event",
                ondelete="RESTRICT",
            ),
            nullable=True,
        ),
        sa.Column("detail_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.UniqueConstraint("account_id", "ledger_seq", name="uq_corporate_event_ledger_seq"),
        sa.UniqueConstraint(
            "business_key", "stage", name="uq_corporate_event_business_stage"
        ),
        sa.CheckConstraint(
            "stage IN ('entitlement', 'ex_date_receivable', 'cash_settled', 'shares_listed')",
            name="ck_corporate_event_stage",
        ),
        sa.CheckConstraint("ledger_seq > 0", name="ck_corporate_event_ledger_seq_pos"),
        sa.CheckConstraint("cash_amount >= 0", name="ck_corporate_event_cash_nonneg"),
        sa.CheckConstraint("shares_delta >= 0", name="ck_corporate_event_shares_nonneg"),
    )
    state["tables"].append("paper_corporate_action_events")
    op.create_index(
        "ix_paper_corporate_action_events_id", "paper_corporate_action_events", ["id"]
    )
    op.create_index(
        "ix_paper_corporate_action_events_account_id",
        "paper_corporate_action_events",
        ["account_id"],
    )
    op.create_index(
        "ix_paper_corporate_action_events_business_key",
        "paper_corporate_action_events",
        ["business_key"],
    )

    op.create_table(
        "paper_equity_snapshots",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "account_id",
            sa.String(32),
            sa.ForeignKey(
                "paper_accounts.account_id",
                name="fk_equity_snapshot_account",
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("observed_at", sa.DateTime(), nullable=False),
        sa.Column("valuation_at", sa.DateTime(), nullable=True),
        sa.Column("cash", Q4, nullable=False),
        sa.Column("receivable", Q4, nullable=False),
        sa.Column("market_value", Q4, nullable=False),
        sa.Column("total_equity", Q4, nullable=False),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.Column("valuation_source", sa.String(100), nullable=False),
        sa.Column("missing_reason", sa.Text(), nullable=True),
        sa.Column("source_ids_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.UniqueConstraint(
            "account_id", "kind", "observed_at", name="uq_equity_snapshot_point"
        ),
        sa.CheckConstraint(
            "kind IN ('intraday', 'daily_close')", name="ck_equity_snapshot_kind"
        ),
        sa.CheckConstraint("cash >= 0", name="ck_equity_snapshot_cash_nonneg"),
        sa.CheckConstraint("receivable >= 0", name="ck_equity_snapshot_receivable_nonneg"),
        sa.CheckConstraint("market_value >= 0", name="ck_equity_snapshot_market_nonneg"),
        sa.CheckConstraint("total_equity >= 0", name="ck_equity_snapshot_equity_nonneg"),
    )
    state["tables"].append("paper_equity_snapshots")
    op.create_index("ix_paper_equity_snapshots_id", "paper_equity_snapshots", ["id"])
    op.create_index(
        "ix_paper_equity_snapshots_account_id", "paper_equity_snapshots", ["account_id"]
    )
    op.create_index(
        "ix_paper_equity_snapshots_account_kind",
        "paper_equity_snapshots",
        ["account_id", "kind", "observed_at"],
    )


# ---------------------------------------------------------------------------
# upgrade: legacy tables
# ---------------------------------------------------------------------------


def _alter_accounts(state: dict) -> None:
    with op.batch_alter_table("paper_accounts") as batch:
        batch.alter_column("cash", type_=Q4, existing_type=sa.Float(), existing_nullable=False)
        batch.alter_column(
            "initial_cash", type_=Q4, existing_type=sa.Float(), existing_nullable=False
        )
        batch.add_column(
            sa.Column(
                "execution_mode", sa.String(20), nullable=False,
                server_default=sa.text("'daily_open'"),
            )
        )
        batch.add_column(
            sa.Column(
                "paused", sa.Boolean(), nullable=False, server_default=sa.text("0")
            )
        )
        batch.add_column(
            sa.Column(
                "revision", sa.Integer(), nullable=False, server_default=sa.text("0")
            )
        )
        batch.add_column(
            sa.Column(
                "ledger_seq", sa.Integer(), nullable=False, server_default=sa.text("0")
            )
        )
        batch.add_column(
            sa.Column(
                "risk_settings_version", sa.Integer(), nullable=False,
                server_default=sa.text("0"),
            )
        )
        batch.add_column(sa.Column("ledger_start_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("engine_status_json", sa.JSON(), nullable=True))
        batch.create_check_constraint(
            "ck_paper_accounts_mode", "execution_mode IN ('daily_open', 'intraday_snapshot')"
        )
        batch.create_check_constraint("ck_paper_accounts_cash_nonneg", "cash >= 0")
        batch.create_check_constraint(
            "ck_paper_accounts_initial_nonneg", "initial_cash >= 0"
        )
        batch.create_check_constraint(
            "ck_paper_accounts_revision_nonneg", "revision >= 0"
        )
        batch.create_check_constraint(
            "ck_paper_accounts_ledger_seq_nonneg", "ledger_seq >= 0"
        )
        batch.create_check_constraint(
            "ck_paper_accounts_settings_version_nonneg", "risk_settings_version >= 0"
        )
    state["steps"].append("accounts")


def _alter_positions(state: dict) -> None:
    with op.batch_alter_table("paper_positions") as batch:
        batch.alter_column(
            "avg_cost", type_=Q4, existing_type=sa.Float(), existing_nullable=False
        )
        batch.add_column(
            sa.Column(
                "pending_quantity", sa.Integer(), nullable=False,
                server_default=sa.text("0"),
            )
        )
        batch.add_column(
            sa.Column(
                "total_cost", Q4, nullable=False, server_default=sa.text("0")
            )
        )
        batch.create_check_constraint(
            "ck_paper_positions_qty_nonneg", "quantity >= 0"
        )
        batch.create_check_constraint(
            "ck_paper_positions_pending_nonneg", "pending_quantity >= 0"
        )
        batch.create_check_constraint(
            "ck_paper_positions_avg_cost_nonneg", "avg_cost >= 0"
        )
        batch.create_check_constraint(
            "ck_paper_positions_total_cost_nonneg", "total_cost >= 0"
        )
    state["steps"].append("positions")


def _alter_orders(state: dict) -> None:
    with op.batch_alter_table("paper_orders") as batch:
        batch.alter_column(
            "limit_price", type_=Q4, existing_type=sa.Float(), existing_nullable=True
        )
        batch.alter_column(
            "run_id", nullable=True, existing_type=sa.String(64), existing_nullable=False
        )
        batch.drop_constraint("fk_paper_orders_run_id", type_="foreignkey")
        batch.create_foreign_key(
            "fk_paper_orders_run_id", "agent_runs", ["run_id"], ["run_id"],
            ondelete="RESTRICT",
        )
        batch.drop_constraint("fk_paper_orders_approval_id", type_="foreignkey")
        batch.create_foreign_key(
            "fk_paper_orders_approval_id", "approvals", ["approval_id"], ["id"],
            ondelete="RESTRICT",
        )
        batch.drop_constraint("fk_paper_order_risk_artifact", type_="foreignkey")
        batch.create_foreign_key(
            "fk_paper_order_risk_artifact", "artifacts", ["risk_artifact_id"], ["id"],
            ondelete="RESTRICT",
        )
        batch.drop_constraint("ck_paper_orders_status", type_="check")
        batch.create_check_constraint(
            "ck_paper_orders_status", f"status IN {NEW_ORDER_STATUSES}"
        )
        batch.add_column(
            sa.Column(
                "source", sa.String(10), nullable=False, server_default=sa.text("'agent'")
            )
        )
        batch.add_column(
            sa.Column(
                "execution_mode", sa.String(20), nullable=False,
                server_default=sa.text("'daily_open'"),
            )
        )
        batch.add_column(
            sa.Column(
                "order_type", sa.String(10), nullable=False,
                server_default=sa.text("'limit'"),
            )
        )
        batch.add_column(sa.Column("activated_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("expires_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("trade_date", sa.String(10), nullable=True))
        batch.add_column(sa.Column("idempotency_principal", sa.String(100), nullable=True))
        batch.add_column(sa.Column("idempotency_operation", sa.String(50), nullable=True))
        batch.add_column(sa.Column("idempotency_key", sa.String(128), nullable=True))
        batch.add_column(sa.Column("request_fingerprint", sa.String(64), nullable=True))
        batch.create_check_constraint(
            "ck_paper_orders_source", "source IN ('agent', 'manual')"
        )
        batch.create_check_constraint(
            "ck_paper_orders_mode",
            "execution_mode IN ('daily_open', 'intraday_snapshot')",
        )
        batch.create_check_constraint("ck_paper_orders_type", "order_type IN ('limit')")
        batch.create_check_constraint(
            "ck_paper_orders_limit_price_pos", "limit_price IS NULL OR limit_price > 0"
        )
        batch.create_check_constraint(
            "ck_paper_orders_agent_run", "source = 'manual' OR run_id IS NOT NULL"
        )
        batch.create_check_constraint(
            "ck_paper_orders_idempotency_complete",
            "(idempotency_principal IS NULL AND idempotency_operation IS NULL "
            "AND idempotency_key IS NULL) OR "
            "(idempotency_principal IS NOT NULL AND idempotency_operation IS NOT NULL "
            "AND idempotency_key IS NOT NULL)",
        )
        batch.create_unique_constraint(
            "uq_paper_orders_idempotency",
            ["idempotency_principal", "idempotency_operation", "idempotency_key"],
        )
    state["steps"].append("orders")
    _create_open_order_uniqueness()
    state["orders_index_created"] = True


def _create_open_order_uniqueness() -> None:
    dialect = op.get_bind().dialect.name
    if dialect in ("sqlite", "postgresql"):
        kwargs = {}
        if dialect == "sqlite":
            kwargs["sqlite_where"] = sa.text(OPEN_ORDER_PREDICATE)
        else:
            kwargs["postgresql_where"] = sa.text(OPEN_ORDER_PREDICATE)
        op.create_index(
            OPEN_ORDER_INDEX,
            "paper_orders",
            ["stock_code"],
            unique=True,
            **kwargs,
        )
        return
    if dialect == "mysql":
        bind = op.get_bind()
        bind.exec_driver_sql(
            "ALTER TABLE paper_orders ADD COLUMN open_stock_code VARCHAR(32) "
            "GENERATED ALWAYS AS (CASE WHEN execution_mode = 'intraday_snapshot' "
            "AND status = 'open' THEN stock_code END) STORED"
        )
        bind.exec_driver_sql(
            f"CREATE UNIQUE INDEX {OPEN_ORDER_INDEX} ON paper_orders (open_stock_code)"
        )
        return
    raise RuntimeError(f"Unsupported dialect for paper order uniqueness: {dialect}")


def _create_risk_settings_account_uniqueness() -> None:
    """Enforce one account-scope row per (account, version).

    The four-column UNIQUE does not constrain rows where ``stock_code`` is
    NULL, so account-scope settings need this additional constraint.
    """
    dialect = op.get_bind().dialect.name
    if dialect in ("sqlite", "postgresql"):
        kwargs = {}
        if dialect == "sqlite":
            kwargs["sqlite_where"] = sa.text("scope = 'account'")
        else:
            kwargs["postgresql_where"] = sa.text("scope = 'account'")
        op.create_index(
            "uq_paper_risk_settings_account_version",
            "paper_risk_settings",
            ["account_id", "version"],
            unique=True,
            **kwargs,
        )
        return
    if dialect == "mysql":
        bind = op.get_bind()
        bind.exec_driver_sql(
            "ALTER TABLE paper_risk_settings ADD COLUMN account_scope_version_key "
            "VARCHAR(64) GENERATED ALWAYS AS (CASE WHEN scope = 'account' "
            "THEN CONCAT(account_id, ':', version) END) STORED"
        )
        bind.exec_driver_sql(
            "CREATE UNIQUE INDEX uq_paper_risk_settings_account_version "
            "ON paper_risk_settings (account_scope_version_key)"
        )
        return
    raise RuntimeError(f"Unsupported dialect for paper risk-setting uniqueness: {dialect}")


def _alter_fills(state: dict) -> None:
    with op.batch_alter_table("paper_fills") as batch:
        for column in ("price", "commission", "stamp_tax", "transfer_fee"):
            batch.alter_column(
                column, type_=Q4, existing_type=sa.Float(), existing_nullable=False
            )
        batch.add_column(sa.Column("ledger_seq", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("authorization_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("risk_check_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("quote_evidence_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_fills_authorization", "paper_order_authorizations",
            ["authorization_id"], ["id"], ondelete="RESTRICT",
        )
        batch.create_foreign_key(
            "fk_fills_risk_check", "paper_risk_checks", ["risk_check_id"], ["id"],
            ondelete="RESTRICT",
        )
        batch.create_foreign_key(
            "fk_fills_quote_evidence", "paper_quote_evidence",
            ["quote_evidence_id"], ["id"], ondelete="RESTRICT",
        )
        batch.create_unique_constraint("uq_paper_fills_ledger_seq", ["ledger_seq"])
        batch.create_check_constraint(
            "ck_fills_commission_nonneg", "commission >= 0"
        )
        batch.create_check_constraint("ck_fills_stamp_nonneg", "stamp_tax >= 0")
        batch.create_check_constraint("ck_fills_transfer_nonneg", "transfer_fee >= 0")
    state["steps"].append("fills")
    op.create_index("ix_paper_fills_authorization_id", "paper_fills", ["authorization_id"])
    op.create_index("ix_paper_fills_risk_check_id", "paper_fills", ["risk_check_id"])
    op.create_index("ix_paper_fills_quote_evidence_id", "paper_fills", ["quote_evidence_id"])


def _alter_order_events(state: dict) -> None:
    with op.batch_alter_table("paper_order_events") as batch:
        # ``authorization_consumed`` is 22 characters; MySQL strict mode
        # rejects the legacy VARCHAR(20) width.
        batch.alter_column(
            "event_type",
            type_=sa.String(32),
            existing_type=sa.String(20),
            existing_nullable=False,
        )
        batch.drop_constraint("ck_order_events_type", type_="check")
        batch.create_check_constraint(
            "ck_order_events_type", f"event_type IN {NEW_EVENT_TYPES}"
        )
    state["steps"].append("order_events")


def _alter_cash_events(state: dict) -> None:
    with op.batch_alter_table("paper_cash_events") as batch:
        batch.alter_column(
            "amount", type_=Q4, existing_type=sa.Float(), existing_nullable=False
        )
        batch.drop_constraint("ck_cash_events_type", type_="check")
        batch.create_check_constraint(
            "ck_cash_events_type", f"event_type IN {NEW_CASH_EVENT_TYPES}"
        )
    state["steps"].append("cash_events")


def _backfill(bind) -> None:
    _normalise_numeric(bind, "paper_accounts", ("cash", "initial_cash"))
    _normalise_numeric(bind, "paper_positions", ("avg_cost",))
    _normalise_numeric(bind, "paper_orders", ("limit_price",))
    _normalise_numeric(
        bind, "paper_fills", ("price", "commission", "stamp_tax", "transfer_fee")
    )
    _normalise_numeric(bind, "paper_cash_events", ("amount",))

    # Total cost is a derived representation of the historical fills; replay
    # them with the same proportional allocation as the intraday ledger. The
    # old rounded average is only a fallback for rows without any fill and is
    # never written back over cash, quantities, fees or fill records.
    cost_by_stock = _replay_position_costs(bind)
    rows = bind.exec_driver_sql(
        "SELECT id, stock_code, quantity, avg_cost FROM paper_positions ORDER BY id"
    ).fetchall()
    for row_id, stock_code, quantity, avg_cost in rows:
        quantity = int(quantity or 0)
        if stock_code in cost_by_stock:
            cost = cost_by_stock[stock_code]
        elif quantity <= 0:
            cost = Decimal("0.0000")
        else:
            cost = (Decimal(str(avg_cost or 0)) * quantity).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
        bind.execute(
            sa.text("UPDATE paper_positions SET total_cost = :cost WHERE id = :row_id"),
            {"cost": format(cost, "f"), "row_id": row_id},
        )

    # Deterministic replay order for existing fills and the account-wide cursor.
    fill_ids = [
        row[0]
        for row in bind.exec_driver_sql("SELECT id FROM paper_fills ORDER BY id ASC").fetchall()
    ]
    for seq, fill_id in enumerate(fill_ids, start=1):
        bind.execute(
            sa.text("UPDATE paper_fills SET ledger_seq = :seq WHERE id = :row_id"),
            {"seq": seq, "row_id": fill_id},
        )
    bind.execute(
        sa.text("UPDATE paper_accounts SET ledger_seq = :seq"),
        {"seq": len(fill_ids)},
    )
    bind.execute(
        sa.text(
            "UPDATE paper_orders SET source = 'agent', execution_mode = 'daily_open', "
            "order_type = 'limit'"
        )
    )
    bind.execute(
        sa.text(
            "UPDATE paper_accounts SET execution_mode = 'daily_open', paused = 0, "
            "revision = 0, risk_settings_version = 0"
        )
    )


# ---------------------------------------------------------------------------
# downgrade / partial-failure reversal
# ---------------------------------------------------------------------------


def _reverse_accounts() -> None:
    with op.batch_alter_table("paper_accounts") as batch:
        for name in (
            "ck_paper_accounts_mode",
            "ck_paper_accounts_cash_nonneg",
            "ck_paper_accounts_initial_nonneg",
            "ck_paper_accounts_revision_nonneg",
            "ck_paper_accounts_ledger_seq_nonneg",
            "ck_paper_accounts_settings_version_nonneg",
        ):
            batch.drop_constraint(name, type_="check")
        for column in (
            "execution_mode",
            "paused",
            "revision",
            "ledger_seq",
            "risk_settings_version",
            "ledger_start_at",
            "engine_status_json",
        ):
            batch.drop_column(column)
        batch.alter_column(
            "cash", type_=sa.Float(), existing_type=Q4, existing_nullable=False
        )
        batch.alter_column(
            "initial_cash", type_=sa.Float(), existing_type=Q4, existing_nullable=False
        )


def _reverse_positions() -> None:
    with op.batch_alter_table("paper_positions") as batch:
        for name in (
            "ck_paper_positions_qty_nonneg",
            "ck_paper_positions_pending_nonneg",
            "ck_paper_positions_avg_cost_nonneg",
            "ck_paper_positions_total_cost_nonneg",
        ):
            batch.drop_constraint(name, type_="check")
        batch.drop_column("pending_quantity")
        batch.drop_column("total_cost")
        batch.alter_column(
            "avg_cost", type_=sa.Float(), existing_type=Q4, existing_nullable=False
        )


def _reverse_orders(*, drop_index: bool | None = None) -> None:
    bind = op.get_bind()
    if drop_index is None:
        drop_index = OPEN_ORDER_INDEX in _indexes(bind, "paper_orders")
    if drop_index:
        if bind.dialect.name == "mysql":
            bind.exec_driver_sql(f"DROP INDEX {OPEN_ORDER_INDEX} ON paper_orders")
            bind.exec_driver_sql("ALTER TABLE paper_orders DROP COLUMN open_stock_code")
        else:
            op.drop_index(OPEN_ORDER_INDEX, table_name="paper_orders")
    with op.batch_alter_table("paper_orders") as batch:
        batch.drop_constraint("uq_paper_orders_idempotency", type_="unique")
        for name in (
            "ck_paper_orders_source",
            "ck_paper_orders_mode",
            "ck_paper_orders_type",
            "ck_paper_orders_limit_price_pos",
            "ck_paper_orders_agent_run",
            "ck_paper_orders_idempotency_complete",
        ):
            batch.drop_constraint(name, type_="check")
        batch.drop_constraint("ck_paper_orders_status", type_="check")
        batch.create_check_constraint(
            "ck_paper_orders_status", f"status IN {LEGACY_ORDER_STATUSES}"
        )
        batch.drop_constraint("fk_paper_orders_run_id", type_="foreignkey")
        batch.create_foreign_key(
            "fk_paper_orders_run_id", "agent_runs", ["run_id"], ["run_id"],
            ondelete="CASCADE",
        )
        batch.drop_constraint("fk_paper_orders_approval_id", type_="foreignkey")
        batch.create_foreign_key(
            "fk_paper_orders_approval_id", "approvals", ["approval_id"], ["id"],
            ondelete="SET NULL",
        )
        batch.drop_constraint("fk_paper_order_risk_artifact", type_="foreignkey")
        batch.create_foreign_key(
            "fk_paper_order_risk_artifact", "artifacts", ["risk_artifact_id"], ["id"],
            ondelete="SET NULL",
        )
        for column in (
            "source",
            "execution_mode",
            "order_type",
            "activated_at",
            "expires_at",
            "trade_date",
            "idempotency_principal",
            "idempotency_operation",
            "idempotency_key",
            "request_fingerprint",
        ):
            batch.drop_column(column)
        batch.alter_column(
            "limit_price", type_=sa.Float(), existing_type=Q4, existing_nullable=True
        )
        batch.alter_column(
            "run_id", nullable=False, existing_type=sa.String(64), existing_nullable=True
        )


def _reverse_fills() -> None:
    bind = op.get_bind()
    for index in (
        "ix_paper_fills_authorization_id",
        "ix_paper_fills_risk_check_id",
        "ix_paper_fills_quote_evidence_id",
    ):
        if index in _indexes(bind, "paper_fills"):
            op.drop_index(index, table_name="paper_fills")
    with op.batch_alter_table("paper_fills") as batch:
        batch.drop_constraint("uq_paper_fills_ledger_seq", type_="unique")
        for name in (
            "fk_fills_authorization",
            "fk_fills_risk_check",
            "fk_fills_quote_evidence",
        ):
            batch.drop_constraint(name, type_="foreignkey")
        for name in (
            "ck_fills_commission_nonneg",
            "ck_fills_stamp_nonneg",
            "ck_fills_transfer_nonneg",
        ):
            batch.drop_constraint(name, type_="check")
        for column in (
            "ledger_seq",
            "authorization_id",
            "risk_check_id",
            "quote_evidence_id",
        ):
            batch.drop_column(column)
        for column in ("price", "commission", "stamp_tax", "transfer_fee"):
            batch.alter_column(
                column, type_=sa.Float(), existing_type=Q4, existing_nullable=False
            )


def _reverse_order_events() -> None:
    with op.batch_alter_table("paper_order_events") as batch:
        batch.alter_column(
            "event_type",
            type_=sa.String(20),
            existing_type=sa.String(32),
            existing_nullable=False,
        )
        batch.drop_constraint("ck_order_events_type", type_="check")
        batch.create_check_constraint(
            "ck_order_events_type", f"event_type IN {LEGACY_EVENT_TYPES}"
        )


def _reverse_cash_events() -> None:
    with op.batch_alter_table("paper_cash_events") as batch:
        batch.alter_column(
            "amount", type_=sa.Float(), existing_type=Q4, existing_nullable=False
        )
        batch.drop_constraint("ck_cash_events_type", type_="check")
        batch.create_check_constraint(
            "ck_cash_events_type", f"event_type IN {LEGACY_CASH_EVENT_TYPES}"
        )


_REVERSERS = {
    "accounts": _reverse_accounts,
    "positions": _reverse_positions,
    "orders": _reverse_orders,
    "fills": _reverse_fills,
    "order_events": _reverse_order_events,
    "cash_events": _reverse_cash_events,
}


def _cleanup_partial(state: dict) -> None:
    bind = op.get_bind()
    # Discard the failed batch's pending DML before reversing. SQLite's DDL is
    # only transactional because batch-mode copies use DML, so the explicit
    # commit below is what makes cleanup durable.
    try:
        bind.rollback()
    except Exception:
        logger.exception("Failed to roll back the failed paper-ledger migration")
    for step in reversed(state["steps"]):
        try:
            if step == "orders":
                _reverse_orders(drop_index=state["orders_index_created"])
            else:
                _REVERSERS[step]()
        except Exception:
            logger.exception("Failed to reverse partially applied paper-ledger step %s", step)
    existing = _tables(bind)
    for table in reversed(state["tables"]):
        if table in existing:
            try:
                op.drop_table(table)
            except Exception:
                logger.exception("Failed to drop partially created table %s", table)
    for table in list(_tables(bind)):
        if table.startswith("_alembic_tmp_"):
            try:
                op.drop_table(table)
            except Exception:
                logger.exception("Failed to drop batch temp table %s", table)
    try:
        bind.commit()
    except Exception:
        logger.exception("Failed to commit paper-ledger migration cleanup")


def _assert_no_new_ledger_data(bind) -> None:
    existing = _tables(bind)
    for table in NEW_TABLE_NAMES:
        if table in existing:
            count = bind.exec_driver_sql(f"SELECT count(*) FROM {table}").scalar() or 0
            if count:
                raise RuntimeError(
                    "Cannot downgrade intraday paper ledger: new ledger data exists in "
                    f"{table}. Restore a pre-migration copy instead; refusing to delete accounting facts."
                )
    checks = (
        (
            "paper_accounts",
            "execution_mode = 'intraday_snapshot' OR ledger_start_at IS NOT NULL "
            "OR engine_status_json IS NOT NULL",
        ),
        (
            "paper_orders",
            "source = 'manual' OR execution_mode <> 'daily_open' OR status = 'open' "
            "OR activated_at IS NOT NULL OR expires_at IS NOT NULL OR trade_date IS NOT NULL "
            "OR idempotency_key IS NOT NULL OR request_fingerprint IS NOT NULL",
        ),
        (
            "paper_fills",
            "authorization_id IS NOT NULL OR risk_check_id IS NOT NULL "
            "OR quote_evidence_id IS NOT NULL",
        ),
        ("paper_cash_events", "event_type = 'dividend'"),
        (
            "paper_order_events",
            "event_type IN ('opened', 'activated', 'authorization_consumed', "
            "'reservation_released')",
        ),
    )
    for table, predicate in checks:
        if table not in existing:
            continue
        count = bind.exec_driver_sql(
            f"SELECT count(*) FROM {table} WHERE {predicate}"
        ).scalar() or 0
        if count:
            raise RuntimeError(
                "Cannot downgrade intraday paper ledger: new ledger rows exist in "
                f"{table}. Restore a pre-migration copy instead; refusing to delete accounting facts."
            )


def _drop_new_tables() -> None:
    bind = op.get_bind()
    existing = _tables(bind)
    for table in (
        "paper_corporate_action_events",
        "paper_order_authorizations",
        "paper_order_reservations",
        "paper_risk_checks",
        "paper_quote_evidence",
        "paper_corporate_entitlements",
        "paper_risk_settings",
        "paper_equity_snapshots",
    ):
        if table in existing:
            op.drop_table(table)


# ---------------------------------------------------------------------------
# entry points
# ---------------------------------------------------------------------------


def upgrade() -> None:
    bind = op.get_bind()
    _preflight(bind)
    state: dict = {"tables": [], "steps": [], "orders_index_created": False}
    try:
        _create_new_tables(state)
        _alter_accounts(state)
        _alter_positions(state)
        _alter_orders(state)
        _alter_fills(state)
        _alter_order_events(state)
        _alter_cash_events(state)
        _backfill(bind)
    except Exception:
        _cleanup_partial(state)
        raise


def downgrade() -> None:
    bind = op.get_bind()
    _assert_no_new_ledger_data(bind)
    _reverse_fills()
    _reverse_orders()
    _reverse_positions()
    _reverse_accounts()
    _reverse_order_events()
    _reverse_cash_events()
    _drop_new_tables()
