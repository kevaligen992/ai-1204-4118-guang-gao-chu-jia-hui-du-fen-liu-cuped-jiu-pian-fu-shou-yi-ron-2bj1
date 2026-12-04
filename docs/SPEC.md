# 系统规格与数据契约规范（SPEC）

## 1. 领域定位与运行约束

- 业务方向：广告出价策略在线实验放量控制与收益安全防护（搜索与推荐方向）
- 运行环境：Python 3.11 纯标准库（零第三方包，不依赖联网安装）
- 持久化引擎：SQLite3（强制开启 `PRAGMA journal_mode=WAL`、`PRAGMA synchronous=NORMAL`、`PRAGMA foreign_keys=ON`）
- 导出一致性：裁决清单 JSON 通过临时文件 + `os.fsync` + `os.replace` 原子写入

## 2. 模块间有向无环依赖（DAG）

```
M7 gatekeeper_journal ──▶ M1 canary_ramp_scheduler
                      ──▶ M5 negative_lift_breaker (contracts)
                      ──▶ M6 rollout_state_machine
M5 negative_lift_breaker ──▶ M3 cuped_variance_reducer (contracts)
                         ──▶ M4 bootstrap_ci_engine (contracts, service)
M4 bootstrap_ci_engine ──▶ M3 cuped_variance_reducer (contracts)
M3 cuped_variance_reducer ──▶ M2 covariate_preperiod_fit (contracts, service)
M1 / M2 / M6 ──▶ core.ramp_wal_db
```

所有跨模块依赖均严格通过 `__init__`、`contracts` 或 `service` 公开边界通信，禁止直接导入兄弟模块的私有算法实现文件。

## 3. 核心数据契约

### 3.1 灰度放量窗口（`RampWindow`）

| 字段 | 类型 | 约束说明 |
| --- | --- | --- |
| `window_id` | `str` | 全局唯一窗口标识 |
| `experiment_id` | `str` | 实验编号 |
| `strategy_family` | `str` | 互斥出价策略族（同族窗口禁止重叠） |
| `stage_name` | `str` | 对应放量阶段名（如 `CANARY_5`、`CANARY_20`） |
| `traffic_pct` | `float` | 流量占比，区间 `(0, 100]`，同计划单调非减 |
| `start_ts` / `end_ts` | `int` | 半开生效区间 `[start_ts, end_ts)`，满足 `end_ts > start_ts` |
| `status` | `str` | `ACTIVE` / `FROZEN` / `COMPLETED` / `CANCELLED` |

### 3.2 竞价实验样本（`AuctionObservation`）

| 字段 | 类型 | 约束说明 |
| --- | --- | --- |
| `entity_id` | `str` | 流量实体或广告位样本标识 |
| `stratum` | `str` | 分层维度（如 `feed`、`search`、`splash`） |
| `arm` | `str` | `baseline`（实验前）/ `control` / `treatment` |
| `window_phase` | `str` | `preperiod` 或 `experiment` |
| `obs_ts` | `int` | 观测时间戳（实验前样本必须严格小于 `experiment_start_ts`） |
| `covariate_x` | `float` | 历史协变量（如近 7 日 RPM） |
| `outcome_y` | `float` | 目标收益指标 |
| `spend` / `ecpm` | `float` | 消耗与千次展示收益护栏指标 |

### 3.3 放量状态机（`RolloutStage`）

合法迁移路径：

- `DRAFT -> CANARY_1 -> CANARY_5 -> CANARY_20 -> CANARY_50 -> FULL_RELEASE`
- 任意活跃阶段均可迁移至 `PAUSED` 或 `ROLLED_BACK`
- `PAUSED` 可恢复至对应灰度阶段或转入 `ROLLED_BACK`
- `ROLLED_BACK` 仅允许重置回 `DRAFT` 重新编排

每次状态写入携带 `expected_version`，并在 SQLite `BEGIN IMMEDIATE` 事务中执行条件更新 `WHERE experiment_id = ? AND version = ?`，冲突时抛出 `StaleRolloutVersionError`（HTTP 409）。

## 4. 负向收益熔断与跨模块状态联动

当 `cuped_variance_reducer`、`bootstrap_ci_engine` 与 `negative_lift_breaker` 确认实验存在统计显著负向收益（校准后相对提升低于阈值且 95% 置信区间上界为负）或 eCPM 护栏跌穿时：

1. `negative_lift_breaker` 输出 `action="ROLLBACK"`、`should_rollback=True`、`should_freeze_ramps=True`。
2. `gatekeeper_journal.apply_verdict` 驱动 `rollout_state_machine` 将状态乐观锁迁移至 `ROLLED_BACK`（流量归零）。
3. `gatekeeper_journal.apply_verdict` 调用 `canary_ramp_scheduler.freeze_experiment_ramps` 冻结该实验所有 `ACTIVE` 放量窗口。
4. `gatekeeper_journal` 写入与前一条记录关联的 SHA-256 哈希链审计行，并原子落盘自动回滚指令清单 JSON。

## 5. 出价比例上调与切流（Ratio Upgrade）

比例上调指把某实验当前生效的 treatment 流量占比调高。核心约束：**已产生结算收入的请求绝不换组**，同时尽量避免把放量目标推迟到窗口收口之后，并且同一分析窗口内不能混入两种比例构成（否则收益差被时间效应拉偏）。

