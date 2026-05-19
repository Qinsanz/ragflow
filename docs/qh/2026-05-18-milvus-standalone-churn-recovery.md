# Milvus standalone 故障恢复 — node churn 与 compaction 决策

> 日期: 2026-05-18
> 关联: [`2026-04-19-milvus-dual-write.md`](2026-04-19-milvus-dual-write.md)
> 状态: 短期止血 — `enableCompaction: false`, 长期方案待定

---

## 1. TL;DR

fineserver (234) 的 `ragflow-milvus` 一整天经历了**三层连环故障**:

```
早上 10:17  cgroup OOM 死循环 (mem_limit=32g 写了但没生效, 实际仍 4GB)
                ↓
中午 12:00+ 内存修好后, 60s session.ttl 撑不过 929 脏 segment 启动加载
                ↓
下午 18:30+ ttl 调到 600 后启动稳定, 但 compaction 跑起来 → node not match churn
                ↓ 关 compaction 缓解
下午 19:40  整体可用, collection 已 load, 检索测试 OK
```

**当前配置 (短期止血)**:
- `mem_limit: 32g` (force-recreate 已生效)
- `common.session.ttl: 600`
- **`dataCoord.enableCompaction: false`** ← 关键, 这是为啥能用
- `dataCoord.enableGarbageCollection: true` ← 留着, 轻量, 24h 后清 dropped 物理文件

---

## 2. 三层根因解析

### 2.1 第一层: cgroup OOM (早上)

**症状**: `docker logs -f ragflow-milvus` 不停 Exit 137, restart 间隔 ~30s

**原因**: `docker-compose-qh-milvus.yml` 里写了 `mem_limit: 32g`, 但容器从未被 `--force-recreate`, **cgroup limit 仍是创建时的 4GB**.

**dmesg 证据**:
```
oom-kill:constraint=CONSTRAINT_MEMCG, oom_memcg=/system.slice/docker-86eac6...
Killed process (milvus) total-vm:22889624kB, anon-rss:4161268kB
```

注意 `CONSTRAINT_MEMCG` = cgroup limit 触发, 不是宿主机内存不够 (234 有 503GB RAM).

**修复**:
```bash
docker compose -f docker-compose-qh-milvus.yml up -d --force-recreate milvus-qh
docker inspect ragflow-milvus --format '{{.HostConfig.Memory}}'   # 应返回 34359738368 (32GiB)
```

**教训**: **改 `mem_limit` / 任何资源限制后, 必须 `--force-recreate`**. 单纯 `restart` 不重建容器, cgroup 配置不变.

### 2.2 第二层: session.ttl 撑不过启动加载 (中午)

**症状**: 容器 mem_limit 修好后, 仍精确 60 秒一个生命周期, exit 137 (但不是 cgroup OOM, dmesg 干净)

**原因**: Milvus `common.session.ttl` 默认 60 秒. 929 个脏 sealed segment 启动加载时间 > 60s, 第一次 keepalive 错过 → etcd 认为下线 → milvus 自杀重启.

**修复 (`/data/project/ragflow/docker/milvus-user.yaml`)**:
```yaml
common:
  session:
    ttl: 600                # 默认 60, 调到 600
    retentionDuration: 600
etcd:
  requestTimeout: 30000
```

加载完成后 sealedSegmentNum=932, healthz=OK.

### 2.3 第三层: compaction CPU 压力触发 node churn (下午)

**症状**: 容器稳定运行, healthz=OK, 但日志大量:
```
[WARN] rpc error: code = Unknown desc = node not match[expectedNodeID=1471][actualNodeID=1473]
[WARN] session idle for long time, idle list=[1471,1472] idle=260000
```

**1 分钟内 1500+ 次 `node not match`**, nodeID 不停递增 (1470→1471→1472→1473→1474→1475).

**根因**:

Milvus standalone **单进程**包了所有组件 (proxy, rootcoord, datacoord, querycoord, datanode, querynode, indexnode). 所有组件共用同一个进程的 CPU. 每个组件都需要定时给 etcd 发 lease keepalive.

