# 自定义构建与部署流程

基于原始 Dockerfile 完整构建镜像，包含前端编译、Python 依赖安装、所有代码和配置。

## 前置条件

- 服务器上已克隆项目仓库
- 服务器可访问 Docker Hub（直接或通过代理）

## 1. 启动基础服务

通过 Docker Compose 启动依赖的服务（MySQL、Elasticsearch、Redis、MinIO）：

```bash
cd docker
docker compose -f docker-compose-base.yml up -d
```

> 首次启动前需要创建数据目录并设置权限，详见下方「数据持久化」章节。

确认服务状态：
```bash
docker ps
```

等待所有基础服务状态变为 `healthy` 后再进行后续步骤。

## 2. 拉取最新代码

```bash
cd /path/to/ragflow
git pull origin main_qh_page_test
```

## 3. 设置代理（如果服务器无法直接访问外网）

设置代理：
```bash
export http_proxy=http://192.168.0.177:10808
export https_proxy=http://192.168.0.177:10808
export no_proxy="localhost,127.0.0.1,192.168.0.*,10.0.0.0/8"
```

取消代理：
```bash
unset http_proxy https_proxy no_proxy
```

## 4. 构建镜像

### 4.1 首次构建前准备：预拉 `infiniflow/ragflow_deps`（强烈推荐）

Dockerfile STEP 7 用 `--mount=type=bind,from=infiniflow/ragflow_deps:latest` 挂载一个 ~550MB 的依赖镜像（deepdoc 模型等）。两个坑必须先解决：

**坑 1：代理走 docker.io 限速严重**

代理本身能跑 2.8 MB/s（用 cloudflare 测试集），但代理 → docker.io CDN 这条路被对端单连接限速到 **~240 KiB/s**，拉这个 550MB 镜像要 38 分钟。

**坑 2：`--mount=from=...` 默认忽略本地缓存**

普通 `FROM` 默认 `--pull=missing`（本地有就不拉），但 `--mount=type=bind,from=...` 行为更接近 `--pull=newer`，**就算本地已 tag 也会去 registry 重新校验/拉取**。

**正确流程**：从国内镜像源（daocloud / 1ms.run）预拉 → tag 成 `docker.io/...` 路径 → build 时加 `--pull=never`。

```bash
# 不带代理，从 1ms.run 拉（实测 ~820 KiB/s，大约 10 分钟）
unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy
podman pull docker.1ms.run/infiniflow/ragflow_deps:latest

# tag 成 docker.io 路径（metadata 操作，零拷贝），让 Dockerfile 短名 `infiniflow/ragflow_deps`
# 通过 unqualified-search-registries 解析到 docker.io 时命中本地
podman tag docker.1ms.run/infiniflow/ragflow_deps:latest \
            docker.io/infiniflow/ragflow_deps:latest

# 验证
podman images | grep ragflow_deps
# 应该看到 docker.io/infiniflow/ragflow_deps  latest  <id>  ...
```

> 同样的预拉技巧适用于 `ubuntu:24.04` 等基础镜像；若网络慢，先 `podman pull docker.1ms.run/library/ubuntu:24.04 && podman tag ... docker.io/library/ubuntu:24.04`。

### 4.2 构建命令

```bash
podman build --pull=never -f Dockerfile -t ragflow:qh \
  --build-arg http_proxy=http://192.168.0.177:10808 \
  --build-arg https_proxy=http://192.168.0.177:10808 \
  --build-arg no_proxy=gitee.com \
  .
```

> **`--pull=never` 是关键**：整个 build 过程不去 registry 拉镜像，只用本地已有的（包括 4.1 预拉的 ragflow_deps 和已有的 ubuntu:24.04）。**没加这个参数，STEP 7 就会忽略本地 tag 重新走 docker.io 慢拉。**
>
> `no_proxy=gitee.com` 避免代理干扰 gitee 的 TLS 连接（graspologic 依赖从 gitee 拉取）。

**备用命令（代理不可用时）**：使用国内镜像源，同时清除历史代理缓存：

```bash
podman build --pull=never -f Dockerfile -t ragflow:qh \
  --build-arg http_proxy="" \
  --build-arg https_proxy="" \
  --build-arg HTTP_PROXY="" \
  --build-arg HTTPS_PROXY="" \
  --build-arg NEED_MIRROR=1 \
  .
```

