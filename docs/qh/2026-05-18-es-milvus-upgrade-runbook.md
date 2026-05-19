# ES 扩容 + Milvus 平行重建 Runbook

> 日期: 2026-05-18
> 目标: 234 服务器 (fineserver)
> 预计执行时长: ES 30 分钟 + Milvus 平行部署 30 分钟 + 灌数据 1-2 小时 = 总计 3 小时左右
> 业务影响: ES 重启期间 ~15-20 分钟检索不可用, Milvus 平行重建对业务零影响 (零停机切换)

---

## 1. 为什么要做这个

### 1.1 背景

2026-05-18 一整天 ragflow-milvus standalone 持续故障:

- 上午 cgroup OOM 死循环 (mem_limit 配了 32g 但没 force-recreate, 实际仍 4g)
- 中午修好 mem_limit 后, 又因 session.ttl=60s 撑不过 929 个脏 segment 启动加载, 重启循环
- 下午 ttl 调到 600s 启动稳定后, **compaction 触发 standalone 单进程 CPU 抢占 → node ID 持续 churn → collection 永远 load 不上 → 检索失败**

详见: [`2026-05-18-milvus-standalone-churn-recovery.md`](2026-05-18-milvus-standalone-churn-recovery.md)

### 1.2 数据量评估

| 项 | 当前 | 预计总量 |
|---|---|---|
| chunk 数 | 40 万 (1/4 进度) | **200 万** |
| ES 容器内存 | **7.5 GB** (MEM_LIMIT=8073741824) | 至少 32 GB |
| Milvus 容器内存 | 32 GB | 32 GB (不变) |
| Milvus 集群形态 | standalone | standalone (新部署, 干净状态) |

ES 7.5 GB 撑 200 万 chunk 的 1024 维向量索引偏紧, 必须扩.

### 1.3 为什么用"平行新老 Milvus"而不是直接重建

| 方案 | 风险 | 回滚成本 |
|---|---|---|
| 直接 drop 老 Milvus 重建 | 中 - 重建过程中检索不可用 | 数据回不来 |
| **平行起新 Milvus, 切流量** | **极低 - 老的还在跑** | **改一行配置切回去** |

平行方案下, 新 Milvus 跑稳一周后再清老的, 出问题随时切回老的.

### 1.4 核心保障: 双写架构下数据安全

ragflow 这套是 **ES 主存 + Milvus 旁路向量索引** (见 [`2026-04-19-milvus-dual-write.md`](2026-04-19-milvus-dual-write.md)):

- 所有 chunk 正文 + 向量都在 ES
- Milvus 整个集合丢了**不会丢业务数据**
- 用 `python -m rag.utils.milvus_sync` 可从 ES **零算力重灌 Milvus** (不重新 embedding)

**所以本 runbook 不需要备份 Milvus 数据**, 但**必须备份 ES**.

---

## 1.5 执行进度 (2026-05-19 15:30 全部主线完成, 进入 §9 观察期)

### 已完成 — 整套迁移 §3-§8 在一天内闭环

| 阶段 | 时间 | 用时 | 关键产出 |
|---|---|---|---|
| §3 ES 备份 | 5-18 晚 | 不停业务热备份 | `/backup/es-snapshot-2026-05-18/` 12 GB |
| §4 ES 扩容 32 GB | 5-19 11:30-11:50 | 20 分钟 | green, 412k chunks 完整, heap 16g |
| §5 平行起 v2 milvus | 5-19 12:50-13:10 | 20 分钟 | NVMe + 32g, node_not_match=0 干净起飞 |
| §6 ragflow 切 v2 | 5-19 13:30-14:00 | 30 分钟 (第二次成功) | 业务 502 → 恢复, milvus 连接成功 |
| §7 灌存量 412,789 | 5-19 14:53-15:06 | 13.5 分钟 | 100% 成功, 0 失败 |
| §8 qthink 切 v2 | 5-19 15:30 | 26 秒 (Spring Boot restart) | gRPC channel 65ms |

### 已完成详情

- [x] §2 前置确认 (发现关键路径混乱见下)
- [x] §3 ES 备份 (热备份, 不停 ES, 12 GB → `/backup/es-snapshot-2026-05-18/`, 完整 2 个 indices)
- [x] **§4 ES 扩容完成 (2026-05-19 11:30-11:50)** ← 见 §4 执行实录
  - compose ES 路径硬编码生效
  - MEM_LIMIT 7.5G → 32G (cgroup 真值已确认)
  - force-recreate 后 status=green, 4 shards active, **412,787 chunks 完整**
  - tenant_id = `f48acfd24a8711f1a407a337cd2a4040` (后续 milvus_sync 用)
  - heap.max=16gb
  - disk watermark 用 ES 默认 (6.8T 盘自定义没意义, 详见 §4.3 决策)
- [x] **§5 平行起新 Milvus v2 完成 (2026-05-19 12:50-13:10)** ← 见 §5 执行实录
  - 数据落 NVMe `/home/hoo/.../milvus*-v2/` (跟 ES 同盘 nvme1n1p1, 老 v1 在 HDD `/data/md0`)
  - 端口 29531/29092, 容器名 `*-v2`, project name `ragflow-milvus-v2`, 老 v1 任何操作不影响 v2
  - 启动后 3 分钟体检: healthz=OK, Restarts=0, **node_not_match=0** (对比老 v1 1500+/分钟)
  - 资源占用极低 (milvus 114M / 32G, etcd 14M / 1G, minio 89M / 2G)
- [x] **§6 ragflow 切流量到 v2 完成 (2026-05-19 13:30-14:00, 第二次重启才成功)** ← 见 §6 执行实录
  - **教训**: 第一次尝试 sed 修 CRLF + unset shell + force-recreate, 触发 ragflow 镜像里某个隐藏的"pip install torch" 自愈逻辑, 长达 10 分钟挂起 + 业务 502
  - **成功路径**: `cp .env.bak.before-milvus-v2-switch .env` 完整回退 (CRLF 保留), 只 `sed` 改 MILVUS_HOST 默认值一行 → `down` + `up -d` 老流程
  - 详见 §6.D 实际成功路径 + §6.C 踩坑总结
- [x] **§7 灌存量 412,789 chunks 完成 (2026-05-19 14:53-15:06, 用时 13.5 分钟)** ← 见 §7 执行实录
  - 用 ragflow hotmount 接口 `POST /api/v1/milvus/sync` 异步触发, 不用 `python -m rag.utils.milvus_sync` CLI
  - 结果: 412,789 全部成功, 0 失败, 0 跳过
  - 对账: ES 412,823 vs Milvus 412,826, diff=3 (切换后双写新增)
  - segment 自动 compaction 完成, L1 Flushed=2 Dropped=24
  - 全程 node_not_match=0, milvus 干净跑
- [x] **§8 qthink (maxkb4j) 切到 v2 完成 (2026-05-19 15:30)** ← 见 §8 执行实录
  - Spring Boot 应用, yml 是 bind mount, **`docker restart` 即可生效** (跟 ragflow 切换方式完全不同)
  - 改两处: `milvus.uri` + `ragflow.milvus.port` (29530 → 29531)
  - 前置: v2 上先建空的 `qthink` db (业务侧 qthink db 数据不迁, 接受空启动)
  - 启动 26 秒, `[milvus-warmup] gRPC channel established in 65ms` 连 v2 成功

### 关键发现 (★ 必读, 影响后续所有 force-recreate)

**路径混乱**: 只有 ES 在 NVMe `/home/hoo`, 其他服务在 RAID `/data`:

| 服务 | 实际 mount | 在哪个盘 |
|---|---|---|
| **ragflow-es** | `/home/hoo/project/ragflow/data/elasticsearch` | **NVMe (/home)** ← 单独搬过来的 |
| ragflow-minio | `/data/project/ragflow/data/minio` | RAID (/data) |
| ragflow-milvus | `/data/project/ragflow/data/milvus` | RAID (/data) |
| ragflow-milvus-etcd | `/data/project/ragflow/data/milvus-etcd` | RAID (/data) |
| ragflow-milvus-minio | `/data/project/ragflow/data/milvus-minio` | RAID (/data) |

但 `.env` 里 `DATA_DIR=/data/project/ragflow/data/`, **跟 ES 实际路径不一致**.

如果直接按原 .env force-recreate ES → docker 会用 `/data/project/.../elasticsearch` 挂载 (空目录) → ES 看到全空启动 → **业务感知数据丢失**.

**对策**: 改 `docker-compose-base.yml` 把 ES 的 volume 硬编码到 `/home/hoo/project/ragflow/data/elasticsearch`, 不依赖 `${DATA_DIR}`. 其他服务保持现状, .env DATA_DIR 不动.

(2026-05-15 SSD 迁移背景: 同事把 ES 单独搬到 NVMe 提升查询性能, 其他服务还在 RAID 上)

### 待执行

- [ ] §9 观察一周 (v1 + v2 双跑, v1 保底) ← **进入观察期**
- [ ] §10 一周后清理老 v1 Milvus

### 关键配置确认 (今晚已查)

- `DATA_DIR=/data/project/ragflow/data/` (其他服务用, ES 不用)
- `ELASTIC_PASSWORD=infini_rag_flow`
- `MEM_LIMIT=8073741824` (当前 7.5 GB, 准备升 32 GB)
- ES 数据量 12 GB, 索引数 2 (`5hieP4qnQ0mOtMCvi9lCvg`, `JOAIM9NrQGa47Kc0X5Oh6g`)
- 备份盘 `/backup`: 充足 (/data 33 TB, 29 TB free)

---

## 2. 前置确认 (动手前必查)