```
脏 L0 segment 还有 825 个 (早上 OOM 死循环时积累的)
    ↓
enableCompaction: true → datanode goroutine 后台拼命合并 L0
    ↓
进程内 CPU 被 datanode 吃满 (docker stats 显示 215%)
    ↓
querynode / proxy / 等组件的 keepalive goroutine 调度延迟
    ↓
etcd 超过 session.ttl/3 没收到心跳 → lease 失效 → 该组件被认为下线
    ↓
组件重新 register → 拿到新 nodeID (旧的 ID + 1)
    ↓
其他客户端记录的旧 nodeID 跟实际不匹配 → "node not match"
    ↓
collection load 操作走到 ChannelManager.NotifyChannelOperation, 发 RPC 给 datanode-1471, 但 datanode 现在是 1475 → channel 加载失败 → 永远 retry
    ↓
collection.load() 永远卡住, querynode entity_size = 0, 检索查不到
```

**为啥 standalone 模式特别容易出**:
- 单进程, 所有 component goroutine 抢一个 GOMAXPROCS
- datanode/indexnode 是 CPU 密集型, 容易把其他组件挤掉
- cluster 模式下 datanode 是独立进程, 不影响 querynode

**短期修复**: 关掉 compaction, CPU 不被吃, churn 停止.

```yaml
dataCoord:
  enableCompaction: false        # 关
  enableGarbageCollection: true  # 留, 轻量
```

`docker compose restart` 整套后, `node_not_match` 降到个位数, collection 顺利 load, 检索测试通过.

---

## 3. 当前状态 (2026-05-18 晚)

| 项 | 值 | 备注 |
|---|---|---|
| `ragflow-milvus` 容器 | running, Restarts=0 | 稳定 |
| `mem_limit` | 32 GiB | cgroup 已生效 |
| `common.session.ttl` | 600 s | 撑住启动加载 |
| `enableCompaction` | **false** | 短期止血 |
| `enableGarbageCollection` | true | 24h 清 dropped |
| L1 数据 segment | 2 个 (Flushed=1, Sealed=1) | 405,462 chunks 全在 |
| L0 segment (delete log) | ~472 (会慢慢 GC) | 不影响检索 |
| Collection load 状态 | Loaded | querynode entity_size ≈ 405462 |
| ragflow 检索 | ✅ 通 | UI 知识库检索 OK |

**etcd / minio 都 healthy**, 不需要动.

---

## 4. 配置变更清单 (本次故障产生的)

### 4.1 `/data/project/ragflow/docker/milvus-user.yaml`

```yaml
proxy:
  port: 29530
  http:
    enable: true
    port: 29530
common:
  session:
    ttl: 600                  # ← 改 (默认 60)
    retentionDuration: 600    # ← 改
etcd:
  requestTimeout: 30000       # ← 加
queryCoord:
  taskExecutionCap: 64
  channelTaskTimeout: 600000
  segmentTaskTimeout: 600000
dataCoord:
  enableCompaction: false              # ← 短期关 (核心)
  enableGarbageCollection: true        # ← 留着
queryNode:
  scheduler:
    receiveChanSize: 10240
```

### 4.2 `docker-compose-qh-milvus.yml` (无变更, 但需要 force-recreate)

`mem_limit: 32g`, `GOMEMLIMIT=10737418240` 已存在, 早上 force-recreate 一次生效.

注意: **下次任何 mem_limit / 资源限制改动, 必须 force-recreate**.

---

## 5. 后续待办

### 5.0 关键前提: 双写架构下数据是安全的

参考 [`2026-04-19-milvus-dual-write.md`](2026-04-19-milvus-dual-write.md):