> 若之前构建时传过代理参数，Podman/Buildah 会将其缓存到构建层，导致代理失效后仍尝试连接。
> 显式传入空值可覆盖缓存，`NEED_MIRROR=1` 切换到清华镜像源替代代理。
>
> 第一次构建较慢（需安装系统依赖、Python 包、编译前端等），后续有 Docker 层缓存会快很多。
> 只有修改了 `pyproject.toml`/`uv.lock` 或 `web/package.json` 才会重新安装依赖。

## 5. 启动服务

```bash
cd docker
docker compose -f docker-compose-qh.yml up -d
```

## 6. 日常更新流程

```bash
# 拉取最新代码
git pull origin main_qh_page_test

# 停止旧容器
cd docker && docker compose -f docker-compose-qh.yml down && cd ..

# 设置代理（如需要）
export http_proxy=http://192.168.0.177:10808
export https_proxy=http://192.168.0.177:10808
export no_proxy="localhost,127.0.0.1,192.168.0.*,10.0.0.0/8"

# 重新构建（有代理时）
podman build --pull=never -f Dockerfile -t ragflow:qh \
  --build-arg http_proxy=http://192.168.0.177:10808 \
  --build-arg https_proxy=http://192.168.0.177:10808 \
  --build-arg no_proxy=gitee.com \
  .

# 重新构建（无代理/代理失效时，使用国内镜像源）
podman build --pull=never -f Dockerfile -t ragflow:qh \
  --build-arg http_proxy="" \
  --build-arg https_proxy="" \
  --build-arg HTTP_PROXY="" \
  --build-arg HTTPS_PROXY="" \
  --build-arg NEED_MIRROR=1 \
  .

# 启动新容器
cd docker && docker compose -f docker-compose-qh.yml up -d

# 取消代理
unset http_proxy https_proxy no_proxy
```

## 开发环境环境变量配置

### 前置依赖安装
开发环境需要先安装Milvus依赖：
```bash
pip install pymilvus>=2.4.0 -i https://pypi.tuna.tsinghua.edu.cn/simple --trusted-host pypi.tuna.tsinghua.edu.cn
```
> 生产环境构建镜像时会自动安装该依赖，无需手动处理。

### 环境变量配置
在 IntelliJ IDEA 中启动项目时，需配置以下环境变量（Run/Debug Configurations → Environment variables）：

```
PYTHONUNBUFFERED=1;DOC_BULK_SIZE=4;DOC_ENGINE=elasticsearch;ELASTIC_PASSWORD=infini_rag_flow;EMBEDDING_BATCH_SIZE=16;ES_HOST=192.168.0.234;ES_PORT=29200;LOG_LEVEL=DEBUG;MINIO_CONSOLE_PORT=29001;MINIO_HOST=192.168.0.234;MINIO_PASSWORD=infini_rag_flow;MINIO_PORT=29000;MINIO_USER=rag_flow;MILVUS_ENABLED=true;MILVUS_HOST=192.168.0.234;MILVUS_PORT=29530;MYSQL_DBNAME=rag_flow;MYSQL_HOST=192.168.0.234;MYSQL_PASSWORD=infini_rag_flow;MYSQL_PORT=29306;MYSQL_USER=root;NLTK_DATA=D:\ragflow\nltk_data;PYTHONPATH=D:\ragflow;RAGFLOW_CRYPTO_ENABLED=false;REDIS_HOST=192.168.0.234;REDIS_PASSWORD=infini_rag_flow;REDIS_PORT=26379;REGISTER_ENABLED=1;SANDBOX_ENABLED=0;SVR_HTTP_PORT=9380;SVR_WEB_HTTP_PORT=29080;TEI_HOST=192.168.0.234;TEI_PORT=26380;TZ=America/Chicago
```

各变量说明：

