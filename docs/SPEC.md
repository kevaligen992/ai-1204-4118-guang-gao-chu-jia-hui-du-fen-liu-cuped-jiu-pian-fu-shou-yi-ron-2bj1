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

## 5. HTTP 错误码映射

| 错误码 | HTTP 状态 | 触发场景 |
| --- | --- | --- |
| `RAMP_WINDOW_OVERLAP` | 409 Conflict | 同策略族放量时间窗重叠或重复窗口 ID |
| `STALE_ROLLOUT_VERSION` | 409 Conflict | 放量状态迁移提交过期乐观锁版本号 |
| `PREPERIOD_LEAKAGE` | 422 Unprocessable Entity | 实验期样本或实验组结果混入 pre-period $\theta$ 拟合 |
| `BREAKER_THRESHOLD_INVALID` | 422 Unprocessable Entity | 熔断阈值配置违反单调性或符号约束 |
| `INVALID_REQUEST` | 400 Bad Request | 请求缺少必填字段或数值类型非法 |
