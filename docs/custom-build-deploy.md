# 自定义构建与部署流程

基于官方镜像 `v0.24.0`，覆盖自定义的 `api`、`rag`、`common`、`web/dist`、`conf` 目录，构建轻量级自定义镜像。

支持两种部署方式：
- 方式一：本地构建镜像，导出传输到服务器
- 方式二：服务器上直接拉取代码构建（推荐）

---

## 方式一：本地构建 + 导出镜像

### 1. 构建前端

```bash
cd web
npm install
npm run build
```

构建产物输出到 `web/dist`。

### 2. 构建 Docker 镜像

确保 Docker Desktop 已启动，在项目根目录执行：

```bash
docker build -f Dockerfile.qh -t ragflow:qh .
```

### 3. 导出镜像

```bash
docker save ragflow:qh -o ragflow-qh.tar
```

> 如果在 Git Bash 或 WSL 中可以压缩导出：
> ```bash
> docker save ragflow:qh | gzip > ragflow-qh.tar.gz
> ```

### 4. 传输到服务器

```bash
scp ragflow-qh.tar user@your-server:/path/to/destination/
```

同时需要将以下文件传到服务器：
- `docker/docker-compose-qh.yml`
- `docker/.env`
- `docker/service_conf.yaml.template`
- `docker/nginx/` 目录（nginx 配置）
- `docker/entrypoint.sh`

### 5. 服务器上加载镜像

```bash
docker load -i ragflow-qh.tar
```

### 6. 启动服务

```bash
cd docker
docker compose -f docker-compose-qh.yml up -d
```

---

## 方式二：服务器直接构建（推荐）

服务器上克隆/拉取仓库代码，直接构建镜像。`Dockerfile.qh` 包含多阶段构建，会自动编译前端，无需服务器安装 Node.js。

### 1. 拉取最新代码

```bash
cd /path/to/ragflow
git pull origin main_qh_page_test
```

### 2. 设置代理（如果服务器无法直接访问 Docker Hub）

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

### 3. 构建镜像

```bash
docker build -f Dockerfile.qh -t ragflow:qh \
  --build-arg http_proxy=http://192.168.0.177:10808 \
  --build-arg https_proxy=http://192.168.0.177:10808 \
  .
```

> 注意：`export` 设置的代理用于拉取基础镜像，`--build-arg` 用于构建过程中的 `npm install` 等操作。两者都需要设置。

### 4. 启动服务

```bash
cd docker
docker compose -f docker-compose-qh.yml up -d
```

### 5. 更新流程（日常迭代）

```bash
# 拉取最新代码
git pull origin main_qh_page_test

# 停止旧容器
docker compose -f docker-compose-qh.yml down

# 设置代理（如需要）
export http_proxy=http://192.168.0.177:10808
export https_proxy=http://192.168.0.177:10808
export no_proxy="localhost,127.0.0.1,192.168.0.*,10.0.0.0/8"

# 重新构建
docker build -f Dockerfile.qh -t ragflow:qh \
  --build-arg http_proxy=http://192.168.0.177:10808 \
  --build-arg https_proxy=http://192.168.0.177:10808 \
  .

# 启动新容器
docker compose -f docker-compose-qh.yml up -d

# 取消代理
unset http_proxy https_proxy no_proxy
```

---

## Dockerfile.qh 覆盖的目录

- `api/` — 后端接口
- `rag/` — RAG 核心处理
- `common/` — 公共模块
- `web/dist/` — 前端编译产物（多阶段构建自动编译）
- `conf/` — 配置文件

## 端口映射

| 服务端口 | 映射端口 | 说明 |
|---------|---------|------|
| 80      | 39080   | HTTP |
| 443     | 39443   | HTTPS |
| 9380    | 39380   | API |
| 9381    | 39381   | API |
| 9382    | 39382   | API |

## docker-compose-qh.yml 网络配置

容器使用 `docker_ragflow` 外部网络，需要确保基础服务（mysql、elasticsearch、redis、minio）已在该网络中运行。