| 变量 | 值 | 说明 |
|------|-----|------|
| `PYTHONUNBUFFERED` | `1` | Python 输出不缓冲 |
| `DOC_BULK_SIZE` | `4` | 文档批处理大小 |
| `DOC_ENGINE` | `elasticsearch` | 文档引擎类型 |
| `ELASTIC_PASSWORD` | `infini_rag_flow` | Elasticsearch 密码 |
| `EMBEDDING_BATCH_SIZE` | `16` | Embedding 批处理大小 |
| `ES_HOST` | `192.168.0.234` | Elasticsearch 地址 |
| `ES_PORT` | `29200` | Elasticsearch 端口 |
| `LOG_LEVEL` | `DEBUG` | 日志级别 |
| `MINIO_HOST` | `192.168.0.234` | MinIO 地址 |
| `MINIO_PORT` | `29000` | MinIO 端口 |
| `MINIO_CONSOLE_PORT` | `29001` | MinIO 控制台端口 |
| `MINIO_USER` | `rag_flow` | MinIO 用户名 |
| `MINIO_PASSWORD` | `infini_rag_flow` | MinIO 密码 |
| `MILVUS_ENABLED` | `true` | 是否启用 Milvus 双写 |
| `MILVUS_HOST` | `192.168.0.234` | Milvus 地址 |
| `MILVUS_PORT` | `29530` | Milvus 端口 |
| `MYSQL_HOST` | `192.168.0.234` | MySQL 地址 |
| `MYSQL_PORT` | `29306` | MySQL 端口 |
| `MYSQL_USER` | `root` | MySQL 用户名 |
| `MYSQL_PASSWORD` | `infini_rag_flow` | MySQL 密码 |
| `MYSQL_DBNAME` | `rag_flow` | MySQL 数据库名 |
| `NLTK_DATA` | `D:\ragflow\nltk_data` | NLTK 数据目录 |
| `PYTHONPATH` | `D:\ragflow` | Python 模块搜索路径 |
| `RAGFLOW_CRYPTO_ENABLED` | `false` | 是否启用加密 |
| `REDIS_HOST` | `192.168.0.234` | Redis 地址 |
| `REDIS_PORT` | `26379` | Redis 端口 |
| `REDIS_PASSWORD` | `infini_rag_flow` | Redis 密码 |
| `REGISTER_ENABLED` | `1` | 是否允许注册 |
| `SANDBOX_ENABLED` | `0` | 是否启用沙箱 |
| `SVR_HTTP_PORT` | `9380` | 服务 HTTP 端口 |
| `SVR_WEB_HTTP_PORT` | `29080` | Web HTTP 端口 |
| `TEI_HOST` | `192.168.0.234` | TEI 服务地址 |
| `TEI_PORT` | `26380` | TEI 服务端口 |
| `TZ` | `America/Chicago` | 时区 |

## 端口映射

| 服务端口 | 映射端口 | 说明 |
|---------|---------|------|
| 80      | 39080   | HTTP |
| 443     | 39443   | HTTPS |
| 9380    | 39380   | API |
| 9381    | 39381   | API |
| 9382    | 39382   | API |
| 29530   | 29530   | Milvus服务端口 |
| 29090   | 29090   | Milvus管理控制台端口 |

### 防火墙开放要求
启用Milvus功能时，需要开放以下端口：
```bash
firewall-cmd --add-port=29530/tcp --permanent
firewall-cmd --add-port=29090/tcp --permanent
firewall-cmd --reload
```

## 数据持久化（挂载目录）

所有中间件的数据通过 bind mount 持久化到宿主机目录，路径由 `docker/.env` 中的 `DATA_DIR` 变量控制：

```env
DATA_DIR=/home/epro/project/ragflow/data
```

各服务挂载目录如下：

| 服务 | 宿主机路径 | 容器内路径 |
|------|-----------|-----------|
| MySQL | `${DATA_DIR}/mysql` | `/var/lib/mysql` |
| Elasticsearch | `${DATA_DIR}/elasticsearch` | `/usr/share/elasticsearch/data` |
| MinIO | `${DATA_DIR}/minio` | `/data` |
| Redis | `${DATA_DIR}/redis` | `/data` |
| OpenSearch | `${DATA_DIR}/opensearch` | `/usr/share/opensearch/data` |
| Infinity | `${DATA_DIR}/infinity` | `/var/infinity` |
| OceanBase | `${DATA_DIR}/oceanbase/` | `/root/ob` 等 |
| SeekDB | `${DATA_DIR}/seekdb` | `/var/lib/oceanbase` |
| Kibana | `${DATA_DIR}/kibana` | `/usr/share/kibana/data` |

