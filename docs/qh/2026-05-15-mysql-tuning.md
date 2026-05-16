# 生产 zy MySQL 调优 — 批量解析卡顿根治

> 日期: 2026-05-15
> 主机: fineserver (zy.yunds.cn, 503 GB RAM)
> 关联: [`2026-05-14-slow-list-detail-investigation.md`](2026-05-14-slow-list-detail-investigation.md) §10
> 状态: **教程就绪 / 待执行**, 须低峰期重启 ragflow-mysql 容器 (业务短暂 5-15s 中断)

---

## 1. 背景

跑批量解析时整个系统卡: 用户访问 /v1/document/list, /v1/document/filter, /v1/kb/detail 全部慢 1-5s, 偶尔 12s。
此前以为是 chunks-POST background 行锁竞争 (假设 A), 但 DIAG 数据证伪:

```
[qh:doc-list] kb=3e9833be total_tbl=13971 | sql_get_by_kb_id=12.817s
              DIAG bg=0 ping=16ms n_trx=0 top=[]
```
`bg=0 n_trx=0` 说明慢的时候**没有任何活跃事务**, 慢的是 SQL 本身。

### 真正的瓶颈 (两个独立但叠加)

| 瓶颈 | 表现 | 解决方向 |
|---|---|---|
| **MySQL plan 错** | `LEFT JOIN user_canvas` 触发 hash join, 14000 行全物化 + filesort | 代码层: 拆两步查询 (已完成, 见 §10) |
| **MySQL 配置硬伤** | UPDATE document 单行 by id 平均 **242ms**, max 78s | 配置层: buffer_pool + flush_log + ... (本文档) |

zy 上 `performance_schema.events_statements_summary_by_digest` top 慢:

| 累计时间 | hits | avg | max | digest |
|---|---|---|---|---|
| 161242s (45h) | 666K | **242ms** | 78s | `UPDATE document SET update_time/progress_msg/run WHERE id=?` |
| 73332s | 292K | 251ms | 610s | `UPDATE task SET update_time/process_duration WHERE id=?` |
| 65547s | 238K | 275ms | 38s | `UPDATE task SET progress_msg WHERE id=?` |
| 18666s | 78K | 239ms | 15s | `COMMIT` |

— 单行 by primary key 的 UPDATE 平均 242ms, 这是 MySQL 默认 `innodb_flush_log_at_trx_commit=1` 每次 commit 都 fsync + buffer_pool 128MB 太小的典型征兆。

### 6 GPU 并发解析直接命中这个瓶颈

`--workers=6` 后, 6 个 task_executor 同时报进度, 每 5s 一次:
- 改前: 6 个 UPDATE 串行 fsync 等待 → 队列堆积, 整个 MySQL slow
- 改后 (`innodb_flush_log_at_trx_commit=2`): 6 个 UPDATE 立刻入 OS buffer 异步刷盘, 并行无等待

---

## 2. 改造前基线 (fineserver 2026-05-15 11:50 抓取)

### 主机资源
```
total       used        free       shared   buff/cache   available
503 GB     182 GB      74 GB      120 GB    246 GB       197 GB
```
**RAM 极富余 (197 GB available), buffer_pool 可以激进调。**

### 容器资源 (改前)
```
NAME                MEM USAGE         MEM %
docker-ragflow-qh   16.95 GiB         3.37%
ragflow-es          5.76 GiB / 7.5G   76.60%
ragflow-mysql       2.07 GiB          0.41%   ← 几乎没用内存, 凶手就是 buffer_pool 太小
ragflow-minio       9.78 GiB          1.94%
```

### MySQL 当前参数 (改前基线)
```
innodb_buffer_pool_instances    1            ← 改后 16
innodb_buffer_pool_size         134217728    (128 MB)   ← 改后 16 GB
innodb_flush_log_at_trx_commit  1            ← 改后 2
innodb_io_capacity              200          ← 改后 2000
innodb_log_file_size            50331648     (48 MB)    ← 改后 2 GB
sync_binlog                     1            ← 改后 0
```

### 数据量基线
```
documents:        44738
knowledgebases:   6
tasks:            18938
```

### 复制状态
```
SHOW SLAVE HOSTS;  →  Empty set  (没有 replication slave)
```
✓ `sync_binlog=0` 安全。

