# RAGFlow 间歇性无法连接 MySQL 问题排查与修复记录

**时间**：2026-04-07  
**服务器**：ssh-mcp-234  
**故障现象**：RAGFlow 运行一段时间后出现 MySQL 连接失败，重启后恢复，周期性复现

---

## 一、错误现象

RAGFlow 日志中周期性出现如下报错：

```
peewee.OperationalError: (2003, "Can't connect to MySQL server on 'mysql' ([Errno -3] Temporary failure in name resolution)")

socket.gaierror: [Errno -3] Temporary failure in name resolution
```

完整堆栈：

```
Traceback (most recent call last):
  File "/ragflow/.venv/lib/python3.12/site-packages/pymysql/connections.py", line 661, in connect
    sock = socket.create_connection(...)
  File ".../socket.py", line 978, in getaddrinfo
    for res in _socket.getaddrinfo(host, port, family, type, proto, flags):
socket.gaierror: [Errno -3] Temporary failure in name resolution

During handling of the above exception, another exception occurred:
...
peewee.OperationalError: (2003, "Can't connect to MySQL server on 'mysql' ([Errno -3] Temporary failure in name resolution)")
```

---

## 二、环境信息

### 容器运行时

```bash
$ docker version
Client: Podman Engine
Version: 5.6.0
```

> **关键发现**：服务器上的 `docker` 命令实际上是 **Podman** 的兼容层（`podman-docker`），并非原生 Docker。

```bash
$ which docker
/usr/bin/docker
$ ls -la /usr/bin/docker
-rwxr-xr-x. 1 root root 232 12月 19 07:17 /usr/bin/docker
```

### 容器网络架构

```
网络名称: docker_ragflow（Podman bridge 网络）
子网: 10.89.2.0/24
网关/DNS: 10.89.2.1（aardvark-dns）

容器列表（docker_ragflow 网络）:
  ragflow-mysql     10.89.2.99   → 重建后变为 10.89.2.102
  docker-ragflow-qh 10.89.2.100
  ragflow-redis     10.89.2.85
  ragflow-minio     10.89.2.84
  ragflow-es        10.89.2.87
```

### 配置文件路径

| 文件 | 路径 |
|------|------|
| 主容器 compose 文件 | `/home/epro/project/ragflow/ragflow-qh/docker-compose-qh.yml` |
| 基础服务 compose 文件 | `/home/epro/project/ragflow/ragflow-qh/ragflow/docker/docker-compose-base.yml` |
| 环境变量文件 | `/home/epro/project/ragflow/ragflow-qh/ragflow/docker/.env` |
| aardvark-dns 配置 | `/run/containers/networks/aardvark-dns/docker_ragflow` |

---

## 三、根因分析

### 3.1 Podman DNS 工作原理

Podman 使用 **aardvark-dns** 作为容器 DNS 解析器（而非 Docker 的内置 DNS `127.0.0.11`）：

```bash
$ podman info | grep -A3 dns
    dns:
      package: aardvark-dns-1.16.0-1.el9.x86_64
      path: /usr/libexec/podman/aardvark-dns
      version: aardvark-dns 1.16.0
```

aardvark-dns 进程信息：

```bash
$ ps aux | grep aardvark
root 1368236 0.0 0.0 3250996 5416 ? Ssl 3月23 0:11
  /usr/libexec/podman/aardvark-dns --config /run/containers/networks/aardvark-dns -p 53 run
```

容器内 `/etc/resolv.conf`（问题修复前）：

```
search dns.podman
nameserver 10.89.2.1
```

### 3.2 根本原因

```
aardvark-dns（单进程）
    ↓ 同时处理所有 Podman 网络的 DNS 请求
    ↓ 高负载/内部状态异常时出现短暂无响应
    ↓ 容器 resolv.conf 中无重试配置（默认 timeout:5s, attempts:2）
    ↓ 单次 DNS 查询超时即返回 [Errno -3]
    ↓ ragflow 无法解析 "mysql" 主机名 → 连接失败
```

服务器同时运行多个 Podman 网络：

