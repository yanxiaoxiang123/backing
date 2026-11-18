# Intraday Paper Trading Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在现有模拟账户上交付手动限价交易和人工批准后的 Agent 盘中交易，提供独立 `/paper` 页面，并保留原日线执行语义。

**Architecture:** 复用现有账户、行情服务、工具网关、审批和 PaperSoakRunner；盘中规则、证据及执行服务单独建模块，手动和 Agent 共用事务与账本。所有资产变更使用 Decimal、账户锁、追加事件和统一重放；前端通过现有认证 API 和 TanStack Query 接入。

**Tech Stack:** Python 3.12、FastAPI、SQLAlchemy、Pydantic v2、Alembic、SQLite、pytest；React 18、TypeScript、Ant Design、TanStack Query、ECharts、Vitest、Playwright。

**Spec:** `docs/superpowers/specs/2026-11-17-intraday-paper-trading-design.md`

**状态：** 实施计划，尚未执行。当前只允许文档编写与核对；下列测试、迁移、产品代码和检查点均为后续实施步骤，不是已完成记录。

## Global Constraints

以下条款摘自设计；各任务均须同时遵守完整设计。

- 单账户；空库初始资金仍为 100 万元，已有账户继续使用实际余额和持仓。
- 首版交易范围为**沪深主板普通 A 股**，需有可核验的上市状态、交易日历及当日价格限制。
- 当日有效的限价单；提供“填入当前价”的操作，其语义仍是限价单。
- 使用现有腾讯行情快照，目标每 3 秒检查一轮；这是轮询目标，不是行情延迟或成交时延保证。
- 采用“新快照到价、全单模拟成交”，不模拟交易所排队、逐笔成交或部分成交。
- “止损距离”用于风险测算，不会自动触发卖出，界面必须说明这一点。
- 历史账户和历史订单默认回填 `daily_open`；历史金额、持仓和成交不因启用新功能被清空。
- 旧接口未提供执行模式时仍按 `daily_open` 解释，账户已切到盘中时明确报模式冲突，不能自动改变旧客户端订单语义。
- 所有金融金额改用 `Numeric(20,4)`/Decimal，股票限价仍按证券价格步长校验。
- 佣金、税费四位小数按 `ROUND_HALF_UP` 固定舍入，API 金额以十进制字符串返回，前端展示两位；禁止使用二进制浮点做执行金额运算。
- 统一用 `Asia/Shanghai` 判断交易日和交易时段，数据库仍采用项目既有的 naive UTC 存储约定。
- 只有 `open` 且有有效、未消费的人工授权记录，才允许盘中成交。
- 首版同一证券同时只允许一个 `open` 委托，减少自相抵消和重复风控的歧义。
- 手动订单的人工授权保存在新表中；不把 `ApprovalRecord.run_id` 置空来改变整个 Agent Runtime 的模型。
- Agent 无权调用手动确认入口或批准自己的提议。Agent 的撤单工具仅可操作当前 Run 所属的订单；用户在模拟盘中可撤销本账户任一可撤订单。
- 首版不增加充值、提现或重置入口，避免在交易闭环前扩大账务范围。
- 首版部署目标为当前 SQLite + 单服务器 systemd 环境。
- 本次不提交/推送代码，也不修改远端服务。

## Review Focus

1. HTTP 超时后换预检标识重试同一经济意图，或批准、撤单、撮合同刻竞争：只留一份授权、冻结和成交，失败事务没有半张订单。归属 Task 6、7、14。
2. 快照源时钟略超前、接收时间早于报单，或多证券时间不同：时间容忍不能生成下单前成交，批次时间不能污染其他证券。归属 Task 2、7。
3. 上游改 checksum、停机跨过支付/上市日、或先卖完已上市股：不重复派息、不删除待上市权益、重放不重复增加现金。归属 Task 3、5、14。
4. 旧集中持仓缺风险设置、已激活订单阻碍修改、旧页面版本落后：可合法减仓，禁止旧证据继续授权和隐式改变全仓假设。归属 Task 4、6、12。
5. 有未定价资产、应收红利或无前日基准，页面隐藏后再显示：不显示完整的虚假收益，不拿应收买股票，立即刷新且不重复提交。归属 Task 4、10、11、13。

## 执行约定与文件职责

- 从 Git 根目录 `E:/stock` 理解本文路径；当前分支 `feat/intraday-paper-trading`。实施开始时按执行 skill 核对隔离工作区，并把未提交的设计/计划带入；不清理或携带无关资源。
- 后端 Run 命令的工作目录为 `backend/`；Windows 本机 `python` 必须解析到 `D:/anaconda3/envs/backing/python.exe`。CI 用其 Python 3.12 环境。前端 Run 命令在 `frontend/` 执行；不使用缺少 slowapi 的 base 环境。
- 每任务 Step 1 一并编写本任务所有步骤列出的命名测试；后续 GREEN 步骤列举的附加场景也在 RED 前写入。观察目标行为失败，再实现并观察通过。环境、导入路径、夹具错误不能替代目标行为的失败；只有该任务新增模块尚不存在的首次 ImportError 可作为起点，随后必须跑到行为断言。
- 提交步骤是候选检查点。只有用户另行授权 commit 才提交，未授权时记录已验证文件与结果后继续，不停下来反复询问。获准后仅暂存本任务文件，使用给定 Conventional Commit 主题和 `Co-Authored-By: Claude Code <noreply@anthropic.com>`；禁止 `git add .`。
- DB schema 只能通过 Alembic 升级；生产数据库备份、迁移或部署不在当前文档授权内。迁移演练只操作临时副本。
- 账户 revision 只在交易、冻结、设置、模式、暂停或权益状态变化时递增；单纯查询、预检落证据、行情心跳不能令自己的预检立即失效。
- 新执行函数使用 aware UTC 参数，写 DB 时显式转 naive UTC；交易日用上海时间。只在旧 API/归因的兼容出口转换为 float，不能把转换结果送回资金计算。

| 文件/区域 | 职责 |
| --- | --- |
| `app/domain/paper.py` | 新 API 请求/响应、Decimal JSON 序列化、严格字段校验 |
| `app/agent_runtime/paper/contracts.py` | 内部不可变证据、账户事实、风险结果及重放结果类型 |
| `paper/money.py`、`paper/errors.py` | 金额舍入与版本费用；稳定 AppError 子类 |
| `models/paper_trading.py`、新迁移 | 既有账本扩展、新证据/授权/冻结/权益表及约束 |
| `paper/evidence.py`、`paper/intraday_rules.py` | 现有行情/规则的执行证据适配；纯时间与到价判断 |
| `paper/ledger.py`、`paper/replay.py` | 不含网络、可组合的账务写入；纯事件重放与核账 |
| `paper/risk_settings.py`、`services/paper_intraday_risk.py` | 用户全仓风险设置与独立盘中风险引擎 |
| `paper/corporate_actions.py` | 元数据覆盖校验、权益资格、分阶段结算和阻碍 |
| `paper/orders.py`、`paper/matching.py` | 预检/提议/人工激活/撤单；快照成交事务 |
| `paper/control.py`、`paper/soak.py`、`paper/locking.py` | 模式/暂停、恢复、唯一 runner 和生命周期 |
| `paper/valuation.py`、`paper/queries.py` | 完整性、权益基准和新的查询投影 |
| `agent_api/paper.py`、`tools/execution.py` | 薄 REST / 工具适配，不各写账务逻辑 |
| 前端 `types/paper.ts`、`services/paper.ts`、`hooks/usePaper*.ts` | 字符串金额契约、共享查询与可见性轮询 |
| 前端 `components/paper/`、`pages/PaperTrading.tsx` | 共用下单/风险编辑、账户记录与权益图表 |

以上后端路径省略 `backend/` 前缀。保留 `service.py` 的旧公开入口，按模式委派；不把所有新职责堆入原文件。Tasks 1–10 逐步构成执行底座，11–13 接前端，14 综合验收；这些是同一账户闭环的依赖任务，不能单独交付一个绕过未完成风控的交易入口。