```bash
# 1. 磁盘空间 (确认 /data 和 /backup 都有富余)
df -h /data /backup /home

# 2. 当前 ES 数据大小
du -sh /data/elasticsearch

# 3. ES 现在能否查通
docker exec ragflow-es curl -s -u elastic:${ELASTIC_PASSWORD} \
  http://localhost:9200/_cluster/health?pretty
# 期望: status=green 或 yellow (单节点 yellow 是正常的)

# 4. 当前 ragflow_* 索引情况
docker exec ragflow-es curl -s -u elastic:${ELASTIC_PASSWORD} \
  "http://localhost:9200/_cat/indices/ragflow_*?v=true&h=index,docs.count,store.size,pri.store.size&s=store.size:desc"

# 5. 老 Milvus 容器状态
docker ps -a | grep ragflow-milvus
docker inspect ragflow-milvus --format 'State={{.State.Status}} Restarts={{.RestartCount}}'

# 6. ragflow .env 当前关键配置
grep -E '^(MEM_LIMIT|MILVUS_|ES_|DATA_DIR|ELASTIC_PASSWORD|DOC_ENGINE)=' \
  /data/project/ragflow/docker/.env

# 7. ragflow_* tenant ID (灌数据时需要)
docker exec ragflow-es curl -s -u elastic:${ELASTIC_PASSWORD} \
  "http://localhost:9200/_cat/indices/ragflow_*?h=index" | head -5
# 索引名格式 ragflow_<tenant_id>, 拿到 tenant_id
```

**记下来**:
- `tenant_id = __________________________`
- `ES 数据大小 = ___________GB`
- `备份盘剩余 = __________GB` (至少 ES 数据 × 2 才够备份滚动)

---

## 3. Step 1: ES 备份 [✅ 已完成 2026-05-18 晚]

### 3.1 实战采用: 热备份 (不停 ES, 业务无感知)

之前方案是停 ES + rsync, 但用户提出"还有人在用 ES, 不能停". 改用**热备份**:

- Lucene segment 文件**写完后 immutable**, 所以热 rsync 大部分内容安全
- 两遍 rsync, 中间夹 flush, 把不一致窗口缩到几秒
- 备份用于"灾难恢复点", 最坏丢几秒写入, 可接受

**注意**:
- ES 8.x 已移除 `_flush/synced`, 用普通 `_flush` 替代
- ES 真实数据路径是 `/home/hoo/project/ragflow/data/elasticsearch` (不是 `.env` 的 DATA_DIR)
- 密码内联 `infini_rag_flow` 或 `set -a; source .env; set +a` 后用 `$ELASTIC_PASSWORD`

```bash
# 1. 准备备份目录 (放 /data RAID, 跟 ES 在 NVMe 不同盘, 双重保险)
mkdir -p /backup/es-snapshot-2026-05-18

# 2. 第一次 flush + refresh (减少 rsync 时的 in-flight 数据)
docker exec ragflow-es curl -s -X POST -u elastic:infini_rag_flow \
  "http://localhost:9200/_flush"; echo
docker exec ragflow-es curl -s -X POST -u elastic:infini_rag_flow \
  "http://localhost:9200/_refresh"; echo

# 3. 第一遍 rsync (大头, 12GB 跨盘 NVMe→RAID 约 75s @ ~150MB/s)
rsync -a --info=progress2 \
  /home/hoo/project/ragflow/data/elasticsearch/ \
  /backup/es-snapshot-2026-05-18/

# 4. 再 flush 一次
docker exec ragflow-es curl -s -X POST -u elastic:infini_rag_flow \
  "http://localhost:9200/_flush"; echo

# 5. 第二遍 rsync 增量 (只同步差异 + 删掉已不存在的旧文件, 缩小不一致窗口)
rsync -a --info=progress2 --delete \
  /home/hoo/project/ragflow/data/elasticsearch/ \
  /backup/es-snapshot-2026-05-18/
```

### 3.2 验证

```bash
# 1. 大小对比 (允许 1-2% 差异, 热备份正常)
du -sh /home/hoo/project/ragflow/data/elasticsearch/
du -sh /backup/es-snapshot-2026-05-18/

# 2. ES 8.x 数据布局: indices/ 在数据根, 不在 nodes/0/ 下 (ES 7.x 是 nodes/0/indices/)
ls /backup/es-snapshot-2026-05-18/
# 期望: indices  node.lock  nodes  snapshot_cache  _state
#   (nodes 是 115 字节的 ASCII 文件, 不是目录, ES 8.x 内部标识)

ls /backup/es-snapshot-2026-05-18/indices/
# 期望: 跟源 indices/ 子目录数量一致 (本次 2 个 UUID 目录)
```

**今晚实际数据**: 源 12G ↔ 备份 12G ✅, indices 子目录 `5hieP4qnQ0mOtMCvi9lCvg` + `JOAIM9NrQGa47Kc0X5Oh6g` 完整 ✅

### 3.3 回滚 (Step 1 失败时)

```bash
# ES 启不起来 → 用备份恢复
docker stop ragflow-es
mv /home/hoo/project/ragflow/data/elasticsearch /home/hoo/project/ragflow/data/elasticsearch.broken
rsync -a /backup/es-snapshot-2026-05-18/ /home/hoo/project/ragflow/data/elasticsearch/
docker start ragflow-es
# 启动时 ES 会用 segment 文件 + translog 自我恢复, 最坏丢几秒最近写入
```

---

## 4. Step 2: ES 扩内存到 32 GB ✅ 完成 (2026-05-19 11:30-11:50)

### 4.A 执行实录 (实际跑的命令 + 验证输出)

**总耗时**: ~20 分钟, 业务无感 (force-recreate 容器 ~3.5s, 加上 90s 冷启动)

**核心结果**:

| 检查项 | 期望 | 实际 |
|---|---|---|
| cgroup Memory | 34359738368 | ✅ 34359738368 |
| 容器 State / Restarts / OOM | running / 0 / false | ✅ running / 0 / false |
| ES mount | /home/hoo/project/ragflow/data/elasticsearch | ✅ 正确 (没被 .env DATA_DIR 拐走) |
| cluster status | green/yellow | ✅ green, 4 primary shards |
| ragflow_* 索引数据 | 跟改前一致 | ✅ `ragflow_f48acfd2...` 412,787 docs / 11.1gb |
| heap.max | ≈ 16gb | ✅ 16gb (容器 50%) |
| disk watermark | (实测后决定跳过) | ✅ 用 ES 默认百分比 (85/90/95%), 6.8T 盘上自定义无意义 |

**实际 tenant_id**: `f48acfd24a8711f1a407a337cd2a4040` (有两个索引: `ragflow_<tenant>` + `ragflow_doc_meta_<tenant>`)

**踩过的两个细节坑**:

1. **`source .env` 失败**: `.env` 文件有 `:` 开头的奇怪行 (yaml-like 注释或格式问题), `set -a; source .env; set +a` 会爆 `: command not found` × 49. **直接内联 `infini_rag_flow` 密码即可** (本次操作已无视 source 失败, 后续验证用内联密码全部 OK).

2. **docker compose orphan 告警**: `docker compose -f docker-compose-base.yml up -d --force-recreate es01` 会提示 `Found orphan containers ([ragflow-milvus ragflow-milvus-minio ragflow-milvus-etcd docker-ragflow-qh])`. **正常**, 因为 base.yml 只定义 es01/minio/mysql/redis, 其他服务在 `docker-compose-qh*.yml` 或 milvus.yml 里. **不要加 `--remove-orphans`!** 会清掉别人.

### 4.0 [前置必做] 改 compose 把 ES 路径硬编码 (避免 force-recreate 数据丢失)

**问题**: `.env` 的 `DATA_DIR=/data/project/ragflow/data/`, 但 ES 实际 mount 是 `/home/hoo/project/ragflow/data/elasticsearch`. 直接 force-recreate ES 会用错误的空目录, **业务感知数据丢失**.

**对策**: 改 `docker-compose-base.yml` 让 ES 用绝对路径, 不再依赖 `${DATA_DIR}`.

```bash
# 1. 备份原 compose
cp /data/project/ragflow/docker/docker-compose-base.yml \
   /data/project/ragflow/docker/docker-compose-base.yml.bak-2026-05-18

# 2. 看 ES 那段 volume 当前配置
grep -B 1 -A 1 'elasticsearch/data' /data/project/ragflow/docker/docker-compose-base.yml

# 3. 用 sed 替换 ES 的 volume 行
sed -i 's|\${DATA_DIR}/elasticsearch:/usr/share/elasticsearch/data|/home/hoo/project/ragflow/data/elasticsearch:/usr/share/elasticsearch/data|' \
  /data/project/ragflow/docker/docker-compose-base.yml

# 4. 验证修改
grep 'elasticsearch/data' /data/project/ragflow/docker/docker-compose-base.yml
# 期望: - /home/hoo/project/ragflow/data/elasticsearch:/usr/share/elasticsearch/data
```

**实际执行 (2026-05-19 11:33)**:
```
volumes:
  - /home/hoo/project/ragflow/data/elasticsearch:/usr/share/elasticsearch/data
ports:
  - ${ES_PORT}:9200
```
✅ ES volume 替换成功, `${DATA_DIR}` 不再出现.

**备份**: `docker-compose-base.yml.bak-2026-05-19-mem32g` (回滚用).

注意: **未来 `git pull` 上游可能跟这个改动有 conflict**, 手动 resolve 保留 `/home/hoo/` 路径.

### 4.1 改 .env MEM_LIMIT

```bash
# 把 MEM_LIMIT 7.5G → 32G
sed -i 's/^MEM_LIMIT=8073741824/MEM_LIMIT=34359738368/' \
  /data/project/ragflow/docker/.env

# 验证
grep '^MEM_LIMIT=' /data/project/ragflow/docker/.env
# 期望: MEM_LIMIT=34359738368
```

**实际执行 (2026-05-19 11:34)**: ✅ `MEM_LIMIT=34359738368`. 备份 `.env.bak-2026-05-19-mem32g`.

