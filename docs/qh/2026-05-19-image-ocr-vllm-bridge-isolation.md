# ragflow 容器 → vllm 网络隔离 — 图片 OCR 超时

> 日期: 2026-05-19
> 状态: 🟡 未修复 (独立 ticket, 跟 2026-05-19 milvus 切换无关)
> 业务影响: 图片解析 (`parser_id=picture`) 5 秒超时; 文字 PDF/Word + 检索功能完全 OK
> 关联: [`2026-05-18-es-milvus-upgrade-runbook.md`](2026-05-18-es-milvus-upgrade-runbook.md) (今天发现这个问题, 但不是 milvus 切换引入的)

---

## 1. 现象

业务侧上传图片 (如 `25825433_2.jpg`, 60KB 日式园林无字图), 触发 ragflow `picture` parser, **5 秒后 timeout 失败**:

```
15:45:50 Task has been received.
15:45:51 Page(1~100000001): Finish OCR: ( ...)
15:45:51 Page(1~100000001): Use CV LLM to describe the picture.
15:45:56 Page(1~100000001): [ERROR]Request timed out.
15:45:56 Page(1~100000001): No chunk built from 25825433_2.jpg
```

错误链路 (ragflow log):
```
ConnectTimeoutError: Connection to 192.168.2.158 timed out. (connect timeout=60)
```

**ragflow 容器从内部 connect `192.168.2.158:7863` 完全连不通 TCP**, 60 秒超时 (业务侧 ragflow `cv_model.py` timeout 设的 5 秒, 5 秒后失败汇报)。

---

## 2. 根因

ragflow 容器是 **docker_ragflow bridge** 网络, qthink 是 **host** 网络。

```bash
docker inspect qthink --format '{{.HostConfig.NetworkMode}}'
# host

docker inspect docker-ragflow-qh --format '{{.HostConfig.NetworkMode}}'
# docker_ragflow
```

verify:
```bash
docker exec qthink sh -c 'timeout 3 bash -c "</dev/tcp/192.168.2.158/7863" && echo OK || echo FAIL'
# qthink: TCP 7863 OK

docker exec docker-ragflow-qh sh -c 'timeout 3 bash -c "</dev/tcp/192.168.2.158/7863" && echo OK || echo FAIL'
# ragflow: TCP 7863 FAIL

# 而且 ragflow 容器试 docker bridge gateway 也 FAIL:
docker exec docker-ragflow-qh sh -c 'timeout 3 bash -c "</dev/tcp/172.22.0.1/7863" && echo OK || echo FAIL'
# FAIL

docker exec docker-ragflow-qh sh -c 'timeout 3 bash -c "</dev/tcp/host.docker.internal/7863" && echo OK || echo FAIL'
# FAIL (host.docker.internal 解析到 172.17.0.1 默认 docker0 gateway)
```

**vllm 服务本身健康**:
- 监听 `0.0.0.0:7863-7867` ✅
- 宿主机 `curl http://localhost:7863/v1/models` 7ms 返回 200 ✅
- qthink 容器 (host 网络) 直连 `192.168.2.158:7863` 完全通 ✅

**只有 ragflow 容器 (bridge 网络) 出不去**。

---

## 3. 网络拓扑

```
234 宿主机 (192.168.0.234)
├─ 网卡 ens15f3 (192.168.2.158)  ← vllm 监听 0.0.0.0:7862-7867
├─ docker0 bridge (172.17.0.1)
├─ br-39747b128856 → docker_ragflow bridge (172.22.0.1/16)
│   └─ docker-ragflow-qh (172.22.0.7)  ← 这个出不去 192.168.2.158
├─ qthink (host network, 跟宿主机共享 stack)  ← 这个通
└─ 多个 docker bridge (172.17/18/19/20/21/23/24)
```

**ragflow 容器试任何 host IP (192.168.2.158, 172.22.0.1, 172.17.0.1) 上的 7863 端口都 FAIL** — 不是单个 IP 路由问题, 是**整体阻断**。

---

## 4. 历史: 这个问题切换前就存在

- vllm 服务地址 `192.168.2.158` 是 234 第二个网卡 IP, **不是默认网卡** (上次 `hostname -I` 没显示出来, 用 `ip -4 addr show` 才看到)
- qthink 一直用 host 网络, 跑了 16h 没问题, 所以业务一直"看起来 OK"
- ragflow 业务侧大部分文字解析不调用 vllm (用嵌入模型 tei, 走 docker 网络容器名), 所以也"看起来 OK"
- 今天测试纯图片解析才暴露: ragflow 调 vllm CV LLM 是个之前没真正跑通过的链路