### 5.1 比例纪元（`RatioEpoch`）

每次生效的比例是一条不可变纪元，活跃区间为半开区间 `[start_ts, end_ts)`：

| 字段 | 说明 |
| --- | --- |
| `epoch_id` | `window_id + upgrade_id + ratio + start_ts` 的确定性哈希 |
| `window_id` | 所属放量窗口 |
| `ratio_pct` | 该纪元生效的 treatment 占比 |
| `start_ts` / `end_ts` | 半开有效区间；`end_ts` 为空表示仍开放 |
| `status` | `OPEN` / `SEALED` / `SUPERSEDED` |
| `upgrade_id` | 由哪次升级创建；初始调度为空 |

请求在**准入时**按“请求键哈希桶 + 当时生效纪元的比例”确定分组，并写入不可变的 `request_assignments`（含 `window_id`、`epoch_id`、`arm`、`ratio_pct`、原始窗口 `effective_end_ts`）。此后无论比例如何上调，该请求的分组与结算归属都不再改写（`STICKY_ADMISSION_GROUP`）。结算把收入记到`admitted_epoch_id`，重复结算按 `(request_key, settled_ts)` 幂等去重。

### 5.2 切流时点决策

`ratio_cutover_planner.plan_cutover` 依输入返回四种 `cutover_mode` 之一：

| 模式 | 触发条件 | 效果 | 目标延迟 |
| --- | --- | --- | --- |
| `ADVANCE_UNSTARTED_WINDOW` | 目标窗口尚未开始（无准入流量） | 原地提高 `traffic_pct`，纪元重建 | 0 |
| `DEFER_TO_SCHEDULED_SUCCESSOR` | 已排好的后继窗口恰在 `end_ts` 开始且其比例已满足目标 | 当前窗口在 `end_ts` 收口，后继到位 | 0 |
| `EXPEDITE_SPLIT_OPEN_WINDOW` | 窗口车内且无满足目标的后继 | 在切点 `t` 处封窗 `[start, t)`，新建后继 `[t, end)` 承载新比例 | 0 |
| `DEFER_TO_WINDOW_BOUNDARY` | 显式 `cutover_policy=defer` | 收口到自然边界，新建后继；目标按边界推迟 | `end_ts - t` |

优先级：先看是否存在已满足目标的后继窗口（若有则零延迟收口）；否则默认 `auto` 选择**窗内切点** split（目标不推迟且每窗只有一种比例的请求构成）；仅在显式 `defer` 时才选择推迟到边界。切流依据写入 `receipt` 的 `cutover_mode`、`cutover_ts`、`rationale`。

被切开的旧窗口**保留原 `traffic_pct` 与 `status` 语义**：窗口 `end_ts` 收缩到切点并置为 `COMPLETED`，旧纪元 `SEALED`；从不覆盖历史比例。

### 5.3 幂等与单一生效版本

`RateUpgradeCommand` 以 `idempotency_key` 去重：

- 同一实验 + 同一 key + 相同判定载荷 → 返回 `upgrade_status="REPLAYED"` 的历史回执，不产生第二个生效版本；`requested_at_ts` 变化不影响判定载荷。
- 同一 key + 不同载荷 → `UPGRADE_ID_CONFLICT`（HTTP 409）。
- 升级行由 `UNIQUE(experiment_id, idempotency_key)` 约束，窗口/纪元变更与回执写入在同一 `BEGIN IMMEDIATE` 事务内完成；并发提交中恰有一次 `APPLIED`，其余为 `REPLAYED`；中断恢复后重试读到同一回执。

### 5.4 关闭窗口审计

`audit_window_closure` 只读重算窗口的准入分组、结算计数与纪元快照，保证升级前已结束窗口的归属与计数原样可核对：`ratio_overridden_by_upgrade=false` 且 `assignment_counts`/`accounted_total` 与升级前一致；若被后续升级改写则返回 `UPGRADE_OVERRODE_CLOSED_WINDOW` 供排查。

## 6. HTTP 错误码映射

| 错误码 | HTTP 状态 | 触发场景 |
| --- | --- | --- |
| `RAMP_WINDOW_OVERLAP` | 409 Conflict | 同策略族放量时间窗重叠或重复窗口 ID |
| `STALE_ROLLOUT_VERSION` | 409 Conflict | 放量状态迁移提交过期乐观锁版本号 |
| `UPGRADE_ID_CONFLICT` | 409 Conflict | 幂等键被复用于不同载荷的比例上调 |
| `RATIO_NOT_INCREASE` | 409 Conflict | 目标比例未严格高于当前生效比例 |
| `WINDOW_STATE_INVALID` | 409 Conflict | 比例上调找不到开放/待开窗口，或审计窗口不存在 |
| `ASSIGNMENT_NOT_FOUND` | 422 Unprocessable Entity | 结算未准入的请求键 |
| `PREPERIOD_LEAKAGE` | 422 Unprocessable Entity | 实验期样本或实验组结果混入 pre-period $\theta$ 拟合 |
| `BREAKER_THRESHOLD_INVALID` | 422 Unprocessable Entity | 熔断阈值配置违反单调性或符号约束 |
| `INVALID_REQUEST` | 400 Bad Request | 请求缺少必填字段或数值类型非法 |
