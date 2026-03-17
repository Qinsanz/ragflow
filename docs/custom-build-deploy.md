# 自定义构建与部署流程

基于官方镜像 `v0.24.0`，覆盖自定义的 `api`、`rag`、`web/dist`、`conf` 目录，构建轻量级自定义镜像。

## 1. 构建前端

```bash
cd web
npm install
npm run build
```

构建产物输出到 `web/dist`。

## 2. 构建 Docker 镜像

确保 Docker Desktop 已启动，在项目根目录执行：

```bash
docker build -f Dockerfile.qh -t ragflow:qh .
```

`Dockerfile.qh` 基于官方镜像，仅覆盖以下目录：
- `api/` — 后端接口
- `rag/` — RAG 核心处理
- `web/dist/` — 前端编译产物
- `conf/` — 配置文件

## 3. 导出镜像

```bash
docker save ragflow:qh -o ragflow-qh.tar
```

> 如果在 Git Bash 或 WSL 中可以压缩导出：
> ```bash
> docker save ragflow:qh | gzip > ragflow-qh.tar.gz
> ```

## 4. 传输到服务器

```bash
scp ragflow-qh.tar user@your-server:/path/to/destination/
```

同时需要将以下文件传到服务器：
- `docker/docker-compose-qh.yml`
- `docker/.env`
- `docker/service_conf.yaml.template`
- `docker/nginx/` 目录（nginx 配置）
- `docker/entrypoint.sh`

## 5. 服务器上加载镜像

```bash
docker load -i ragflow-qh.tar
```

## 6. 启动服务

```bash
cd docker
docker compose -f docker-compose-qh.yml up -d
```

## 端口映射

| 服务端口 | 映射端口 | 说明 |
|---------|---------|------|
| 80      | 39080   | HTTP |
| 443     | 39443   | HTTPS |
| 9380    | 39380   | API |
| 9381    | 39381   | API |
| 9382    | 39382   | API |
