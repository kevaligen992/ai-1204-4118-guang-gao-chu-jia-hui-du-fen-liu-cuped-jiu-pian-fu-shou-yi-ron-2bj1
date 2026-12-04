> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# cuped_gatekeeper

广告出价策略灰度放量分流、CUPED 方差缩减评估与负向收益熔断网关（Python 3.11 纯标准库实现，无第三方依赖、无前端静态页面）。

## 核心职责

- **主业务对象**：广告出价灰度放量计划与协变量实验样本流
- **主业务产出**：经 CUPED 纠偏的放量准入裁决与自动回滚指令
- **交付形态**：纯后端命令行工具（CLI）+ 标准库 `ThreadingHTTPServer` JSON API + SQLite WAL 持久化状态库

## 模块架构（7 个物理独立子包）

| 模块 | 子包路径 | 职责摘要 |
| --- | --- | --- |
| M1 | `src/cuped_gatekeeper/canary_ramp_scheduler/` | 分阶段出价灰度放量窗口调度、半开区间重叠校验与加盐分桶 |
| M2 | `src/cuped_gatekeeper/covariate_preperiod_fit/` | 实验前协变量斜率 $\theta$ 拟合、Welford 数值稳定方差与实验期泄漏隔离 |
| M3 | `src/cuped_gatekeeper/cuped_variance_reducer/` | CUPED 纠偏指标计算、方差缩减统计与配置哈希缓存失效 |
| M4 | `src/cuped_gatekeeper/bootstrap_ci_engine/` | 确定性种子分层 Bootstrap 置信区间与空臂/零样本安全降级 |
| M5 | `src/cuped_gatekeeper/negative_lift_breaker/` | MAD/IQR 异常消耗样本隔离与负向收益自动熔断决策 |
| M6 | `src/cuped_gatekeeper/rollout_state_machine/` | SQLite WAL 放量阶段状态机与乐观锁版本号并发保护 |
| M7 | `src/cuped_gatekeeper/gatekeeper_journal/` | 哈希链裁决日志、跨模块自动回滚联动与原子 JSON 清单导出 |

## 快速运行

### 1. 运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 演示与降级边界验证

```bash
PYTHONPATH=src python3 -m cuped_gatekeeper.cli demo
PYTHONPATH=src python3 -m cuped_gatekeeper.cli degraded
```

### 3. 启动标准库 HTTP API 服务

```bash
PYTHONPATH=src python3 -m cuped_gatekeeper.api --host 0.0.0.0 --port 8000
```

或使用 Docker Compose（默认映射宿主机 `18218 -> 8000`）：

```bash
docker compose up --build
```

## API 端点清单

- `GET /healthz`：检查 SQLite WAL 模式、当前策略配置与 CUPED 缓存状态
- `GET /routes`：列出网关支持的 HTTP 路由清单
- `GET /api/ramp/schedule` / `POST /api/ramp/schedule`：查询或注册分阶段放量窗口计划
- `POST /api/cuped/evaluate`：执行 pre-period $\theta$ 拟合、CUPED 纠偏、分层 Bootstrap CI、异常隔离、熔断判断与跨模块状态联动
- `GET /api/ramp/transition` / `POST /api/ramp/transition`：读取放量状态快照或提交带乐观锁版本号的阶段迁移
- `POST /api/ramp/ratio-upgrade`：比例上调，返回幂等回执（切流模式、切点、封窗计数、是否推迟目标）
- `POST /api/ramp/settle`：结算请求收入，保持准入分组不变（按请求键 + 结算时间戳幂等）
- `GET /api/ramp/assignment`：查询请求键的粘性准入归组（窗口 / 纪元 / 臂）
- `GET /api/ramp/window-audit`：只读核对已结束窗口的归组与计数，确认未被新比例覆盖
- `GET /api/journal`：查询裁决审计日志并校验 SHA-256 哈希链完整性

## 比例上调与切流

`POST /api/ramp/ratio-upgrade`（CLI：`ratio-upgrade`）在窗口内以切点封窗、新建后继窗口承载新比例，目标不推迟且每个窗口只有一种请求构成；已结算与在途请求按准入时的窗口/纪元/臂粘性归组，绝不换组。存在满足目标的已排后继时零延迟收口；仅在显式 `cutover_policy=defer` 时推迟到边界。幂等键保证中断恢复与并发提交只落一个生效版本。详见 [docs/SPEC.md](docs/SPEC.md#5-出价比例上调与切流ratio-upgrade)。

```bash
PYTHONPATH=src python3 -m cuped_gatekeeper.cli ratio-upgrade \
  --experiment-id exp_bid_ocpx_001 --target-pct 20 \
  --requested-at-ts 1764808000 --idempotency-key up-20261204-01
```
