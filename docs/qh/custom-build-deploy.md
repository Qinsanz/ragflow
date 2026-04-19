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

```bash
docker build -f Dockerfile -t ragflow:qh \
  --build-arg http_proxy=http://192.168.0.177:10808 \
  --build-arg https_proxy=http://192.168.0.177:10808 \
  --build-arg no_proxy=gitee.com \
  .
```

> `no_proxy=gitee.com` 避免代理干扰 gitee 的 TLS 连接（graspologic 依赖从 gitee 拉取）。

**备用命令（代理不可用时）**：使用国内镜像源，同时清除历史代理缓存：

```bash
docker build -f Dockerfile -t ragflow:qh \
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
docker build -f Dockerfile -t ragflow:qh \
  --build-arg http_proxy=http://192.168.0.177:10808 \
  --build-arg https_proxy=http://192.168.0.177:10808 \
  --build-arg no_proxy=gitee.com \
  .

# 重新构建（无代理/代理失效时，使用国内镜像源）
docker build -f Dockerfile -t ragflow:qh \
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