## 共享接口字典

Task 1 定义这些类型，后续任务不得各自创建同义 dict。请求/view 在 `app/domain/paper.py`，内部类型在 `paper/contracts.py`。

| 类型 | 固定字段/含义 |
| --- | --- |
| `OrderIntent` | `stock_code: str`、`side: Literal['buy','sell']`、`quantity: int`、`limit_price: Decimal`、`execution_mode: Literal['intraday_snapshot']`；经济指纹只含规范化经济参数 |
| `QuoteEvidence` | `stock_code`、`last/previous_close: Decimal`、`volume_shares: int`、`market_at/received_at: datetime`、`source_id/vendor/fingerprint: str`、原始 payload 与状态/缓存信息 |
| `SecurityRules` | 交易日、主板/普通股资格、停牌状态、tick、上下限、日历及证券状态证据版本；任何缺项不可变成已核验 |
| `QuoteQualification` | `kind: Literal['baseline','advance','skip','reset']`、`quote: QuoteEvidence`、`reason: str | None`；无 advance 不撮合 |
| `AccountFacts` | `revision: int`、`cash/initial_cash/receivable: Decimal`、已上市/待上市持仓及成本池、有效冻结、当日买入事实 |
| `RiskSettingsSnapshot` | `version: int`、`stops: dict[str, Decimal]`，版本属于全账户 |
| `CorporateActionTerms` | 证券、登记/除权/支付/上市日期、`cash_per_share/bonus_ratio: Decimal`、已实施证明、来源及公告/观测时间、业务键和 checksum |
| `CorporateActionBundle` | 条款集合、逐证券/类型/区间覆盖证明、当日同步时间、未解决原因；verified empty 和 missing 分开 |
| `ExecutionFacts` | `account_revision: int`、`quotes/rules/prior_volumes` 映射、`actions: CorporateActionBundle`、`observed_at: datetime` |
| `RiskDecision` | `allowed: bool`、稳定原因码、冻结/费用/仓位/止损风险估计、`engine_version`、policy/settings/account 版本、输入指纹 |
| `FeeBreakdown` / `MatchDecision` | commission/stamp_tax/transfer_fee/total均Decimal、费用版本`paper-fees-v1`；到价结果eligible: bool、price: Decimal或None、reason: str或None |
| `CorporateSettlementResult` | processed: int、blockers: list[str]；不能因部分阶段已处理就隐藏其他阻碍 |
| `PaperControlView` | execution_mode、paused、revision、blockers；模式/暂停写接口返回的控制状态，不依赖尚未完成的估值 |
| `ReplayState` / `ReplayAudit` | 重放现金、已上市/待上市股数、总成本、应收、冻结和末序号；`ok: bool`、差异与阻碍集合 |
| `PaperRecordFilters` / `PaperRecordPage` | source/mode/status、date_from/date_to、order_id为可选严格字段；Page按kind返回orders/fills/cash_events/corporate_actions/points资源键及next_cursor；非法或跨筛选游标拒绝 |
| `PreviewView` / `OrderView` | 预检 ID、30 秒到期、经济指纹、绑定版本和风险；订单 ID/来源/模式/状态/有效期/证据关联，金额统一字符串 |
| `CycleSummary` / `EngineHealth` | 本轮处理/成交/到期/跳过计数及原因；leader、最后接收/成功时间、逐票 market_at、异常、恢复及账务阻碍 |
| `PaperSummaryView` / `PaperPositionView` / `EquityPointView` | Task 10 定义的完整账户/资产投影；完整性、估值时间、缺价原因及收益基准可用性为必填状态 |

`IntradayRunRiskRequest` 显式包含 `execution_mode='intraday_snapshot'`、targets/受服务端约束的limits、逐目标 `limit_prices: dict[str, Decimal]`、`risk_settings_version: int`。盘中target_weight/stop_loss_pct和限额比例采用Decimal字段，沿用既有字段含义，不直接继承旧float字段；服务端现有RiskLimits只经十进制文本归一化参与盘中比较。`IntradayRunRiskView` 包含独立版本风险产物、账户/设置版本和建议 `OrderIntent` 列表；原 `PortfolioRiskRequest` 和 `portfolio-risk-v1` 返回保持日线契约。

---

### Task 1: 金额、数据模型与兼容迁移

**Files:** Create `backend/app/domain/paper.py`、`backend/app/agent_runtime/paper/{contracts,money,errors}.py`、`backend/migrations/versions/20261117_01_intraday_paper_trading.py`、`backend/tests/test_paper_intraday_migration.py`；Modify `backend/app/models/paper_trading.py`、`backend/app/models/__init__.py`、`backend/app/agent_runtime/paper/{service,rules,attribution}.py`、`backend/tests/conftest.py`；Test 现有 `test_paper_{service,rules,attribution}.py`。

**Interfaces:** Consumes 当前 revision `20261031_01` 的模型和旧 API 契约；执行前核对仍为单 head，若已推进只改 `down_revision`。Produces 共享接口字典；`money(value: Decimal | str | int) -> Decimal`（拒绝 float/非有限值）、`estimate_fees(side: str, price: Decimal, quantity: int) -> FeeBreakdown`、`economic_fingerprint(intent: OrderIntent) -> str`。提供 `paper_db`（临时文件 SQLite、FK 开启、可另开连接）、`paper_clock`（可设置 aware 时间的 callable）、`paper_seed`（创建旧/新账户及可核验证券/日历/成交数据）测试夹具。

- [ ] **Step 1: 写失败测试。** `test_upgrade_preserves_legacy_ledger` 从旧 head 建临时数据库，种账户/订单/审批/fill/cash event 后升级，断言金额为 Decimal、数值按十进制四位保留、条数不变、模式 daily_open；`test_manual_nullable_run_agent_required` 断言 manual 可无 Run、agent 无 Run 违反约束；`test_run_and_evidence_delete_is_restricted` 断言有账务引用的 Run、approval、risk artifact、执行证据不能删除。`test_money_rounds_half_up` 断言 `money('0.00005') == Decimal('0.0001')`、NaN/Infinity/float 被拒。
- [ ] **Step 2: RED。** Run `python -m pytest tests/test_paper_intraday_migration.py -q`；Expected 新字段/约束/金额断言失败，不可连接个人数据库。
- [ ] **Step 3: 实现模型及 Alembic batch migration。** 所有原金融 Float 转 Numeric(20,4)，旧值 `Decimal(str(value))` 四位归一，不重算历史费用。按设计第 8 节建八张新表；order 增 source/mode/类型/激活与到期/交易日/幂等主体操作指纹，position 增 pending_quantity、total_cost，account 增 revision/ledger_seq/risk_settings_version/暂停/账务起点及engine_status_json。增加 open 与所需事件 CHECK、金额/股数非负、每单授权/冻结唯一、`(principal,operation,idempotency_key)` 唯一、权益业务键阶段唯一；SQLite为intraday_snapshot且status=open建stock_code部分唯一索引，其他受支持dialect使用等价约束。盘中全量成交用 `fill_seq=1` 及既有唯一键防重。旧订单回填 agent/daily_open，订单到 Run 改 RESTRICT，相关证据改保留引用；不放宽 ApprovalRecord 的 Run。旧 fill 的 ledger_seq 按既有重放顺序稳定回填，重放顺序与原账户一致。新增表须被 Alembic metadata 导入。旧日线资金计算一并改 Decimal，旧费用函数的历史 float 调用仅在兼容入口规范化；旧 JSON 出口/归因明确转为旧数值类型。新金额序列化固定十进制文本，金融值保留四位。
- [ ] **Step 4: GREEN。** Run `python -m pytest tests/test_paper_intraday_migration.py tests/test_paper_service.py tests/test_paper_rules.py tests/test_paper_attribution.py -q`；Expected 全部 PASS，升级失败回滚不留半套表；迁移不可丢失的 downgrade 必须明确拒绝，不删新账。
- [ ] **Step 5: 检查点。** `feat: add precise intraday paper ledger schema`；记录迁移前后余额、股数、条数和旧 API 类型比对结果，遵守全局提交规则。

