# 盘中模拟盘运行手册（intraday paper trading）

> 适用分支：`feat/intraday-paper-trading`
> 部署目标：当前 SQLite + 单服务器 systemd 环境；首版只操作本机模拟盘，不接真实券商。
> 本文是运行/排查说明，不是实盘交易或收益承诺。设计见
> `docs/superpowers/specs/2026-11-17-intraday-paper-trading-design.md`。

## 1. 规则与行情来源

- 交易范围：沪深主板普通 A 股；必须有可核验的上市状态、交易日历和当日价格限制
  （`SecurityRules.verified`）。未知日历、停牌、非主板、缺证券状态时不撮合，并给出
  稳定原因码。
- 行情：复用现有腾讯行情快照适配器（来源、`source_id`、`market_at`、`received_at`
  和缓存状态都会持久化为执行证据）。**不读网页、不猜测价格**。
- 轮询目标为每 3 秒检查一轮；这是轮询目标，**不是**行情延迟、网络抖动或成交时延
  的保证。真实交易时段的腾讯时效、覆盖率和持续运行时长尚未在 Task 14 中验证。
- 撮合模型固定为 `snapshot-limit-v1`：提交之后到达的新快照按因果顺序推进，只有
  “新快照到价”才整笔模拟成交，不模拟排队、逐笔成交或部分成交。
- 费用版本为 `paper-fees-v1`，佣金/印花税/过户费按四位小数 `ROUND_HALF_UP`。
  界面和摘要固定披露：**“扣交易费用、未模拟红利差异税”**。
- 止损距离只用于风险测算，不会自动触发卖出。
- 金额一律 Decimal / 十进制字符串；前端只做展示格式化，不把金额转成二进制浮点参与
  计算。

## 2. 人工确认、Agent 与审批

- 手动预检只读：不创建订单、不冻结资金/股份、不产生授权。只有用户明确点击
  “确认模拟买入/卖出”，服务端才在同一事务中创建订单、人工授权和冻结。
- Agent 只能通过 allowlist 工具提议；“人工批准”和“手动确认”不是 Agent 可调用
  工具。没有 `active` 且未消费的人工授权记录，盘中订单绝不成交。
- 审批卡显示的当日有效期统一为北京时间，以服务端 `valid_until` / `expires_at`
  为准。
- 同一证券首版同时只允许一个 `open` 委托；撤销本账户任一可撤订单是用户操作，
  Agent 撤单只能作用于当前 Run 所属订单。

## 3. 公司行为（分红、送转、上市）

- 资格由**登记日收盘**的可重放持仓决定（从 fill/公司行为事件按 `ledger_seq`
  重建），不读取当前持仓拍脑袋。除权日新买的股份不享有旧权益。
- 阶段：登记日资格 → 除权日应收/待上市股份 → 支付日现金到账 → 上市日待上市
  股份转为已上市可卖。应收和到账不会双计权益；送转不改变成本池。
- 公司行为元数据按日同步并保存覆盖证据；**缺覆盖（missing）与“已核验为空”
  （verified_empty）严格区分**。缺覆盖、条款修订后取整失败（零碎分配）、未实施
  公告、未知条款或未解决权益都会成为账务阻碍。
- 阻碍存在时：不得启用/切回盘中模式，不能用“恢复交易”绕过；暂停期间仍可撤单、
  到期，并结算已经取得且证据完整的权益。
- 不能凭公告标题或推测实施日期记账；必须有实施证据和来源/观测时间。
- 查看位置：`GET /api/v1/paper/summary`（阻碍、应收、待上市数量）、
  `GET /api/v1/paper/corporate-actions`（逐条条款/状态/未解决原因）、`/paper`
  页面的“公司行为”标签。

## 4. 模式切换（旧日线 ↔ 盘中）

- 旧接口未显式给执行模式时仍按 `daily_open` 解释。账户已切到盘中后，旧客户端
  再发日线请求会明确报 `paper_mode_conflict`；服务端不会自动改变旧订单语义。
- 切到盘中（`POST /api/v1/paper/account/mode`）前必须：没有
  `pending_approval` / `approved` / `open` 在途单；账本审计通过；公司行为覆盖
  完整、无未解决权益；持仓证券规则可核验。任一条件不满足会返回**具体阻碍**，
  不会自动撤单，也不会静默忽略应收或待上市资产。
- 切回 `daily_open`：服务端会在同一账户锁/事务内重新审计当前账本。物化现金、股数、
  成本、冻结或应收与事件重放不一致（含 `ledger_inconsistent`）时以
  `paper_mode_conflict` 拒绝切换；存在未结应收、待上市股份或未解决公司行为时仍按
  `corporate_action_unresolved` 拒绝（旧投影无法表达这些资产）。不要为了切模式手工
  删权益记录。
