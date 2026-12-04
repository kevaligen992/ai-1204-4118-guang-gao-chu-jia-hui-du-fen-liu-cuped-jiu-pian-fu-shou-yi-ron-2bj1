# 工程深度与模块验收登记表（DEPTH）

- 项目名称：`cuped_gatekeeper`（广告出价策略灰度放量分流、CUPED 方差缩减评估与负向收益熔断网关）
- 领域：AI/ML - 搜索与推荐
- 运行形态：纯后端（CLI / 标准库 HTTP API，无 Web 页面）
- 依赖约束：Python 3.11 纯标准库零第三方依赖 + SQLite WAL 持久化

## 功能模块

| 编号 | 模块名 | 核心职责 | 核心源码文件 | 专属测试文件 |
| --- | --- | --- | --- | --- |
| M1 | `canary_ramp_scheduler` | 分阶段灰度放量窗口调度、半开区间重叠校验、加盐分桶、比例上调切流与在途请求粘性归组 | `src/cuped_gatekeeper/canary_ramp_scheduler/contracts.py`, `src/cuped_gatekeeper/canary_ramp_scheduler/window_interval_allocator.py`, `src/cuped_gatekeeper/canary_ramp_scheduler/ratio_cutover_planner.py`, `src/cuped_gatekeeper/canary_ramp_scheduler/service.py` | `tests/test_canary_ramp_scheduler.py`, `tests/test_ratio_upgrade_cutover.py` |
| M2 | `covariate_preperiod_fit` | 实验前协变量斜率拟合、Welford 数值稳定矩估计与实验期泄漏隔离 | `src/cuped_gatekeeper/covariate_preperiod_fit/contracts.py`, `src/cuped_gatekeeper/covariate_preperiod_fit/welford_theta_estimator.py`, `src/cuped_gatekeeper/covariate_preperiod_fit/service.py` | `tests/test_covariate_preperiod_fit.py` |
| M3 | `cuped_variance_reducer` | CUPED 纠偏收益与方差缩减计算及协变量配置哈希缓存失效 | `src/cuped_gatekeeper/cuped_variance_reducer/contracts.py`, `src/cuped_gatekeeper/cuped_variance_reducer/cuped_adjustment_kernel.py`, `src/cuped_gatekeeper/cuped_variance_reducer/service.py` | `tests/test_cuped_variance_reducer.py` |
| M4 | `bootstrap_ci_engine` | 确定性种子分层 Bootstrap 置信区间与空臂/零样本安全降级 | `src/cuped_gatekeeper/bootstrap_ci_engine/contracts.py`, `src/cuped_gatekeeper/bootstrap_ci_engine/stratified_bootstrap_sampler.py`, `src/cuped_gatekeeper/bootstrap_ci_engine/service.py` | `tests/test_bootstrap_ci_engine.py` |
| M5 | `negative_lift_breaker` | MAD/IQR 异常消耗样本隔离与校准后负向收益熔断决策 | `src/cuped_gatekeeper/negative_lift_breaker/contracts.py`, `src/cuped_gatekeeper/negative_lift_breaker/ood_calibrated_breaker.py`, `src/cuped_gatekeeper/negative_lift_breaker/service.py` | `tests/test_negative_lift_breaker.py` |
| M6 | `rollout_state_machine` | SQLite WAL 放量阶段状态机与乐观锁版本号并发保护 | `src/cuped_gatekeeper/rollout_state_machine/contracts.py`, `src/cuped_gatekeeper/rollout_state_machine/optimistic_stage_fsm.py`, `src/cuped_gatekeeper/rollout_state_machine/service.py` | `tests/test_rollout_state_machine.py` |
| M7 | `gatekeeper_journal` | 哈希链裁决日志、跨模块回滚状态联动与原子清单导出 | `src/cuped_gatekeeper/gatekeeper_journal/contracts.py`, `src/cuped_gatekeeper/gatekeeper_journal/verdict_audit_ledger.py`, `src/cuped_gatekeeper/gatekeeper_journal/service.py` | `tests/test_gatekeeper_journal.py` |

## 工程深度陷阱登记（TRAP）