### Task 2: 腾讯快照证据与纯交易规则

**Files:** Create `backend/app/agent_runtime/paper/{evidence,intraday_rules}.py`、`backend/tests/test_paper_intraday_evidence.py`、`backend/tests/test_paper_intraday_rules.py`；Modify `backend/app/services/tencent_realtime.py`（保留原始十进制执行字段）、`backend/app/services/realtime_service.py`（保留执行元信息，展示契约不变）；Test 现有 realtime / tencent 测试。

**Interfaces:** Consumes Task 1 的 QuoteEvidence/SecurityRules/QuoteQualification/OrderIntent 和费用函数。Produces `load_execution_facts(db: Session, stock_codes: set[str], *, now: datetime) -> ExecutionFacts`（网络在锁外）；`normalize_quote(row: Mapping[str, Any], *, received_at: datetime, provider: str) -> QuoteEvidence`；`qualify_quote(previous: QuoteEvidence | None, current: QuoteEvidence, *, now: datetime) -> QuoteQualification`；`match_snapshot(intent: OrderIntent, qualification: QuoteQualification, rules: SecurityRules, *, activated_at: datetime, now: datetime) -> MatchDecision`（含 eligible、price、reason）。公司行为 bundle 的加载接 Task 5；该任务完成前只能返回unverified，不能伪造已覆盖，不在此实现结算。

- [ ] **Step 1: 写失败测试。** `test_each_security_uses_own_market_time` 两票 09:30:10/09:30:01 不共享批次时间；`test_volume_lots_normalized_to_shares` 123 手→12300 股。参数化 `test_age_boundaries`：now−market_at 为 −2/0/10 秒通过，−2.001/10.001 拒绝；`test_pre_activation_received_quote_never_matches` 即使源时间晚于激活，received_at 不晚仍拒绝。`test_first_duplicate_out_of_order_reset_and_next_day` 分别断言 baseline/skip/skip/reset/baseline，不成交。
- [ ] **Step 2: RED。** Run `python -m pytest tests/test_paper_intraday_evidence.py tests/test_paper_intraday_rules.py -q`；Expected 新规则缺失或时间/单位行为断言失败。
- [ ] **Step 3: 实现规范化和纯判定。** 只接受有效腾讯快照，不伪造 bid/ask、market_at 或日线 batch_id；保留 FetchResult ok/empty/unavailable、stale/cache_age。用实际 provider 原始十进制字段创建 Decimal（不得先经 float 再用于执行），保留上游现有展示字段兼容。验证判定时间和源时间均在 09:30≤t<11:30 或 13:00≤t<14:57；确认交易日/状态/规则。买 last≤limit、卖 last≥limit，涨停买/跌停卖拒绝；tick、100股/清仓零股、正有限价格、T+1 输入均明确校验。量必须递增，回退告警并重建基线，跨日清空；审计存原始负年龄，展示 max(age,0)。
- [ ] **Step 4: GREEN。** 同 Step 2；同时验证 Step 1 写入的 `test_trading_session_boundaries`（09:30、11:30、13:00、14:57、15:00、节假日/未知日历）、`test_touch_limit_uses_snapshot_price`、`test_limit_locked_and_missing_rules_skip`、`test_fee_schedule`（100股×10元：买佣金5、过户0.0100；卖另印花0.5000），再运行受影响既有行情测试；Expected 全部 PASS，empty 仍200、unavailable仍503。
- [ ] **Step 5: 检查点。** `feat: validate causal intraday quote evidence`。

### Task 3: 原子账务原语与统一重放

**Files:** Create `backend/app/agent_runtime/paper/ledger.py`、`backend/tests/test_paper_intraday_ledger.py`；Modify `backend/app/agent_runtime/paper/replay.py`、`backend/scripts/paper_replay_audit.py`；Test 现有 `backend/tests/test_paper_replay.py`。

**Interfaces:** Consumes Task 1 模型、金额和事件类型。Produces `read_account_facts(db: Session, *, now: datetime) -> AccountFacts`；`reserve_order(db: Session, order: PaperOrder, *, now: datetime) -> PaperOrderReservation`；`release_reservation(db: Session, order: PaperOrder, *, reason: str, now: datetime) -> None`；`record_fill(db: Session, order: PaperOrder, *, price: Decimal, quote_id: int, risk_check_id: int, now: datetime) -> PaperFill`；`replay_paper_ledger(db: Session) -> ReplayState`、`audit_paper_ledger(db: Session) -> ReplayAudit`。写原语要求调用者已持账户锁/事务，不自行 commit、不访问网络；旧 `replay_account` 作为兼容适配保留。

- [ ] **Step 1: 写失败测试。** `test_reservation_is_not_cash_spending` 冻结1005.0100后现金仍1000000.0000、可用998994.9900、无buy流水；`test_improved_fill_releases_surplus` 限价10、成交9.90、100股后现金999004.9901，冻结归零。`test_replay_merges_fills_and_corporate_stages_once` 手工事件输入含100元应收→到账，最终现金只加100一次；`test_pending_only_position_keeps_cost_pool` 已上市归零且pending>0，仍保留成本池。
- [ ] **Step 2: RED。** Run `python -m pytest tests/test_paper_intraday_ledger.py -q`；Expected 冻结/成本池/统一事件重放断言失败。
- [ ] **Step 3: 实现账务原语。** 现金只由 cash events 重放；统一 ledger_seq 合并 fill/公司阶段事件重建资产；order events 重建冻结。费用按新模型显式写买卖/fee，不能双扣；买卖现金事件只记不含费成交额，fee现金事件记各项费用之和，freeze/release不记现金事件。成本以 total_cost 为权威，avg_cost 为四位展示投影；部分卖出分摊四位成本，最后一份经济持股清零时释放剩余成本，送转只改分母。T+1 从当日买入 fill 计算，股份上市事件不计为买入。每次资产/冻结变更追加事件并递增 revision。仅有效未用授权可记成交，授权消费、fill、现金、成本和冻结均在外层事务内。
- [ ] **Step 4: GREEN。** Run `python -m pytest tests/test_paper_intraday_ledger.py tests/test_paper_replay.py -q`；Expected 全部 PASS；同时验证 Step 1 写入的 `test_fill_exception_rolls_back_every_projection`（flush后注入异常，独立会话查无半笔账）、`test_replay_needs_no_provider`、`test_audit_detects_cash_share_and_reservation_drift`。核账现金差异>0.01或任何股数不符必须失败，成本/冻结/应收差异也不得被忽略。
- [ ] **Step 5: 检查点。** `feat: add replayable paper reservations and settlement`。

### Task 4: 全仓风险设置与盘中风险引擎

**Files:** Create `backend/app/agent_runtime/paper/risk_settings.py`、`backend/app/services/paper_intraday_risk.py`、`backend/tests/test_paper_risk_settings.py`、`backend/tests/test_paper_intraday_risk.py`；Modify `backend/app/services/paper_order_risk.py`（显式版本 dispatch）；Test 现有 `test_paper_{order_risk,risk_assessment}.py`。

**Interfaces:** Consumes AccountFacts/ExecutionFacts/OrderIntent、现有 RiskLimits、Task 3 账户事实。Produces `get_risk_settings(db: Session) -> RiskSettingsSnapshot`；`save_risk_setting(db: Session, stock_code: str, stop_loss_pct: Decimal, *, expected_version: int, actor: str, now: datetime) -> RiskSettingsSnapshot`；`evaluate_intraday_risk(intent: OrderIntent, account: AccountFacts, facts: ExecutionFacts, settings: RiskSettingsSnapshot, limits: RiskLimits, *, exclude_order_id: str | None = None, fill_price: Decimal | None = None) -> RiskDecision`；`assess_intraday_run_risk(db: Session, run_id: str, request: IntradayRunRiskRequest, *, facts: ExecutionFacts, now: datetime) -> IntradayRunRiskView`。引擎版本固定 `portfolio-risk-intraday-v1`。