- 首次启用会写入 `ledger_start_at`，用于阻止对旧语义历史补记公司行为。
- 首次启用时若已加载到登记日早于拟写 `ledger_start_at` 的公司行为条款，服务端返回
  409 `historical_company_actions_required`，payload 列出将被排除的证券、登记日、除权日
  与类型。旧账务从未登记这些权益，**不会自动补记**。只有显式确认（API 请求字段
  `acknowledge_historical_company_actions: true`，或前端按钮“确认并启用（历史公司行为不补记）”）后
  才写入 `ledger_start_at` 并继续原有启用检查；确认列表、确认主体与时间保存在
  `engine_status_json.historical_company_actions_excluded` 供审计。
- 上述确认的风险是明确的：被排除的历史红利/送转不会到账，也不追溯调整现金或股数；
  若确实需要补记，必须在启用前用真实证据另行核对，本版本不提供静默补记或手工调账。

## 5. 暂停与恢复

- `POST /api/v1/paper/account/trading-state {"paused": true}` 持久化暂停：禁止
  新报单、批准和新成交；仍允许撤单、到期，以及已取得权益的到期结算。
- 恢复（`paused: false`）只清除暂停标志，**不会清除**账务/公司行为阻碍，也不会
  立即成交。恢复后的第一轮只建立新的行情基线，随后才接受新的有效快照。
- 暂停状态跨进程/重启保留；查看 `GET /api/v1/paper/engine/health`。

## 6. 单主进程与并发

- 同一 SQLite 数据库只允许一个盘中轮询 leader；`PaperSoakRunner` 用进程间
  runner 锁选举，其他 Uvicorn 进程只做 follower，不抓行情、不写成交。
- 所有经济写操作仍获取账户级 `paper_mutation_lock` 和数据库事务；行情网络请求
  在锁外，锁内重新检查账户 revision、订单状态、暂停标志和行情时效。
- 不要手工启动第二个 engine/soak 进程来“加速”；SQLite 部署应保持单服务器、本地
  磁盘，不要把同一库放到网络盘。
- 进程崩溃只允许“整笔已提交”或“整笔未提交”；重启后先回放/审计、过期前一交易日
  挂单、结算已有证据的到期权益，再建立新行情基线。不会补做离线期间假定应成交的
  订单。

## 7. 账务阻碍与重放排查

只读审计（不会调账）：

```bash
cd backend
python scripts/paper_replay_audit.py
# 或对临时副本：
python scripts/paper_replay_audit.py --database-url sqlite:///D:/tmp/paper-copy.db
```

- 工具从 append-only 的 cash events、fills、公司行为事件和订单事件重建现金、
  已上市/待上市股数、成本池、应收、冻结与 `ledger_seq`，并与物化投影比对。
- 现金差异 > 0.01 元，或股数/成本/冻结/应收/生命周期链不符，退出码非 0。
- 若 `paper_fills.ledger_seq` 为空（迁移回填缺失或手工修库引入），重放不会猜测
  顺序，审计直接报 `unsequenced_fill:<order_id>`，该阻碍会以 `ledger_inconsistent`
  阻止启用/切回盘中模式。处理方式：保留现场并从一致备份恢复，或用未修改的旧库
  重新执行迁移回填；**不要手工补 `ledger_seq`、跳过该笔成交或直接删除 fill**。
- **本项目不提供静默调账命令**。出现 FAIL 时：
  1. 立即暂停新报单（必要时暂停整个盘中执行），不要删除/修改 `paper_*` 行；
  2. 备份数据库文件，保留日志与 `GET /paper/events`、`GET /paper/engine/health`
     输出；
  3. 用审计输出定位首个差异的 `ledger_seq` / order / business_key，按事件链核对；
  4. 只能通过代码修复后重新重放，或从一致的备份恢复。不要直接用 SQL 改余额“抹平”。
- `maintenance_cli.py analysis` 的 `purge_old_analysis` 只删 `AnalysisRecord`；
  `backtests`/`alerts` 也只删各自记录。当前没有 AgentRun/artifact 物理清理入口；
  Run、审批、风险产物和行情证据一旦被账本引用，删除会被数据库 RESTRICT 拒绝。
  未来增加清理功能时必须保留所有有账务引用的 Run/证据。
