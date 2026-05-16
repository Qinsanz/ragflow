# ragflow 中间件数据迁 SSD — 接续记录

> 日期: 2026-05-15
> 主机: fineserver (zy.yunds.cn)
> 状态: **同事执行中**, 等迁完启动测试再继续
> 关联:
>   - [`2026-05-15-mysql-tuning.md`](2026-05-15-mysql-tuning.md) (MySQL 配置调优, 跟本任务互斥/可选)
>   - [`2026-05-14-slow-list-detail-investigation.md`](2026-05-14-slow-list-detail-investigation.md) §10 (背景)

---

## 1. 为什么要做这个迁移

### 病因总结

跑批量解析时整个 zy 系统卡, list/filter/kb-detail 1-12s。两层根因:

1. **代码层 plan 错** (今天已修)
   - `DocumentService.get_by_kb_id`: LEFT JOIN user_canvas 触发 hash join → 14000 行物化 + filesort
   - `DocumentService.get_filter_by_kb_id`: 双 SQL + 拉 ext_json LONGTEXT + 不必要 JOIN
2. **磁盘层 HDD 慢** (本任务在做)
   - MySQL/ES/Milvus 都在 `/data/project/ragflow/data/` 下, 这个路径在 `/dev/md0` HDD RAID 上
   - 单次 fsync 10-15ms, UPDATE document by id 平均 **242ms** (理论应 < 10ms)
   - 234 上对比 (NVMe MySQL): list 接口 ms 级返回; zy 上 (HDD MySQL): 1-12s 返回

### 关键证据 (改造前基线)

fineserver 磁盘布局:
```
/dev/nvme0n1p3  907G    /            OS 根 (NVMe SSD)
/dev/nvme1n1p1  7.0T    /home        NVMe SSD, 余 5.1T  ← 迁移目标
/dev/md0         33T    /data        RAID (3 HDD), 余 30T   ← 现状
```

容器实际挂载:
```
ragflow-mysql:       /data/project/ragflow/data/mysql      → /var/lib/mysql
ragflow-es:          /data/project/ragflow/data/es01       → /usr/share/elasticsearch/data
ragflow-milvus:      /data/project/ragflow/data/milvus     → ...
ragflow-milvus-etcd: /data/project/ragflow/data/milvus_etcd → ...
ragflow-milvus-minio:/data/project/ragflow/data/milvus_minio → ...
ragflow-minio:       /data/project/ragflow/data/minio      → /data      (← 这个不迁)
ragflow-redis:       /data/project/ragflow/data/redis      → /data
```

MySQL 当前参数 (改造前):
```
innodb_buffer_pool_instances    1
innodb_buffer_pool_size         134217728    (128 MB, 默认)
innodb_flush_log_at_trx_commit  1            (默认, 每次 commit fsync)
innodb_io_capacity              200
innodb_log_file_size            50331648     (48 MB, 默认)
sync_binlog                     1
```

数据量基线:
```
documents:        44738
knowledgebases:   6
tasks:            18938
SHOW SLAVE HOSTS  → 空 (无 replication)
```

`performance_schema` top 慢 query (改造前 baseline):

| query | 累计时间 | hits | avg | max |
|---|---|---|---|---|
| `UPDATE document update_time/progress` | 161 242 s | 666K | **242 ms** | 78 s |
| `UPDATE task update_time/process_duration` | 73 333 s | 292K | 251 ms | 610 s |
| `COMMIT` | 18 666 s | 78K | 239 ms | 15 s |

---

## 2. 迁移方案 (同事正在做)

### 分级策略

| 服务 | IO 特性 | 目标位置 | 理由 |
|---|---|---|---|
| MySQL | 高频写 fsync | NVMe `/home/epro/...` | UPDATE 242ms 主因 |
| ES | 随机读写 | NVMe `/home/epro/...` | chunks 检索 |
| Milvus | 向量索引随机读 | NVMe `/home/epro/...` | 检索 |
| milvus-etcd | 小但频繁 fsync | NVMe `/home/epro/...` | 元数据 |
| milvus-minio | 向量段读 | NVMe `/home/epro/...` | Milvus 依赖 |
| Redis | AOF 后台同步 | NVMe `/home/epro/...` | 顺手, 提升不显著 |
| **MinIO** | **大文件顺序读写** | **HDD `/data/...` (保持原状)** | **HDD 顺序写够用, 不占 SSD 空间** |

### .env 改造方案

```bash
# 改造前
DATA_DIR=/data/project/ragflow/data

# 改造后 (新加 1 行)
DATA_DIR=/home/epro/project/ragflow/data       # 主目录 → NVMe
MINIO_DATA_DIR=/data/project/ragflow/data       # MinIO 单独留 HDD (新增变量)
```

### docker-compose-base.yml 改造 (只动 minio 一处)