- **ES 是主存, Milvus 是旁路向量索引** — Milvus 整个集合丢了不会丢数据
- 存量同步工具 `rag.utils.milvus_sync` 可以**从 ES 零算力重灌 Milvus** (不重新 embedding)
- 命令: `python -m rag.utils.milvus_sync --tenant-id <tenant>`
- 单进程 1000-5000 条/分钟, 40 万 chunk 大约 1-2 小时

**所以"必须集群"是伪命题**. 数据量 40 万距离 cluster 触发阈值 (1-2M 实战, 100M 理论) 还有 250 倍, **今天的故障是配置失误 + 脏 segment 堆积**, 不是数据量打满 standalone.

### 5.1 短期 (今晚 / 本周): 干净重建 standalone (方案 A)

干净重建是性价比最高的回血方式. 步骤:

```bash
# 1. drop 所有 ragflow_* collection (Milvus 数据丢, ES 数据安全)
python3 -c "
from pymilvus import connections, utility
connections.connect('default', host='192.168.0.234', port='29530')
for name in utility.list_collections():
    if name.startswith('ragflow_'):
        utility.drop_collection(name)
        print('dropped', name)
"

# 2. 停 milvus, 删 minio/etcd 数据目录 (彻底清状态)
docker compose -f /data/project/ragflow/docker/docker-compose-qh-milvus.yml down
# !! 操作前确认 ES 数据完好, 这步是无法回滚的 Milvus 侧清空
rm -rf /data/milvus /data/milvus-etcd /data/milvus-minio  # 路径以实际 DATA_DIR 为准

# 3. 起一遍干净的 milvus
docker compose -f /data/project/ragflow/docker/docker-compose-qh-milvus.yml up -d

# 4. 从 ES 重新灌数据
python -m rag.utils.milvus_sync --tenant-id <tenant_id> --batch-size 200 --delay 0.2
```

重建后保持配置:
- `enableCompaction: true` (干净状态下不会 churn)
- `enableGarbageCollection: true`
- 其他配置照旧 (session.ttl=600, mem_limit=32g 等)

**为什么干净重建能解决问题**: 今天的 churn 主因是**早上 OOM 死循环留下 929 个脏 segment**, 开 compaction 后 datanode 拼命合并这些脏数据 → CPU 满 → keepalive 跟不上. 干净 milvus 只有 2 个 L1 segment, 没工作量, compaction goroutine 99% 时间 idle, 不会触发 CPU 抢占.

### 5.2 中期 (1-2 周): standalone tuning (方案 B)

A 跑稳之后, 补几个 production hardening 配置:

```yaml
# /data/project/ragflow/docker/milvus-user.yaml
dataCoord:
  segment:
    maxSize: 4096          # 4GB (默认 1GB), 减少 segment 数量, 适合 1024 维 + HNSW
    sealProportion: 0.12   # 让 growing 在 ~500MB 时 seal, 控制内存峰值
  enableCompaction: true
  enableGarbageCollection: true

common:
  session:
    ttl: 600
    retentionDuration: 600

etcd:
  requestTimeout: 30000

queryCoord:
  taskExecutionCap: 64
```

### 5.3 监控指标 (任何方案都要做)

每周看一次 segment 数量趋势:

```bash
docker exec ragflow-milvus curl -s http://localhost:9091/metrics 2>&1 | grep '^milvus_datacoord_segment_num{segment_level="L1"' | sort
```

阈值:
- L1 Flushed + Sealed < 50 → 正常
- 50-200 → 关注
- > 200 → 必须开 compaction 跑一晚 (或检查是否要迁 cluster)

### 5.4 何时考虑 cluster (方案 C)

**这些信号出现一个**就该评估迁 cluster:

- 单 tenant chunk 数 > 200 万
- L1 segment 数量持续 > 300
- 频繁出现 node not match (即使干净重建后)
- 业务有强一致 / 高可用 SLA 要求

迁 cluster 路径 (基于双写文档第 73-92 行的"横向集群扩展"承诺):
- etcd / minio 直接复用 (理论上)
- 新增独立 querynode / datanode / indexnode 容器
- 改 `MILVUS_HOST` 指向 LB
- 实际操作: 需要单独 PoC, 别盲信"零迁移", 至少要 downtime 验证一次