- [ ] **Step 1: 写失败测试。** `test_settings_cas_and_account_wide_version` 版本0保存0.05→1，再用0写0.08冲突且仍0.05；`test_active_order_blocks_setting_change` 覆盖open和旧approved。`test_unconfigured_concentrated_position_can_reduce` 缺stop且集中度超15%仍可合法减仓，不可增仓；`test_pending_shares_and_receivable_risk` pending计入敞口、应收计入权益但不可花/不可充现金储备。`test_fill_excludes_own_reservation` 不双扣本单冻结。
- [ ] **Step 2: RED。** Run `python -m pytest tests/test_paper_risk_settings.py tests/test_paper_intraday_risk.py -q`；Expected 新风险入口/设置版本或减仓断言失败。
- [ ] **Step 3: 实现设置与风险。** 设置范围(0,1]，锁内 compare-and-set、追加actor/old/new/version，清仓不删；未成交不能隐式保存。按现配置上限15%/80%/10%/1%/5%/5%验证，不接客户端更宽限额。手动 exact quantity/limit 不改数量；Agent按目标权重以限价和费用保守整手建议，返回数量依据，再逐建议执行同一 exact risk；不使其他未批准建议变成实际冻结。保存全账户版本，旧预检/待批标识失效；request stop与保存值不符报risk_settings_mismatch。Run artifact仍核对所属Run、文件hash、输入、时效及独立引擎版本，不能接受日线v1来授权盘中单。
- [ ] **Step 4: GREEN。** 同 Step 2 加现有两组风险测试；Expected 全部 PASS。新增 `test_setting_change_invalidates_old_preview_and_proposal`、`test_limits_cannot_be_relaxed`、`test_manual_quantity_is_not_resized`、`test_pure_reduce_still_checks_t1_fees_and_cash`；减仓例外不能绕过时段、证券资格、T+1和费用后非负。
- [ ] **Step 5: 检查点。** `feat: add versioned intraday paper risk checks`。

### Task 5: 公司行为证据、权益与结算

**Files:** Create `backend/app/agent_runtime/paper/corporate_actions.py`、`backend/tests/test_paper_corporate_actions.py`；Modify `backend/app/agent_runtime/paper/evidence.py`、`backend/app/services/market_data_sync.py`（补执行需要的实际实施/覆盖证据，不改回测历史解释）；Test `backend/tests/test_paper_intraday_ledger.py` 及既有 corporate action 测试。

**Interfaces:** Consumes Task 1 条款/bundle/模型、Task 3账务与重放、现有 `sync_metadata(db,code,start,end,*,provider=None,rate_limit_s=1.0)`、`metadata_snapshot`、`actions_at`。Produces `load_corporate_action_bundle(db: Session, stock_codes: set[str], *, now: datetime) -> CorporateActionBundle`（必要同步在账本锁外，复用当日覆盖）；`settle_corporate_actions(db: Session, bundle: CorporateActionBundle, *, now: datetime) -> CorporateSettlementResult`（processed、blockers，调用者锁/事务内，无网络）；`corporate_action_blockers(db: Session) -> list[str]`。

- [ ] **Step 1: 写失败测试。** `test_record_date_ownership_not_current_quantity` 登记日买入持至收盘有权、登记日卖出无权、除权日新买无旧权。`test_cash_entitlement_then_payment_is_equity_neutral` 1000股×0.1→100应收，支付日现金+100、应收−100。`test_integer_bonus_listing_and_cost_pool` 10转2→pending200，上市前不可卖、上市日可卖、总成本不变；已上市全卖仍保留pending。`test_missing_coverage_differs_from_verified_empty` 前者阻碍、后者正常。
- [ ] **Step 2: RED。** Run `python -m pytest tests/test_paper_corporate_actions.py -q`；Expected 权益阶段和证据覆盖断言失败。
- [ ] **Step 3: 实现 Decimal 持久化权益。** 复用既有登记/应收/待上市语义，不调用回测float账本执行资金。现 sync_metadata 会分步提交且标历史实施分配，不能仅凭返回batch IDs或推导公告日期视为盘中完整成功；需要两类覆盖均完整、当天成功且记录真实observed_at，条款具实际已实施与公告证据。缺确证则明确阻碍，不猜日期。首次启用审计遗留账务，写起点前不自动补钱。业务键(证券、登记日、除权日、类型)+阶段去重；已入账条款实质改变、零碎分配、配股/换股/退市、覆盖冲突置 corporate_action_unresolved，整账户不新激活/成交。记录effective_date/recorded_at、固定tax_rate=0、来源修订，重复checksum变化不重复派息。合资格股数由登记日收盘账本事实重建；同日权益先于交易，锁内结算与revision/事件同事务。
- [ ] **Step 4: GREEN。** 同 Step 2 加 Task 3账本测试；Expected 全部 PASS。同时验证 Step 1 写入的 `test_restart_catches_up_due_phases_without_fill`、`test_source_revision_is_not_new_entitlement`、`test_fractional_or_corrected_action_blocks_account`、`test_settlement_failure_is_atomic`、`test_unknown_announcement_is_not_implemented_evidence`；无外网fixture也能完整重放。
- [ ] **Step 5: 检查点。** `feat: settle auditable paper corporate entitlements`。

### Task 6: 共用预检、人工授权、激活与撤单

**Files:** Create `backend/app/agent_runtime/paper/orders.py`、`backend/tests/test_paper_intraday_orders.py`；Modify `backend/app/agent_runtime/paper/service.py`（批准按模式委派）；Test `backend/tests/test_paper_service.py`。

**Interfaces:** Consumes Tasks 2–5 的事实、风险、权益和账务。Produces `preview_manual_order(db: Session, intent: OrderIntent, *, actor: str, facts: ExecutionFacts, now: datetime) -> PreviewView`；`confirm_manual_order(db: Session, intent: OrderIntent, *, preview_id: str, idempotency_key: str, actor: str, facts: ExecutionFacts, now: datetime) -> OrderView`；`propose_intraday_order(db: Session, intent: OrderIntent, *, run_id: str, risk_artifact_id: int, idempotency_key: str, actor: str, facts: ExecutionFacts, now: datetime) -> OrderView`；`decide_intraday_approval(db: Session, approval_id: int, decision: Literal['approved','rejected'], *, actor: str, facts: ExecutionFacts, now: datetime) -> OrderView`；`cancel_paper_order(db: Session, order_id: str, *, actor: str, run_id: str | None, now: datetime) -> OrderView`。REST/工具只调这些公开入口；每入口自行统一账户锁和一个事务，内部组合函数不commit。

- [ ] **Step 1: 写失败测试。** `test_preview_has_no_order_authorization_or_reservation`；`test_confirm_binds_human_and_freezes_once` 确认后open、run_id为空、授权来自actor、现金冻结一次。`test_retry_same_intent_with_new_preview_returns_original_order` 同主体同key同经济参数但新preview返回原order_id（优先查幂等结果），换价格冲突；不同主体/操作域不混用。`test_agent_proposal_only_reserves_after_human_approval` pending无冻结，批准才open。
- [ ] **Step 2: RED。** Run `python -m pytest tests/test_paper_intraday_orders.py -q`；Expected 激活/幂等/授权断言失败。
- [ ] **Step 3: 实现三阶段前两阶段事务。** 预检落risk check和quote evidence，30秒有效且绑定actor/指纹/revision/settings_version，不能修改设置；新确认须校验未过期、同参数同主体并重新检查事实。先完成权益、检查pause/mode/rules/time/事实新鲜度/风险/同票open，再写订单、人工授权、冻结和事件；回滚不留半单。Agent提议保留Run/artifact/ApprovalRecord，批准失败保持pending且无冻结；旧设置版本报risk_settings_changed必须新提议。approved/rejected/terminal重放不能再激活。撤单、释放、授权失效、审批同步同事务；用户可撤本账户，run_id非空调用只能撤当前Run的agent订单。
- [ ] **Step 4: GREEN。** 同 Step 2 加 `tests/test_paper_service.py`；Expected 全部 PASS。同时验证 Step 1 写入的 `test_expired_preview_and_changed_account_reject`（30秒到期边界明确为now>=expires_at）、`test_setting_mismatch_never_updates_setting`、`test_cancel_is_idempotent_but_filled_conflicts`、`test_two_connections_compete_for_last_cash`、`test_failure_after_authorization_flush_rolls_back_all_rows`、`test_approval_cannot_cross_run_or_reuse_terminal_order`。
- [ ] **Step 5: 检查点。** `feat: share paper order activation and authorization`。