- 旧账户/旧订单默认 `daily_open`；迁移不改写历史成交金额与条数，但会用统一
  Decimal 重放按历史 fill 重建成本池（`total_cost` / `avg_cost`）。重建值可能与
  旧 Float 结果存在末位差异，**以重放值为准**；不要为了让审计通过而改写历史成交
  或直接改成本列。

### 调查账务阻碍的入口

| 目的 | 接口/位置 |
| --- | --- |
| 账户阻碍、应收、待上市、缺价原因 | `GET /api/v1/paper/summary` |
| leader、最后行情/成功时间、异常、阻碍、跳过原因 | `GET /api/v1/paper/engine/health` |
| 订单/资金事件 | `GET /api/v1/paper/events` |
| 公司行为条款与未解决原因 | `GET /api/v1/paper/corporate-actions` |
| 订单、成交、资金记录 | `/paper` 页面标签或对应 REST 记录接口 |

## 8. 迁移演练（只对临时副本）

生产库升级、备份和部署不在本手册授权内。演练必须复制文件到临时目录，**绝不**
直接升级或修改原库：

```bash
# Linux/macOS
cp backend/stock_backtest.db /tmp/paper-migration-drill.db
cd backend
DATABASE_URL=sqlite:////tmp/paper-migration-drill.db \
  python -m alembic -c alembic.ini upgrade head
python scripts/paper_replay_audit.py \
  --database-url sqlite:////tmp/paper-migration-drill.db
```

```powershell
# Windows PowerShell（路径按实际临时目录替换）
$db = Join-Path $env:TEMP 'paper-migration-drill.db'
Copy-Item backend\stock_backtest.db $db
cd backend
# SQLAlchemy 需要绝对路径使用正斜杠；$env:TEMP 默认是反斜杠路径。
$env:DATABASE_URL = "sqlite:///" + ($db -replace '\\', '/')
python -m alembic -c alembic.ini upgrade head
python scripts\paper_replay_audit.py --database-url $env:DATABASE_URL
```

核验项：

- 迁移前后的账户/持仓/订单/成交/事件/审批条数；
- 账户现金与 `initial_cash`、`execution_mode`、`ledger_seq`；
- 持仓 `quantity`、`pending_quantity`、`avg_cost`、`total_cost`；
- 重放现金与物化现金差异必须 ≤ 0.01 元，股数/成本/应收/冻结必须完全一致；
- `alembic_version` 必须到 `20261117_01`，新表存在；
- 若任一差异 > 0.01 元或股数不符：**不要让该副本进入盘中模式**，保留副本和输出
  用于排查。

回退限制：

- 新迁移的 downgrade 会拒绝删除新增账本数据（有数据时明确失败），不会帮你“清空
  新功能”；
- 从备份恢复会丢失备份时间之后的全部活动（包括真实模拟成交）；
- 演练中用合成事实检查失败路径时，只修改临时副本；不得把演练数据写回生产库。

## 9. 已知识别限制与未验证范围

- `GET /api/v1/agent-runs/{run_id}/approvals` 返回结构化审批字段：
  `order_id`、`execution_mode`、`source`、`risk_settings_version`、`valid_until`
  和 `order_status`（并保留 `id/action/summary/risk_summary/expires_at/status`）。
  前端审批卡只读这些字段，**不再解析 `summary` 文本**；`order_id` 为 `null`
  表示关联订单未创建或已被清理，卡片按“关联订单不存在/已清理”展示。账务判断
  仍以服务端订单/账本为准，展示字段不能替代服务端校验。
- 演示脚本 `scripts/paper_e2e_demo.py` 只覆盖旧 `daily_open` 路径；必须有
  `PAPER_DEMO_ALLOW_LIVE=1` 和 `PAPER_DEMO_ALLOW_LIVE_LLM=1` 才会运行，且会
  内联执行 Agent Run（可能产生付费 LLM 调用）。它不是盘中验收，也不应在自动
  验收中调用。
- Playwright 验收 mock 了 `/api/v1/auth/me` 以及全部 paper/agent-runs 接口；真实
  session cookie、CSRF double-submit 与权限链路只由后端 API 测试
  （`tests/test_paper_intraday_api.py`、`tests/test_paper_api.py` 等）覆盖。浏览器验收
  通过不代表认证/授权链路已在真实浏览器与真实后端上验证。
- Task 14 的验证范围：后端单元/集成、临时副本迁移演练、mock 浏览器（Playwright
  拦截全部 paper/agent-runs 接口）。**未验证**：真实交易时段的腾讯行情时效与
  覆盖率、真实网络延迟、长时间（数小时/数周）无人工干预运行、真实账户/券商
  接入（首版不存在）。3 秒是设计轮询目标，不是 SLA。