### 5.5 兜底: 关 Milvus 双写, Java 检索回退 ES (方案 D, 不推荐但留着)

- 优点: 一劳永逸, 少一个组件
- 缺点: Java 检索代码需要改 (现在是直接走 Milvus, 不走 ES 向量搜索)
- 适用: cluster 也救不了 + Java 团队能配合改代码

只有 A/B/C 都不行才走 D. 改 `docker/.env` 把 `MILVUS_ENABLED=false`, Java 那侧 fallback 到 ES 向量查询.

### 5.6 其他小修

- [ ] 修 etcd healthcheck (distroless 没 sh, CMD-SHELL 永远 unhealthy 但实际是好的)
  ```yaml
  healthcheck:
    test: ["CMD", "etcdctl", "endpoint", "health", "--endpoints=http://localhost:2379"]
  ```
- [ ] 评估 GOMEMLIMIT 从 10G 提到 24G (32G 容器内偏紧)

---

## 6. Milvus standalone 的具体坑货清单 + 社区调研

(2026-05-18 web 调研 + 实战踩坑总结, 调研源见 §6.8)

### 6.1 已知 bug: 几乎一模一样的问题

[Milvus issue #44116](https://github.com/milvus-io/milvus/issues/44116) (2025-08 开, v2.6.0):
> "milvus-standalone container crashes when entities in collection grows to millions by losing connection to etcd"

- 标记 `triage/accepted`, 修复目标 v2.6.14 (未发)
- 在 r6a.4xlarge (16 vCPU / 128 GB) 上都会复现 — **不是资源问题, 是架构问题**
- 触发条件: 百万级 entity + 1536 维, 但 + 大量脏 segment 时阈值可被拉低 (我们今天就是 40 万 + 929 脏 segment 触发)

### 6.2 Milvus standalone 的 10 个具体坑 (踩过 / 即将踩)

| # | 坑 | 触发条件 | 后果 | 规避 |
|---|---|---|---|---|
| 1 | `mem_limit` 配置改了不 force-recreate 不生效 | 修改 compose 仅 `restart` 不重建 | cgroup 仍是旧值, 容器 OOM 死循环 (exit 137) | 改 mem_limit 后必须 `up -d --force-recreate`, 然后 `docker inspect --format '{{.HostConfig.Memory}}'` 验证 |
| 2 | 默认 `session.ttl=60s` 撑不过大量脏 segment 启动加载 | 启动时 sealed segment 数量 > ~500 (脏数据多) | 第一次 etcd keepalive 错过 → 自杀重启 → 死循环 (exit 137) | `common.session.ttl: 600`, `etcd.requestTimeout: 30000` |
| 3 | **`enableCompaction=true` + 脏 segment 多 → CPU 抢占 → node churn** (今天踩) | 启动后后台 datanode 大量合并 L0 → CPU 215% | 同进程 querynode keepalive 跟不上 → session 失效 → nodeID 每秒涨 1 → collection load 永远卡住 → 检索查不到 | 干净状态下不踩; 脏数据时临时 `enableCompaction: false`, 业务低峰再开 |
| 4 | **单进程模型, 所有组件抢同一份 CPU** | datanode 或 indexnode 在做重活 (compaction / index build / GC) | 其他组件 (querynode, proxy) keepalive goroutine 调度延迟 → 各种 "node not match" RPC 报错 | 唯一根治: 迁 cluster 模式 (datanode 独立进程) |
| 5 | bundled etcd 是单点 + healthcheck 不准 | etcd 任何问题 (CPU 满 / IO 慢 / lease 风暴) | milvus 立即崩, 没冗余 | 用外置 etcd cluster; healthcheck 改成 `["CMD","etcdctl","endpoint","health",...]` (distroless 没 sh) |
| 6 | **collection.load() 不是自动的** (今天踩) | milvus 重启后 | querynode entity_size=0 检索查不到, ragflow 触发 load 可能 30s 超时 | 启动后必须显式跑 `python -m rag.utils.milvus_sync` 或 `Collection.load()` |
| 7 | `GOMEMLIMIT` (Go runtime) vs `mem_limit` (cgroup) 双限制 | GOMEMLIMIT 设得离 cgroup 太近 | GC 抖动 / OOM | GOMEMLIMIT 应 = cgroup 限制的 70-80% (10G/32G 偏紧, 建议 24G) |
| 8 | `dropTolerance` 默认 24h 才删 minio 上 dropped segment | 大量删除 / compaction 后 | 磁盘释放慢, 监控指标显示 dropped 不掉 | 短期可调到 1h, 长期保留 24h 防误删 |
| 9 | **standalone → cluster 不能在线迁** | 数据涨到必须 cluster | 必须 downtime + 重灌 | 提前规划; 双写架构下可从 ES 重灌 |
| 10 | metrics 端口实际是 **容器内 9091**, 不是 compose 默认暴露的 9090 | 看 metrics 拉不到 | 误判 milvus 没暴露 | `docker exec ragflow-milvus curl http://localhost:9091/metrics` |

### 6.3 数据量阶梯 (实战经验值)

| 数据规模 | Milvus standalone | Milvus cluster | ES 单节点 | ES 集群 (HA) |
|---|---|---|---|---|
| **< 10 万** | ✅ 没问题 | 过度设计 | ✅ 完全够 | 不需要 |
| **10 - 50 万** | ⚠️ 大概率没问题, 脏数据会触发 | 过度设计 | ✅ 完全够 | 不需要 |
| **50 - 200 万** | ⚠️⚠️ 有概率出 churn, **必须监控** | 推荐 (如需 HA) | ✅ 完全够 | 不需要 |
| **200 - 500 万** | ❌ 频繁出问题 | ✅ 必须 | ✅ 够用 | 不需要 (除非 HA) |
| **500 - 2000 万** | ❌ 用不了 | ✅ 必须 + 调优 | ⚠️ heap 紧, 建议拆 2-3 node | ✅ 推荐 (HA) |
| **> 2000 万** | ❌ 完全用不了 | ✅ 必须 + 专职运维 | ❌ 单节点不够 | ✅ 必须 |

**注**: 上表是**实战经验值**, 不是 Milvus 官方文档值. 官方文档说 standalone 撑 100M, 但 issue #44116 等多个 case 表明实战 1-2M 就开始出问题. 数据脏 / 配置不当时阈值更低.

### 6.4 Milvus 官方对 standalone 的态度

- 文档: standalone "适合 medium-sized datasets, up to 100M vectors"
- 维护者在 [#30433](https://github.com/milvus-io/milvus/discussions/30433) 承认: "We didn't test milvus on low-end machines"
- **standalone → cluster 不能在线升级**, 必须 downtime

### 6.5 RAGFlow 默认不用 Milvus

- ragflow 默认 `DOC_ENGINE=elasticsearch`
- 官方 [switch_doc_engine](https://ragflow.io/docs/switch_doc_engine) 文档**只覆盖 ES → Infinity 切换**, **完全没有 Milvus 迁移路径**
- 用户 issue #2839 问"为什么不用 Milvus", 官方未正面回应
- 这套架构是 [[2026-04-19-milvus-dual-write]] 二次开发加上的, 不是 ragflow 内置支持

### 6.6 官方推荐的 standalone tuning (缓解, 不治本)

[milvus.io 官方配置 guide](https://milvus.io/blog/the-developers-guide-to-milvus-configuration.md) 建议:
- 增大 `dataCoord.segment.maxSize` 到 4-8 GB (减少 segment 数量)
- 降低 `dataCoord.segment.sealProportion` 让 growing 在 200-500 MB seal (控制内存峰值)
- 增大 `etcd.requestTimeout` (我们已改 30s)
- 增大 `common.session.ttl` (我们已改 600s)
- **最好用外置 etcd cluster** (我们目前是 bundled, 是隐患, 见坑 #5)

### 6.7 决策快查

| 情况 | 选哪个方案 |
|---|---|
| 今天就要恢复 + 数据量 < 200 万 | §5.1 (干净重建 standalone) |
| 想跑半年稳定 + 数据量 < 200 万 | §5.1 + §5.2 (重建 + tuning) |
| 数据量将涨到 200 万+ | §7 (200 万规模决策) |
| 完全不想再为 Milvus 操心 | §5.5 (回 ES, 但要改 Java) |

### 6.8 调研源

- [Milvus #44116 — standalone losing connection to etcd at millions of entities](https://github.com/milvus-io/milvus/issues/44116)
- [Milvus #40171 — standalone OOM killed when memory usage is low](https://github.com/milvus-io/milvus/issues/40171)
- [Milvus #27008 — "node not match" error after start](https://github.com/milvus-io/milvus/issues/27008)
- [Milvus #30433 — RAM & CPU optimization (maintainer admits no low-end testing)](https://github.com/milvus-io/milvus/discussions/30433)
- [Milvus #35697 — Standalone vs Cluster mode limitations](https://github.com/milvus-io/milvus/discussions/35697)
- [Milvus #21639 — Is Milvus standalone production ready?](https://github.com/milvus-io/milvus/discussions/21639)
- [Milvus production config guide](https://milvus.io/blog/the-developers-guide-to-milvus-configuration.md)
- [RAGFlow #2839 — Why does Ragflow use Elasticsearch instead of Milvus?](https://github.com/infiniflow/ragflow/issues/2839)
- [RAGFlow switch_doc_engine docs (官方只覆盖 ES↔Infinity)](https://ragflow.io/docs/switch_doc_engine)

---

## 7. 200 万规模下的选择

> **场景前提**: 2026-05-18 排查时确认, 当前 40 万 chunk 只是 **1/4 进度**, 总量预计涨到 **200 万左右**, 而且**会持续批量写入**.

200 万这个量按 §6.3 阶梯表落在"频繁出问题"档. **Milvus standalone 必崩**. 但**ES 单节点完全够**.

### 7.1 ES 在 200 万 chunk 下的容量分析

| 项 | 200 万 chunk 需求 | ES 单节点能力 | 余量 |
|---|---|---|---|
| 向量原始数据 | ~8 GB (1024 维 × float32) | 单节点能存 100+ GB 索引 | 12× |
| 完整索引总大小估算 | 30-50 GB (含 HNSW + 倒排) | 单节点磁盘 TB 级 | 数十× |
| heap 内存 | 16-32 GB | 234 机器 503 GB, 富裕 | 充足 |
| 查询 QPS | ragflow 查询量级 (几十 QPS) | 单节点千-万 QPS | 100× |

**结论**: ES 单节点处理 200 万 chunk 是**绰绰有余**. 电商搜索单 ES 节点跑几千万文档很常见.

### 7.2 ES 集群 vs 单节点的差异 (HA, 不是容量)

| 维度 | 单节点 (现状) | 集群 (3+ node) |
|---|---|---|
| 容量上限 | 几千万文档 | 亿级+ |
| 单点故障 | ES 挂 = ragflow 检索停摆 | 1 node 挂不影响 |
| 部署 | 1 容器 | 3 容器 + discovery 配置 |
| 运维 | 极简 | shard 平衡 / master 选举 |
| 资源 | 16-32 GB heap | 每 node 8-16 GB × 3 = 24-48 GB |

**ES 集群的价值是高可用 (HA), 不是容量或性能**. 你 200 万的数据量, **容量角度完全不需要集群**.

### 7.3 部署难度对比

| 方案 | 难度 | 工作量 |
|---|---|---|
| ES 单节点 (现状) | — | 0 |
| ES 单节点 → 3 node 集群 | ★★☆☆☆ | 1-2 天 (改 elasticsearch.yml + docker compose + 重启) |
| Milvus standalone → cluster | ★★★★☆ | 3-5 天 + 踩坑 (没现成 ragflow 集成) |

ES 集群部署有成熟生态, 比 Milvus cluster 简单得多. ragflow 自身就支持 ES 多 node 配置.

### 7.4 200 万规模的 4 个真实路径

#### 方案 1: 保 ES 单节点 + 干掉 Milvus (推荐, 长期最省心)

- 改 Java 检索走 ES 向量查询 (ES 8.x kNN search 性能完全够 200 万)
- 关闭 ragflow 双写: `MILVUS_ENABLED=false`
- **省掉整个 Milvus + etcd + minio-milvus 三容器栈**
- ES 8.x HNSW kNN 查询时延 50-100ms, ragflow 场景够用
- **前提**: Java 团队能配合改检索代码

#### 方案 2: Milvus 迁 cluster + ES 不动

- ES 单节点继续
- Milvus 改 cluster (独立 datanode / querynode, 解决单进程 CPU 抢占)
- 维持双写架构
- **代价**: 运维成本陡增, 没专人挺折磨

#### 方案 3: Milvus standalone 保留, 但只当一次性服务

- ES 单节点继续
- Milvus 当**纯一次性向量索引**: 批量灌完就不再大量写入, 出问题就 milvus_sync 重灌
- **适用**: 数据是阶段性导入, 不是持续大流量

#### 方案 4: ES 集群 + 保 Milvus

- **过度设计**: ES 200 万不需要集群, Milvus 反正还是 standalone 的坑
- 不推荐

### 7.5 推荐路径

**短期 (今晚 / 本周)**:
→ 按 §5.1 干净重建 Milvus standalone, 业务先回血. **别迁集群, 太重**.

**中期 (这周 / 下周) 决策**:
→ 跟 Java 团队问一句: "改成 ES 向量检索, 工作量多大?"
   - 答 < 1 周 → **走方案 1** (关 Milvus, 长期最省心)
   - 答 ≥ 2 周 / Java 不愿改 → **走方案 3** (standalone + 重建工作流)

**长期**:
→ 除非业务有 24×7 强 SLA, **ES 都不用上集群**. 数据真涨到 5000 万再考虑.

### 7.6 决策影响时间表

```
Day 0 (今晚)    干净重建 Milvus standalone (§5.1), 业务恢复
Day 1-3        Java 沟通 + 方案决策
Day 7          方案 1 实施完 (改 Java + 切流量) / 方案 3 流程文档化
Day 30+        数据涨到 100 万, 监控 segment 数量, 验证 standalone 是否稳定
Day 60+        数据涨到 200 万, 决策点: 走方案 1/2 还是继续 3
```

---

## 8. 排查命令参考 (下次出问题翻这里)

### 8.1 容器健康

```bash
# 容器状态 (Exit 码, Restarts, OOM 标志)
docker inspect ragflow-milvus --format 'State={{.State.Status}} Exit={{.State.ExitCode}} OOM={{.State.OOMKilled}} Restarts={{.RestartCount}} Started={{.State.StartedAt}}'

# cgroup mem_limit 是否生效 (应返回 34359738368 = 32 GiB)
docker inspect ragflow-milvus --format '{{.HostConfig.Memory}}'

# healthz
docker exec ragflow-milvus curl -s http://localhost:9091/healthz
```

### 8.2 metrics (容器内 9091, 宿主机映射 9090→29090 没用别用)

```bash
# Segment 总览
docker exec ragflow-milvus curl -s http://localhost:9091/metrics 2>&1 | grep '^milvus_datacoord_segment_num' | sort

# QueryNode 内存里的数据量 (检索能否查到的关键)
docker exec ragflow-milvus curl -s http://localhost:9091/metrics 2>&1 | grep '^milvus_querynode_entity_size' | sort

# Compaction 任务
docker exec ragflow-milvus curl -s http://localhost:9091/metrics 2>&1 | grep '^milvus_datacoord_compaction' | grep -v '_bucket\|_sum{\|_count{le' | sort
```

### 8.3 排查 node churn

```bash
# 最近 1 分钟 node_not_match 数量 (> 100 就是 churn 中)
docker logs --since 1m ragflow-milvus 2>&1 | grep -c 'node not match'

# 看具体 nodeID 漂移
docker logs --since 30s ragflow-milvus 2>&1 | grep 'expectedNodeID' | head -5
```

### 8.4 etcd

```bash
# 健康
docker exec ragflow-milvus-etcd etcdctl endpoint health --endpoints=http://localhost:2379

# DB 状态
docker exec ragflow-milvus-etcd etcdctl endpoint status --endpoints=http://localhost:2379 -w table

# 看 key 总览 (注意 prefix 没有前导 `/`, 是 `by-dev/...`)
docker exec ragflow-milvus-etcd etcdctl get '' --prefix --keys-only 2>&1 | awk -F'/' '{print $1}' | sort -u
docker exec ragflow-milvus-etcd etcdctl get --prefix by-dev/session --keys-only

# Lease 数量 (~25 正常, 多于 50 可能有 stale)
docker exec ragflow-milvus-etcd etcdctl lease list | wc -l
```

### 8.5 Collection load

```bash
# pymilvus 看 collection 状态 + 触发 load
# (写文件比 heredoc 稳, 终端粘贴会加缩进破坏 heredoc)
printf '%s\n' \
'from pymilvus import connections, utility, Collection' \
'connections.connect(host="localhost", port="29530")' \
'for c in utility.list_collections():' \
'    col = Collection(c)' \
'    print(f"{c}: num_entities={col.num_entities} load_state={utility.load_state(c)}")' \
'    if "Loaded" not in str(utility.load_state(c)):' \
'        col.load()' \
'        print(f"  after load: {utility.load_state(c)}")' \
> /tmp/load.py
python3 /tmp/load.py
```

### 8.6 一键体检 (inline, 不依赖文件)

```bash
echo "=== $(date) ==="; \
echo "[healthz] $(docker exec ragflow-milvus curl -s http://localhost:9091/healthz)"; \
docker inspect ragflow-milvus --format '[container] State={{.State.Status}} OOM={{.State.OOMKilled}} Restarts={{.RestartCount}}'; \
echo "[node_not_match last 1m] $(docker logs --since 1m ragflow-milvus 2>&1 | grep -c 'node not match')"; \
echo "[segments]"; docker exec ragflow-milvus curl -s http://localhost:9091/metrics 2>&1 | grep '^milvus_datacoord_segment_num' | sort; \
echo "[entity_size]"; docker exec ragflow-milvus curl -s http://localhost:9091/metrics 2>&1 | grep '^milvus_querynode_entity_size' | sort
```

---

## 9. 教训记录

### 9.1 配置改动必须验证生效

`mem_limit: 32g` 写在 compose 里不等于 cgroup 是 32g. 必须:
1. `--force-recreate`
2. `docker inspect --format '{{.HostConfig.Memory}}'` 验证

不验证就以为修好了, 早上多浪费 3 小时.

### 9.2 Milvus standalone 是单进程模型, 不要重负载

- 数据量 < 100 万 chunk 时 OK
- 启动后 compaction / GC 等后台任务能吃满 CPU → 触发组件 churn
- 重负载下必须 cluster 模式, 或者改 DOC_ENGINE=elasticsearch

### 9.3 关 compaction 不影响检索, 但批量写入要监控

- L1 segment 数量超 200 必须维护
- 批量导入文档前后, 业务低峰开一次 compaction
- 不要让 segment 数量无限累积

### 9.4 终端粘贴用 heredoc 会加缩进破坏 `EOF`

写脚本文件时用 `printf '%s\n' ...` 或 `base64 -d`, 别用 heredoc.