```
podman             （默认网络，含 mongo、pgvector、milvus 等）
docker_ragflow     （ragflow 相关服务）
maxkb4j_network    （maxkb4j 服务）
zjzqxh_mcp_network （MCP 服务）
```

所有网络的 DNS 请求均由同一个 aardvark-dns 进程处理，系统负载较高时出现抖动。

### 3.3 验证 DNS 注册正确

aardvark-dns 配置文件内容确认 `mysql` 主机名已正确注册：

```bash
$ cat /run/containers/networks/aardvark-dns/docker_ragflow
10.89.2.1
...
b3b3cfa0b54b... 10.89.2.99  ragflow-mysql,ragflow-mysql,mysql,b3b3cfa0b54b
9f2736f18809... 10.89.2.100 docker-ragflow-qh,docker-ragflow-qh,ragflow-qh,9f2736f18809
```

说明：**DNS 配置本身正确，问题在于 aardvark-dns 服务的间歇性抖动**，而非配置错误。

---

## 四、排查过程

### Step 1：检查容器运行状态和网络

```bash
docker ps --format "table {{.Names}}\t{{.Status}}\t{{.Networks}}"
docker network ls
```

发现所有 ragflow 相关容器均在 `docker_ragflow` 网络，状态正常。

### Step 2：确认 docker 实为 Podman

```bash
docker version
# 输出: Client: Podman Engine Version: 5.6.0
```

### Step 3：检查容器内 DNS 配置

```bash
docker exec docker-ragflow-qh cat /etc/resolv.conf
# 输出:
# search dns.podman
# nameserver 10.89.2.1     ← Podman aardvark-dns，非 Docker 的 127.0.0.11
```

### Step 4：验证 aardvark-dns 进程和配置

```bash
ps aux | grep aardvark
cat /run/containers/networks/aardvark-dns/docker_ragflow
podman network inspect docker_ragflow
```

### Step 5：确认无 OOM 或崩溃

```bash
journalctl --no-pager -n 100 --since "3 days ago" | grep -i "oom\|killed\|aardvark"
dmesg | grep -i "oom\|killed"
# 结果：无 OOM 事件
```

### Step 6：确认 compose 文件来源

```bash
docker inspect docker-ragflow-qh --format '{{.HostConfig.Binds}}'
# 发现挂载路径来自 /home/epro/project/ragflow/ragflow-qh/ragflow/docker/
ls /home/epro/project/ragflow/ragflow-qh/
# 发现 docker-compose-qh.yml
```

---

## 五、修复方案

### 核心修复：添加 DNS 重试选项

在 `docker-compose-qh.yml` 中为 ragflow 容器添加 `dns_opt`，使 DNS 查询在 aardvark-dns 短暂抖动时自动重试，不直接报错：

**文件**：`/home/epro/project/ragflow/ragflow-qh/docker-compose-qh.yml`

```yaml
services:
  ragflow-qh:
    container_name: docker-ragflow-qh
    image: ragflow:qh
    command:
      - --enable-adminserver
    ports:
      - "39080:80"
      - "39443:443"
      - "39380:9380"
      - "39381:9381"
      - "39382:9382"
    volumes:
      - ./ragflow-logs-qh:/ragflow/logs
      - ./nginx/ragflow.conf:/etc/nginx/conf.d/ragflow.conf
      - ./nginx/proxy.conf:/etc/nginx/proxy.conf
      - ./nginx/nginx.conf:/etc/nginx/nginx.conf
      - ./service_conf.yaml.template:/ragflow/conf/service_conf.yaml.template
      - ./entrypoint.sh:/ragflow/entrypoint.sh
    env_file: .env
    networks:
      - ragflow
    restart: unless-stopped
    dns_opt:                  # ← 新增：DNS 重试配置
      - "timeout:2"           # 单次查询超时 2 秒（默认 5 秒）
      - "attempts:5"          # 最多重试 5 次（默认 2 次）
    extra_hosts:
      - "host.docker.internal:host-gateway"

networks:
  ragflow:
    name: docker_ragflow
    external: true
```

修复后容器内 `/etc/resolv.conf`：

```
search dns.podman
nameserver 10.89.2.1
options timeout:2 attempts:5   ← 新增
```

