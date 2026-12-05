# 技术规格与数据契约（SPEC）

## 1. 系统边界与模块依赖图（严格 DAG）

系统划分为 7 个物理独立的领域子包，跨模块交互仅通过各子包的 `__init__.py`、`contracts.py` 或 `service.py` 公开门面衔接，禁止跨子包直接导入内部算法引擎文件：

```text
M1 airframe_term_fetch ──┐
M2 compat_embed_fetch  ──┼──► M3 part_channel_merger ──► M4 airspace_mod_blocker ──► M5 pilot_click_debias ──► M7 repair_recall_ledger
M6 firmware_gate_cache ──┴────────────────────────────────────▲──────────────────────────────────────────────────────▲
```

双版回放编排器 `replay/`（`DualVersionReplayService`）位于 M7 之外、仅编排既有门面，用 M6 归档快照驱动一次离线历史执行与一次现行执行并列位/拦截差异。

共享基础层 `core/drone_wal_db.py` 仅封装 SQLite WAL 连接事务管理、UTC 时间解析、规范化 SHA-256 摘要与原子 JSON 落盘，不含任何领域业务规则。

## 2. 核心数据契约

### 2.1 配件文档与硬件规格输入
- `sku`: 配件唯一编码（如 `OEM-T50-NOZ-C02`、`MOD-OVL-75L`）
- `part_name`: 配件名称（支持中英文混合型号分词）
- `category`: 类别（`nozzle` / `esc` / `blade` / `pump` / `mod_kit`）
- `airframe_models`: 适配机身型号列表（如 `["T50", "T40"]`）
- `min_firmware` / `max_firmware`: 配件允许的飞控固件版本闭区间
- `mod_tags`: 合规/改装标签集合（如 `oem_standard`、`overload_tank`、`nfz_bypass`、`high_power_rf`）
- `specs`: 8 维机电兼容特征（`rated_voltage_v`, `max_current_a`, `mount_pitch_mm`, `shaft_diameter_mm`, `flow_rate_lpm`, `connector_pins`, `pwm_freq_hz`, `ip_rating_code`）

### 2.2 固件适配与空域策略快照（`FirmwareGateSnapshot`）
- `policy_key`: 策略主键（默认 `ag-drone-compat-default`）
- `version`: SQLite WAL 乐观锁单调递增整型版本号
- `config_digest`: 针对策略主键、版本号、固件规则、排序后的禁售 SKU 列表、空域规则及通道权重计算的规范化 SHA-256 十六进制摘要
- `airframe_firmware_rules`: 按机型索引的固件起止版本及允许母线电压列表
- `banned_mod_skus`: 强制拦截的违规增程/超载/绕过禁飞改件 SKU 列表
- `airspace_ban_rules`: 带 `priority`、`action`（`DENY` / `WARN` / `ALLOW`）、`airspace_zone`、`effective_from`、`effective_until` 的空域规则列表
- 规则撤销（revocation）扩展字段（均可选，向后兼容）：`revoked_at`、`revoked_by`、`revocation_note`、`superseded_by`。带 `revoked_at` 的规则永久退出裁决（其 `revoked_rule_ids` 会出现在 `AirspaceBlockDecision` 中），但仍保留在快照中供审计；撤销是策略管理行为而非时间窗，故早于撤销的归档快照（不含 `revoked_at`）仍可精确复现当时召回。翻回旧版（rollback）时，当前版本存在而目标版本缺失的规则会以 `superseded_by=POLICY-Vn` 标记保留，不静默删除。