### 磁盘
```
sda/sdb/sdc       ROTA=1   (HDD)
nvme0n1/nvme1n1   ROTA=0   (SSD)
/data            /dev/md0  ext4  35 TB  6% used  (软 RAID, 容量推断是 3 HDD 组的 RAID5/6)
```
**MySQL 数据卷 `${DATA_DIR}/mysql` 大概率在 HDD RAID 上**。3 盘软 RAID 的随机写 IOPS 1000-2000 量级, 用 `innodb_io_capacity=1000-2000` 比较合理 (如果是单盘 HDD, 应该用 200)。

> 如果你后来发现 `${DATA_DIR}` 实际指向 `/data/...` 在 NVMe 上, 可以把 `io_capacity` 提到 4000+。

---

## 3. 改造方案 (在 zy 上执行)

### 文件位置
```
/data/project/ragflow/docker/docker-compose-base.yml    ← 改这个
/data/project/ragflow/docker/.env                       ← 不动, 密码 infini_rag_flow
```

### Step 1: 备份
```bash
cd /data/project/ragflow/docker
cp docker-compose-base.yml docker-compose-base.yml.bak.$(date +%Y%m%d_%H%M%S)
ls -la docker-compose-base.yml*
```

### Step 2: 改 mysql service 的 command 段

找到这段:
```yaml
  mysql:
    container_name: ragflow-mysql
    image: mysql:8.0.39
    env_file: .env
    environment:
      - MYSQL_ROOT_PASSWORD=${MYSQL_PASSWORD}
    command:
      --max_connections=1000
      --character-set-server=utf8mb4
      --collation-server=utf8mb4_unicode_ci
      --default-authentication-plugin=mysql_native_password
      --tls_version="TLSv1.2,TLSv1.3"
      --init-file /data/application/init.sql
      --binlog_expire_logs_seconds=604800
```

**在 `--binlog_expire_logs_seconds=604800` 那行后面追加 7 行** (YAML 缩进同样 6 空格):
```yaml
      --innodb_buffer_pool_size=16G
      --innodb_buffer_pool_instances=16
      --innodb_flush_log_at_trx_commit=2
      --sync_binlog=0
      --innodb_log_file_size=2G
      --innodb_io_capacity=2000
      --innodb_io_capacity_max=4000
```

### 各参数说明 + 取值依据

| 参数 | 改前 | 改后 | 为什么这个值 |
|---|---|---|---|
| `innodb_buffer_pool_size` | 128 MB | **16 GB** | 503 GB 机器 3% 占用; ragflow 当前数据全套估 2-5 GB, 留足 5 年增长; 改后 buffer_pool hit rate 接近 100%, evict 频率大降 |
| `innodb_buffer_pool_instances` | 1 | **16** | 16 GB ÷ 16 = 1 GB/instance (MySQL 8 推荐每片 ≥ 1 GB), 多 instance 减少 buffer_pool mutex 争用 |
| `innodb_flush_log_at_trx_commit` | 1 | **2** | **最大杠杆**。1=每次 commit fsync (写最慢), 2=每次 commit 写 OS buffer, OS 每秒 fsync。ragflow 进程崩没事 (重跑), 只有整机断电才丢 1s。预期 UPDATE 242ms → 30ms |
| `sync_binlog` | 1 | **0** | 无 replication slave (已验证 SHOW SLAVE HOSTS 空), 关闭 binlog fsync 提升写性能 |
| `innodb_log_file_size` | 48 MB | **2 GB** | 默认太小, 写密集 workload 频繁切换 log file 卡顿; 调大减少切换。MySQL 8.0+ 启动会自动 resize, 不需要手动 drop |
| `innodb_io_capacity` | 200 | **2000** | 默认是单 HDD 假设; 3 盘 RAID 实际可承受 1000-2000 写 IOPS |
| `innodb_io_capacity_max` | (派生) | **4000** | 突发写 IO 上限, 通常设 io_capacity 的 2x |

### Step 3: 重启 mysql 容器

> **预计中断 30s-2 分钟** (其中 redo log 重建几秒到 1 分钟)

```bash
docker compose -f docker-compose-base.yml up -d ragflow-mysql

# 跟启动日志 (会看到 redo log resize, 正常)
docker logs -f --tail 50 ragflow-mysql
# 等到 "ready for connections" 按 Ctrl-C
```