**额外加跑 compose config dry-run** (不动容器, 验证 yaml 没破):
```bash
docker compose -f docker-compose-base.yml config 2>&1 | grep -A 3 'elasticsearch:' | head -20
# 输出:
#   image: elasticsearch:8.11.3
#   mem_limit: "34359738368"
#   networks:
#     ragflow: null
```

### 4.2 force-recreate ES

**关键**: 用 `docker-compose-base.yml` (跟容器 label `com.docker.compose.project.config_files` 一致), 不是 `docker-compose.yml`.

```bash
cd /data/project/ragflow/docker

# 0. 增量 rsync 把过去一晚的写入同步到备份 (不停 ES)
docker exec ragflow-es curl -s -X POST -u elastic:infini_rag_flow \
  http://localhost:9200/_flush; echo
rsync -a --info=progress2 --delete \
  /home/hoo/project/ragflow/data/elasticsearch/ \
  /backup/es-snapshot-2026-05-18/

# 1. force-recreate (~3.5s 容器重建)
docker compose -f docker-compose-base.yml up -d --force-recreate es01
# WARN: orphan containers (ragflow-milvus/etc) 是正常的, 别加 --remove-orphans

# 2. 等 ES 起来 (12GB 数据冷启动)
sleep 90

# 3. cgroup 验证 (核心)
docker inspect ragflow-es --format 'Memory={{.HostConfig.Memory}} State={{.State.Status}} OOM={{.State.OOMKilled}} Restarts={{.RestartCount}}'

# 4. mount 验证 (确认没被 .env DATA_DIR 拐到错误路径)
docker inspect ragflow-es --format '{{range .Mounts}}{{.Source}} -> {{.Destination}}{{println}}{{end}}'

# 5. ES 健康 + 索引完整 + heap (★ source .env 会爆 ': command not found', 直接内联密码)
docker exec ragflow-es curl -s -u elastic:infini_rag_flow \
  http://localhost:9200/_cluster/health?pretty
docker exec ragflow-es curl -s -u elastic:infini_rag_flow \
  "http://localhost:9200/_cat/indices/ragflow_*?v=true&h=index,docs.count,store.size,health"
docker exec ragflow-es curl -s -u elastic:infini_rag_flow \
  "http://localhost:9200/_cat/nodes?v=true&h=name,heap.percent,heap.max,ram.percent"
```

**实际执行结果 (2026-05-19 11:38-11:42)**:

```
# 3. cgroup
Memory=34359738368 State=running OOM=false Restarts=0   ✅

# 4. mount
/home/hoo/project/ragflow/data/elasticsearch -> /usr/share/elasticsearch/data   ✅

# 5a. health
{
  "cluster_name" : "docker-cluster",
  "status" : "green",
  "number_of_nodes" : 1,
  "active_primary_shards" : 4,
  "active_shards" : 4,
  "unassigned_shards" : 0,
  "active_shards_percent_as_number" : 100.0
}

# 5b. indices
ragflow_doc_meta_f48acfd24a8711f1a407a337cd2a4040      90789     11.1mb green
ragflow_f48acfd24a8711f1a407a337cd2a4040              412787     11.1gb green   ← 跟改前对得上

# 5c. nodes
name heap.percent heap.max ram.percent
es01            2     16gb          53   ← heap=16g, 容器 50%
```

**如果数据没出来 / health 红 → 立刻按 §3.3 回滚**.

### 4.3 disk watermark — **决定跳过 (2026-05-19 实测后决定)**

**结论**: 本次部署**不自定义** watermark, 用 ES 默认百分比模式 (low=85%/high=90%/flood_stage=95%)。

**为什么改了又撤回**:

| 模式 | low | high | flood_stage (read-only) |
|---|---|---|---|
| 默认百分比 (85/90/95%) | 5.78 TB 用 | 6.12 TB 用 | 6.46 TB 用 |
| runbook 原方案 GB (50/20/10) | 6.75 TB 用 | 6.78 TB 用 | 6.79 TB 用 |

机器 6.8 TB 盘, 当前 ES 12 GB, 全量 200 万 chunk 预计 ~50 GB。**两种模式触发点都远在天边, 业务实际表现没区别**。GB 绝对值模式只在小盘 (≤ 1 TB) 才有意义, 6.8 TB 盘上属于多余配置.

**用默认值的好处** (跟用户"重启后跟一开始 32GB 部署一致"诉求对齐):
- 0 维护, 重启 / 容器重建后自然就是默认行为
- 跟 ES 标准文档语义一致, 新同事接手不会困惑

**实操记录 (2026-05-19 11:45 - 12:10)**:
- 11:45 先按 runbook 原方案设了 transient (50/20/10 GB) — `acknowledged:true`
- 12:08 讨论后判断: 6.8 T 盘上自定义意义为 0, 决定回默认
- 12:10 清空 transient (PUT null), 验证 settings persistent + transient 都空, 集群 green, 索引 open 数据完整

**清空命令** (如果误设了, 回默认用这个):
```bash
docker exec ragflow-es curl -s -X PUT -u elastic:infini_rag_flow \
  http://localhost:9200/_cluster/settings -H 'Content-Type: application/json' -d '{
    "transient": {
      "cluster.routing.allocation.disk.watermark.low": null,
      "cluster.routing.allocation.disk.watermark.high": null,
      "cluster.routing.allocation.disk.watermark.flood_stage": null
    },
    "persistent": {
      "cluster.routing.allocation.disk.watermark.low": null,
      "cluster.routing.allocation.disk.watermark.high": null,
      "cluster.routing.allocation.disk.watermark.flood_stage": null
    }
  }'
```

**何时需要重新评估**: 如果以后机器换成 ≤ 1 TB 小盘, 或者磁盘用到 > 50%, 再回来用 GB 绝对值模式 (persistent 写入)。

---

**(以下两个 watermark 解释保留, 给后人当背景知识参考)**

ES disk watermark 三档作用:

| 水位 | 默认 | 触发行为 |
|---|---|---|
| low | 85% 已用 | 不再分配新 shard 到这个节点 |
| high | 90% 已用 | 把这个节点的 shard 迁出 (单节点没意义) |
| flood_stage | 95% 已用 | **所有索引强制 read-only** ★ 业务写入会拒绝 |

`transient` vs `persistent`:
- `transient`: 存内存, **ES 进程重启就丢** (包括 `docker restart`, `force-recreate`)
- `persistent`: 写到 cluster state 文件, 跨重启保留

### 4.4 验证业务

```bash
# 跑一次 ragflow UI 检索, 确认还能用
# (前端登录 → 选知识库 → 问个问题)
```

### 4.5 回滚

```bash
# 改回 .env 的 MEM_LIMIT 旧值 + 还原 compose ES 路径, 再 force-recreate 一次
sed -i 's/^MEM_LIMIT=34359738368/MEM_LIMIT=8073741824/' /data/project/ragflow/docker/.env
cp /data/project/ragflow/docker/docker-compose-base.yml.bak-2026-05-18 \
   /data/project/ragflow/docker/docker-compose-base.yml
cd /data/project/ragflow/docker && docker compose -f docker-compose.yml up -d --force-recreate es01
```

---

## 5. Step 3: 平行起新 Milvus ✅ 完成 (2026-05-19 12:50-13:10)

### 5.A 执行实录

**实际耗时**: ~20 分钟 (含 3 次踩坑修复)

**最终状态**:

| 项 | 值 |
|---|---|
| 3 个容器 | 全 running, milvus Restarts=0 |
| node_not_match (启动后 3 分钟) | **0** (对比老 v1 1500+/分钟) |
| 资源占用 | milvus 114MB / etcd 14MB / minio 89MB |
| 数据落盘位置 | `/home/hoo/.../milvus*-v2/` (NVMe nvme1n1p1, 跟 ES 同盘) |
| 跟老 v1 隔离 | project name `ragflow-milvus-v2` + 容器名 `*-v2` + 端口 29531/29092 + 数据目录 `*-v2` |

### 5.B 踩坑实录 (3 次)

**坑 1: 默认路径在 HDD 上 (用户提醒)**

我最初按老 v1 的 `${DATA_DIR}/milvus-v2` 写, 实际 `DATA_DIR=/data/project/...` 在 HDD RAID (md0, 16.4T x3 ST18000NM000J 机械). 用户提醒"得固态盘", 实测 `lsblk -d -o NAME,ROTA`:

| 设备 | ROTA | 类型 | 挂载点 |
|---|---|---|---|
| nvme0n1 (931 GB) | 0 | INTEL SSDPE2KX010T8 | `/` |
| **nvme1n1 (7 TB)** | **0** | **INTEL SSDPF2KX076T9K** | **`/home`** ← ES 已在此 |
| sda/sdb/sdc (16.4T × 3) | 1 | ST18000NM000J | `/data` ← milvus v1 在此 (慢!) |

最终把 v2 三个数据目录都放到 `/home/hoo/project/ragflow/data/milvus*-v2/`, 跟 ES 同盘 NVMe。

**坑 2: docker compose v2.40 严格 schema, `.env` self-ref 解析失败**

234 的 `.env` 里这种写法:
```
MILVUS_ETCD_MEM_LIMIT=${MILVUS_ETCD_MEM_LIMIT:-1g}    ← bash 风格 self-ref
```

docker compose **不做递归展开**, yaml 里 `${MILVUS_ETCD_MEM_LIMIT:-1g}` 拿到 `.env` 提供的字面字符串 `${MILVUS_ETCD_MEM_LIMIT:-1g}` (不空), 然后 schema parse memory 字段时报 `invalid suffix: 'g`.

老 v1 一直用 `up -d` (没用过 `config`), 老版 compose 宽松没炸. v2.40 起 schema 变严.