```yaml
  minio:
    ...
    volumes:
      # 改前: - ${DATA_DIR}/minio:/data
      - ${MINIO_DATA_DIR:-${DATA_DIR}}/minio:/data    # fallback 语法: 没定义 MINIO_DATA_DIR 就用 DATA_DIR
```

其它服务 (mysql / es / milvus / etcd / milvus-minio / redis) compose 一行不改, 自动继承新的 DATA_DIR。

### 同事执行的顺序

```
1. 备份 .env 和 docker-compose-base.yml
2. docker compose down (停所有容器)
3. mkdir -p /home/epro/project/ragflow/data
4. rsync -a --info=progress2 /data/project/ragflow/data/{mysql,es01,milvus,milvus_etcd,milvus_minio,redis}/ /home/epro/project/ragflow/data/
   (注意: 不 rsync minio 目录, 留在原地)
5. 校验 du -sh 两边一致
6. 改 .env (DATA_DIR + 新增 MINIO_DATA_DIR)
7. 改 docker-compose-base.yml 的 minio volumes 行
8. docker compose config 验证 minio 仍指向 /data, 其它指向 /home/epro
9. docker compose up -d
10. 业务验证
```

### 回滚

任何阶段出问题:
```bash
docker compose down
cp .env.bak .env
cp docker-compose-base.yml.bak docker-compose-base.yml
docker compose up -d
# 旧数据从未被动过 (rsync 只复制不删源), 30s 内回到迁前状态
```

---

## 3. 迁完之后要测试的事

### 必跑 (验证迁移成功)

```bash
cd /data/project/ragflow/docker

# 1. 确认容器挂载路径都对
docker compose config | grep -A 3 -E 'container_name:|/data|/home/epro'
# 期望:
#   mysql/es/milvus/milvus-etcd/milvus-minio/redis volumes → /home/epro/...
#   minio volumes → /data/project/ragflow/data/minio

# 2. 容器全 healthy
docker ps --format '{{.Names}}\t{{.Status}}' | grep ragflow

# 3. MySQL 数据完好
docker exec ragflow-mysql mysql -uroot -p'infini_rag_flow' -D rag_flow -e "
SELECT COUNT(*) AS docs FROM document;
SELECT COUNT(*) AS kbs FROM knowledgebase;
SELECT COUNT(*) AS tasks FROM task;" 2>/dev/null
# 期望 docs ≥ 44738, kbs = 6, tasks ≥ 18938 (业务有继续在写)

# 4. fsync benchmark 对比
echo "--- 迁后 mysql 数据盘 (应该是 NVMe) ---"
sync && dd if=/dev/zero of=/home/epro/project/ragflow/data/_iotest.bin bs=512 count=1000 oflag=dsync 2>&1 | tail -2
rm -f /home/epro/project/ragflow/data/_iotest.bin
# 期望 < 1 秒 (1000 次 fsync)

# 5. MinIO 还在 HDD
docker inspect ragflow-minio --format '{{range .Mounts}}{{.Source}} → {{.Destination}}{{println}}{{end}}'
# 期望 /data/project/ragflow/data/minio → /data
```

### 性能验证 (跑批量解析对比)

#### A. UPDATE document 延迟 (最直接的衡量)

```bash
# 重置性能计数器
docker exec ragflow-mysql mysql -uroot -p'infini_rag_flow' -e "
TRUNCATE TABLE performance_schema.events_statements_summary_by_digest;" 2>/dev/null

# 让业务跑 30 分钟 (触发批量解析 + 用户浏览列表)

# 查 UPDATE document 平均
docker exec ragflow-mysql mysql -uroot -p'infini_rag_flow' --table -e "
SELECT
  ROUND(AVG_TIMER_WAIT/1e9, 2)    AS avg_ms,
  COUNT_STAR                      AS hits,
  SUBSTRING(DIGEST_TEXT, 1, 80)   AS digest
  FROM performance_schema.events_statements_summary_by_digest
 WHERE SCHEMA_NAME='rag_flow'
   AND DIGEST_TEXT LIKE 'UPDATE \`document\`%'
 ORDER BY AVG_TIMER_WAIT DESC LIMIT 5;
" 2>/dev/null
```

| 指标 | 迁前 | 迁后期望 |
|---|---|---|
| `UPDATE document avg` | 242 ms | **< 10 ms** (NVMe fsync 极快, 配置不变也快) |
| `UPDATE task avg` | 251 ms | < 10 ms |
| `COMMIT avg` | 239 ms | < 5 ms |

#### B. 业务侧 (从 234 debug-remote 跑 batch_start_parsing-remote.sh)

