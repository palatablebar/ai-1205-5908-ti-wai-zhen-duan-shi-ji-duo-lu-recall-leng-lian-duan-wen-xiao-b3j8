# 数据字典 (`DATA-DICTIONARY`)

## 1. 试剂批号台账对象 (`ReagentLotRecord`)

| 字段名 | 类型 | 说明 | 脏数据/边界处理 |
| :--- | :--- | :--- | :--- |
| `lot_id` | `str` | 试剂生产批号唯一主键（如 `LOT-CLIA-TNI-2601A`） | 空值回退 `"UNKNOWN-LOT"` |
| `sku_code` | `str` | 试剂包装规格编码 | 空值回退 `"UNKNOWN-SKU"` |
| `assay_code` | `str` | 标准化检验项目代号（如 `HS-CTNI`、`HBV-DNA`） | 统一转大写 |
| `methodology` | `str` | 方法学：`CLIA` / `PCR` / `BIO` / `COAG` / `UNKNOWN` | 非法值归一为 `UNKNOWN` |
| `tests_per_kit` | `int` | 单盒人份测试数（如 `48`、`100`、`400`） | `null`/非正数记入 `malformed_fields` 并回退 `100` |
| `compatible_analyzers` | `list[str]` | 兼容全自动分析仪型号清单 | 空列表默认空元组 |
| `channel_mode` | `str` | 通道属性：`CLOSED`（封闭通道）或 `OPEN`（开放通道） | 非法值回退 `CLOSED` |
| `temp_min_c` / `temp_max_c` | `float` | 冷链储存温度下限与上限（℃） | `NaN`/`Inf` 记入 `malformed_fields` 并在门禁触发断温保护 |
| `valid_from_ts` / `expiry_ts` | `int` | 半开效期窗口 `[valid_from_ts, expiry_ts)` Unix 秒级时间戳 | `valid_from_ts >= expiry_ts` 触发 `INVALID_WINDOW` |
| `open_vial_hours_used` / `limit` | `float` | 开瓶上机累计小时数与稳定性上限 | `used >= limit` 触发 `OPEN_VIAL_EXCEEDED` |
| `excursion_records` | `list[dict]` | 冷链超温记录（`temp_c`、`duration_minutes`、`recorded_ts`） | 超温且时长 `>= max_excursion_minutes` 触发 `COLDCHAIN_BREAK` |
| `recalled` | `bool` | 生产厂家或监管部门召回标志 | `true` 触发 `LOT_RECALLED` |
| `exposure_propensity` | `float` | 历史曝光倾向度 `(0, 1]` | 非有限或 `<= 0` 回退 `0.5` 并记入 `malformed_fields` |

## 2. 检验科检索请求 (`AssayQueryInput`)

| 字段名 | 类型 | 说明 |
| :--- | :--- | :--- |
| `request_id` | `str` | 检验科请领/检索流水号 |
| `raw_query` | `str` | 原始检索词（含项目名、靶标、T 数、样本类型等） |
| `analyzer` | `str` | 目标上机分析仪型号 |
| `channel_mode` | `str` | 请求通道要求：`ANY` / `CLOSED` / `OPEN` |
| `sample_type` | `str` | 样本类型：`serum` / `plasma` / `whole_blood` / `swab` / `sputum` / `urine` / `csf` / `unknown` |
| `desired_tests_per_kit` | `int \| None` | 期望包装测试数（未传时尝试从 `raw_query` 正则解析） |
| `request_ts` | `int` | 校验时间戳，用于半开效期窗口判定 |
| `top_k` | `int` | 返回合规候选上限（范围 `[1, 50]`） |

## 3. 门禁规则优先级表 (`RULE_PRECEDENCE`)

1. `CIRCUIT_BREAKER_OPEN` — 冷链全局熔断开启（硬拦截）
2. `REGISTRY_LOT_BANNED` — SQLite WAL 批次禁售台账命中（硬拦截）
3. `COLDCHAIN_BREAK` — 冷链温度超限且持续时长达到阈值（硬拦截）
4. `LOT_RECALLED` — 厂方或监管召回批次（硬拦截）
5. `LOT_EXPIRED` — 当前时间落在半开效期 `[valid_from_ts, expiry_ts)` 之外（硬拦截）
6. `INVALID_WINDOW` — 效期窗口倒置或缺失（硬拦截）
7. `OPEN_VIAL_EXCEEDED` — 开瓶上机稳定性超时（硬拦截）
8. `CHANNEL_MISMATCH` — 封闭/开放通道与请求不兼容（硬拦截）
9. `NEAR_EXPIRY_WARN` — 距离失效不足预警阈值（软告警，允许派发）

## 4. SQLite WAL 核心数据表

- `ivd_policy_state`：单行策略状态表（`state_id=1`, `revision`, `config_hash`, `circuit_open`, `updated_at`）
- `ivd_banned_lots`：断温/停售批次明细表（`lot_id`, `reason_code`, `excursion_temp_c`, `operator`, `revision_added`, `active`）
- `ivd_ban_audit_log`：禁售、恢复与熔断操作审计日志表
- `ivd_dispatch_ledger`：召回候选与禁发隔离单 JSON 台账持久化表
