# Tag 标签功能 - 端到端测试

## 📦 测试资源

本目录包含 Tag 标签功能的完整测试资源：

| 文件 | 说明 |
|------|------|
| `tag-feature-e2e-test-plan.md` | 详细的端到端测试计划 |
| `test-results-template.md` | 测试结果记录模板 |
| `run-tag-tests.sh` | 测试环境准备脚本（Windows 需要用 Git Bash） |

## 🚀 快速开始

### 1. 准备测试环境

确保你有以下环境：

- Docker Desktop（用于运行后端服务）
- Node.js >= 18.20.4
- 现代浏览器（Chrome / Firefox / Edge）

### 2. 启动后端服务

```bash
cd D:\ragflow\docker

# 启动基础服务
docker compose -f docker-compose-base.yml up -d

# 等待 MySQL 健康（约 30 秒）
docker compose ps

# 启动 RAGFlow 服务
docker compose --profile cpu up -d

# 查看服务状态
docker compose ps

# 查看服务日志
docker logs -f ragflow-server
```

### 3. 启动前端服务

```bash
cd D:\ragflow\web

# 安装依赖（如果还没安装）
npm install

# 启动开发服务器
npm run dev
```

### 4. 访问应用

打开浏览器访问：http://localhost:9380

默认账号：`admin` / `123456`

## 📋 执行测试

### 方式一：按照测试计划手动测试

打开 `tag-feature-e2e-test-plan.md`，按照文档中的测试场景逐步执行。

### 方式二：使用测试结果模板记录

复制 `test-results-template.md` 为 `test-results.md`，边测试边记录结果。

## 🧪 测试场景概览

| 场景 | 说明 |
|------|------|
| 场景一 | 创建新知识库并添加标签 |
| 场景二 | 上传文档并设置标签 |
| 场景三 | 使用标签筛选文档 |
| 场景四 | 在检索中使用标签筛选 |
| 场景五 | 编辑和删除标签 |
| 场景六 | 批量设置文档标签 |

## 📝 注意事项

### 测试数据准备

准备 3 个测试文档：
1. 技术文档（PDF/Word）
2. 产品文档（PDF/Word）
3. 设计文档（PDF/Word）

### 服务停止

```bash
# 停止所有服务
cd D:\ragflow\docker
docker compose --profile cpu down
docker compose -f docker-compose-base.yml down
```

## 🔗 相关资源

- 前端自动化测试：`../src/pages/dataset/dataset-setting/tag-table/__tests__/README.md`
- 前端测试模板：`../src/pages/dataset/dataset-setting/tag-table/__tests__/tag-table.test.tsx`

---

**如有问题，请联系团队成员协助！** 🎉
