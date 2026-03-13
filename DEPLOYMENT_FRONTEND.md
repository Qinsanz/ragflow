# 前端独立部署指南

本指南说明如何将 RAGFlow 前端独立部署，并通过外部配置文件修改后端地址和 API Token。

## 配置文件说明

### 1. `conf.json` - 运行时配置文件

前端构建后，`conf.json` 会被复制到构建输出目录，可以在部署时修改此文件。

配置项：
```json
{
  "appName": "RAGFlow",
  "apiBaseUrl": "http://192.168.0.234:29080",
  "apiToken": "Bearer ragflow-DnEYq5R0mwy4ecrATy7s9TuHS3grtU7cDEP9Lvy8gzY"
}
```

- `appName`: 应用名称
- `apiBaseUrl`: 后端 API 地址
- `apiToken`: API 认证 Token

### 2. `.env` - 开发时环境变量（仅开发用）

在 `web/` 目录下创建 `.env` 文件：

```bash
cd web
cp .env.example .env
# 编辑 .env 修改配置
```

## 开发模式

```bash
cd web
npm install
npm run dev
```

## 生产构建

```bash
cd web
npm install
npm run build
```

构建产物在 `web/dist` 目录。

## Docker 部署

### 使用提供的 docker-compose-frontend.yml

1. 准备前端构建文件：
```bash
cd web
npm run build
# 将 dist 目录内容复制到你的部署目录
cp -r dist/* /home/epro/project/ragflow/for_maxkb4j_page/
```

2. 配置 `conf.json`：
```bash
# 编辑部署目录下的 conf.json
vi /home/epro/project/ragflow/for_maxkb4j_page/conf.json
```

3. 启动服务：
```bash
docker compose -f docker-compose-frontend.yml up -d
```

### 配置说明

- 前端访问地址：`http://<your-server-ip>:29083`
- 日志目录：`./nginx-logs/`
- Nginx 配置：`./docker/nginx/frontend.conf`

## 修改配置后重启

修改 `conf.json` 后，需要刷新浏览器页面（不需要重启容器）：

```bash
# 编辑 conf.json
vi /home/epro/project/ragflow/for_maxkb4j_page/conf.json

# 在浏览器中刷新页面
```

如果修改了 nginx 配置，需要重启容器：
```bash
docker compose -f docker-compose-frontend.yml restart
```