### Task 7: 快照撮合与并发下的整笔成交

**Files:** Create `backend/app/agent_runtime/paper/matching.py`、`backend/tests/test_paper_intraday_matching.py`；Modify `backend/app/agent_runtime/paper/service.py`（保留旧run_matching_cycle并显式dispatch）；Test 既有 paper service / tools 测试。

**Interfaces:** Consumes Tasks 2–6。Produces `run_intraday_matching_cycle(db: Session, *, facts: ExecutionFacts, qualifications: Mapping[str, QuoteQualification], now: datetime) -> CycleSummary`；事务内部用 `match_snapshot`、`evaluate_intraday_risk(..., exclude_order_id=order.order_id, fill_price=qualification.quote.last)`、`record_fill`。现 `run_matching_cycle(db: Session) -> dict[str,int]` 的旧调用继续日线语义；账户盘中时必须明确走新周期，不复用 `_match_one` 的日线价格。

- [ ] **Step 1: 写失败测试。** `test_new_qualifying_snapshot_fills_at_last_price_once` baseline后递增量新快照触价，仅一笔fill且授权used/冻结0；`test_ineligible_quotes_leave_order_open` 重复、乱序、received_at<=activated_at均不成交。`test_missing_evidence_waits_but_new_hard_risk_cancels` 缺行情保留open，完整证据下硬风险失败则cancelled/risk_blocked且释放并告警。`test_cancel_fill_race_has_one_terminal_outcome` 只允许filled或cancelled之一，二者不并存。
- [ ] **Step 2: RED。** Run `python -m pytest tests/test_paper_intraday_matching.py -q`；Expected 缺新撮合入口或并发/状态断言失败。
- [ ] **Step 3: 实现撮合事务。** 网络已由facts提供；拿锁后重新读revision/state/pause、当前真实时刻和quote age，facts.revision不匹配则跳过重新获取，不拿过时账户风险继续执行。先结算应生效权益，再按activated_at/order_id稳定顺序逐单重读账户；自己的结算导致revision更新时从当前状态重算风险，不能复用早先结果。要求advance、双时间严格晚于激活、有效未消费授权、同模式。到价后同事务写risk/quote证据、fill、成本/资金、事件、授权消费和冻结释放；唯一约束/条件状态更新是最终防线。临时缺证据不按硬风险撤单。
- [ ] **Step 4: GREEN。** 同 Step 2 加原paper service/tools测试；Expected 全部 PASS。同时验证 Step 1 写入的 `test_lock_wait_rechecks_quote_age`、`test_two_processes_cannot_double_fill`（文件SQLite和独立进程）、`test_no_authorization_never_fills`、`test_failure_between_cash_and_fill_rolls_back`、`test_full_risk_recheck_uses_latest_account_after_previous_fill`。旧目标日日线在15:30前仍不成交，之后按旧日线open记账。
- [ ] **Step 5: 检查点。** `feat: match paper orders from causal snapshots`。

### Task 8: REST 与 Agent 工具接入、身份和旧接口兼容

**Files:** Modify `backend/app/agent_api/paper.py`、`backend/app/tools/execution.py`、`backend/app/tools/registry.py`（沿用现有注册方式）、`backend/app/agent_runtime/paper/service.py`；Create `backend/tests/test_paper_intraday_api.py`；Modify `backend/tests/test_paper_api.py`、`backend/tests/test_paper_tools.py`。

**Interfaces:** Consumes Task 4风险入口、Task 6订单入口、Task 7撮合入口。Produces authenticated REST：`GET /paper/risk-settings` 返回RiskSettingsSnapshot，`POST /paper/risk-settings` 接stock_code/stop_loss_pct/expected_version并调用Task 4保存；`POST /paper/orders/preview` 接OrderIntent，`POST /paper/orders` 接intent+preview_id及`Idempotency-Key`请求头，`POST /paper/orders/{order_id}/cancel`；原Run risk接受daily默认请求或显式IntradayRunRiskRequest，原paper-orders的ProposeOrderParams增加显式mode及盘中必须的limit_price/idempotency_key，decide按固定订单模式委派。工具继续使用ToolContext，运行主体来自context，不接受参数actor。

- [ ] **Step 1: 写失败测试。** `test_manual_authenticated_csrf_confirm_flow` 用同一个paper_db、真实session登录/CSRF中间件完成保存设置→预检→确认，断言无CSRF为403、有CSRF为201、授权身份不能被body覆盖；`test_same_database_agent_approval_happy_path` 风险产物→提议→实际批准，断言open和冻结，不沿用现有仅bogus decision/另一DB的错误分支测试。`test_agent_allowlist_has_no_manual_confirm_approve_or_save_setting` 检查注册表无上述能力；`test_agent_cancel_cannot_modify_other_run_or_manual_order` 必须拒绝。
- [ ] **Step 2: RED。** Run `python -m pytest tests/test_paper_intraday_api.py tests/test_paper_tools.py -q`；Expected 新路径404、权限/真实审批行为失败；先排除fixture数据库不一致造成的假404。
- [ ] **Step 3: 实现薄接口。** 新写接口extra=forbid且actor只取get_authenticated_actor；注册表仅增加风险设置只读工具，不暴露人工操作。原_propose_order/_cancel_order调用共用服务，补当前Run归属检查；Agent事实仍经typed gateway，不让模型直接请求供应商。Run提议的幂等键放工具参数，manual创建用HTTP头；日线缺mode仍daily_open，遇盘中账户明确mode_conflict。旧`/paper/match`仅保留daily_open的手动演示触发；盘中账户返回409 mode_conflict，盘中成交只由持leader锁的runner处理，不能绕过baseline重复撮合。新错统一AppError envelope，原日线HTTP返回保持兼容。
- [ ] **Step 4: GREEN。** Run `python -m pytest tests/test_paper_intraday_api.py tests/test_paper_api.py tests/test_paper_tools.py -q`；Expected 全部PASS。固定错误映射：非法参数422；quote_stale/quote_unavailable/calendar_unknown/rules_unavailable为503；资金/可卖不足、T+1、preview_expired/preview_stale、risk_settings_mismatch/changed、mode_conflict/order_state_conflict/idempotency_conflict、暂停/非交易时段、corporate_action_unresolved/ledger_inconsistent为409；对象不存在/越Run访问404。测试外部X-API-Key、伪造actor、缺认证、JSON金额字符串，以及旧account/orders包装及数值类型。所有认证/CSRF测试必须覆盖main.py等价中间件组合，不能只override认证依赖。
- [ ] **Step 5: 检查点。** `feat: expose authorized intraday paper order APIs`。

### Task 9: 唯一后台引擎、模式、暂停与恢复

**Files:** Create `backend/app/agent_runtime/paper/control.py`、`backend/tests/test_paper_intraday_runner.py`；Modify `backend/app/agent_runtime/paper/{soak,locking}.py`、`backend/app/agent_api/paper.py`；Modify `backend/main.py` 仅在生命周期接线需要时；Test 旧PaperSoakRunner相关测试。

**Interfaces:** Consumes Task 3核账、Task 5权益、Task 7撮合。Produces `paper_runner_leader(db: Session) -> ContextManager[bool]`；`recover_paper_account(db: Session, *, facts: ExecutionFacts, now: datetime) -> ReplayAudit`；`set_execution_mode(db: Session, mode: Literal['daily_open','intraday_snapshot'], *, actor: str, facts: ExecutionFacts, now: datetime) -> PaperControlView`；`set_trading_state(db: Session, paused: bool, *, actor: str, now: datetime) -> PaperControlView`；`expire_intraday_orders(db: Session, *, now: datetime) -> int`；`read_engine_health(db: Session) -> EngineHealth`。mode/state返回独立控制状态，本任务可以完整测试，不依赖Task 10估值。PaperSoakRunner保留现有start/stop/running及daily interval，新增keyword `intraday_interval_s: float = 3.0`。

