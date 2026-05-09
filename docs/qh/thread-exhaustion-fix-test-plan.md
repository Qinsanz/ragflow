# task_executor 线程枯竭修复 — 测试方案

> 关联问题：解析失败日志 `RuntimeError: can't start new thread`（截图见排查工单 2026-05-09）
> 关联改动：`deepdoc/parser/figure_parser.py`、`docker/.env`、`docker/docker-compose-qh.yml`
> 关联诊断：234 容器实测 cgroup `pids.max=2048`、空闲态 `pids.current=1169`、`task_executor` 进程 571 线程

---

## 1. 背景与根因

### 1.1 实测红线

234 上 `docker-ragflow-qh` 容器实测：

| 指标 | 值 | 说明 |
|---|---|---|
| `cgroup pids.max` | **2048** | podman 默认 hard-coded 上限 |
| `pids.current` 空闲 | **1169** | 已用 57%，还没开始解析 |
| `task_executor` 单进程线程 | **571** | 全部 state=S（睡眠等任务），是池里 idle |
| `ragflow_server` 单进程线程 | 212 | |
| `admin_server` / `sync_data_source` | 各 116 | |

**结论**：cgroup `pids.max=2048` 是唯一红线，其它 ulimit/kernel 限额都远高于此。

### 1.2 根因 3 处

1. **`deepdoc/parser/figure_parser.py:180` 反模式**：每次 vision 调用都 `with ThreadPoolExecutor(max_workers=10) as executor:`，新建/销毁一次性池。同一文件第 190 行已经定义了模块级 `shared_executor` 但被该函数忽略。并发解析时 N 个文档同时进 vision 阶段 → N×10 个新线程同时创建。
2. **`THREAD_POOL_MAX_WORKERS=128` 默认偏大**：共享 `thread_pool_exec()` 一旦被打满，idle worker 不会缩。task_executor 单进程 571 线程主要来自这里 + 各类客户端连接池累积。
3. **`MAX_CONCURRENT_TASKS=5` 让 5 个文档同时入流水线**，每个文档都会 spawn 自己的 LLMBundle / httpx 连接池线程，叠加成本进一步推高线程数。

### 1.3 修复策略

| 层 | 改动 | 文件 | 效果 |
|---|---|---|---|
| 代码 | 复用模块级 `shared_executor` | `deepdoc/parser/figure_parser.py` | 消除每次 vision 调用新建 10 worker 池的尖峰 |
| 配置 | `THREAD_POOL_MAX_WORKERS` 128 → 32 | `docker/.env` | 压低 idle 累积底数 |
| 配置 | 新增 `MAX_CONCURRENT_TASKS=2` | `docker/.env` | 降低多文档并发的客户端连接池叠加 |
| 兜底 | `pids_limit: 16384`、`ulimits.nproc: 65535` | `docker/docker-compose-qh.yml` | cgroup 安全网，防 sidecar 抢占 |

---

## 2. 测试方案

目标：**证明修改有效** + **不引入回归**。完整跑约 30 分钟。

### 步骤 0 — 部署改动到 234（5 分钟）

```bash
# 在 234 上拉取最新代码（如果是 git 工作树）
cd /path/to/ragflow && git pull

# 或 scp 三个文件
scp docker/.env docker/docker-compose-qh.yml deepdoc/parser/figure_parser.py 234:/path/

# 重建容器（.env 与 compose 改动必须 down/up）
podman compose -f docker/docker-compose-qh.yml down
podman compose -f docker/docker-compose-qh.yml up -d
```

> ⚠️ podman-compose 部分版本不识别 `pids_limit`，重启后必须验 step 1 才能确认生效。

### 步骤 1 — Sanity check：限额是否生效（30 秒）

```bash
docker exec docker-ragflow-qh bash -lc '
  echo "=== cgroup pids.max（期望 16384，原 2048）===";
  cat /sys/fs/cgroup/pids.max 2>/dev/null || cat /sys/fs/cgroup/pids/pids.max;
  echo "=== Max processes（期望 65535）===";
  cat /proc/1/limits | grep "Max processes";
  echo "=== Max open files（期望 65535）===";
  cat /proc/1/limits | grep "Max open files";
  echo "=== THREAD_POOL_MAX_WORKERS（期望 32）===";
  printenv THREAD_POOL_MAX_WORKERS;
  echo "=== MAX_CONCURRENT_TASKS（期望 2）===";
  printenv MAX_CONCURRENT_TASKS;
'
```

**判定**：4 项全部对得上 → 进入步骤 2。任何一项没对上，先排查这一步，不然后面跑了也白跑。

**`pids_limit` 没生效的应急方案**（podman-compose 不识别该字段时）：

```bash
# 不停容器，热更 cgroup 限额
podman update --pids-limit 16384 docker-ragflow-qh
# 验证
cat /sys/fs/cgroup/pids.max
```

### 步骤 2 — 空闲态线程对比（5 分钟）

容器起来 2 分钟、所有进程稳态后采。

```bash
docker exec docker-ragflow-qh bash -lc '
  echo "=== cgroup pids 当前用量 ===";
  cat /sys/fs/cgroup/pids.current;
  echo "=== task_executor 线程数 ===";
  for p in $(pgrep -f task_executor.py); do
    threads=$(grep Threads /proc/$p/status | awk "{print \$2}");
    echo "task_executor pid=$p threads=$threads";
  done
  echo "=== ragflow_server 线程数 ===";
  for p in $(pgrep -f ragflow_server.py); do
    threads=$(grep Threads /proc/$p/status | awk "{print \$2}");
    echo "ragflow_server pid=$p threads=$threads";
  done
'
```

