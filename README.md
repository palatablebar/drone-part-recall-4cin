> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 植保无人机配件多路召回与空域禁飞适配联动（`drone_part_recall`）

面向农业植保飞手维修场景的纯 Python 3.11 标准库后端服务：输入维修检索词、机型固件版本、机电参数目标与作业空域，联动固件适配与禁售改件策略版本门控，输出经多路尺度校准与曝光位置偏置纠偏的适配配件召回集，以及可审计的空域禁改件拦截单。

## 核心架构

项目包含 7 个物理隔离的领域子包，依赖关系构成无环有向图（DAG）：

1. **`airframe_term_fetch`（M1）**：中英混合型号与配件词加权字段 BM25 文本召回，采用最大值平移 log-sum-exp softmax 与分段安全 sigmoid 应对极端分值与非有限权重。
2. **`compat_embed_fetch`（M2）**：面向电压、电流、安装孔距、轴径、流量、接口针数、PWM 频率与防护等级的兼容性向量检索，使用 Welford 单遍算法估计方差并屏蔽零方差维度防止除零与大偏移精度损失。
3. **`part_channel_merger`（M3）**：基于并列感知经验分位数与 RRF 秩融合整合异构通道分数，保证正仿射变换尺度不变性、单/全通道空集安全降级，并随策略摘要驱动缓存失效。
4. **`airspace_mod_blocker`（M4）**：依据固件门控快照硬拦截禁售改件 SKU 与固件/电压不兼容件，并对重叠空域规则按优先级及同级 `DENY > WARN > ALLOW` 裁决，严格执行 UTC 半开生效时间窗 `[effective_from, effective_until)`。
5. **`pilot_click_debias`（M5）**：基于逆倾向加权（IPS）与自归一化 IPS（SNIPS）消除飞手历史点击的首屏曝光位置偏置，对极端低倾向度与超界点击执行裁剪保护。
6. **`firmware_gate_cache`（M6）**：基于 SQLite WAL 持久化机型固件适配与禁售改件策略，通过 `expected_version` 乐观锁防止并发覆盖，升版即刷新 SHA-256 配置摘要并通知 M3 驱逐过期缓存；支持按规则 ID 撤销空域规则、将归档版本回退为新版本（缺失规则以 `superseded_by` 留痕），并读取不可变历史快照。
7. **`repair_recall_ledger`（M7）**：在 SQLite WAL 事务中记录召回结果与禁改件拦截单，核验候选数量守恒与 SKU 互斥性，支持带校验和的原子 JSON 报告导出；回放条目保留原查询文本/时点并携带 `replay_of_*` 归属，重复回放只追加不覆盖。
8. **`replay`（双版回放）**：以 M6 归档快照重跑历史版、再以现行策略重跑同一查询，输出排位差异（`added/removed/up/down/unchanged`）与拦截差异（`added/removed/changed`）；历史执行完全旁路 M3 缓存，不污染现行结果。

## 快速运行（零第三方依赖）

需要 Python 3.11+，无需安装任何第三方依赖。

### 1. 运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 场景

```bash
# 正常黑龙江夏播植保维修场景
PYTHONPATH=src python3 -m drone_part_recall.cli demo

# 脏数据/极端分值/零方差/边界时间窗压力场景
PYTHONPATH=src python3 -m drone_part_recall.cli degraded

# 使用持久化 WAL 数据库执行策略乐观锁升版
PYTHONPATH=src python3 -m drone_part_recall.cli --db-path /tmp/drone_recall.db demo
PYTHONPATH=src python3 -m drone_part_recall.cli --db-path /tmp/drone_recall.db update-firmware-gate \
  --expected-version 1 --add-banned-sku TP-T50-BLD-LITE --updated-by safety-ops --note "临时封禁副厂桨叶"

# 撤销某条空域规则（CAS，成功即驱逐 M3 缓存）
PYTHONPATH=src python3 -m drone_part_recall.cli --db-path /tmp/drone_recall.db revoke-airspace-rule \
  --expected-version 2 --rule-id RULE-PROV-SPRAY-003 --updated-by safety-ops --note "撤回省级临时允许"

# 将归档版本回退为新版本（缺失规则标记 superseded_by，成功即驱逐缓存）
PYTHONPATH=src python3 -m drone_part_recall.cli --db-path /tmp/drone_recall.db rollback-policy \
  --expected-version 3 --target-version 1 --updated-by incident-commander --note "事故回退"

# 双版回放：历史版（缺省取该查询最近实盘台账版本）vs 现行版，输出排位/拦截差异
PYTHONPATH=src python3 -m drone_part_recall.cli --db-path /tmp/drone_recall.db replay \
  --input sample_data/ag_drone_parts_catalog.json --historical-version 1 --export-dir /tmp/replays
```

### 3. 启动 HTTP 服务

```bash
PYTHONPATH=src python3 -m drone_part_recall.server --host 127.0.0.1 --port 8000
```

验证存活与路由：

```bash
curl -s http://127.0.0.1:8000/healthz
curl -s http://127.0.0.1:8000/routes
```

### 4. 容器部署

```bash
docker compose up --build -d
# 宿主映射端口：18309 -> 容器 8000
curl -s http://127.0.0.1:18309/healthz
```

详细模块清单、陷阱映射及数据契约请参阅 [docs/SPEC.md](docs/SPEC.md)。