- [ ] **Step 1: 写失败测试。** `test_two_processes_elect_one_runner` 两独立进程同文件DB只有leader调用fetch/match，leader退出后另一个可接管；`test_restart_preserves_today_expires_yesterday_and_baselines` 当日open不丢、昨天到期、第一轮无成交；`test_pause_persists_but_allows_cancel_expiry_and_due_entitlement` 重建runner仍暂停，健康权益仍可结算。
- [ ] **Step 2: RED。** Run `python -m pytest tests/test_paper_intraday_runner.py -q`；Expected leader、恢复或暂停行为失败，测试用可控clock/fetch与事件同步，不sleep等待真实交易时间。
- [ ] **Step 3: 实现控制与恢复。** 独立runner进程间锁与短paper_mutation_lock分开，按规范化DB身份命名，SQLite首版支持Windows/Linux；follower不拉行情、不写成交。leader循环串行，无超时叠加；daily沿用60秒，intraday目标3秒。启动先核账→过期→已核验到期权益→建基线；不一致持久化阻碍，禁止交易但能查询/撤单。pause和恢复都持久化，恢复清baseline但不能清账务阻碍。15:00/跨日过期同步审批/授权/冻结。facts只拉持仓+活动单，确认/拟买入请求额外拉目标证券及全部保留资产，metadata按日成功覆盖缓存、失败可重试，不每3秒强刷；网络均在账本锁外，轮次新鲜度仍须锁内复核。模式变更和无在途检查同锁事务，覆盖pending_approval/approved/open；进入盘中先核对账户可重建、现持仓资格、遗留公司权益与coverage，缺stop不独自阻止启用；应收/pending/公司阻碍禁止切回daily。
- [ ] **Step 4: GREEN。** Run `python -m pytest tests/test_paper_intraday_runner.py tests/test_paper_intraday_api.py -q`；Expected PASS。同时验证 Step 1 写入的 `test_pause_does_not_bypass_company_blocker_on_resume`、`test_switch_blocks_all_nonterminal_orders_and_unsettled_assets`、`test_legacy_unreconciled_company_action_blocks_enablement`、`test_fetch_runs_without_mutation_lock`、`test_timeout_does_not_overlap_cycles`、`test_daily_orders_keep_existing_schedule`。健康状态含leader、接收/来源时间和skip reason，心跳不修改经济revision；这些健康字段在Step 3实现。
- [ ] **Step 5: 检查点。** `feat: recover and coordinate intraday paper execution`。

### Task 10: 权益、完整性与记录查询

**Files:** Create `backend/app/agent_runtime/paper/{valuation,queries}.py`、`backend/tests/test_paper_intraday_queries.py`；Modify `backend/app/domain/paper.py`、`backend/app/agent_api/paper.py`、`backend/app/agent_runtime/paper/{soak,service}.py`。

**Interfaces:** Consumes AccountFacts、RiskSettingsSnapshot、EngineHealth、CorporateActionBundle和重放事实。Produces `get_paper_summary(db: Session, *, now: datetime) -> PaperSummaryView`、`get_paper_positions(db: Session, *, now: datetime) -> list[PaperPositionView]`；`record_equity_snapshot(db: Session, *, facts: ExecutionFacts, kind: Literal['intraday','close'], now: datetime) -> EquityPointView`；`list_paper_records(db: Session, kind: Literal['orders','fills','cash-events','corporate-actions','equity'], *, filters: PaperRecordFilters, cursor: str | None, limit: int) -> PaperRecordPage`。Page用各资源原包装键，外加next_cursor；orders始终保留orders。新增GET summary/positions/fills/cash-events/equity，positions返回`{positions: PaperPositionView[]}`，其余按资源包装；风险设置GET/POST沿用Task 8，mode/state沿用Task 9。公司行为标签数据使用GET `/paper/corporate-actions`（实现所需的只读投影，不增加人工调账能力）。

- [ ] **Step 1: 写失败测试。** `test_equity_includes_receivable_pending_and_frozen_cash_once` 权益=cash+receivable+(listed+pending)×价格，冻结不减权益；`test_missing_price_retains_last_complete_value` 返回最后完整值及时间、incomplete原因，不能把缺价按0或输出完整收益；`test_no_previous_complete_close_has_no_daily_return` 日盈亏/率为null+基准缺失原因，不伪造0%。`test_stable_cursor_same_timestamp_no_duplicates` 多条同时间按ID稳定分页。
- [ ] **Step 2: RED。** Run `python -m pytest tests/test_paper_intraday_queries.py -q`；Expected 估值/完整性/分页断言失败。
- [ ] **Step 3: 实现只读投影与权益观测。** 字段明确区分cash、available_cash、reserved_cash、receivable、listed/pending/economic quantity、sellable/reserved、total_cost/avg_cost、market_value、gross_unrealized_pnl、net_pnl、fees、dividend_income；净盈亏=权益−initial，价差不冒充净收益。summary附能力/阻碍、pause/mode、settings_version、engine及撮合/税务披露。记录每交易日五分钟bucket最多一份同版本观测，收盘点用可核验当日日线close；补历史估值只追加修订、不生成fill，缺价/公司阻碍点不作收益基准。旧account/attribution无法表达应收/pending/不完整时显式报intraday_mode_incompatible，引导summary，不能静默漏资产。所有记录可按source/mode/date过滤，游标含筛选指纹与稳定主键，limit限定1–100。
- [ ] **Step 4: GREEN。** 同 Step 2 加 `tests/test_paper_intraday_api.py tests/test_paper_attribution.py`；Expected PASS。同时验证 Step 1 写入的 `test_equity_bucket_and_close_revision_are_append_only`、`test_cash_payment_does_not_double_count_dividend_income`、`test_old_projection_fails_explicitly_when_incompatible`、`test_query_does_not_increment_revision_or_fetch_network`。迁移/演练输出与成交记录保留snapshot-limit-v1和“扣交易费用、未模拟红利差异税”，不为首版扩展新导出系统。
- [ ] **Step 5: 检查点。** `feat: expose complete paper account valuation and records`。

### Task 11: 前端契约、查询缓存和可见性轮询

**Files:** Create `frontend/src/types/paper.ts`、`frontend/src/services/paper.ts`、`frontend/src/services/paper.test.ts`、`frontend/src/hooks/usePaperAccount.ts`、`frontend/src/hooks/usePaperOrders.ts`、`frontend/src/hooks/usePaperAccount.test.tsx`；Modify `frontend/src/services/queryKeys.ts`、`frontend/src/services/agentRuns.ts`、`frontend/src/types/agent.ts`、`frontend/src/services/agentRuns.test.ts`。

**Interfaces:** Consumes Task 8/10 JSON契约。Produces `DecimalString = string` 及同名API view types；`paperApi.previewOrder(intent: OrderIntent): Promise<PreviewView>`、`confirmOrder(input: {intent: OrderIntent; preview_id: string}, idempotencyKey: string): Promise<OrderView>`、`cancelOrder(orderId: string): Promise<OrderView>`、`saveRiskSetting(input: {stock_code: string; stop_loss_pct: DecimalString; expected_version: number}): Promise<RiskSettingsSnapshot>`、`setMode(mode: ExecutionMode): Promise<PaperControlView>`、`setTradingState(paused: boolean): Promise<PaperControlView>`、`getSummary(): Promise<PaperSummaryView>`、`getPositions(): Promise<{positions: PaperPositionView[]}>`、`getOrders(filters: PaperOrderFilters): Promise<PaperOrderPage>`、`getRecords(kind: 'fills'|'cash-events'|'corporate-actions'|'equity', filters: PaperRecordFilters): Promise<PaperRecordPage>`、`getRiskSettings(): Promise<RiskSettingsSnapshot>`；`PaperOrderFilters`是PaperRecordFilters加cursor/limit，`PaperOrderPage`是PaperRecordPage的orders分支。hooks `usePaperAccount({enabled}: {enabled: boolean})` / `usePaperOrders(filters: PaperOrderFilters, {enabled}: {enabled: boolean})`；`invalidatePaperState(queryClient: QueryClient): Promise<void>` 统一失效摘要、持仓、订单、成交、现金、权益、公司行为、风险设置及关联Run审批。