### 首次部署创建目录

```bash
mkdir -p /home/epro/project/ragflow/data/{mysql,elasticsearch,minio,redis}
```

### 目录权限修复

Elasticsearch 容器内以 UID 1000 运行，需要设置正确的目录权限，否则 ES 无法启动：

```bash
chown -R 1000:1000 /home/epro/project/ragflow/data/elasticsearch
```

> 其他服务（MySQL UID 999、MinIO/Redis 以 root 运行）会在首次启动时自动创建正确权限的数据文件，一般无需手动处理。

## docker-compose-qh.yml 网络配置

容器使用 `docker_ragflow` 外部网络，需要确保基础服务已在该网络中运行。

查看网络：
```bash
docker network ls | grep ragflow
```

## 主 MinIO 恢复（事故预案）

### 症状
- `docker ps | grep minio` 只看到 `ragflow-milvus-minio`，没有 `ragflow-minio`
- 前端能登录、知识库列表正常，但老文档"下载原文"失败、看不到原始文件
- `/home/epro/project/ragflow/data/minio/` 目录下 bucket 完整（≈数百 MB 起）
- 事发时机通常是最近用 `docker-compose-qh-milvus.yml` 起过 Milvus 栈

### 根因
旧版 `docker-compose-qh-milvus.yml` 里 `services.minio` 的 service 名和主栈 `docker-compose-base.yml` 里的 `services.minio` 重名，同 project 下被 compose 判定为"同一 service 的配置变更"，于是把主 `ragflow-minio` 容器吃掉重建成 `ragflow-milvus-minio`（挂到 `${DATA_DIR}/milvus-minio` 这个新空目录）。主 MinIO 老数据 bind mount 在 `${DATA_DIR}/minio` 原地没动，只是没容器挂它了。Milvus 侧 MinIO 又在 `docker_ragflow` 网络里占用了 DNS alias `minio`，`ragflow-qh` 访问 `minio:9000` 解析到空桶，表象就是"数据全丢"。

2026-04-22 之后 compose 已把 service 名统一改成 `milvus-minio`/`milvus-etcd`，新环境不会再触发。**下面步骤是给老环境救急用的**。

### 恢复步骤
```bash
# 1. 先把占着 minio alias 的 ragflow-milvus-minio 改名
#    （Milvus 主容器连的是 container name ragflow-milvus-minio:9000，不受 alias 影响）
docker network disconnect docker_ragflow ragflow-milvus-minio
docker network connect --alias milvus-minio docker_ragflow ragflow-milvus-minio

# 2. 起回主 ragflow-minio，带 alias minio，挂老数据目录
docker run -d \
  --name ragflow-minio \
  --restart unless-stopped \
  --network docker_ragflow \
  --network-alias minio \
  -p 29000:9000 \
  -p 29001:9001 \
  -v /home/epro/project/ragflow/data/minio:/data \
  -e MINIO_ROOT_USER=rag_flow \
  -e MINIO_ROOT_PASSWORD=infini_rag_flow \
  quay.io/minio/minio:RELEASE.2025-06-13T11-33-47Z \
  server /data --console-address ":9001"

# 3. 验证
docker logs --tail=20 ragflow-minio
curl -sf http://127.0.0.1:29000/minio/health/live && echo "MINIO OK"
# 浏览器 http://<host>:29001 用 rag_flow / infini_rag_flow 登录，bucket 列表应该完整

# 4. 重启 ragflow-qh 刷新 MinIO 连接池
docker restart docker-ragflow-qh

# 5. 前端冒烟：老文档 → 下载原文 → 成功即恢复
```

### 后续规范化
上面 `docker run` 起的 `ragflow-minio` 不受 compose 管理。未来如果想把主 MinIO 也纳回 compose（走 `docker-compose-base.yml` 里的 `services.minio`），需要：
1. `docker stop ragflow-minio && docker rm ragflow-minio`
2. `cd docker && docker compose -f docker-compose-base.yml up -d minio`（compose 会按 base 配置重建容器，container_name 仍是 `ragflow-minio`，挂的仍是 `${DATA_DIR}/minio`，数据连续）

## task_executor 并发数 / 多卡 OCR 并发调优