---

## 5. 排查方向 (待修复)

### 5.1 验证宿主机本身能否访问 docker bridge IP

```bash
# 宿主机直接 curl docker_ragflow bridge gateway
for ip in 127.0.0.1 172.22.0.1 172.17.0.1 192.168.2.158; do
  echo -n "$ip:7863  "
  curl -s -m 3 -o /dev/null -w "http=%{http_code} time=%{time_total}\n" \
    http://$ip:7863/v1/models -H "Authorization: Bearer xdGA5AeUbCNtXQN4" 2>&1
done
```

- 如果**所有 IP 都从宿主机 OK** → vllm 监听对的, 是 docker bridge 出网被 firewall 阻断
- 如果**只有 127.0.0.1 OK** → vllm 实际只 bind 到 lo, 需要重启 vllm 加 `--host 0.0.0.0`

### 5.2 看 host iptables / firewall

```bash
ufw status
iptables -L INPUT -n -v 2>&1 | head -30
iptables -L FORWARD -n -v 2>&1 | head -30
iptables -L DOCKER-USER -n -v 2>&1
```

可能的真凶:
- `DOCKER-USER` 链有 DROP 规则阻断 bridge → host:7863
- 宿主机 `ufw` 或 `firewalld` 默认阻断 docker bridge 流量

### 5.3 候选修复 (待评估)

**方案 A: 加 iptables 白名单** (最小侵入)

```bash
# 允许 docker_ragflow bridge (172.22.0.0/16) 访问 vllm 端口 7862-7867
for p in 7862 7863 7864 7865 7866 7867; do
  iptables -I DOCKER-USER -s 172.22.0.0/16 -p tcp --dport $p -j ACCEPT
done
# 持久化 (Ubuntu)
iptables-save > /etc/iptables/rules.v4
```

⚠️ 需要 `dst` 是宿主机 IP, 不是容器内部 IP. 验证规则写法。

**方案 B: ragflow 改 host 网络** (跟 qthink 一样)

- 影响大, 需要把 docker-compose-qh.yml 改 network_mode: host
- ragflow 不能用容器名 (ragflow-milvus-v2 等), 要全部改 IP / host.docker.internal
- ragflow 跟 mysql / es01 / redis 等都通过容器名连接 (service_conf.yaml), 全部要改
- 工作量大, 不推荐

**方案 C: 把 vllm 也 docker 化, 加入 docker_ragflow 网络**

- vllm 是 python 直跑, docker 化需要重新 build
- 8 个 GPU, 每个 vllm 实例独立, docker 化后端口/资源管理复杂
- 也不推荐

**方案 D: ragflow LLM api_base 改成 ragflow 能访问的 URL** (但目前所有 host IP 都不通, 这条路也走不通除非先解决 §5.2 firewall)

---

## 6. 临时处置

**业务侧**:
- 图片解析功能暂时不可用 (5 秒超时)
- 用户上传图片走 picture parser 会失败, 但**不影响**:
  - 文字 PDF / Word / Excel 解析 (走 deepdoc, 不调 vllm CV LLM)
  - 检索 / 对话 (走 milvus + ES, 不调 vllm)
  - milvus 切换主线 100% 完成

**优先级**: P2 — 业务核心功能没断, 图片 OCR 是次要场景, 可以等修。

---

## 7. 怎么处理

1. 先做 §5.1 + §5.2 诊断, 确认根因 (firewall 还是路由)
2. 优先尝试 §5.3 方案 A (iptables 白名单)
3. 验证修复后业务侧重新触发图片解析, 看是否能成功
4. 如果 A 不行, 再评估 B/C/D

---

## 8. 关联日志样本

ragflow 容器内 python 测试 (从容器内访问 192.168.2.158:7863):

```python
import requests, time
start = time.time()
try:
    r = requests.post('http://192.168.2.158:7863/v1/chat/completions',
        headers={'Authorization': 'Bearer xdGA5AeUbCNtXQN4'},
        json={...}, timeout=60)
except requests.exceptions.ConnectTimeout as e:
    print(f'time={time.time()-start:.1f}s ConnectTimeout: {e}')
# 输出: time=60.0s ConnectTimeout: ...
```

对应 stack:
```
urllib3.exceptions.ConnectTimeoutError:
  Connection to 192.168.2.158 timed out. (connect timeout=60)
```