```bash
# 234 上
cd /backup
export RAGFLOW_API_KEY=ragflow-zPoykE4fKHlkko84chiNb_jZl6L00VmioobS9QGlSWM
LOGDIR=/backup/batch_parse_$(date +%Y%m%d_%H%M%S)
mkdir -p "$LOGDIR"

KB=3e9833be4ad111f1b64309feed90b974   # 规范 KB, 14092 docs
nohup bash /backup/batch_start_parsing-remote.sh \
  --kb-id "$KB" --apply -y --base http://127.0.0.1:49380 \
  --batch 10 --status 2 --limit 50 \
  > "$LOGDIR/$KB.log" 2>&1 &
echo "LOGDIR=$LOGDIR"

# 同时浏览器刷规范 KB 列表 / filter
# 同时抓 debug-remote 日志:
docker logs --tail 200 docker-ragflow-qh-debug-remote 2>&1 | grep -E '\[qh:doc-(list|filter)\]|\[qh:chunks-POST'
```

| 接口 | 改前 (HDD MySQL) | 改后期望 (NVMe MySQL) |
|---|---|---|
| `[qh:doc-list] sql_get_by_kb_id` | 0.6-1.6 s (代码已修后) | **< 200 ms** |
| `[qh:doc-filter] sql_filter` | 1.1-6.3 s | **< 500 ms** |
| `[qh:access] SLOW` 行数 | 每分钟几十条 | < 5 条 |
| `chunks-POST background DONE` total | 5-12 s | **< 3 s** |
| `[qh:queue_tasks] bulk_insert` | 0.1-0.6 s | < 50 ms |

#### C. zy 39080 主服务列表也应该恢复 ms 级

```bash
# 浏览器直接登 zy.yunds.cn:39080 看规范 KB
# 期望: 跟 234 39080 主服务一样, 列表毫秒级响应
```

---

## 4. 迁完之后 MySQL 配置调优还要不要做?

**取决于业务感受**:

| 情况 | 建议 |
|---|---|
| 迁完后 UPDATE document < 20ms, 业务流畅 | **不用做配置调优**, 当前 MySQL 默认值 + NVMe 已经够 |
| 迁完后 UPDATE document 还 30-100ms | 只做 `innodb_buffer_pool_size=16G + instances=16` (零风险) |
| 业务还卡 + 跑大批量解析 | 完整做 [`2026-05-15-mysql-tuning.md`](2026-05-15-mysql-tuning.md) §3 (7 个参数) |

**核心逻辑**: HDD 上 fsync 慢是配置调优最大的杠杆 (改 `flush_log_at_trx_commit=2` 绕开 fsync)。
迁到 NVMe 之后 fsync 本来就快 < 1ms, 这条优化的收益边际递减。

---

## 5. 代码层改动已做完的清单 (跟本任务正交)

| 改动 | 文件 (D:\ragflow) | 同步到 234 /backup/ | 已部署到 debug-remote |
|---|---|---|---|
| `get_by_kb_id` 拆两步查询 | `api/db/services/document_service.py` L161 | ✓ | ✓ |
| `get_filter_by_kb_id` 单 SQL + 删 JOIN + 不拉 ext_json LONGTEXT | `api/db/services/document_service.py` L287 | ✓ | ✓ |
| `[qh:doc-list/filter]` 慢路径 DIAG 诊断 (ping/n_trx/trx_top/bg_inflight) | `api/apps/document_app.py` | ✓ | ✓ |
| `delete_by_doc_ids` 修复 (昨天 §10.3 #6) | `common/doc_store/milvus_conn.py` | ✓ | ✓ |
| 全 8 个 .py + document_service.py 挂载 | `docker-compose-qh-debug-remote.yml` | ✓ | ✓ |

zy 上同名文件**没改**, 因为代码改动还没合入主分支 + 迁移做完了再统一处理。
迁移完成 + zy 重启业务后, 看 39080 主服务列表是否仍按未优化的代码运行慢, 如有就把这些 .py 也部署到 zy。

---

## 6. 下次会话快速接续

打开本文档 + [`2026-05-14-slow-list-detail-investigation.md`](2026-05-14-slow-list-detail-investigation.md) §10 +
[`2026-05-15-mysql-tuning.md`](2026-05-15-mysql-tuning.md), 拼出全貌:

1. **同事已开始迁移**: 把 mysql/es/milvus/milvus-etcd/milvus-minio/redis 从 HDD `/data/` 搬到 NVMe `/home/epro/project/ragflow/data/`; MinIO 保留 HDD
2. **改了 .env**: 新增 `MINIO_DATA_DIR` 变量分流, compose 用 fallback 语法
3. **代码改动已部署到 234 debug-remote**: 等迁完后看 zy 39080 主服务是否需要同步推送
4. **首要测试**: 跑 batch_start_parsing-remote.sh + 浏览器刷列表, 看 UPDATE document avg 是否从 242ms 掉到 < 10ms
5. **次要选择**: 看效果决定要不要继续做 MySQL 配置调优

### 一行 status 速查

```bash
# 是否已经迁完: 看 mysql 实际挂在 NVMe 还是 HDD
ssh root@zy.yunds.cn 'docker inspect ragflow-mysql --format "{{range .Mounts}}{{.Source}}{{println}}{{end}}"'
# 期望迁完后看到: /home/epro/project/ragflow/data/mysql
```