期望日志关键行 (8.0.39):
```
InnoDB: Initializing buffer pool, total size = 16.000000G, instances = 16, chunk size = 128M
InnoDB: Resizing redo log from 2*48M to 2*1024M
InnoDB: ... ready for connections.
```

健康检查:
```bash
docker ps | grep ragflow-mysql   # 应该 (healthy)
```

### Step 4: 验证新配置生效

```bash
docker exec ragflow-mysql mysql -uroot -p'infini_rag_flow' -e "
SHOW VARIABLES WHERE Variable_name IN (
  'innodb_buffer_pool_size',
  'innodb_buffer_pool_instances',
  'innodb_flush_log_at_trx_commit',
  'sync_binlog',
  'innodb_log_file_size',
  'innodb_io_capacity'
);" 2>/dev/null
```

期望:
```
innodb_buffer_pool_instances    16
innodb_buffer_pool_size         17179869184    ← 16 GB
innodb_flush_log_at_trx_commit  2
innodb_io_capacity              2000
innodb_log_file_size            2147483648     ← 2 GB
sync_binlog                     0
```

### Step 5: 数据完好性

```bash
docker exec ragflow-mysql mysql -uroot -p'infini_rag_flow' -D rag_flow -e "
SELECT COUNT(*) AS docs FROM document;
SELECT COUNT(*) AS kbs FROM knowledgebase;
SELECT COUNT(*) AS tasks FROM task;" 2>/dev/null
```

应该跟改前一致:
```
docs = 44738
kbs = 6
tasks = 18938
```
(实际跑可能略增, 因为业务一直在写, 但量级不变)

---

## 4. 效果观察 (改后 30-60 分钟)

### 重置 performance_schema 计数器

```bash
docker exec ragflow-mysql mysql -uroot -p'infini_rag_flow' -e "
TRUNCATE TABLE performance_schema.events_statements_summary_by_digest;" 2>/dev/null
```

### 让业务跑一会 (用户点列表 / 触发解析 / 浏览器刷新), 然后看 top 慢 query

```bash
docker exec ragflow-mysql mysql -uroot -p'infini_rag_flow' --table -e "
SELECT
  ROUND(SUM_TIMER_WAIT/1e12, 2)  AS total_s,
  COUNT_STAR                      AS hits,
  ROUND(AVG_TIMER_WAIT/1e9, 2)    AS avg_ms,
  ROUND(MAX_TIMER_WAIT/1e9, 2)    AS max_ms,
  SUBSTRING(REPLACE(DIGEST_TEXT,'\n',' '), 1, 80) AS digest
  FROM performance_schema.events_statements_summary_by_digest
 WHERE SCHEMA_NAME='rag_flow'
   AND DIGEST_TEXT NOT LIKE 'SHOW%'
 ORDER BY SUM_TIMER_WAIT DESC LIMIT 10;
" 2>/dev/null
```

期望 (vs 改前):

| query | 改前 avg | 改后 avg (预期) |
|---|---|---|
| `UPDATE document update_time/progress` | 242 ms | **< 30 ms** |
| `UPDATE task update_time/process_duration` | 251 ms | **< 30 ms** |
| `UPDATE task progress_msg` | 275 ms | **< 30 ms** |
| `COMMIT` | 239 ms | **< 10 ms** |
| `SELECT thumbnail FROM document JOIN ...` | 932 ms (已经被代码层修了) | < 50 ms |

### 容器内存观察

```bash
docker stats --no-stream ragflow-mysql
```
内存会从 2 GB 慢慢爬到接近 16 GB (lazy fill buffer pool)。**这是正常的, 不要担心**。

### list / filter 业务侧影响

回 234 debug-remote 容器抓 `[qh:doc-list]` / `[qh:doc-filter]` 日志:
```bash
ssh root@192.168.0.234 'docker logs --tail 200 docker-ragflow-qh-debug-remote 2>&1 | grep -E "\[qh:doc-(list|filter)\]" | tail -20'
```

期望:
- `sql_get_by_kb_id` 持续 < 500 ms (改前 1-1.6 s, 时不时 spike 到 4-12 s)
- `sql_filter` 持续 < 800 ms (改前 1-6 s)
- DIAG 行的 `top=[...]` 大概率为空 (UPDATE 快了, 抓不到长 trx)

