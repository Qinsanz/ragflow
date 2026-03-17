# 自定义构建与部署流程

基于原始 Dockerfile 完整构建镜像，包含前端编译、Python 依赖安装、所有代码和配置。

## 前置条件

- 服务器上已克隆项目仓库
- 服务器可访问 Docker Hub（直接或通过代理）
- 基础服务（mysql、elasticsearch、redis、minio）已在 `docker_ragflow` 网络中运行

## 1. 拉取最新代码

```bash
cd /path/to/ragflow
git pull origin main_qh_page_test
```

## 2. 设置代理（如果服务器无法直接访问外网）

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

## 3. 构建镜像

```bash
docker build -f Dockerfile -t ragflow:qh \
  --build-arg http_proxy=http://192.168.0.177:10808 \
  --build-arg https_proxy=http://192.168.0.177:10808 \
  .
```

> 第一次构建较慢（需安装系统依赖、Python 包、编译前端等），后续有 Docker 层缓存会快很多。
> 只有修改了 `pyproject.toml`/`uv.lock` 或 `web/package.json` 才会重新安装依赖。

## 4. 启动服务

```bash
cd docker
docker compose -f docker-compose-qh.yml up -d
```

## 5. 日常更新流程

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

## docker-compose-qh.yml 网络配置

容器使用 `docker_ragflow` 外部网络，需要确保基础服务已在该网络中运行。

查看网络：
```bash
docker network ls | grep ragflow
```