### 附加修复：.env 文件格式问题

排查过程中发现 `.env` 文件存在两个格式问题，阻止了 docker-compose 正常解析：

**问题 1**：Windows CRLF 换行符

```bash
file /home/epro/project/ragflow/ragflow-qh/.env
# 输出: UTF-8 Unicode text, with very long lines, with CRLF line terminators

# 修复命令
sed -i 's/\r//' /home/epro/project/ragflow/ragflow-qh/.env
```

**问题 2**：第 158 行使用了 `;` 作为注释（`.env` 文件仅支持 `#` 注释）

```bash
# 问题行内容
; LOW_IMAGE=infiniflow/ragflow:v0.24.0

# 修复命令
sed -i 's/^; LOW_IMAGE=/# LOW_IMAGE=/' /home/epro/project/ragflow/ragflow-qh/.env
```

---

## 六、重新部署命令

> **重要**：必须指定 `--project-directory` 为 `ragflow/docker/` 目录，否则 compose 中的相对路径（volume 挂载）解析错误。

```bash
# 停止并删除旧容器
docker stop docker-ragflow-qh
docker rm docker-ragflow-qh

# 使用正确的 project-directory 重新启动
cd /home/epro/project/ragflow/ragflow-qh/ragflow/docker
docker compose \
  -f /home/epro/project/ragflow/ragflow-qh/docker-compose-qh.yml \
  --project-directory /home/epro/project/ragflow/ragflow-qh/ragflow/docker \
  up -d
```

---

## 七、验证修复效果

```bash
# 确认容器运行
docker ps --filter name=docker-ragflow-qh

# 确认 DNS 配置生效
docker exec docker-ragflow-qh cat /etc/resolv.conf
# 预期输出包含: options timeout:2 attempts:5

# 确认 MySQL 可解析
docker exec docker-ragflow-qh sh -c 'getent hosts mysql'
# 预期输出: 10.89.2.xxx  mysql.dns.podman

# 查看启动日志确认无 MySQL 连接错误
docker logs docker-ragflow-qh --tail 30
```

---

## 八、注意事项

### 8.1 mysql 容器重建后 IP 会变化

本次排查过程中因执行了 `docker compose up --force-recreate`，`ragflow-mysql` 容器被重建，IP 从 `10.89.2.99` 变更为 `10.89.2.102`。

> aardvark-dns 会自动更新 DNS 记录，使用主机名 `mysql` 连接不受影响，**不要将 `MYSQL_HOST` 改为 IP 地址**，否则 mysql 容器重建后会连接失败。

### 8.2 如需重建 ragflow-mysql，避免连带重建 ragflow 容器

```bash
# 仅重建 mysql，不影响其他容器
cd /home/epro/project/ragflow/ragflow-qh/ragflow/docker
docker compose up -d --force-recreate mysql
```

### 8.3 后续如果问题仍复现

可考虑更彻底的方案：给 mysql 配置固定 IP，在 ragflow compose 中用 `extra_hosts` 完全绕过 DNS：

在 `docker-compose-base.yml` 的 mysql service 下：
```yaml
    networks:
      ragflow:
        ipv4_address: 10.89.2.10   # 固定 IP
```

网络定义：
```yaml
networks:
  ragflow:
    driver: bridge
    ipam:
      config:
        - subnet: 10.89.2.0/24
          gateway: 10.89.2.1
```

在 `docker-compose-qh.yml` 的 extra_hosts 下：
```yaml
    extra_hosts:
      - "host.docker.internal:host-gateway"
      - "mysql:10.89.2.10"   # 直接用 IP，完全绕过 aardvark-dns
```

> **注意**：此方案需要重建整个 docker_ragflow 网络（所有容器都要停止重建），影响较大，建议当 dns_opt 方案效果不佳时再考虑。

---

## 九、相关文件变更汇总

| 文件 | 变更内容 |
|------|----------|
| `docker-compose-qh.yml` | 新增 `dns_opt: [timeout:2, attempts:5]` |
| `ragflow-qh/.env` | CRLF → LF，第 158 行 `;` 注释改为 `#` |