---

## 5. 一键回滚

任何阶段出问题 (启动不来 / 业务报错 / 性能反而变差):

```bash
cd /data/project/ragflow/docker
# 看你之前备份的文件名
ls docker-compose-base.yml.bak*

# 替换回去
cp docker-compose-base.yml.bak.YYYYMMDD_HHMMSS docker-compose-base.yml

# 重启 mysql
docker compose -f docker-compose-base.yml up -d ragflow-mysql

# 30 秒内恢复原配置, 数据完全保留 (bind mount 不动)
```

恢复后再次验证:
```bash
docker exec ragflow-mysql mysql -uroot -p'infini_rag_flow' -e "
SELECT @@innodb_flush_log_at_trx_commit, @@innodb_buffer_pool_size;" 2>/dev/null
# 应该回到 1, 134217728
```

---

## 6. 注意事项

1. **业务短暂中断**: restart 期间 mysql 不可访问 30s-2 min (含 redo log resize). 用户可能看到 1-2 个 502 / 连接错。建议低峰期改。

2. **redo log 重建是正常的**: MySQL 启动看到 `innodb_log_file_size` 变了, 自动 drop 旧的 `ib_logfile0/1` 重建。期间不要 kill 容器。

3. **buffer_pool warm-up 慢**: 新启动 MySQL 缓存是冷的, 头 5-15 分钟可能反而比旧配置略慢。等吃热数据再判断效果。

4. **memory 不会瞬间到 16 GB**: 按需分配, 业务跑一会才慢慢爬。`docker stats` 看到的可能停在 4-8 GB 也是 OK (业务工作集不到 16 GB)。

5. **生产负载下用 `--max_connections=1000`** 已经够, 暂不调。

6. **HDD 还是 SSD 影响 `io_capacity`**: 上面填 2000 假设 RAID 是 HDD 3 盘组。如果是 NVMe 直挂, 可以提到 8000-10000。**这是性能 ceiling**, 设小了会限制写吞吐。

---

## 7. 跟代码层优化的关系 (已完成的工作)

| 优化 | 文件 | 状态 | 收益 |
|---|---|---|---|
| `get_by_kb_id` 拆两步查询 | `api/db/services/document_service.py` L161 | ✓ 已 scp + 部署到 234 debug-remote | doc-list 4-12s → 0.6-1.6s |
| `get_filter_by_kb_id` 删 JOIN + 单查询 + 不拉 ext_json | `api/db/services/document_service.py` L287 | ✓ 已 scp + 部署到 234 debug-remote | filter 中位略改善, spike 因并发 UPDATE 还在 |
| [qh:doc-list] / [qh:doc-filter] 慢路径 DIAG 诊断 (ping/n_trx/trx_top/bg_inflight) | `api/apps/document_app.py` | ✓ 已 scp | 排查工具 |
| `_BACKGROUND_TASKS` 计数器导出 | `api/apps/sdk/doc.py` L990 | ✓ 已存在 | DIAG 用 |
| **MySQL 配置调优** | docker-compose-base.yml | **待执行** | UPDATE 242ms → 30ms, 全局性能提升 |

**未来可选优化** (按需做, 不紧急):

- 方案 2 代码合批 UPDATE document: task_executor `update_progress` 累积到 Redis, 每 5s 批量 flush。6 worker 写量 ↓ 60x。涉及上游 `rag/svr/task_executor.py`, 改动较大。
- get_filter SQL 聚合: 不拉 14K 行, 改 `GROUP BY suffix/run/has_user_tags` + `JSON_TABLE` 展开 tags。预期 < 200 ms。但需要 MySQL 8 + 重写计数逻辑。

---

## 8. 给下次会话快速接续

读这个文档 + [`2026-05-14-slow-list-detail-investigation.md`](2026-05-14-slow-list-detail-investigation.md) §10 + memory `reference_ssh_234_scp.md`, 就能拼出全貌:

1. 卡顿 = 代码层 plan 错 (已修) + MySQL 配置硬伤 (本文档待修)
2. 改 docker-compose-base.yml mysql command 7 行, 5 分钟见效, 数据 0 影响, 一键回滚
3. 改完用 performance_schema 看 UPDATE document 平均延迟从 242ms 跌到 < 30ms 就算成功