### 症状
- 用 vision-LLM 类 PDF 解析器（`deepseek-ocr2` / 任何 `IMAGE2TEXT` 模型）解析文档,后端模型服务部署了多张 GPU,但 `nvidia-smi` 只有 **一张卡 GPU-Util > 0**,其余几张满显存但 0% util,功耗 ~77W idle
- 即使页面同时开了多个 doc 解析,实际进度也是慢悠悠（典型 5 秒/页节奏）
- `docker exec docker-ragflow-qh ps -ef | grep task_executor.py` 只看到 1 个进程,host_id 末尾只有 `_0`

### 根因
两层串行叠加导致只能用上 1 张卡：
1. **`docker-compose-qh.yml` 的 `command` 段没传 `--workers=N`**,`entrypoint.sh:40` 默认 `WORKERS=1` → 容器内只起 1 个 `task_executor` 进程 → 整个 ragflow 同一时刻只在跑 1 个 doc 的 OCR 调用
2. **`VisionParser.__call__`（`deepdoc/parser/pdf_parser.py:2028`）是 `for` 循环串行**调外部 OCR,一个 doc 内部一次只发 1 个 page 请求 → 即使后端模型有 8 worker LB,客户端不并发,LB 永远命中同一个 worker
3. 注意：`.env` 里的 `WS` 变量只在裸机开发的 `launch_backend_service.sh` 里生效,**容器内 `entrypoint.sh` 不读 `WS`**。容器场景必须用 `--workers=N` 命令行参数

### 调整方案（仅改 `--workers`,治标够用）

适用范围：后端 OCR 模型服务做了多 worker LB（典型部署：每张 GPU 1 个 python worker,各加载完整模型,前面挂个 nginx / vllm 路由）。这种部署只缺"客户端并发请求",WS=N 一开就立刻散开。

**1. 改 `docker-compose-qh.yml`,在 `command` 段加 `--workers=N`**

```yaml
services:
  ragflow-qh:
    container_name: docker-ragflow-qh
    image: ragflow:qh
    command:
      - --enable-adminserver
      - --workers=8           # 按 OCR 后端 worker 数对齐,通常 = GPU 数
```

`N` 怎么选：
- 等于后端模型 worker 数（= 后端 GPU 数）最对齐
- 太大没用：WS=16 但后端只有 8 worker,多出来的请求在 LB 排队
- 容器内存吃紧时先 4 起步,看 `docker stats` 余量再加（每个 task_executor 都会加载本地 deepdoc fallback ONNX,几 GB/进程）

**2. 重启容器（注意：milvus / mysql / es / redis / minio 不受影响,它们是独立容器）**

```bash
cd /data/project/ragflow/docker
docker compose -f docker-compose-qh.yml down
docker compose -f docker-compose-qh.yml up -d
sleep 30
```

**3. 验证**

```bash
# 启动日志应该是 "Starting 8 task executor(s)"
docker logs docker-ragflow-qh 2>&1 | grep -i "task executor" | head

# 8 个进程
docker exec docker-ragflow-qh ps -ef | grep task_executor.py | grep -v grep | wc -l
# 应输出 8

# 触发 16+ doc 并发,看 nvidia-smi 是不是 8 张卡都跑起来
watch -n 2 nvidia-smi
```

期望：8 张 GPU `GPU-Util` 都在 30~70% 之间,功耗都跳到 130W+。

### 排查：WS=8 起来了,但 nvidia-smi 还是只有 1~2 张卡跑

可能原因（按概率排序）：

1. **当前 RUNNING 的 doc 数 < N**。一个 task_executor 同一时刻只处理一个 doc 的 OCR,不并发不上不来：
   ```bash
   docker exec ragflow-mysql mysql -uroot -pinfini_rag_flow -D rag_flow -N -B -e \
     "SELECT COUNT(*) FROM document WHERE run='1';" 2>/dev/null
   ```
   `< N` 就用 `scripts/batch_start_parsing.sh --batch 50` 多发几个 doc

2. **后端 OCR endpoint 配的是单 worker 端口,不是 LB 入口**。
   ```bash
   docker exec ragflow-mysql mysql -uroot -pinfini_rag_flow -D rag_flow -N -B -e "
     SELECT llm_factory, llm_name, api_base
       FROM tenant_llm
      WHERE llm_name LIKE '%ocr%';" 2>/dev/null
   ```
   `api_base` 如果是某个具体 worker 的端口（比如 `:18001`,`:18002` 这种递增的）,所有 ragflow 请求只会打到这个 worker,需要换成 nginx upstream / 后端 LB 的统一入口

