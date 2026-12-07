# 系统设计文档 · 体外诊断试剂多路召回与冷链断温效期禁售联动（`ivd_kit_recall`）

## 1. 系统定位与架构概览

- **领域**：AI/ML - 搜索与推荐
- **包名**：`ivd_kit_recall`
- **核心机制**：围绕检验科体外诊断试剂规格检索与冷链断温效期台账，构建 BM25 稀疏标志物召回、64 维分析仪/通道向量召回、半开冷链效期优先级门禁、IPS 截断纠偏概率校准及 SQLite WAL 版本哈希联动台账。
- **使用者与场景**：医院检验科试剂管理员与中心冷链质控员在试剂请领、断温核查与召回停售时验证多路候选排序与隔离单裁决。
- **业务对象与输出**：对象：检验科体外诊断试剂规格检索与冷链断温及效期台账；结果：IPS 纠偏融合试剂候选池与断温/临期禁发隔离单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 检验项目与规格编码 | 解析 CLIA/PCR/BIO/COAG 项目代号、T 数、样本与通道请求 | `POST /api/v1/ivd/recall` | `src/ivd_kit_recall/assay_query_encoder/assay_parser.py` `src/ivd_kit_recall/assay_query_encoder/contracts.py` `src/ivd_kit_recall/assay_query_encoder/service.py` | `tests/test_assay_query_encoder.py` |
| 标志物稀疏词法召回 | 基于靶标与项目代号执行 Okapi BM25 稀疏召回 | `POST /api/v1/ivd/recall` | `src/ivd_kit_recall/biomarker_lex_recall/marker_bm25.py` `src/ivd_kit_recall/biomarker_lex_recall/contracts.py` `src/ivd_kit_recall/biomarker_lex_recall/service.py` | `tests/test_biomarker_lex_recall.py` |
| 分析仪与通道向量召回 | 匹配全自动分析仪机型与封闭/开放通道 64 维特征向量 | `POST /api/v1/ivd/recall` | `src/ivd_kit_recall/analyzer_vec_recall/instrument_vec.py` `src/ivd_kit_recall/analyzer_vec_recall/contracts.py` `src/ivd_kit_recall/analyzer_vec_recall/service.py` | `tests/test_analyzer_vec_recall.py` |
| 冷链断温与效期门禁 | 核验半开效期窗口、断温时长与多规则优先级裁决 | `POST /api/v1/ivd/recall` | `src/ivd_kit_recall/coldchain_expiry_gate/thermal_expiry_guard.py` `src/ivd_kit_recall/coldchain_expiry_gate/contracts.py` `src/ivd_kit_recall/coldchain_expiry_gate/service.py` | `tests/test_coldchain_expiry_gate.py` |
| IPS 纠偏融合与校准 | 执行截断 IPS 加权、分位数/RRF 融合、稳定 Softmax 与 OOD 拒识 | `POST /api/v1/ivd/recall` | `src/ivd_kit_recall/reagent_ips_blender/ips_rank_blender.py` `src/ivd_kit_recall/reagent_ips_blender/contracts.py` `src/ivd_kit_recall/reagent_ips_blender/service.py` | `tests/test_reagent_ips_blender.py` |
| WAL 批次禁售与哈希广播 | 乐观锁注册断温/停售批次并广播 `config_hash` 至下游模块 | `POST /api/v1/ivd/lot/ban` | `src/ivd_kit_recall/lot_ban_registry/ban_wal_registry.py` `src/ivd_kit_recall/lot_ban_registry/contracts.py` `src/ivd_kit_recall/lot_ban_registry/service.py` | `tests/test_lot_ban_registry.py` |
| 召回台账与隔离单导出 | 持久化试剂召回候选与断温/临期禁发隔离单并原子导出 JSON | `GET /api/v1/ivd/traces` | `src/ivd_kit_recall/ivd_dispatch_trace/dispatch_journal.py` `src/ivd_kit_recall/ivd_dispatch_trace/contracts.py` `src/ivd_kit_recall/ivd_dispatch_trace/service.py` | `tests/test_ivd_dispatch_trace.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 规则优先级冲突仲裁 | 同一批次同时触发断温、召回、过期与通道冲突；直觉处理易导致：按代码判断顺序覆盖主因 | 显式 `RULE_PRECEDENCE` 优先级排序裁决 | `src/ivd_kit_recall/coldchain_expiry_gate/thermal_expiry_guard.py:63` | `tests/test_coldchain_expiry_gate.py::TestColdchainExpiryGate::test_explicit_multi_rule_priority_arbitration` |
| 半开时间与数值区间边界 (请求时间恰好等于 `expiry_ts` 或起止时间戳倒置) | 闭区间误放行已到期临界批次 | 严格半开区间 `[valid_from_ts, expiry_ts)` 与倒置拦截 | `src/ivd_kit_recall/coldchain_expiry_gate/thermal_expiry_guard.py:24` | `tests/test_coldchain_expiry_gate.py::TestColdchainExpiryGate::test_half_open_expiry_window_boundaries` |
| 并发更新乐观锁冲突拦截 | 并发禁售/恢复批次出现陈旧修订号提交；直觉处理易导致：后写无条件覆盖导致台账错乱 | SQLite WAL `BEGIN IMMEDIATE` 核验 `expected_revision` 冲突抛 409 | `src/ivd_kit_recall/lot_ban_registry/ban_wal_registry.py:90` | `tests/test_lot_ban_registry.py::TestLotBanRegistry::test_optimistic_lock_rejects_stale_revision` |
| 极端得分数值溢出稳定性 | 极高/极低融合 Logits 达 ±1000；直觉处理易导致：直接 `exp(x)` 溢出或产生 `NaN` | `max` 平移 `stable_log_sum_exp` 与 `stable_softmax` | `src/ivd_kit_recall/reagent_ips_blender/ips_rank_blender.py:20` | `tests/test_reagent_ips_blender.py::TestReagentIpsBlender::test_stable_log_sum_exp_and_softmax_avoid_overflow` |
| 空集与零正样本安全评测 | 空查询、零命中或全部召回批次被门禁拦截；直觉处理易导致：`max()` 空序列或除零崩溃 | 返回 `EMPTY_RECALL` 结构化退化结果与隔离清单 | `src/ivd_kit_recall/reagent_ips_blender/ips_rank_blender.py:118` | `tests/test_reagent_ips_blender.py::TestReagentIpsBlender::test_empty_hit_and_all_blocked_protection` |
| 置信度校准与分布外拒识 | 未知外源靶标 OOD 噪声查询混入候选；直觉处理易导致：单候选 Softmax 给 1.0 高置信误放行 | 温度缩放校准叠加原始对齐度与域内支持 OOD 拒识 | `src/ivd_kit_recall/reagent_ips_blender/ips_rank_blender.py:244` | `tests/test_reagent_ips_blender.py::TestReagentIpsBlender::test_temperature_calibration_and_ood_rejection` |
| 多路异构分数融合与位置纠偏 | 稀疏 BM25 与向量分数量纲悬殊且存在曝光倾斜；直觉处理易导致：直接相加且冷门批次逆倾向方差爆炸 | 截断 IPS（`min_propensity`）+ 分位数/RRF/归一融合 | `src/ivd_kit_recall/reagent_ips_blender/ips_rank_blender.py:55` | `tests/test_reagent_ips_blender.py::TestReagentIpsBlender::test_clipped_ips_debiasing_and_rrf_quantile_blend` |
| 版本与参数变更缓存自动失效 | 批次禁售或恢复后下游仍使用旧版状态缓存；直觉处理易导致：门禁、融合与台账版本哈希不一致 | 提交时同步向 M4/M5/M7 广播 `BanPolicySnapshot.config_hash` | `src/ivd_kit_recall/lot_ban_registry/service.py:34` | `tests/test_end_to_end.py::TestEndToEndIvdRecall::test_ban_propagation_across_three_downstream_modules` |

## 4. 核心不变式与一致性约束

- **版本与缓存一致性**：每次策略、词典、特征契约或权限配置发生发布或回滚，均生成确定性配置指纹并同步失效关联子系统缓存。
- **并发写原子性**：所有状态切换均在 SQLite WAL 事务内执行版本校验与原子落盘，过期提交直接拒绝并保留错误码。
- **数值与边界稳定性**：概率归一化、方差归约与空集指标计算均经过极端值保护，确保无 `NaN` / `Inf` 或除零异常。

## 5. 运行边界与非目标范围

- 本系统定位为单机离线自足的检索/推荐核心引擎（CLI + 标准库 HTTP 服务），不依赖外部消息队列、分布式向量库或第三方 Python 运行时包。
- 持久化状态默认写入本地 SQLite WAL 数据库与原子 JSON 快照文件；容器部署支持纯标准库跨架构（`arm64` / `amd64`）无网运行。
