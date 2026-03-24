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

# 重新构建
docker build -f Dockerfile -t ragflow:qh \
  --build-arg http_proxy=http://192.168.0.177:10808 \
  --build-arg https_proxy=http://192.168.0.177:10808 \
  --build-arg no_proxy=gitee.com \
  .

# 启动新容器
cd docker && docker compose -f docker-compose-qh.yml up -d

# 取消代理
unset http_proxy https_proxy no_proxy
```

## 端口映射

| 服务端口 | 映射端口 | 说明 |
|---------|---------|------|
| 80      | 39080   | HTTP |
| 443     | 39443   | HTTPS |
| 9380    | 39380   | API |
| 9381    | 39381   | API |
| 9382    | 39382   | API |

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