**修复**: v2 compose 直接硬编码字面值, 不依赖 `.env`:
```bash
sed -i \
  -e 's|\${MILVUS_ETCD_MEM_LIMIT:-1g}|1g|' \
  -e 's|\${MILVUS_ETCD_MEM_RESERVE:-512m}|512m|' \
  -e 's|\${MILVUS_MINIO_MEM_LIMIT:-1g}|2g|' \
  -e 's|\${MILVUS_MINIO_MEM_RESERVE:-256m}|512m|' \
  docker-compose-qh-milvus-v2.yml
```

**别动 `.env`** (老 v1 还在用 self-ref 跑得起来, 改了 v1 受影响).

**坑 3: 第一次启动后 minio keystore 已坏, 必须清 data 重启**

第一次启动时 milvus 报 `invalid header field value for "Authorization"`. 后来发现 `.env` 里 MINIO_USER / MINIO_PASSWORD 实际是字面值, **不是** self-ref. 实际是时序问题: 第一次启动时 minio root user 在初始化中, milvus 撞到中间态, minio keystore 写盘后状态损坏, 后续重试都用坏 keystore.

**修复**: down + `rm -rf` 三个数据目录 (含隐藏文件 `.minio.sys`, etcd `member/`, milvus `rdb_data*/`) + 重新 up:
```bash
docker compose -f docker-compose-qh-milvus-v2.yml down
rm -rf /home/hoo/project/ragflow/data/milvus-v2/* \
       /home/hoo/project/ragflow/data/milvus-v2/.[!.]* \
       /home/hoo/project/ragflow/data/milvus-etcd-v2/* \
       /home/hoo/project/ragflow/data/milvus-etcd-v2/.[!.]* \
       /home/hoo/project/ragflow/data/milvus-minio-v2/* \
       /home/hoo/project/ragflow/data/milvus-minio-v2/.[!.]* 2>/dev/null
docker compose -f docker-compose-qh-milvus-v2.yml up -d
```

顺手把 v2 compose 里 4 处 `${MINIO_*}` 也 sed 成字面值 (虽然 `.env` 是字面, 但硬编码后 v2 完全脱离 `.env` 污染):
```bash
sed -i \
  -e 's|\${MINIO_USER:-rag_flow}|rag_flow|g' \
  -e 's|\${MINIO_PASSWORD:-infini_rag_flow}|infini_rag_flow|g' \
  docker-compose-qh-milvus-v2.yml
```

**经验**: v2 启动失败别想着复用脏 state, 直接 `down + rm -rf + up` 是最快的路.

### 5.C 已知非问题

- **`ragflow-milvus-etcd-v2` 显示 `(unhealthy)`** — distroless 镜像没 sh, `CMD-SHELL` healthcheck 永远失败, 但 `etcdctl endpoint health` 直接验证 `is healthy`. 故障复盘文档 §6.2 坑 #5 已记。
- 老 `ragflow-milvus-etcd` 也是同样状态 (一直 unhealthy 但实际 OK), 不影响业务。

---

## 5. Step 3: 平行起新 Milvus (30 分钟, 原计划文字)

### 5.1 复制并改 compose 文件

```bash
cd /data/project/ragflow/docker
cp docker-compose-qh-milvus.yml docker-compose-qh-milvus-v2.yml
vi docker-compose-qh-milvus-v2.yml
```

**改动清单** (一项都不能漏):

| 原值 | 改成 | 在 yml 中位置 |
|---|---|---|
| `services.milvus-qh` | `services.milvus-qh-v2` | services key |
| `services.milvus-etcd` | `services.milvus-etcd-v2` | services key |
| `services.milvus-minio` | `services.milvus-minio-v2` | services key |
| `container_name: ragflow-milvus` | `container_name: ragflow-milvus-v2` | milvus 段 |
| `container_name: ragflow-milvus-etcd` | `container_name: ragflow-milvus-etcd-v2` | etcd 段 |
| `container_name: ragflow-milvus-minio` | `container_name: ragflow-milvus-minio-v2` | minio 段 |
| `29530:19530` | `29531:19530` | milvus ports |
| `9090:9091` | `29092:9091` | milvus ports |
| `${DATA_DIR}/milvus` | `${DATA_DIR}/milvus-v2` | milvus volumes |
| `${DATA_DIR}/milvus-etcd` | `${DATA_DIR}/milvus-etcd-v2` | etcd volumes |
| `${DATA_DIR}/milvus-minio` | `${DATA_DIR}/milvus-minio-v2` | minio volumes |
| `depends_on: milvus-etcd` | `depends_on: milvus-etcd-v2` | milvus 段 |
| `depends_on: milvus-minio` | `depends_on: milvus-minio-v2` | milvus 段 |
| Milvus 环境变量 `ETCD_ENDPOINTS=ragflow-milvus-etcd:2379` | `ETCD_ENDPOINTS=ragflow-milvus-etcd-v2:2379` | milvus environment |
| Milvus 环境变量 `MINIO_ADDRESS=ragflow-milvus-minio:9000` | `MINIO_ADDRESS=ragflow-milvus-minio-v2:9000` | milvus environment |

**网络保持不变**, 都还用 `docker_ragflow` 网络.

### 5.2 拷贝 user.yaml 配置 (复用今天的 tuning)

```bash
# 老的 user.yaml 沿用 (session.ttl=600 等关键配置)
cp /data/project/ragflow/docker/milvus-user.yaml \
   /data/project/ragflow/docker/milvus-user-v2.yaml

# 重要: 把 enableCompaction 改成 true (新 Milvus 是干净状态, 不会 churn)
vi /data/project/ragflow/docker/milvus-user-v2.yaml
# 改:
#   dataCoord:
#     enableCompaction: true              # 干净状态可以开
#     enableGarbageCollection: true
```

**修改新 compose 把 user.yaml 挂载路径指向 v2 版**:
```yaml
volumes:
  - ./milvus-user-v2.yaml:/milvus/configs/user.yaml
```

### 5.3 启动新 Milvus

```bash
docker compose -f docker-compose-qh-milvus-v2.yml up -d

# 等 60 秒让它启动
sleep 60

# 看启动日志
docker logs --tail 50 ragflow-milvus-v2 2>&1 | grep -iE 'started|error|panic' | tail -10

# 健康检查
docker exec ragflow-milvus-v2 curl -s http://localhost:9091/healthz
# 期望: OK

# 容器状态
docker ps | grep ragflow-milvus-v2
docker inspect ragflow-milvus-v2 --format 'State={{.State.Status}} Restarts={{.RestartCount}}'
# 期望: running, Restarts=0
```

### 5.4 验证新 Milvus 不 churn

```bash
# 等 3 分钟让所有组件都起来
sleep 180

# 看是否有 node_not_match
docker logs --since 2m ragflow-milvus-v2 2>&1 | grep -c 'node not match'
# 期望: 0 (或个位数, 启动时少量 reregister 是正常的)

# segment 状态 (干净状态应该都是 0)
docker exec ragflow-milvus-v2 curl -s http://localhost:9091/metrics 2>&1 | \
  grep '^milvus_datacoord_segment_num' | sort
# 期望: 全是 0 或者没输出 (没数据)
```

### 5.5 回滚 (Step 3 失败)

```bash
# 直接停掉新 Milvus, 不影响老的
docker compose -f docker-compose-qh-milvus-v2.yml down
rm -rf ${DATA_DIR}/milvus-v2 ${DATA_DIR}/milvus-etcd-v2 ${DATA_DIR}/milvus-minio-v2
```

---

## 6. Step 4: ragflow 切到新 Milvus ✅ 完成 (2026-05-19 13:30-13:45)

### 6.A 执行实录

**实际耗时**: ~15 分钟 (含 3 次踩坑修复)

**最终状态**:

| 检查项 | 期望 | 实际 |
|---|---|---|
| `.env` MILVUS_HOST 默认值 | `ragflow-milvus-v2` | ✅ `MILVUS_HOST=${MILVUS_HOST:-ragflow-milvus-v2}` |
| ragflow 容器内 env | `MILVUS_HOST=ragflow-milvus-v2` (无 `\r`) | ✅ 干净 LF |
| **milvus 连接日志** | `Successfully connected to Milvus at ragflow-milvus-v2:29530` | ✅ **每个 worker 都连接成功** |
| 容器内 DNS | 172.22.0.12 (v2 IP) | ✅ |
| 业务感知 | force-recreate 期间 ~12 秒断窗口 | ✅ (docker compose Started 12.8s) |

### 6.B 实际命令 (含踩坑修复)

#### 1) 改 .env MILVUS_HOST 默认值

```bash
cd /data/project/ragflow/docker
cp .env .env.bak.before-milvus-v2-switch

# ★ 第一次 sed 失败 — .env 是 CRLF 行尾 (^M$), `}$` anchor 找不到匹配
# sed -i 's|^MILVUS_HOST=${MILVUS_HOST:-ragflow-milvus}$|...|' .env  ← 失败
# 改用无 anchor + 唯一片段
sed -i 's|:-ragflow-milvus}|:-ragflow-milvus-v2}|' .env

# 验证
grep '^MILVUS_HOST' .env
# 输出: MILVUS_HOST=${MILVUS_HOST:-ragflow-milvus-v2}
```

**MILVUS_PORT 不变**: 容器内端口是 29530 (`milvus-user-v2.yaml` 把默认 19530 改成了 29530, 跟 v1 完全兼容). 宿主机映射 29531 只给外部客户端 (如 Java 检索) 用.

> 原 runbook 错写成 MILVUS_PORT=19530 (默认值), 实际 user.yaml 改过, 容器内监听 29530.

#### 2) ★ 关键: 修 `.env` CRLF (隐藏炸弹)