3. **后端 LB 算法是 ip-hash / 长连接复用**。8 个 task_executor 都从 ragflow 容器同一 IP 出来,hash 到同一后端。让后端改用 `least_conn` 或 round-robin

### 治本方案（改代码 page 级并发,暂未做）

`VisionParser.__call__` 里 `for idx, img_binary in enumerate(self.page_images):` 改 `asyncio.gather` 并发 N page,单 doc 内部就能打满 LB。加个 env 开关 `VISION_OCR_CONCURRENCY=8`,默认 1 保持向下兼容。

要做的时候改：
- `deepdoc/parser/pdf_parser.py:2028` 附近,for 循环改 async
- `rag/app/picture.py::vision_llm_chunk` 同步改 async 或加 ThreadPoolExecutor
- 端到端测试不少,优先级让位于业务功能

### 历史背景
2026-05-13 首次发现并修复。当时单卡 `deepseek-ocr2` 解析 ≈5 秒/页,8 张 L40 中 7 张空闲。加 `--workers=8` 后立刻 4~7 张卡同时被命中,吞吐 4~8 倍提升。

---

## 附录: 本机 → 234 免密 SCP 配置 (2026-05-15 配置)

D:\ragflow 仓库改完热更新文件 (api/apps/*.py 之类) 后,直接 scp 到 234 /backup/, 比 b64 切块快 100 倍。

### 一次性配置

1. **本机已有 `~/.ssh/id_ed25519.pub`** (没有就 `ssh-keygen -t ed25519 -N '' -f ~/.ssh/id_ed25519`)
2. **公钥追加到 234 `/root/.ssh/authorized_keys`** (通过 ssh-mcp / 任意已通的连接执行一次):
   ```bash
   PUBKEY='<本机 ~/.ssh/id_ed25519.pub 内容>'
   mkdir -p /root/.ssh && chmod 700 /root/.ssh
   touch /root/.ssh/authorized_keys && chmod 600 /root/.ssh/authorized_keys
   grep -qxF "$PUBKEY" /root/.ssh/authorized_keys || echo "$PUBKEY" >> /root/.ssh/authorized_keys
   ```
3. **测试免密通了**:
   ```bash
   ssh -o BatchMode=yes root@192.168.0.234 'hostname && date'
   # 期望: rocky / 当前时间
   ```

### 日常用法 (上传一个改过的 .py)

```bash
scp D:/ragflow/api/apps/document_app.py root@192.168.0.234:/backup/document_app.py
ssh root@192.168.0.234 'md5sum /backup/document_app.py'
md5sum D:/ragflow/api/apps/document_app.py
# 两个 md5 一致 → 上传成功

# 让 ro-mount 生效
ssh root@192.168.0.234 'docker restart docker-ragflow-qh-debug-remote'
# 注意: SIGTERM 不响应是正常的, 10s 后 SIGKILL 即可
```

### 容器内文件 ↔ /backup 主机文件 的挂载映射

`/backup/docker-compose-qh-debug-remote.yml` (跟 `qh-zy.yml` 主机映射同步):
```
/backup/__init__.py            → /ragflow/api/apps/__init__.py
/backup/document_app.py        → /ragflow/api/apps/document_app.py
/backup/kb_app.py              → /ragflow/api/apps/kb_app.py
/backup/doc.py                 → /ragflow/api/apps/sdk/doc.py
/backup/task_service.py        → /ragflow/api/db/services/task_service.py
/backup/pdf_parser.py          → /ragflow/deepdoc/parser/pdf_parser.py
/backup/milvus_conn.py         → /ragflow/common/doc_store/milvus_conn.py
/backup/milvus_sync_api.py     → /ragflow/api/apps/restful_apis/milvus_sync_api.py
```

全 `:ro` 只读, 改了主机文件 → docker restart 容器即可。
注意 `/backup/service_conf-remote.yaml.template` 是 debug-remote 专用的 template (端口可配版),
跟生产 qh 的 template 物理上独立, 改这份不影响 39080 生产容器。