- [ ] **Step 1: 写失败测试。** `test_confirm_preserves_decimal_strings_and_idempotency_header` 断言'10.0100'原样传递、复用同key；`test_hidden_tab_stops_polling_and_visibility_refetches` fake timers下可见每3000ms查询、hidden期间无新请求、恢复立即fetch、unmount停止；`test_mutation_invalidates_all_affected_paper_queries` 核对失效键。`test_daily_run_calls_keep_default_contract` 旧风险请求不被附加盘中字段。
- [ ] **Step 2: RED。** Run `npm test -- src/services/paper.test.ts src/hooks/usePaperAccount.test.tsx src/services/agentRuns.test.ts`；Expected 新服务/hook缺失或序列化/轮询断言失败。
- [ ] **Step 3: 实现服务与hooks。** 使用既有axios实例和CSRF拦截器，无VITE密钥。queryKeys统一paper前缀、筛选和分页参数；summary/活动订单仅页面可见且enabled时3秒，`refetchIntervalInBackground=false`并显式visibilitychange处理立即刷新；其他标签懒加载，别把高频轮询推广到全站。金额请求与响应保留十进制字符串；只在显示/图表边界转Number，不能在浏览器算可用资金、费用或执行规则。保留现有daily risk/propose类型，以显式判别联合增加intraday请求和返回。
- [ ] **Step 4: GREEN。** 同 Step 2，再Run `npm run typecheck`；Expected 测试PASS、tsc退出0。同时验证 Step 1 写入的 `test_503_and_409_keep_server_error_codes`、`test_approval_mutation_refreshes_run_and_paper`，卸载或切票时旧请求结果不得覆盖新筛选数据。
- [ ] **Step 5: 检查点。** `feat: add paper account query and mutation clients`。

### Task 12: 共用交易抽屉与证券风险设置编辑

**Files:** Create `frontend/src/components/paper/PaperOrderDrawer.tsx`、`RiskSettingsEditor.tsx`、各自同目录`.test.tsx`；Create `frontend/src/components/paper/formatMoney.ts` 及其测试（仅负责显示，不计算账务）。

**Interfaces:** Consumes Task 11服务/hooks/types。Produces `PaperOrderDrawer({open, stockCode, side, onClose, onCompleted}: {open: boolean; stockCode?: string; side?: 'buy'|'sell'; onClose: () => void; onCompleted?: (order: OrderView) => void})`；`RiskSettingsEditor({stockCode, onSaved}: {stockCode: string; onSaved?: () => void})`；`formatPaperMoney(value: DecimalString | null): string`（两位，缺值为'—'，格式化不输出NaN）。

- [ ] **Step 1: 写失败测试。** `test_preview_is_read_only_until_explicit_confirm` 点击预检只调preview，不confirm；点击“确认模拟买入/卖出”才报单；`test_change_intent_discards_preview_and_rotates_key` 改方向/数量/限价/证券必须重新预检，同意图超时重试保留原key，即使刷新preview；`test_risk_setting_save_is_explicit_and_full_position` 编辑止损不自动保存/下单，保存说明对全仓生效；`test_setting_cas_conflict_refreshes_instead_of_overwriting` 409后读新版本，不自动重放覆盖。
- [ ] **Step 2: RED。** Run `npm test -- src/components/paper/PaperOrderDrawer.test.tsx src/components/paper/RiskSettingsEditor.test.tsx`；Expected 新组件或明确确认/版本行为断言失败。
- [ ] **Step 3: 实现受控抽屉。** 先方向/股数/限价（InputNumber stringMode），填当前价仍是限价；预检区展示费用、资金/股份、行情来源/时间、版本和风险，再呈现明确人工确认。30秒截止时间取服务端expires_at，过期/参数变化/设置变更禁确认；服务端拒绝后保留用户输入，解释再预检。缺设置引导独立保存；active订单阻碍保存时提示先撤单，合法纯减仓仍能预检。点击确认时立即阻止重复点击；不把请求超时解释为失败后更换经济key，先用同key取原结果。显示“止损距离仅用于风险测算，不会自动卖出”、snapshot-limit-v1及税务假设。
- [ ] **Step 4: GREEN。** 同 Step 2，加 `formatMoney.test.ts`（小数/大额/0/null，不能依赖浮点做账）；Expected PASS。同时验证 Step 1 写入的 `test_expired_stale_paused_and_t1_errors_keep_input`、`test_click_fill_current_price_does_not_submit`、`test_confirmation_button_keyboard_reachable`；保存设置与确认成功都调用统一cache失效。
- [ ] **Step 5: 检查点。** `feat: add explicit paper order confirmation drawer`。

### Task 13: 模拟盘页面、个股入口和 Agent 工作台联动

**Files:** Create `frontend/src/pages/PaperTrading.tsx`、`frontend/src/pages/__tests__/PaperTrading.test.tsx`、`frontend/src/components/paper/PaperEquityChart.tsx`、`PaperRecords.tsx`、`PaperEquityChart.test.tsx`、`frontend/src/styles/paper.css`；Modify `frontend/src/App.tsx`、`frontend/src/pages/StockChart.tsx`、`frontend/src/pages/AgentWorkspace.tsx`、`frontend/src/components/agent/{RiskAssessmentPanel,ApprovalCard}.tsx`、对应现有测试及新增`ApprovalCard.test.tsx`、`frontend/src/index.css`（仅引入样式）。

**Interfaces:** Consumes Tasks 11–12；Produces auth gate内lazy route `/paper` 和同风格菜单；`PaperEquityChart({points}: {points: EquityPointView[]})` 复用LazyECharts/CHART_TEXT；`PaperRecords({kind}: {kind: 'positions'|'orders'|'fills'|'cash-events'|'corporate-actions'})`。`/paper?order_id=...` 定位订单、`/paper?stock_code=...` 预填交易证券，URL不触发提交。RiskAssessmentPanel显式按当前账户模式调用daily或intraday服务；ApprovalCard展示盘中授权的实际信息。

- [ ] **Step 1: 写失败测试。** `test_paper_route_shows_account_and_record_tabs` 概览/曲线、持仓/委托/成交/资金/公司行为俱全；`test_unknown_valuation_and_baseline_are_not_zero_return` 无价或无基准显示原因和时间；`test_stock_entry_reuses_order_drawer_without_auto_submission` 点个股交易入口只开同组件；`test_intraday_agent_proposal_requires_limit_saved_risk_and_human_approval` 展示已保存设置、限价、数量、费用、模式、当日有效期，提议与批准分开。
- [ ] **Step 2: RED。** Run `npm test -- src/pages/__tests__/PaperTrading.test.tsx src/components/agent/RiskAssessmentPanel.test.tsx src/components/agent/ApprovalCard.test.tsx src/components/paper/PaperEquityChart.test.tsx`；Expected 缺路由/页面或模式/完整性文案行为失败。
- [ ] **Step 3: 实现页面与联动。** 顶部权益/可用/冻结/费用/盈亏和曲线，下方记录tabs；持仓显示listed/pending/sellable/成本/风险编辑，公司行为显示应收、支付/上市日及阻碍。模式切换、暂停/恢复显式操作且显示具体阻碍。Agent展示order source/mode/settings_version及真实期限，移除在盘中仍说“下一交易日开盘”的文案；旧daily保留原文。批准成功刷新Run和paper，订单可跳转定位；修正ApprovalCard只依赖onDecide真实结果，不把message.info当批准成功。曲线只绘完整点，缺口不连线，带估值时间及完整性提示。遵循现28/20/14/12、Inter+Noto Sans SC、250px桌面侧栏和红涨绿跌，窄屏单列、表格区域横滚，不改既有K线滑动逻辑。
- [ ] **Step 4: GREEN。** 同 Step 2，加 `npm run typecheck`；Expected PASS/退出0。同时验证 Step 1 写入的 `test_company_and_tax_disclosures_visible`、`test_pending_shares_are_not_sellable`、`test_external_url_only_focuses_order`、`test_daily_approval_copy_and_payload_unchanged`、`test_chart_omits_incomplete_returns`。图表使用现有ECharts和字体工具，无新增图表框架；图表具体颜色/轴与实现阶段适用的可视化skill核对。
- [ ] **Step 5: 检查点。** `feat: add paper trading workspace and research entries`。