`.env` 是 Windows CRLF (`^M$`), `docker compose config` 输出 `MILVUS_HOST: "ragflow-milvus\r"` — **每个 env 值末尾都带 `\r`**! 注入到容器后:
- `MINIO_ACCESS_KEY_ID=rag_flow\r` → milvus 构造 HTTP Authorization 头, `\r` 是协议保留字符, 立刻拒绝 (这就是 §5 启动时 `invalid header field value` 的真凶, 不是我之前以为的 keystore 状态损坏)
- `MILVUS_HOST=ragflow-milvus-v2\r` → docker DNS 解析失败, 业务直接挂

```bash
# 看 \r 数量
grep -c $'\r' .env
# 实际输出: 314 (整个 .env 都是 CRLF)

# 修
sed -i 's/\r$//' .env

# 验证
grep -c $'\r' .env       # 期望 0
file .env                # 期望: ASCII text (无 with CRLF line terminators)
grep '^MILVUS_HOST' .env | cat -A  # 末尾只有 $, 没 ^M
```

#### 3) ★ 关键: 清理 shell env 污染

修 `.env` 后, `docker compose config` 居然还输出 `MILVUS_HOST: "ragflow-milvus\r"` — 而且值是 `ragflow-milvus` (老的), 不是 `.env` 新设的 `ragflow-milvus-v2`!

排查发现是**当前 SSH session 的 shell 环境变量被污染**了 (之前某次 `source .env` 的残留, 带 `\r` 的值还在):

```bash
env | grep MILVUS | cat -A
# 输出多行 MILVUS_*=...^M$, 都带 \r

# unset 全部
unset MILVUS_ENABLED MILVUS_HOST MILVUS_PORT MILVUS_COLLECTION_PREFIX MILVUS_MONITOR_PORT \
      MILVUS_MEM_LIMIT MILVUS_MEM_RESERVE MILVUS_ETCD_MEM_LIMIT MILVUS_ETCD_MEM_RESERVE \
      MILVUS_MINIO_MEM_LIMIT MILVUS_MINIO_MEM_RESERVE
unset MINIO_USER MINIO_PASSWORD

# 验证 shell 干净
env | grep -E '^MILVUS_|^MINIO_(USER|PASSWORD)$' || echo "shell env clean"

# 再 dry-run, 应该拿到 .env 默认值且干净 (没 \r)
docker compose -f docker-compose-qh.yml config 2>&1 | grep 'MILVUS_HOST'
# 期望: MILVUS_HOST: ragflow-milvus-v2  (没引号包 \r)
```

> **后续防止再被污染**: 这种 shell 污染只在当前 SSH session 持续, 新 SSH 连接是干净的 (除非 .bashrc 主动 `source .env`). force-recreate 必须在干净 shell 跑.

#### 4) force-recreate ragflow (不是 restart!)

```bash
# ★ docker compose restart 不重新读 .env, 必须 force-recreate
docker compose -f docker-compose-qh.yml up -d --force-recreate ragflow-qh
sleep 60

# 容器内 env 干净 + host 指向 v2
docker exec docker-ragflow-qh env | grep -E '^MILVUS_' | cat -A
# 期望: MILVUS_HOST=ragflow-milvus-v2$  (无 ^M)

# 启动日志看 milvus 连接
docker logs --since 90s docker-ragflow-qh 2>&1 | grep -iE 'milvus|connected|error|fatal' | tail -10
# 期望: Successfully connected to Milvus at ragflow-milvus-v2:29530
```

### 6.C 踩坑总结 (实战修订, 2026-05-19 14:00 业务最终恢复)

| # | 坑 | 触发 | 后果 | 规避 |
|---|---|---|---|---|
| 1 | sed `}$` anchor 对 CRLF 文件失效 | `\r` 在 `}` 和 `$` 之间, anchor 找不到 | sed 静默不替换 | 用无 anchor 的精准片段 (如 `:-ragflow-milvus}`) |
| 2 | `docker compose restart` 不重读 .env | 习惯性用 restart | 改了 .env 但容器内 env 是创建时的, 没生效 | 必须 `down` + `up -d` 重建容器 (项目老流程, 比 `--force-recreate` 更稳) |
| 3 | **过度治理 `.env` CRLF → LF 反而炸了业务** ⚠️ | 我们 sed 修了整个 .env 的 \r, 让一些 env 干净一些还带 \r | 容器内 env 处于 "半干净半脏" 混合状态, 触发 ragflow 内部某个 conditional 走到 "pip install torch" 路径, 长时间挂起 + 502 | **不要全清 \r**, 老 v1 跑 16h 都带 \r 业务没事. 只改 MILVUS_HOST 默认值一行, 不动 CRLF |
| 4 | shell env 污染 | 之前 session 跑过 `source .env` 之类, 带 \r 的值 export 进 shell | docker compose 优先用外部 shell env, 跟 .env 状态混合 | 同 #3, 别折腾 \r. 如果非要清, `unset` 完整变量列表或新开 SSH |

### 6.D 实际成功路径 (照这个做)

```bash
cd /data/project/ragflow/docker

# 1. ★ 回退 .env 到改 MILVUS_HOST 之前的完整状态 (CRLF + self-ref 都保留, 跟老 v1 跑通时一致)
cp .env.bak.before-milvus-v2-switch .env

# 2. 只改 MILVUS_HOST 默认值一行, 不动其他 (用无 anchor sed, 兼容 CRLF)
sed -i 's|:-ragflow-milvus}|:-ragflow-milvus-v2}|' .env
grep '^MILVUS_HOST' .env | cat -A
# 期望: MILVUS_HOST=${MILVUS_HOST:-ragflow-milvus-v2}^M$  (注意 ^M 还在, 这是正常的!)

# 3. 项目老流程: down + up
docker compose -f docker-compose-qh.yml down
docker compose -f docker-compose-qh.yml up -d

# 4. 等 90s, 验证 9380 + ragflow_server.py 进程
sleep 90
docker exec docker-ragflow-qh sh -c 'ps -ef | grep ragflow_server.py | grep -v grep'
# 期望: root 167 144 ... python3 api/ragflow_server.py
```

**关键经验**: 之前我尝试 sed 修 CRLF + unset shell + force-recreate 多次, 触发了 ragflow 镜像里某个奇怪的 "pip install torch" 自愈逻辑 (本地 entrypoint.sh 里没这段, 估计在 ragflow:qh 镜像内部 Python 代码), 长达 10 分钟挂起 + 业务 502. **退回 CRLF 状态 + down+up 老流程后, 一切正常**。

### 6.E 过渡期: milvus collection not loaded 错误是预期

切换后业务能用, 但日志会有:
```
RPC error: [delete], <MilvusException: (code=101, message=collection not loaded)>
```

原因: v2 是空的, ragflow 写入 / 删除时找不到老数据所在的 collection (collection 没 load). 业务 API 仍返回 200 给用户, 但 milvus 侧静默失败。

**这就是 §7 milvus_sync 灌存量要解决的事**, 灌完后 collection 自动 load, 错误消失。

### 6.D 回滚 (灾难情况)

```bash
# 1. 改回 .env 默认值
sed -i 's|:-ragflow-milvus-v2}|:-ragflow-milvus}|' /data/project/ragflow/docker/.env

# 2. 必须 force-recreate (restart 没用)
cd /data/project/ragflow/docker
docker compose -f docker-compose-qh.yml up -d --force-recreate ragflow-qh

# ragflow 后端回到老 v1 (~12 秒切回), v2 暂时空跑
```

---

## 6. (原计划文字, 保留参考) Step 4: ragflow 切到新 Milvus

### 6.1 改 .env 把 ragflow 双写指向 v2 ⚠️ 端口写错

原稿写 `MILVUS_PORT=19530`, 实际是 `29530` (`milvus-user-v2.yaml` 改过默认端口, 跟 v1 兼容).

---

## 7. Step 5: 从 ES 灌存量数据到新 Milvus ✅ 完成 (2026-05-19 14:53-15:06)

### 7.A 执行实录

**总耗时**: **811.74 秒 = 13.5 分钟** (远低于预估 1-2 小时, 因为走 ragflow 接口直接从 ES 拿现成 vector 不重新 embedding, 纯 milvus 写入)

**结果**:

```json
{
  "tenant_id": "f48acfd24a8711f1a407a337cd2a4040",
  "total": 412789,
  "success": 412789,
  "skipped": 0,
  "failed": 0,
  "duration": 811.74
}
```

✅ **412,789 全部成功, 0 失败, 0 跳过**

### 7.B 实际触发命令 (走 ragflow 接口, 不用 CLI)

老 runbook 原稿写 `python -m rag.utils.milvus_sync` CLI, **实际用的是 hotmount 的 REST 接口**:

```bash
# ragflow 容器内 curl 异步触发 (docker exec -d 不依赖 SSH session)
docker exec -d docker-ragflow-qh sh -c '
  curl -s -X POST http://localhost:9380/api/v1/milvus/sync \
    -H "Content-Type: application/json" \
    -d "{\"all_tenants\": true, \"batch_size\": 200, \"delay\": 0.1}" \
    > /tmp/milvus_sync_$(date +%Y%m%d_%H%M%S).log 2>&1
'

# 查看后台 curl 在跑
docker exec docker-ragflow-qh sh -c 'ps -ef | grep "curl.*milvus/sync" | grep -v grep'
```

参数:
- `all_tenants: true` — 灌所有 tenant (用户 234 上只有一个 tenant)
- `batch_size: 200` — 每批 200 chunks
- `delay: 0.1` — 每批间隔 0.1s (限速防止打挂 milvus)

### 7.C 监控 (另开 SSH 窗口跑)

