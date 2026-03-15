#!/bin/bash

# Tag 标签功能端到端测试脚本

# 颜色输出
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

echo -e "${GREEN}🚀 开始 Tag 标签功能端到端测试${NC}"

# 检查 Docker 是否正在运行
if ! docker info > /dev/null 2>&1; then
    echo -e "${RED}⚠️  Docker 服务未运行${NC}"
    echo -e "${YELLOW}请确保 Docker 已经启动${NC}"
    exit 1
fi

# 检查项目目录
if [ ! -d "D:\ragflow" ]; then
    echo -e "${RED}⚠️  项目目录不存在${NC}"
    echo -e "${YELLOW}当前目录不是 D:\ragflow${NC}"
    exit 1
fi

# 进入项目目录
cd D:\ragflow

# 检查服务是否已经启动
echo -e "${YELLOW}🔍 检查服务状态...${NC}"
if docker ps | grep -q "ragflow-server"; then
    echo -e "${GREEN}✅ 服务已在运行${NC}"
else
    echo -e "${YELLOW}🚀 启动基础服务...${NC}"

    # 启动基础服务
    cd docker
    docker compose -f docker-compose-base.yml up -d
    if [ $? -ne 0 ]; then
        echo -e "${RED}❌ 启动基础服务失败${NC}"
        exit 1
    fi

    # 等待基础服务启动
    echo -e "${YELLOW}⏳ 等待基础服务启动（约 30 秒）...${NC}"
    sleep 30

    # 检查 MySQL 是否健康
    echo -e "${YELLOW}🔍 检查 MySQL 健康状态...${NC}"
    if ! docker inspect --format "{{.State.Health.Status}}" ragflow-mysql | grep -q "healthy"; then
        echo -e "${RED}❌ MySQL 服务未启动或不健康${NC}"
        docker logs ragflow-mysql
        exit 1
    fi

    # 启动 RAGFlow 服务
    echo -e "${YELLOW}🚀 启动 RAGFlow 服务...${NC}"
    docker compose --profile cpu up -d
    if [ $? -ne 0 ]; then
        echo -e "${RED}❌ 启动 RAGFlow 服务失败${NC}"
        exit 1
    fi

    # 等待服务启动
    echo -e "${YELLOW}⏳ 等待服务启动（约 60 秒）...${NC}"
    sleep 60
fi

# 检查服务状态
echo -e "${YELLOW}🔍 检查服务状态...${NC}"
cd D:\ragflow\docker
docker compose ps

# 检查前端依赖
cd D:\ragflow\web
if [ ! -d "node_modules" ]; then
    echo -e "${YELLOW}📦 安装前端依赖...${NC}"
    npm install
    if [ $? -ne 0 ]; then
        echo -e "${RED}❌ 安装依赖失败${NC}"
        exit 1
    fi
fi

# 检查前端服务是否在运行
echo -e "${YELLOW}🔍 检查前端开发服务...${NC}"
if lsof -ti :3000 > /dev/null; then
    echo -e "${GREEN}✅ 前端服务已在运行${NC}"
else
    echo -e "${YELLOW}🚀 启动前端开发服务（后台运行）...${NC}"
    npm run dev > ../web-dev.log 2>&1 &
    FRONTEND_PID=$!
    echo $FRONTEND_PID > frontend.pid
    echo -e "${YELLOW}⏳ 等待前端服务启动（约 30 秒）...${NC}"
    sleep 30

    # 检查前端服务是否成功启动
    if ! lsof -ti :3000 > /dev/null; then
        echo -e "${RED}❌ 前端服务启动失败${NC}"
        cat ../web-dev.log
        exit 1
    fi
fi

echo -e "${GREEN}✅ 环境准备完成！${NC}"
echo -e ""
echo -e "${GREEN}🎯 测试访问地址：${NC}"
echo -e "   - 应用：http://localhost:9380"
echo -e "   - 前端开发服务：http://localhost:3000"
echo -e ""
echo -e "${YELLOW}📋 测试说明：${NC}"
echo -e "1. 打开浏览器访问 http://localhost:9380"
echo -e "2. 使用账号密码登录（默认：admin/123456）"
echo -e "3. 按照测试计划执行测试"
echo -e ""
echo -e "${YELLOW}📝 测试文件：${NC}"
echo -e "   - 详细测试计划：D:\\ragflow\\web\\e2e-tests\\tag-feature-e2e-test-plan.md"
echo -e "   - 前端自动化测试：D:\\ragflow\\web\\src\\pages\\dataset\\dataset-setting\\tag-table\\__tests__"
echo -e ""
echo -e "${YELLOW}🔍 常用命令：${NC}"
echo -e "   - 查看日志：docker logs -f ragflow-server"
echo -e "   - 重启服务：docker restart ragflow-server"
echo -e "   - 停止服务：cd docker && docker compose down"
echo -e "   - 查看前端日志：tail -f web-dev.log"
echo -e ""
echo -e "${GREEN}祝测试顺利！🎉${NC}"
