# 体外诊断试剂多路召回与冷链断温效期禁售联动规格说明

## 1. 业务阶段与核心对象

- **阶段定位**：多路召回与履约禁售联动
- **输入对象**：检验科体外诊断试剂规格检索请求（项目代号、标志物、测试数 T、样本类型、分析仪型号、通道模式）及冷链断温与效期台账批次记录
- **输出结果**：经过 IPS 纠偏融合的合规试剂候选池，以及包含明确裁决优先级与版本哈希的断温/临期禁发隔离单

## 2. 端到端数据流

1. `assay_query_encoder` 对请求文本进行 NFKC 规整、双语分词、别名映射（如 `高敏肌钙蛋白I` -> `HS-CTNI`）、测试数正则抽取（`48T`/`100T`/`400T`）及方法学推断（`CLIA`/`PCR`/`BIO`/`COAG`）。
2. `biomarker_lex_recall` 基于标志物与项目代号构建 Okapi BM25 倒排索引，输出稀疏词法召回候选集。
3. `analyzer_vec_recall` 使用 SHA-256 符号哈希将试剂与请求投影到 64 维 L2 归一化向量空间，叠加分析仪机型匹配与封闭/开放通道兼容加权，输出密集向量召回候选集。
4. `coldchain_expiry_gate` 对照 `lot_ban_registry` 同步的最新 `BanPolicySnapshot`（含 `revision`、`config_hash`、`banned_lots`、`circuit_open`），逐批校验：
   - 熔断开关与台账禁售状态
   - 温度带与半开超温时长窗口 `[0, max_excursion_minutes)`
   - 半开效期窗口 `[valid_from_ts, expiry_ts)` 与临期预警窗口
   - 开瓶稳定性余量与通道模式匹配
   - 触发多项违规时按显式规则优先级裁决表排序确定主因
5. `reagent_ips_blender` 对合规候选集执行截断逆倾向加权（`p_clipped = max(min_propensity, propensity)`）、分位数排名融合、RRF 融合及原始分归一化，经由温度缩放 `stable_softmax` 输出校准概率，并执行空命中与 OOD 拒识拦截。
6. `ivd_dispatch_trace` 生成并持久化带 `config_hash` 印记的 `DispatchTraceRecord` 与 `QuarantineIsolationOrder`，支持按请求追溯与原子 JSON 导出。

## 3. CLI 与 HTTP 接口规范

### CLI 子命令

- `ivd-kit-recall demo [--output-dir DIR]`：运行完整正常流程，包含批次禁售广播与台账原子导出。
- `ivd-kit-recall degraded`：运行 `sample_data/dirty_ivd_coldchain.json` 脏数据与退化场景（断温+召回多重违规、边界精确过期、倒置时间窗、空查询、OOD 拒识）。
- `ivd-kit-recall recall-kits --query ... [--analyzer ...] [--channel ANY|CLOSED|OPEN] [--db PATH]`：单次检索与门禁执行。
- `ivd-kit-recall ban-lot --lot-id ... [--expected-revision N] [--restore] [--db PATH]`：乐观锁禁售或恢复批次。

### HTTP 端点

- `GET /healthz`：返回服务状态、`wal_mode`、`revision`、`config_hash` 与已索引批次数。
- `GET /routes`：返回所有已注册路径列表。
- `POST /api/v1/ivd/recall`：提交检索请求 JSON，返回融合候选与隔离单。
- `POST /api/v1/ivd/lot/ban`：提交 `lot_id`、`reason_code`、`expected_revision`，成功返回 200 及三模块同步哈希，版本过期返回 409。
- `POST /api/v1/ivd/lot/restore`：解除指定批次禁售并广播新哈希，版本过期返回 409。
- `GET /api/v1/ivd/traces`：查询最近留痕台账（支持 `limit` 与 `request_id` 参数）。