```bash
watch -n 30 '
echo "=== $(date) ==="
echo "[v2 stored_rows]"
docker exec ragflow-milvus-v2 curl -s http://localhost:9091/metrics 2>&1 | grep "^milvus_datacoord_stored_rows_num"
echo
echo "[v2 churn last 1m]  (干净状态应该一直是 0)"
docker logs --since 1m ragflow-milvus-v2 2>&1 | grep -c "node not match"
echo
echo "[ragflow CPU/MEM]"
docker stats --no-stream docker-ragflow-qh --format "  cpu={{.CPUPerc}} mem={{.MemUsage}}"
'
```

**实测过程数据**:
- 启动后 6 分钟: 67,800 / 412,789 (16%)
- 启动后 13 分钟: 412,789 / 412,789 (100%)
- 全程 node_not_match = 0, milvus 容器 CPU ~5-10%, MEM 2.5G / 32G
- 每批 200 chunks, 速度约 **510 chunks/秒**

### 7.D 最终验证 (3 个角度对账)

```bash
# 1. v2 总数据量 (Flushed + Growing + Sealed 加起来)
docker exec ragflow-milvus-v2 curl -s http://localhost:9091/metrics 2>&1 | \
  grep '^milvus_datacoord_stored_rows_num' | awk '{sum+=$NF} END {print "v2 total stored_rows =", sum}'

# 2. v2 健康
docker inspect ragflow-milvus-v2 --format 'Restarts={{.RestartCount}} OOM={{.State.OOMKilled}} State={{.State.Status}}'

# 3. ES vs Milvus 对账
ES_TOTAL=$(docker exec ragflow-es curl -s -u elastic:infini_rag_flow \
  "http://localhost:9200/_cat/indices/ragflow_f48acfd24a8711f1a407a337cd2a4040?h=docs.count" 2>&1 | tr -d ' \r')
MILVUS_TOTAL=$(docker exec ragflow-milvus-v2 curl -s http://localhost:9091/metrics 2>&1 | \
  grep '^milvus_datacoord_stored_rows_num' | awk '{sum+=$NF} END {print sum}')
echo "ES chunks  = $ES_TOTAL    Milvus rows = $MILVUS_TOTAL    diff = $((MILVUS_TOTAL - ES_TOTAL))"
```

**实测验证结果**:

| 项 | 期望 | 实际 |
|---|---|---|
| v2 stored_rows | ≈ 412,789 | **412,826** (多 37 是切换后新写入) |
| Restarts / OOM | 0 / false | ✅ |
| node_not_match 5min | 0 | ✅ |
| segment 分布 | L1 Flushed=2, Dropped=24 | ✅ compaction 自动跑完, 26 个小段合 2 个大段 |
| ES vs Milvus diff | < 100 | **3** (✅ 切换后还在双写新增, 误差 < 0.001%) |
| 磁盘占用 (NVMe) | 50-100 GB | milvus 1.7G + etcd 124M + minio 13G = **15 GB** |
| MEM 占用 | < 10% | milvus 7.82%, etcd 1.84%, minio 8.80% |

### 7.E 单文档级 verify (随机抽查 doc 级一致性)

业务侧 hotmount 的 `/api/v1/milvus/verify` 接口可对账单个 doc 在 MySQL / ES / Milvus 三处的一致性:

```bash
# 1. 从 mysql 随机挑 5 个 doc (注意容器名是 `mysql` 不是 `ragflow-mysql`)
docker exec mysql mysql -uroot -pinfini_rag_flow rag_flow -N -e \
  "SELECT id FROM document WHERE tenant_id='f48acfd24a8711f1a407a337cd2a4040' AND status='1' ORDER BY RAND() LIMIT 5"

# 2. 对每个 doc_id verify
for doc_id in <id1> <id2> ...; do
  echo "=== $doc_id ==="
  docker exec docker-ragflow-qh curl -s \
    "http://localhost:9380/api/v1/milvus/verify?doc_id=${doc_id}&tenant_id=f48acfd24a8711f1a407a337cd2a4040" \
    | python3 -c "import sys,json; d=json.load(sys.stdin); diff=d['data']['diff']; print(f\"status={diff['status']} matched={diff['matched']} es={diff['es_total']} milvus={diff['milvus_total']} missing_in_milvus={len(diff.get('missing_in_milvus',[]))}\")"
done
```

期望每个 doc:
- `status=OK`
- `matched=N` (跟 es_total / milvus_total 一致)
- `missing_in_milvus=0`

---

### 7.F (历史保留) 原计划 CLI 方式 — 实际未用

### 7.2 灌的过程中监控 (新开一个 SSH 窗口)

```bash
# 每 30 秒看一次
watch -n 30 '
echo "=== $(date) ==="
echo "[entity_count]"
docker exec ragflow-milvus-v2 curl -s http://localhost:9091/metrics 2>&1 | grep "^milvus_datacoord_stored_rows_num"
echo "[segments]"
docker exec ragflow-milvus-v2 curl -s http://localhost:9091/metrics 2>&1 | grep "^milvus_datacoord_segment_num" | sort
echo "[node_not_match last 1m]"
docker logs --since 1m ragflow-milvus-v2 2>&1 | grep -c "node not match"
'
```

**关键看 node_not_match**: 应该保持 0 或个位数. 如果开始大量涨, 说明新 Milvus 也撑不住 → 立刻停 sync, 联系运维.

### 7.3 灌完后 load collection

```bash
# 容器内 (或宿主机 pymilvus 环境)
python3 -c "
from pymilvus import connections, utility, Collection
connections.connect('default', host='192.168.0.234', port='29531')
for name in utility.list_collections():
    col = Collection(name)
    print(f'{name}: num_entities={col.num_entities}')
    col.load()
    print(f'  loaded: {utility.load_state(name)}')
"
```

### 7.4 验证

```bash
# 新 Milvus 数据条数应等于 ES 该 tenant 的 chunk 数 (减去 skipped 的 KG / 空内容)
docker exec ragflow-milvus-v2 curl -s http://localhost:9091/metrics 2>&1 | \
  grep '^milvus_querynode_entity_size{.*Sealed' 
# 期望: 数字接近 400000

# 走一次 ragflow 检索测试 (UI 上问知识库一个问题)
```

---

## 8. Step 6: Java 检索 (qthink/maxkb4j) 切到新 Milvus ✅ 完成 (2026-05-19 15:30)

### 8.A 执行实录 (实际比预想简单)

**实际场景**: qthink 是 Spring Boot + yml 配置, **比 ragflow 切换简单得多**:
- 容器: `qthink:1.0`, jar 启动 (`java -jar -Dfile.encoding=UTF-8 maxkb4j-start.jar`)
- 配置: `/data/project/QThink/config/application-prod.yml` 是 bind mount 进容器的
- 改 yml + `docker restart` = Spring Boot 进程重启读新 yml, **不用 down + up**

**结果**: 改 yml 2 处 + restart → 26 秒启动完成 → `[milvus-warmup] gRPC channel established in 65ms` ✅

### 8.B 实际命令 (完整流程)

```bash
# 1. 先在 v2 上建 qthink db (qthink yml 配置 db-name: qthink, 是独立 db 不在 default)
docker exec docker-ragflow-qh python3 -c "from pymilvus import connections, db; connections.connect('default', host='ragflow-milvus-v2', port='29530'); ex=db.list_database(); print('before:', ex); _=('qthink' in ex) or db.create_database('qthink'); print('after:', db.list_database())"

# 2. 改 yml 配置: 两处 29530 → 29531
cd /data/project/QThink/config
cp application-prod.yml application-prod.yml.bak-2026-05-19-milvus-v2
grep -n '29530' application-prod.yml         # 应有 2 行: milvus.uri + ragflow.milvus.port
sed -i 's/29530/29531/g' application-prod.yml
diff application-prod.yml.bak-2026-05-19-milvus-v2 application-prod.yml

# 3. docker restart (Spring Boot yml mount 模式, 不需要 down + up)
docker restart qthink
sleep 45

# 4. 验证启动 + milvus 连接
tail -200 /data/project/QThink/logs/QThink-all.log | grep -iE 'milvus|started|connect' | tail -10
```

期望日志:
```
INFO Started MaxKb4jApplication in 26.08 seconds
INFO [milvus-warmup] gRPC channel established in 65ms
```

### 8.C 配置改动详情

qthink yml 里**有两个 milvus 配置块**, 这次都切 v2:

```yaml
# 顶层 milvus: qthink 自己业务用, 独立 db
milvus:
  uri: http://192.168.2.158:29531    # 切换前: 29530
  db-name: qthink                    # ★ 独立 db, 不在 default!
  enable: true

# ragflow.milvus: qthink 直连 ragflow 检索用 (走 default db)
ragflow:
  milvus:
    enabled: true
    host: 192.168.2.158
    port: 29531                      # 切换前: 29530
```

业务影响:
- ✅ ragflow 检索路径 (`ragflow.milvus → default db`) — v2 上有完整 412,826 chunks, 业务正常
- ⚠️ qthink 自己业务 (`db=qthink`) — **v2 上空, qthink 业务数据没迁** (§7 只灌了 default db)

用户决策: 接受 qthink 业务数据丢失, 让业务侧重新生成。如未来需要迁 qthink db:
- 量小: pymilvus 写脚本 dump/restore
- 量大: 用 milvus-backup 工具

### 8.D 关键发现 — Spring Boot 跟 ragflow 切换的本质区别

| 维度 | ragflow (Python + .env) | qthink (Spring Boot + yml) |
|---|---|---|
| 配置注入 | docker compose env_file → 容器 ENV 变量 | yml 文件 bind mount → 容器内文件 |
| `docker restart` 重读? | ❌ ENV 是容器创建时固定的 | ✅ Spring Boot 重新读 yml |
| 改动操作 | 改 .env + `down + up` 重建容器 | 改 yml + `docker restart` 重启 jvm 进程 |
| CRLF / shell 污染 | 严重 (见 §6 踩坑) | 0 影响 (Java String 容忍 \r) |
| 改一个配置耗时 | ~30s 业务断 (重建+启动) | ~26s 业务断 (jvm 重启) |