### Task 14: 闭环、迁移演练与交付验收

**Files:** Create `frontend/e2e/fixtures/paperTrading.ts`、`frontend/e2e/paper-trading.spec.ts`、`backend/tests/test_paper_intraday_journey.py`、`docs/runbooks/intraday-paper-trading.md`；Modify `backend/scripts/{paper_replay_audit,paper_e2e_demo}.py`（明确daily/intraday、只读audit及演示边界）。不新增用于“修复”不一致账本的静默调账命令。

**Interfaces:** Consumes Tasks 1–13；Produces 可复现的确定性闭环测试、临时DB迁移报告、运维启停/暂停/阻碍说明；沿用现Playwright配置和API认证方式，不改生产服务。

- [ ] **Step 1: 写失败的跨层测试。** `test_manual_agent_corporate_restart_journey` 在同一临时DB完成设置→预检→确认→baseline/新快照成交→T+1拒卖→次日可卖→Agent提议/批准/撤单→登记/除权/到账/上市→重启重放；断言每阶段现金、股份、冻结、授权、序号与查询一致。`test_fault_injection_and_run_deletion_cannot_erase_ledger` 覆盖commit前失败、提交成功但响应丢失、Run/证据删除保护及重试。Playwright `manual confirmation and cancel`、`agent approval updates account`、`risk version conflict`、`company blocker and stale valuation`、`hidden tab resumes`、`narrow screen drawer` 用有状态API fixture，所有金额来自后端契约fixture，不虚构实时成交。
- [ ] **Step 2: RED。** Run `python -m pytest tests/test_paper_intraday_journey.py -q`；前端Run `npm run test:e2e -- e2e/paper-trading.spec.ts`；Expected 尚未覆盖的跨层契约断言失败；若首跑全绿，检查断言确实观察了授权、冻结和资产变化后记录结果，不人为造失败。
- [ ] **Step 3: 完成演练和运行说明。** 临时旧head DB种历史事实→安全备份→alembic upgrade head→核条数、余额、cost/股数、重放；差异>0.01/股数不符必须使mode启用失败。已有maintenance.purge_old_analysis只删AnalysisRecord，不应伪造AgentRun清理入口；测试它不影响账务，并验证直接删有引用Run受RESTRICT。无现成Run/artifact物理清理入口则不新增；将保留账务引用写入未来清理约束。runbook记录规则/来源要求、公司行为覆盖、模型/税务披露、旧模式切换、pause/恢复、主进程争抢、账务阻碍排查、仅临时副本演练命令和回退限制。演示默认fixtures，live必须显式开关且只能模拟盘，不能在验收中调用付费LLM或外部交易账户。
- [ ] **Step 4: 跑最终检查。** 后端Run `python -m ruff check app/ main.py task_worker.py maintenance_cli.py migrations/ tests/`（Ruff 0.16.3）及 `python -m pytest -q`；TradingAgents-astock目录Run `python -m pytest -q`。前端依次Run `npm run typecheck`、`npm run lint`、`npm run format:check`、`npm run build`、`npm test`，再Run本任务Playwright spec。Expected 各命令退出0；不把未跑检查写成PASS。浏览器宽1440/768/390检查实际页面/抽屉、键盘、区域滚动、字体和数据状态，切换viewport后恢复desktop；需要起服务时使用preview_start和适用browse/QA流程。Playwright mock通过不等于真实行情联调。
- [ ] **Step 5: 检查点与最终审查。** `test: verify intraday paper trading lifecycle`；按执行方式进行独立审查，重点检查Review Focus和真实变更范围，修复重要问题再跑受影响测试。最终报告区分单元/集成、mock浏览器、真实浏览器及真实交易时段结果；当前不开真实下单、不部署。真实交易时段的腾讯时效/覆盖可用性、稳定运行时长和网络延迟若未实际观察，明确列为未验证，不将设计的3秒目标写成服务保证。

## 设计验收覆盖表

| Spec第12节 | 实现任务 | 决定性验证 |
| --- | --- | --- |
| 1 人工确认及授权 | 3、6、7、8、12 | 预检零订单/零冻结，无授权绝不成交 |
| 2 Agent不能绕过 | 6、8、13、14 | allowlist、当前Run归属、同DB真实批准 |
| 3 交易时段和证券规则 | 2、4、7、9 | 两个时段边界、封板、停牌、日历未知 |
| 4 新快照与因果 | 2、7、9 | −2/10边界、接收时间、乱序/量回退/基线 |
| 5 T+1与不超用 | 3、4、6、7 | 同日买不可卖、冻结资金/可卖并发竞争 |
| 6 费用与冻结释放 | 1、3、6、7 | Decimal精确费用、改善成交价、终态零冻结 |
| 7 并发原子性 | 3、6、7、9、14 | 文件SQLite双连接/双进程、注入异常与响应丢失 |
| 8 恢复和重放 | 3、5、9、14 | 今日保留/昨日过期、无离线补成交、权益补结 |
| 9 旧语义和模式 | 1、7、8、9、11、13 | 15:30日线语义、在途阻碍、缺mode仍daily |
| 10 完整权益 | 3、5、10、13 | 冻结不扣权益、缺价/缺基准不伪造收益 |
| 11 错误和减仓 | 2、4、6、8、12 | 稳定错误码、精确数量、遗留超限可合法减仓 |
| 12 迁移和保留 | 1、3、14 | 旧head迁移/核账、Run和证据不可级联删除 |
| 13 风险设置全仓版本 | 4、6、8、12、13 | CAS、已激活阻碍、旧预检/提议失效、Agent只读 |
| 14 公司行为 | 3、5、9、10、14 | 登记日资格、应收/到账、pending/上市、成本池、修订阻碍 |
| 15 浏览器闭环 | 11、12、13、14 | 手动/Agent/错误/刷新/窄屏及既有K线回归 |

## 计划自检与实施交接

- 范围：按Spec第1–13节逐项映射，所有15项验收均有实现归属；不增加实盘、外部账户、部分成交、自动止损、充值重置或独立多账户。
- 接口：任务间统一使用共享字典及各任务Produces；预检、risk artifact、order均保存全账户risk_settings_version；金额为Decimal/DecimalString，日线兼容只在边界转换。
- 事务：网络在锁外、最终风险和时间检查在锁内，账务原语不commit，公开经济操作一个事务，runner leader锁不取代账户锁。
- Review Focus：五类使用者最容易遇到的故障均已落实到命名测试；公司行为未确证和不完整估值不得被“正常成功”掩盖。
- 体量：14个可独立验证的任务，每个列RED→GREEN与检查点；主要记录接口、约束、测试和验证命令，函数体留给实现者。
- 当前交付仅为计划；尚未创建产品模块、运行新测试/迁移、安装依赖或提交/推送。

实施方式建议采用 **Subagent-driven**：14个任务涉及账务、授权、权益和恢复，逐任务独立审查有助于在前端接入前发现接口或资产计算问题，成本高于Native。**Native** 则由同一会话逐项TDD实现，最后一次独立审查整分支，成本较低。根据writing-plans的Execution Handoff，进入实现前需要用户审阅计划并确定执行方式；本计划不代表该选择已发生。

