# 架构与核心设计 · 体外诊断试剂多路召回与冷链断温效期禁售联动 (`ivd_kit_recall`)

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：围绕检验科体外诊断试剂规格检索与冷链断温效期台账，构建 BM25 稀疏标志物召回、64 维分析仪/通道向量召回、半开冷链效期优先级门禁、IPS 截断纠偏概率校准及 SQLite WAL 版本哈希联动台账。
- **业务场景**：医院检验科试剂管理员与中心冷链质控员在试剂请领、断温核查与召回停售时验证多路候选排序与隔离单裁决。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `检验项目与规格编码` | 解析 CLIA/PCR/BIO/COAG 项目代号、T 数、样本与通道请求 | `src/ivd_kit_recall/assay_query_encoder/assay_parser.py` `src/ivd_kit_recall/assay_query_encoder/contracts.py` `src/ivd_kit_recall/assay_query_encoder/service.py` | `tests/test_assay_query_encoder.py` |
| `标志物稀疏词法召回` | 基于靶标与项目代号执行 Okapi BM25 稀疏召回 | `src/ivd_kit_recall/biomarker_lex_recall/marker_bm25.py` `src/ivd_kit_recall/biomarker_lex_recall/contracts.py` `src/ivd_kit_recall/biomarker_lex_recall/service.py` | `tests/test_biomarker_lex_recall.py` |
| `分析仪与通道向量召回` | 匹配全自动分析仪机型与封闭/开放通道 64 维特征向量 | `src/ivd_kit_recall/analyzer_vec_recall/instrument_vec.py` `src/ivd_kit_recall/analyzer_vec_recall/contracts.py` `src/ivd_kit_recall/analyzer_vec_recall/service.py` | `tests/test_analyzer_vec_recall.py` |
| `冷链断温与效期门禁` | 核验半开效期窗口、断温时长与多规则优先级裁决 | `src/ivd_kit_recall/coldchain_expiry_gate/thermal_expiry_guard.py` `src/ivd_kit_recall/coldchain_expiry_gate/contracts.py` `src/ivd_kit_recall/coldchain_expiry_gate/service.py` | `tests/test_coldchain_expiry_gate.py` |
| `IPS 纠偏融合与校准` | 执行截断 IPS 加权、分位数/RRF 融合、稳定 Softmax 与 OOD 拒识 | `src/ivd_kit_recall/reagent_ips_blender/ips_rank_blender.py` `src/ivd_kit_recall/reagent_ips_blender/contracts.py` `src/ivd_kit_recall/reagent_ips_blender/service.py` | `tests/test_reagent_ips_blender.py` |
| 乐观锁注册断温/停售批次并广播 `config_hash` 至下游模块 | `POST /api/v1/ivd/lot/ban` | `src/ivd_kit_recall/lot_ban_registry/ban_wal_registry.py` `src/ivd_kit_recall/lot_ban_registry/contracts.py` `src/ivd_kit_recall/lot_ban_registry/service.py` | `tests/test_lot_ban_registry.py` |
| `召回台账与隔离单导出` | 持久化试剂召回候选与断温/临期禁发隔离单并原子导出 JSON | `src/ivd_kit_recall/ivd_dispatch_trace/dispatch_journal.py` `src/ivd_kit_recall/ivd_dispatch_trace/contracts.py` `src/ivd_kit_recall/ivd_dispatch_trace/service.py` | `tests/test_ivd_dispatch_trace.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 同一批次同时触发断温、召回、过期与通道冲突：显式 `RULE_PRECEDENCE` 优先级排序裁决 | `src/ivd_kit_recall/coldchain_expiry_gate/thermal_expiry_guard.py:63` | `tests/test_coldchain_expiry_gate.py::TestColdchainExpiryGate::test_explicit_multi_rule_priority_arbitration` |
| INV-02 | 请求时间恰好等于 `expiry_ts` 或起止时间戳倒置：严格半开区间 `[valid_from_ts, expiry_ts)` 与倒置拦截 | `src/ivd_kit_recall/coldchain_expiry_gate/thermal_expiry_guard.py:24` | `tests/test_coldchain_expiry_gate.py::TestColdchainExpiryGate::test_half_open_expiry_window_boundaries` |
| INV-03 | 并发禁售/恢复批次出现陈旧修订号提交：SQLite WAL `BEGIN IMMEDIATE` 核验 `expected_revision` 冲突抛 409 | `src/ivd_kit_recall/lot_ban_registry/ban_wal_registry.py:90` | `tests/test_lot_ban_registry.py::TestLotBanRegistry::test_optimistic_lock_rejects_stale_revision` |
| INV-04 | 极高/极低融合 Logits 达 ±1000：`max` 平移 `stable_log_sum_exp` 与 `stable_softmax` | `src/ivd_kit_recall/reagent_ips_blender/ips_rank_blender.py:20` | `tests/test_reagent_ips_blender.py::TestReagentIpsBlender::test_stable_log_sum_exp_and_softmax_avoid_overflow` |
| INV-05 | 空查询、零命中或全部召回批次被门禁拦截：返回 `EMPTY_RECALL` 结构化退化结果与隔离清单 | `src/ivd_kit_recall/reagent_ips_blender/ips_rank_blender.py:118` | `tests/test_reagent_ips_blender.py::TestReagentIpsBlender::test_empty_hit_and_all_blocked_protection` |
| INV-06 | 未知外源靶标 OOD 噪声查询混入候选：温度缩放校准叠加原始对齐度与域内支持 OOD 拒识 | `src/ivd_kit_recall/reagent_ips_blender/ips_rank_blender.py:244` | `tests/test_reagent_ips_blender.py::TestReagentIpsBlender::test_temperature_calibration_and_ood_rejection` |
| INV-07 | 稀疏 BM25 与向量分数量纲悬殊且存在曝光倾斜：截断 IPS（`min_propensity`）+ 分位数/RRF/归一融合 | `src/ivd_kit_recall/reagent_ips_blender/ips_rank_blender.py:55` | `tests/test_reagent_ips_blender.py::TestReagentIpsBlender::test_clipped_ips_debiasing_and_rrf_quantile_blend` |
| INV-08 | 批次禁售或恢复后下游仍使用旧版状态缓存：提交时同步向 M4/M5/M7 广播 `BanPolicySnapshot.config_hash` | `src/ivd_kit_recall/lot_ban_registry/service.py:34` | `tests/test_end_to_end.py::TestEndToEndIvdRecall::test_ban_propagation_across_three_downstream_modules` |
| INV-09 | 同等匹配批次需按取用场景取舍：常规场景短效批次 FEFO 先用减报废，急诊场景优先长效期/开瓶余量/规格适配批次以减少换批与质控 | `src/ivd_kit_recall/reagent_ips_blender/ranking_policy.py`（`resolve_usage_scenario` 位于 `assay_query_encoder/contracts.py`） | `tests/test_scenario_fusion.py::TestCanonicalTniScenarioTradeoff`、`TestFreshnessFactorsDriveEqualMatchOrder` |
| INV-10 | 低曝光 IPS 提权不得让临期小包装单靠提权压过适配正装；门禁放行后剩余效期与开瓶可用时长均须影响名次 | `guarded_ips_weight` + `rank_row_features`（`reagent_ips_blender/ranking_policy.py`），特征由 `LotGateDecision.open_vial_remaining_hours` 与 `IvdPipelineEngine` 注入 | `tests/test_scenario_fusion.py::TestIpsAlignmentGuard`、`test_neutral_default_keeps_spec_full_pack_first_and_guards_ips` |
| INV-11 | 目录索引更新后旧词表对新别名的拒识须失效（目录派生别名词表随 `_reindex`/`reload_catalog` 重建并合并）；仅匹配机型的乱码仍须 OOD 拒识 | `assay_parser.build_catalog_alias_map`、`server.IvdPipelineEngine._reindex`、`ips_rank_blender` 的 `ANALYZER_ONLY_NO_ASSAY_SUPPORT` 规则与 `POST /api/v1/ivd/catalog/reload` | `tests/test_scenario_fusion.py::TestCatalogAliasRefresh`、`TestAnalyzerOnlyGarbleRejected`、`TestHttpScenarioAndCatalogReloadEndpoint` |