★ **教训**: 配置改动后是不是必须 `down + up`, 看配置注入方式:
- env 变量注入 → 必须 `down + up` 或 `force-recreate`
- 文件 bind mount → `docker restart` 就够 (进程重启读文件)

### 8.E (历史保留) 原方案 — 实际不用这么复杂

原稿假设 qthink 是 docker compose env 注入 (跟 ragflow 一样), 写了 `down + up` 流程。实际 maxkb4j 是 yml 文件 mount, 直接 restart 即可。

### 8.F 业务侧联调验证

```bash
# v2 收到 qthink 的 search/query 流量
docker exec ragflow-milvus-v2 curl -s http://localhost:9091/metrics 2>&1 | \
  grep -E '^milvus_proxy_req_count.*(Search|Query|HasCollection|DescribeCollection)'

# v2 qthink db 业务侧写入会自动建 collection
docker exec docker-ragflow-qh python3 -c "from pymilvus import connections, db, utility; connections.connect('default', host='ragflow-milvus-v2', port='29530'); db.using_database('qthink'); print('qthink collections:', utility.list_collections())"
```

### 8.G 回滚 (如果切完出问题)

```bash
cd /data/project/QThink/config
cp application-prod.yml.bak-2026-05-19-milvus-v2 application-prod.yml
docker restart qthink
# 回到老 v1, 30 秒生效
```

---

## (历史保留) 原方案 — 假设 qthink 走 env 注入

参考 §6 切 ragflow 时踩过的坑:

| 操作 | 是否重读 .env | 结论 |
|---|---|---|
| `docker restart qthink` | ❌ 不重读 | env 是容器创建时定的, 改了不生效 |
| `docker compose restart` | ❌ 不重读 | 同上 |
| **`docker compose down + up -d`** | ✅ 重建容器 | **走这个** |
| `docker compose up -d --force-recreate` | ✅ 重建容器 | 也行 |

```bash
# 1. 找 qthink 的 compose 文件
docker inspect qthink --format '{{index .Config.Labels "com.docker.compose.project.config_files"}}'
# 假设输出: /xxx/docker-compose-qthink.yml

# 2. down + up (项目惯用流程)
cd <qthink compose 目录>
docker compose -f <qthink-compose.yml> down
docker compose -f <qthink-compose.yml> up -d
```

### 8.3 切完验证

```bash
# 1. ★ 容器内 env 干净 (无 \r 污染)
docker exec qthink env 2>/dev/null | grep -iE 'milvus' | cat -A
# 期望: MILVUS_HOST=ragflow-milvus-v2$  (末尾只 $, 没 ^M)

# 2. qthink 容器跑起来 + 状态健康
docker inspect qthink --format 'State={{.State.Status}} Restarts={{.RestartCount}}'

# 3. v2 Milvus 收到了 search 请求 (等切完 1-2 分钟后看)
docker exec ragflow-milvus-v2 curl -s http://localhost:9091/metrics 2>&1 | \
  grep -E '^milvus_proxy_req_count.*Search|^milvus_querynode_search_count'

# 4. v2 query 延迟
docker exec ragflow-milvus-v2 curl -s http://localhost:9091/metrics 2>&1 | \
  grep -E '^milvus_proxy_req_latency_bucket.*Search' | head -5
```

### 8.4 业务侧联调

切完后用 qthink 的检索接口跑一次老知识库查询:
- ✅ 检索结果不空, 跟切换前一致
- ✅ 响应时间 < 500ms (NVMe + 412k 量级应该跟 v1 差不多)

如果检索结果异常 → §8.5 回滚 → 跟 Java 同事查问题。

### 8.5 回滚 (如果切完出问题)

```bash
# 改回 qthink env: MILVUS_HOST=ragflow-milvus
# 然后 down + up qthink
# 老 v1 还在跑, 数据完整, 回滚瞬间业务恢复
```

### 8.6 踩坑预警 (从 §6 ragflow 切换经验)

| 坑 | 现象 | 规避 |
|---|---|---|
| .env 是 CRLF 行尾 | 容器内 env 带 `\r`, Java 通常容忍但有些 HTTP client 会拒绝 | 用 `cat -A` 验证, 必要时 sed 修 |
| 用 docker compose restart | env 没生效, 切换没真发生 | 必须 `down + up` |
| shell session 污染 | force-recreate 时被外部 env 覆盖 .env | 新 SSH 或 `env -i` 跑命令 |
| 改的端口写 19530 (默认端口) | 连不上 | 写 29530 (user.yaml 实际端口) |

---

## 9. 观察期 (一周)

### 9.1 每天看一次

```bash
# segment 状态
docker exec ragflow-milvus-v2 curl -s http://localhost:9091/metrics 2>&1 | \
  grep '^milvus_datacoord_segment_num' | sort

# node churn 数 (24h 累计)
docker logs --since 24h ragflow-milvus-v2 2>&1 | grep -c 'node not match'
# 期望: < 100 (启动期会有少量)

# 容器健康
docker inspect ragflow-milvus-v2 --format 'Restarts={{.RestartCount}} OOM={{.State.OOMKilled}}'
# 期望: Restarts=0 OOM=false
```

### 9.2 一周后判断

| 指标 | 通过条件 | 不通过怎么办 |
|---|---|---|
| Restarts | = 0 | 排查并解决 |
| node_not_match (24h) | < 200 | 加 tuning 或考虑迁 cluster |
| 检索可用性 | 100% | 同上 |
| L1 segment 数 | < 50 | 等 compaction 自然清理 |
| 业务批量写入吞吐 | 不变或略升 | 排查 |

---

## 10. Step 7: 一周稳定后清理老 Milvus

### 10.1 停老的

```bash
cd /data/project/ragflow/docker
docker compose -f docker-compose-qh-milvus.yml down

# 验证停掉了
docker ps -a | grep ragflow-milvus  # 应该没有 ragflow-milvus / -etcd / -minio (除了 -v2)
```

### 10.2 备份老数据目录 (保险, 留一份)

```bash
mv ${DATA_DIR}/milvus       /backup/milvus-old-2026-05-18/
mv ${DATA_DIR}/milvus-etcd  /backup/milvus-etcd-old-2026-05-18/
mv ${DATA_DIR}/milvus-minio /backup/milvus-minio-old-2026-05-18/
```

### 10.3 (可选, 再过一周) 彻底删除

```bash
# 如果备份盘紧张, 再过一周后彻底删
rm -rf /backup/milvus-old-* /backup/milvus-etcd-old-* /backup/milvus-minio-old-*
```

---

## 11. 全流程回滚 (灾难情况)

如果走到 Step 4 / 5 / 6 发现新 Milvus 也不行 / 数据不对:

```bash
# 1. ragflow 切回老 Milvus
vi /data/project/ragflow/docker/.env
#   MILVUS_HOST=ragflow-milvus
#   MILVUS_PORT=29530
docker compose -f docker-compose.yml restart ragflow

# 2. Java 切回老 Milvus (通知 Java 团队)

# 3. 停新 Milvus
docker compose -f /data/project/ragflow/docker/docker-compose-qh-milvus-v2.yml down

# 4. 删新 Milvus 数据
rm -rf ${DATA_DIR}/milvus-v2 ${DATA_DIR}/milvus-etcd-v2 ${DATA_DIR}/milvus-minio-v2

# 业务恢复 (除了 Java 切换有几分钟中断, 其它无感)
```

灾难极端情况 (ES 也挂了):

```bash
# 用 Step 1 的备份恢复 ES
docker stop ragflow-es
rm -rf /data/elasticsearch
rsync -a /backup/es-snapshot-2026-05-18/ /data/elasticsearch/
docker start ragflow-es
```

---

## 12. 附录: 常用诊断命令 (含 2026-05-19 实战验证版)

### 12.1 ES 体检

```bash
# 集群健康
docker exec ragflow-es curl -s -u elastic:infini_rag_flow http://localhost:9200/_cluster/health?pretty

# 节点信息 (heap, ram, disk)
docker exec ragflow-es curl -s -u elastic:infini_rag_flow \
  "http://localhost:9200/_cat/nodes?v=true&h=name,heap.percent,heap.max,ram.percent,disk.used_percent"

# 索引列表
docker exec ragflow-es curl -s -u elastic:infini_rag_flow \
  "http://localhost:9200/_cat/indices/ragflow_*?v=true&h=index,docs.count,store.size,health"

# cgroup 内存验证 (扩容后用这个验证 32g 真生效)
docker inspect ragflow-es --format 'Memory={{.HostConfig.Memory}}'
# 期望: Memory=34359738368 (32 GiB)

# mount 路径验证 (防 force-recreate 后挂错目录)
docker inspect ragflow-es --format '{{range .Mounts}}{{.Source}} -> {{.Destination}}{{println}}{{end}}'
```

### 12.2 Milvus v2 体检

```bash
# 健康 + 容器状态
docker exec ragflow-milvus-v2 curl -s http://localhost:9091/healthz
docker inspect ragflow-milvus-v2 --format 'State={{.State.Status}} OOM={{.State.OOMKilled}} Restarts={{.RestartCount}}'

# stored_rows 总和 (跟 ES docs.count 对账)
docker exec ragflow-milvus-v2 curl -s http://localhost:9091/metrics 2>&1 | \
  grep '^milvus_datacoord_stored_rows_num' | awk '{sum+=$NF} END {print "total =", sum}'

# segment 分布 (健康: L1 Flushed > 0, Growing 少, Dropped 24h GC)
docker exec ragflow-milvus-v2 curl -s http://localhost:9091/metrics 2>&1 | \
  grep '^milvus_datacoord_segment_num{' | sort

# node churn (干净 v2 永远 = 0, 老 v1 1500+/分钟说明 standalone CPU 抢占)
docker logs --since 5m ragflow-milvus-v2 2>&1 | grep -c 'node not match'

# 资源占用
docker stats --no-stream ragflow-milvus-v2 ragflow-milvus-etcd-v2 ragflow-milvus-minio-v2 \
  --format 'table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}'

# 磁盘占用 (NVMe)
du -sh /home/hoo/project/ragflow/data/milvus-v2/ \
       /home/hoo/project/ragflow/data/milvus-etcd-v2/ \
       /home/hoo/project/ragflow/data/milvus-minio-v2/
```