### 2.3 输出契约
- **合规纠偏召回集**（`debiased_ranking.candidates`）：包含 `sku`、`fused_score`、`raw_ctr`、`effective_propensity`、`ips_weight`、`ips_relevance`、`final_score`、`final_rank`、`rank_delta`、`compliance_action`、`warnings`。
- **空域禁改件拦截单**（`airspace_compliance.blocked_tickets`）：包含 `ticket_id`、`sku`、`policy_version`、`rule_id`、`block_category`（`banned_mod_sku` / `firmware_incompatible` / `airframe_mismatch` / `voltage_gate_mismatch` / `airspace_rule_deny` / `missing_compliance_metadata`）、`reason`、`airspace_zone`、`evaluated_at`。
- **守恒审计台账**（`audit_record`）：记录 `conservation_ok` 及四项核验不变量，持久化至 SQLite WAL 表 `recall_audit_ledger` 与 `blocked_mod_tickets`，导出报告采用同目录临时文件 `fsync` + `os.replace` 原子替换并附带 `report_checksum_sha256`。回放条目额外记录 `query_text`、`query_time`、`replay_mode`（`live` / `replay_historical` / `replay_current`）、`replay_of_policy_version`、`replay_of_audit_id`、`historical_audit_id`、`replayed_by`；`audit_id` 每次回放均重新生成，重复回放只追加新台账、绝不覆盖旧审计归属。
- **双版回放报告**（`DualVersionReplayResult`）：`historical` / `current` 两个 `ReplayVersionPin`（各自 `policy_version`、`config_digest`、`audit_id`、`degraded_mode`），`diff.ranking_delta`（`added` / `removed` / `up` / `down` / `unchanged` 及 `rank_shift`）与 `diff.ticket_delta`（`added` / `removed` / `changed`），`historical_fingerprint_match` 表示历史重放是否与原命中台账的排位/拦截完全一致。

## 3. SQLite WAL 表结构

| 表名 | 用途 | 关键约束 |
| --- | --- | --- |
| `firmware_gate_policies` | 策略当前生效快照 | `policy_key PRIMARY KEY`，更新严格带 `WHERE policy_key = ? AND version = ?` |
| `firmware_gate_history` | 策略每次升版历史归档 | `UNIQUE(policy_key, version)` |
| `recall_audit_ledger` | 每次召回与守恒核验台账 | `audit_id PRIMARY KEY`，索引 `(query_id, recorded_at)`，回放字段 `replay_mode` / `query_text` / `replay_of_audit_id` 等，旧库自动 `ALTER TABLE` 补列 |
| `blocked_mod_tickets` | 每次拦截生成的禁改件工单 | `FOREIGN KEY(audit_id)`，索引 `(audit_id, sku)` |

## 4. HTTP JSON API 契约

- `GET /healthz`：服务存活状态、SQLite `journal_mode`、当前 `policy_version` 与 `config_digest`
- `GET /routes`：已注册路由清单
- `GET /api/v1/firmware-gate`：查询当前策略快照与历史版本序列
- `GET /api/v1/firmware-gate/history/{version}`：读取某个归档不可变快照（回放数据源）
- `POST /api/v1/firmware-gate/update`：乐观锁升级策略（版本过期返回 `409 Conflict`），成功即刻驱逐 M3 旧缓存；支持 `revoke_airspace_rule_ids` 撤销规则
- `POST /api/v1/firmware-gate/revoke-airspace-rule`：以 CAS 撤销指定空域规则并驱逐缓存
- `POST /api/v1/firmware-gate/rollback`：将归档版本恢复为新版本（`expected_version` + `target_version`），缺失规则标记 `superseded_by`，成功即驱逐缓存；版本过期 `409`，目标版本不存在 `404`
- `POST /api/v1/bm25/search`：M1 文本召回调试接口
- `POST /api/v1/compat/search`：M2 Welford 机电兼容向量召回接口
- `POST /api/v1/recall/pipeline`：端到端 M1+M2+M6→M3→M4→M5→M7 执行接口（支持 `export_report: true` 触发原子 JSON 导出）
- `POST /api/v1/recall/replay`：历史版 vs 现行版双版回放（`historical_version` 可选，缺省取该查询最近一次实盘台账版本 + `replay_by`），返回排位与拦截差异；`export_report: true` 导出带校验和的双版报告
- `GET /api/v1/ledger/audits` / `GET /api/v1/ledger/audits/<audit_id>` / `GET /api/v1/ledger/tickets`：M7 审计台账与禁改件拦截单查询