**对比表**：

| 指标 | 修复前（基线） | 修复后期望 | 判定 |
|---|---|---|---|
| `pids.current` 空闲 | 1169 | **≤ 700** | **必过** |
| task_executor 线程数 | 571 | **≤ 200** | **必过** |
| ragflow_server 线程数 | 212 | ≤ 200 | 参考 |

`task_executor` 没显著降下来 → `THREAD_POOL_MAX_WORKERS=32` 没读到，回步骤 1 排查环境变量是否注入。

### 步骤 3 — 负载复测：复现原失败场景（15 分钟）

**关键**：必须用引发故障的同一批文档，不是随便挑。

复测档：

| 输入 | 数量 | 来源 |
|---|---|---|
| 监理工程师证明材料 PDF（13~21 页） | 当时失败的 8~10 个 | 知识库 `6bcab642331e11f1a9fa994ac75f417d` |

并行开两个监控终端：

**终端 A — pids 实时监控**：
```bash
docker exec docker-ragflow-qh bash -lc '
  while sleep 2; do
    cur=$(cat /sys/fs/cgroup/pids.current);
    max=$(cat /sys/fs/cgroup/pids.max);
    pct=$((100*cur/max));
    echo "$(date +%T) pids=$cur/$max ($pct%)";
  done
'
```

**终端 B — task_executor 线程波动**：
```bash
docker exec docker-ragflow-qh bash -lc '
  while sleep 2; do
    p=$(pgrep -f task_executor.py | head -1);
    [ -z "$p" ] && continue;
    threads=$(grep Threads /proc/$p/status | awk "{print \$2}");
    echo "$(date +%T) task_executor pid=$p threads=$threads";
  done
'
```

**触发**：UI 或 API 把 10 个失败文档全部点"重新解析"，让它们同时入队。

**判定标准**：

| 维度 | 通过条件 |
|---|---|
| 错误消失 | 进度日志**不再出现** "can't start new thread"、"Visual model error"、"Generate embedding error" |
| 全部成功 | 10 个文档 `run_status` 最终全部 = `3`（done） |
| pids 留余量 | 终端 A 看到的 `pids.current` 峰值 **≤ 1500**（远低于 16384 上限） |
| task_executor 不溢出 | 终端 B 看到的 `task_executor` 线程峰值 **≤ 300** |
| Vision 真在干活 | 进度日志看到 `Visual model detected. Attempting to enhance figure extraction...` 后**没有** error，最终 chunks 含视觉描述 |

**警示信号 / 二次诊断**：

| 现象 | 可能原因 |
|---|---|
| pids 峰值仍 > 1500 | 主要压力不在 task_executor，而在 ragflow_server，要看 API 路径 |
| task_executor 峰值 > 300 | `THREAD_POOL_MAX_WORKERS=32` 没生效，或还有别处线程池没用共享池 |
| Vision 一行描述都没生成 | `shared_executor` 引用顺序在某些 Python 解释器炸了 NameError，看 task_executor 错误日志 |
| chunk_limiter 等待时间过长 | 把 `MAX_CONCURRENT_CHUNK_BUILDERS` 调到 2 试试（注意会重新放大压力） |

### 步骤 4 — 性能对比（5 分钟，可选但建议）

跑同一批的总耗时：

```
基线（修复前）：3600s 全失败
预期（修复后）：600~1200s 全成功
```

吞吐应该比"未失败"的旧档慢 20~40%（`MAX_CONCURRENT_TASKS=5→2`），但比全失败好不止一个数量级。

如果发现吞吐慢得离谱（>3x），且 pids 仍有大量余量，把 `MAX_CONCURRENT_TASKS` 回调到 3 试。

---

## 3. 回滚方案

任何步骤失败需要快速回滚：

```bash
git checkout -- docker/.env docker/docker-compose-qh.yml deepdoc/parser/figure_parser.py
podman compose -f docker/docker-compose-qh.yml down
podman compose -f docker/docker-compose-qh.yml up -d
```

回滚后回到原 `pids.max=2048` 状态，问题会复现，但不会留下脏数据。

---

## 4. 上线后观察清单

修复合并到 `main_qh` 后，第一周观察：

- 容器 `pids.current` 峰值持续 < 2000
- task_executor 平均线程数稳定在 ~150
- 知识库解析失败率（`run_status=4` 占比）回到 < 1%
- 客户演示用例（监理证明材料、HCL/温度文档）全部通过

异常处理：
- 任何文档再现 "can't start new thread" → 立即对 RAGFlow + sidecar Java 进程做线程数采样，看是否新引入了线程池
- 单 task_executor 线程数突破 300 → 排查 LLMBundle 是否在每次调用新建客户端而不复用

---

## 5. 长期跟踪

| 项 | 跟踪点 |
|---|---|
| 上游 RAGFlow #7260 | "如何减少 task_executor"，至今 open，关注是否有官方修复 |
| 上游 RAGFlow #7537 | OCR 多 executor 不并发问题，关注是否解锁 |
| 上游 RAGFlow #7144 | KG fan-out 撞 peewee MaxConnections，同类反模式 |
| 合并 v0.25.x 时 | 复查 `figure_parser.py` 上游是否仍有 `with ThreadPoolExecutor` 反模式，需要重新打补丁 |