| TRAP 编号 | 风险场景与防线说明 | 处理位置 | 验证测试 |
| --- | --- | --- | --- |
| TRAP-25 | 同出价策略族内有效放量时间窗 `[start_ts, end_ts)` 发生批内或跨计划重叠时拒绝调度并输出冲突区间 | `src/cuped_gatekeeper/canary_ramp_scheduler/window_interval_allocator.py:17` | `tests/test_canary_ramp_scheduler.py::TestCanaryRampScheduler::test_reject_overlapping_effective_windows_trap_25` |
| TRAP-26 | 放量阶段状态机通过 SQLite WAL 事务内版本号 CAS 检查拦截过期并发迁移请求 | `src/cuped_gatekeeper/rollout_state_machine/optimistic_stage_fsm.py:80` | `tests/test_rollout_state_machine.py::TestRolloutStateMachine::test_optimistic_lock_rejects_stale_version_trap_26` |
| TRAP-32 | 使用单趟 Welford 算法计算协变量均值/方差/协方差，避免 `1e9 + delta` 大偏置相消误差并对零方差常量协变量安全降级 | `src/cuped_gatekeeper/covariate_preperiod_fit/welford_theta_estimator.py:30` | `tests/test_covariate_preperiod_fit.py::TestCovariatePreperiodFit::test_welford_large_offset_numerical_stability_trap_32` |
| TRAP-42 | 拟合 CUPED 斜率 $\theta$ 前严格隔离实验期与实验组结果，拒绝 `obs_ts >= experiment_start_ts` 或非 `preperiod` 样本泄漏 | `src/cuped_gatekeeper/covariate_preperiod_fit/welford_theta_estimator.py:99` | `tests/test_covariate_preperiod_fit.py::TestCovariatePreperiodFit::test_reject_treatment_period_leakage_trap_42` |
| TRAP-43 | 分层 Bootstrap 置信区间对空实验组、空对照组、零样本及单边缺臂分层返回结构化降级状态，杜绝除零或越界崩溃 | `src/cuped_gatekeeper/bootstrap_ci_engine/stratified_bootstrap_sampler.py:63` | `tests/test_bootstrap_ci_engine.py::TestBootstrapCIEngine::test_empty_treatment_arm_and_zero_samples_safe_handling_trap_43` |
| TRAP-44 | 熔断器采用稳健 MAD 栅栏与消耗上限隔离极端 OOD 计费异常样本后重算提升与置信区间，防止误回滚或掩盖真实负向收益 | `src/cuped_gatekeeper/negative_lift_breaker/ood_calibrated_breaker.py:42` | `tests/test_negative_lift_breaker.py::TestNegativeLiftBreaker::test_ood_extreme_spend_outlier_quarantined_prevents_false_rollback_trap_44` |
| TRAP-54 | CUPED 评估结果按实验编号 + 协变量规范 SHA-256 + 样本指纹建键缓存，协变量版本或变换变更时自动失效旧缓存并清理持久化元数据 | `src/cuped_gatekeeper/cuped_variance_reducer/cuped_adjustment_kernel.py:57` | `tests/test_cuped_variance_reducer.py::TestCupedVarianceReducer::test_covariate_spec_change_invalidates_cache_trap_54` |
| TRAP-55 | 比例上调在窗内切点封窗并新建后继窗口承载新比例；请求准入分组（窗口/纪元/臂）不可变，已结算请求绝不换组，避免同窗前后两组构成不同导致时间效应偏差；已结束窗口的归属与计数只读可审计，不被升级覆盖 | `src/cuped_gatekeeper/canary_ramp_scheduler/ratio_cutover_planner.py:107` | `tests/test_ratio_upgrade_cutover.py::TestCanaryRatioUpgrade::test_in_flight_requests_keep_original_arm_after_upgrade` |
| TRAP-56 | 比例上调以幂等键去重并在 WAL 单事务内写入升级行、窗口拆分与回执；并发提交仅一次 `APPLIED` 其余 `REPLAYED`，中断恢复重试回放同一生效版本，复用键不同载荷拒绝 `UPGRADE_ID_CONFLICT` | `src/cuped_gatekeeper/canary_ramp_scheduler/service.py:496` | `tests/test_ratio_upgrade_cutover.py::TestCanaryRatioUpgrade::test_concurrent_submissions_commit_exactly_one_version` |
