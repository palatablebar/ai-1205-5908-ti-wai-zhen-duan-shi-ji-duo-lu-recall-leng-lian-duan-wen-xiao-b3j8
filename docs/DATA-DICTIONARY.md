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
| `open_vial_hours_used` / `limit` | `float` | 开瓶上机累计小时数与稳定性上限 | `used >= limit` 触发 `OPEN_VIAL_EXCEEDED`；门禁决策输出剩余可用时长 `open_vial_remaining_hours = max(0, limit - used)` 参与融合名次 |
| `aliases` | `list[str]` | 目录维护的受控新别名（与 `biomarkers` 一并进入 BM25 高权重词项与目录派生别名词表） | 缺省为空元组；目录更新重建索引后新别名即刻可解析到 `assay_code` |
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
| `department` | `str` | 申请科室（如 `急诊检验科`、`常规生化室`），用于推断取用场景 | 默认 `临床检验科` |
| `usage_scenario` | `str` | 取用场景显式标签，兼容键 `scenario`/`usage_scene`/`scene` 等 | 规范化为 `ROUTINE`（常规 FEFO 短效先用）/ `EMERGENCY`（急诊稳定优先、减少换批质控）/ `NEUTRAL`；缺省时按 `department` 与 `raw_query` 线索推断，无线索为 `NEUTRAL` |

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

## 5. 融合排序因子与 OOD 裁决（场景化排序）

`BlendedCandidate.to_dict()` 在原有分数外输出以下可观测因子（阈值/权重见 `configs/ivd_defaults.json` 的 `ips_blender.ranking`）：

| 字段 | 类型 | 含义 |
| :--- | :--- | :--- |
| `usage_scenario` | `str` | 该次检索生效的取用场景：`ROUTINE` / `EMERGENCY` / `NEUTRAL` |
| `remaining_shelf_seconds` | `float` | 门禁放行时距 `expiry_ts` 的剩余效期秒数（来自批次与 `request_ts`） |
| `open_vial_remaining_hours` | `float \| null` | 开瓶可用时长余量（小时）= `open_vial_hours_limit - open_vial_hours_used` |
| `shelf_health` / `open_health` | `float` | 两项剩余时间按 horizon 归一化后的 `[0,1]` 健康度 |
| `freshness_score` | `float` | `0.5*shelf_health + 0.5*open_health` |
| `spec_fit` | `float` | 包装规格契合度：`exp(-((|tests_per_kit-desired|/desired)/0.5)^2)`；未传期望 T 数时为 `1` |
| `ips_weight` / `raw_ips_weight` | `float` | 经效期+规格对齐约束后的有效 IPS 权重 / 原始截断 IPS 权重 |
| `scene_adjustment` | `float` | 场景化有界对数分调整：ROUTINE 为 FEFO 紧迫度奖励，EMERGENCY 为稳定/规格/库存奖励，NEUTRAL 为温和质量倾向 |
| `alias_match_bonus` | `float` | 命中已解析别名（含目录新别名）的有界精确匹配加成 |

最终 `blended_logit = base_fusion*4*ips_weight + scene_adjustment + alias_match_bonus`，按 `(-blended_logit, lot_id)` 确定性排序后做温度 Softmax。

OOD 拒识原因码（写入 `BlendedRecallResult.degraded_reason`）：

- `ANALYZER_ONLY_NO_ASSAY_SUPPORT`：无词法命中、无 `assay_codes`/`biomarker_terms` 域内证据，但向量通道存在分析仪机型匹配——仅匹配机型的乱码仍拒识。
- `WEAK_RAW_ALIGNMENT` / `NO_DOMAIN_SUPPORT` / `FLAT_CALIBRATED_PROB`：原有弱对齐/无域支持/低置信拒识路径。
