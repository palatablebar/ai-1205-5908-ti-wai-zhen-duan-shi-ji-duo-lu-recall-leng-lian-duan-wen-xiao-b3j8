> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 体外诊断试剂多路召回与冷链断温效期禁售联动 (`ivd_kit_recall`)

纯 Python 3.11 标准库实现的检验科体外诊断（IVD）试剂规格多路召回、冷链断温/效期禁售裁决、IPS 逆倾向纠偏融合及断温/临期禁发隔离台账服务。

## 核心架构（7 个物理独立子包，严格 DAG 分层）

1. `assay_query_encoder` — 化学发光（CLIA）/PCR/生化（BIO）/凝血（COAG）试剂项目代号、测试数（`48T`/`100T`/`400T`）与样本类型解析及脏数据规整
2. `biomarker_lex_recall` — 标志物与靶标名称稀疏 Okapi BM25 词法召回
3. `analyzer_vec_recall` — 全自动分析仪机型（如 Mindray CL-2000i、Roche cobas e801、ABI 7500、Beckman AU5800）与封闭/开放通道 64 维特征哈希向量召回
4. `coldchain_expiry_gate` — 半开冷链与效期窗口 `[start, end)`与显式多禁售规则优先级裁决，同步批次禁发版本哈希
5. `reagent_ips_blender` — IPS 逆倾向截断加权与分位数/RRF 融合、稳定 LogSumExp/Softmax、空命中保护、温度缩放校准与 OOD 拒识；融合排序内置**取用场景策略**（`ROUTINE` 常规 FEFO 短效先用减报废 / `EMERGENCY` 急诊长效期与规格适配优先以减少换批质控 / `NEUTRAL`），门禁放行后的**剩余效期**与**开瓶可用时长**均进入名次因子，低曝光 IPS 提权经效期与规格契合度约束，避免临期小包装单靠提权压过适配正装
6. `lot_ban_registry` — SQLite WAL `BEGIN IMMEDIATE` 乐观锁注册断温/停售批次并向冷链门禁、IPS 融合与台账模块广播 `config_hash`
7. `ivd_dispatch_trace` — 试剂召回候选与断温/临期禁发隔离单台账记录及原子 JSON 导出

检索请求支持 `scenario` / `usage_scenario` / `usage_scene` / `scene` 等字段（取值 `ROUTINE`/`EMERGENCY`/`NEUTRAL` 或中文 `常规`/`急诊`），未显式给出时按 `department`（如 `急诊检验科`、`常规生化室`）与查询文本线索推断。目录索引更新（`IvdPipelineEngine.reload_catalog(path)` 或 `POST /api/v1/ivd/catalog/reload`）会同时重建 BM25 索引、向量索引与**目录派生别名词表**，新别名即刻可命中对应项目；仅命中分析仪机型、无项目/标志物/别名域内证据的乱码查询仍按 `OOD_REJECTED`（`ANALYZER_ONLY_NO_ASSAY_SUPPORT`）拒识。

## 快速运行

```bash
# 运行 48 项单元测试与端到端测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行正常示例与退化/脏数据场景
PYTHONPATH=src python3 -m ivd_kit_recall.cli demo
PYTHONPATH=src python3 -m ivd_kit_recall.cli degraded

# 启动标准库 ThreadingHTTPServer
PYTHONPATH=src python3 -m ivd_kit_recall.server --host 0.0.0.0 --port 8000
```

## HTTP API 路由

- `GET /healthz` — 健康检查、SQLite WAL 模式、当前策略版本与 `config_hash`
- `GET /routes` — 已注册 API 路由清单
- `POST /api/v1/ivd/recall` — 执行多路召回、冷链效期门禁、IPS 融合（含取用场景/新鲜度/规格策略）与台账留痕
- `POST /api/v1/ivd/lot/ban` — 基于乐观锁的断温/停售批次登记与哈希广播（冲突返回 409）
- `POST /api/v1/ivd/lot/restore` — 基于乐观锁的批次解除隔离与哈希广播
- `POST /api/v1/ivd/catalog/reload` — 重新加载并重建目录索引（含目录派生别名词表），请求体 `{"catalog_path": "..."}`
- `GET /api/v1/ivd/traces` — 查询召回候选与禁发隔离单台账（支持 `limit` 与 `request_id` 参数）

## 容器部署

```bash
docker compose up --build
# 宿主机映射端口：18708 -> 容器 8000，数据库路径：IVD_DB_PATH=/app/var/ivd_recall.db
```