### 12.3 ★ 一键完整体检 (今天用过的实战版)

```bash
echo "==================== ES 索引规模 ===================="
docker exec ragflow-es curl -s -u elastic:infini_rag_flow \
  "http://localhost:9200/_cat/indices/ragflow_*?v&h=index,docs.count,store.size,pri.store.size,health"

echo
echo "==================== Milvus v2 规模 ===================="
echo "[stored_rows_num 总和]"
docker exec ragflow-milvus-v2 curl -s http://localhost:9091/metrics 2>&1 | \
  grep '^milvus_datacoord_stored_rows_num' | awk '{sum+=$NF} END {print "  total =", sum}'

echo "[v2 segment 分布]"
docker exec ragflow-milvus-v2 curl -s http://localhost:9091/metrics 2>&1 | \
  grep '^milvus_datacoord_segment_num{' | sort

echo
echo "==================== Milvus v2 磁盘占用 (NVMe) ===================="
du -sh /home/hoo/project/ragflow/data/milvus-v2/ \
       /home/hoo/project/ragflow/data/milvus-etcd-v2/ \
       /home/hoo/project/ragflow/data/milvus-minio-v2/ 2>&1

echo
echo "==================== Milvus 容器资源占用 ===================="
docker stats --no-stream \
  ragflow-milvus-v2 ragflow-milvus-etcd-v2 ragflow-milvus-minio-v2 \
  --format 'table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}'

echo
echo "==================== v2 健康复核 ===================="
echo -n "[healthz] "
docker exec ragflow-milvus-v2 curl -s http://localhost:9091/healthz; echo
docker inspect ragflow-milvus-v2 --format 'Restarts={{.RestartCount}} OOM={{.State.OOMKilled}}'
echo -n "[node_not_match last 5m] "
docker logs --since 5m ragflow-milvus-v2 2>&1 | grep -c 'node not match'

echo
echo "==================== ES vs Milvus 对账 ===================="
ES_TOTAL=$(docker exec ragflow-es curl -s -u elastic:infini_rag_flow \
  "http://localhost:9200/_cat/indices/ragflow_f48acfd24a8711f1a407a337cd2a4040?h=docs.count" 2>&1 | tr -d ' \r')
MILVUS_TOTAL=$(docker exec ragflow-milvus-v2 curl -s http://localhost:9091/metrics 2>&1 | \
  grep '^milvus_datacoord_stored_rows_num' | awk '{sum+=$NF} END {print sum}')
echo "  ES   chunks  = $ES_TOTAL"
echo "  Milvus rows  = $MILVUS_TOTAL"
echo "  diff         = $((MILVUS_TOTAL - ES_TOTAL))   (允许 0~几十, 业务持续双写)"
```

### 12.4 业务侧单 doc 一致性验证 (走 ragflow 接口)

```bash
# 随机抽 5 个 doc_id 验证 mysql / ES / milvus 三处数据一致
docker exec mysql mysql -uroot -pinfini_rag_flow rag_flow -N -e \
  "SELECT id FROM document WHERE tenant_id='f48acfd24a8711f1a407a337cd2a4040' AND status='1' ORDER BY RAND() LIMIT 5"

# 对每个 doc 跑 verify
for doc_id in <id1> <id2> ...; do
  echo "=== $doc_id ==="
  docker exec docker-ragflow-qh curl -s \
    "http://localhost:9380/api/v1/milvus/verify?doc_id=${doc_id}&tenant_id=f48acfd24a8711f1a407a337cd2a4040" \
    | python3 -c "import sys,json; d=json.load(sys.stdin); diff=d['data']['diff']; print(f\"status={diff['status']} matched={diff['matched']} es={diff['es_total']} milvus={diff['milvus_total']} missing_in_milvus={len(diff.get('missing_in_milvus',[]))}\")"
done
# 期望每个: status=OK matched=N es=N milvus=N missing_in_milvus=0
```

### 12.5 qthink 体检 (Spring Boot)

```bash
# 容器状态
docker inspect qthink --format 'State={{.State.Status}} Restarts={{.RestartCount}} NetworkMode={{.HostConfig.NetworkMode}}'

# 看启动日志 milvus 连接 (按文件名找当前 active log)
tail -200 /data/project/QThink/logs/QThink-all.log | grep -iE 'milvus|started|connect' | tail -10

# 直接看 milvus 看 qthink db 的 collection (qthink 业务写入会自动建)
docker exec docker-ragflow-qh python3 -c "from pymilvus import connections, db, utility; connections.connect('default', host='ragflow-milvus-v2', port='29530'); db.using_database('qthink'); print('qthink collections:', utility.list_collections())"
```

### 12.6 网络/端口诊断 (排查 ragflow → 外部服务连接问题)

```bash
# 从某容器测试到 host 上某端口 (bash builtin, 不依赖 ip/nc)
docker exec <container> sh -c 'timeout 3 bash -c "</dev/tcp/<host>/<port>" && echo OK || echo FAIL'

# 容器网络模式 (host vs bridge — 决定能不能访问 host 网卡 IP)
docker inspect <container> --format '{{.HostConfig.NetworkMode}}'

# host 监听 (确认服务真的 bind 到 0.0.0.0 还是 127.0.0.1)
ss -tlnp | grep <port>

# host 本机所有 IP (排查"主机 IP" 是哪个网卡)
ip -4 addr show | grep inet

# docker iptables 规则 (DOCKER-USER 链可加白名单)
iptables -L DOCKER-USER -n -v
```

### 12.7 ragflow / .env 配置检查

```bash
# .env CRLF 状态 (业务正常时应保持 CRLF, 不要全清; 见 §6 教训)
grep -c $'\r' /data/project/ragflow/docker/.env

# 容器内拿到的关键 env (验证 .env 改动是否生效)
docker exec docker-ragflow-qh env | grep -E '^MILVUS_|^MYSQL_HOST|^ES_HOST' | cat -A

# 看 ragflow 后端 milvus 连接日志 (启动后会输出)
docker logs --since 5m docker-ragflow-qh 2>&1 | grep -iE 'milvus|connect' | tail -10
```

---

## 13. 关联文档

- [`2026-05-18-milvus-standalone-churn-recovery.md`](2026-05-18-milvus-standalone-churn-recovery.md) - 本次故障详细复盘 + Milvus standalone 10 个具体坑 + 数据量阶梯
- [`2026-04-19-milvus-dual-write.md`](2026-04-19-milvus-dual-write.md) - 双写架构原文 + milvus_sync 工具说明
- [`2026-03-17-custom-build-deploy.md`](2026-03-17-custom-build-deploy.md) - 234 服务器 ragflow 部署细节
- [`2026-05-19-image-ocr-vllm-bridge-isolation.md`](2026-05-19-image-ocr-vllm-bridge-isolation.md) - **遗留 ticket**: ragflow 容器 → 192.168.2.158:7863 vllm 连接超时, 跟 milvus 切换无关

---

## 14. 检查清单 (做完一项打勾)

- [x] §2  前置确认完成 (2026-05-18, 发现路径混乱, 见 §1.5)
- [x] §3  ES 备份完成 (热备份, 12 GB, /backup/es-snapshot-2026-05-18/)
- [x] §4.0 改 docker-compose-base.yml 把 ES 路径硬编码 (2026-05-19 11:33)
- [x] §4.1 改 .env MEM_LIMIT 7.5G → 32G (2026-05-19 11:34)
- [x] §4.2 force-recreate ES, 验证 cgroup + 数据完整 (2026-05-19 11:38, Memory=32GiB, green, 412787 chunks)
- [x] §4.3 disk watermark — 实测后决定跳过, 用 ES 默认 (6.8T 盘上自定义无意义, 2026-05-19 12:10 清空)
- [x] §4.4 验证业务检索 (业务正常)
- [x] §5  新 Milvus 起动, healthz=OK, 不 churn (2026-05-19 13:08, node_not_match=0, 干净起飞)
- [x] §6  ragflow .env 切到新 Milvus (2026-05-19 14:00, 业务恢复, milvus 连接成功)
- [x] §7  milvus_sync 灌完 412,789, ES vs Milvus diff=3 (2026-05-19 15:06, 用时 13.5 分钟)
- [x] §8  qthink (maxkb4j) 切到 v2 (2026-05-19 15:30, Spring Boot restart 即生效)
- [ ] §9  观察一周 (v1 + v2 同时跑, v1 数据保底) ← **2026-05-26 满一周**
- [ ] §10 一周后清理老 v1 milvus + 备份老数据目录

---

### 遗留 ticket (跟 milvus 切换无关, 独立跟踪)

- [ ] **ragflow 容器 → vllm 网络隔离**: 详见 [`2026-05-19-image-ocr-vllm-bridge-isolation.md`](2026-05-19-image-ocr-vllm-bridge-isolation.md)
  - 现象: 上传图片解析 5 秒超时
  - 根因: ragflow 是 docker_ragflow bridge 网络, qthink 是 host 网络. ragflow 容器到 `192.168.2.158:7863` (vllm) 60s connect timeout
  - 影响: 图片 OCR 不可用; 文字 PDF / 检索老数据完全 OK
  - 切换前就存在, 今天测试时暴露
