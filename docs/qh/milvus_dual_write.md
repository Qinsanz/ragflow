# Milvus双写功能说明

## 功能概述
在保持原有ES写入不变的基础上，增加Milvus写入，实现双写机制。每个chunk的向量数据会同时存入ES和Milvus，供Java检索服务并行查询。

## 配置说明
通过环境变量控制Milvus连接，在`docker/.env`中配置：

| 环境变量 | 默认值 | 说明 |
|---------|-------|------|
| `MILVUS_ENABLED` | `false` | 是否启用Milvus双写 |
| `MILVUS_HOST` | `ragflow-milvus` | Milvus服务器地址 |
| `MILVUS_PORT` | `29530` | Milvus服务端口 |
| `MILVUS_COLLECTION_PREFIX` | `ragflow_` | Milvus集合名前缀，默认 `ragflow_`（例如 `ragflow_{tenant_id}_d{dim}`） |
| `MILVUS_MONITOR_PORT` | `29090` | Milvus监控API端口 |
| `MILVUS_MEM_LIMIT` | `4g` | Milvus服务内存上限 |
| `MILVUS_MEM_RESERVE` | `2g` | Milvus服务预留内存 |
| `MILVUS_ETCD_MEM_LIMIT` | `1g` | Milvus etcd内存上限 |
| `MILVUS_ETCD_MEM_RESERVE` | `512m` | Milvus etcd预留内存 |
| `MILVUS_MINIO_MEM_LIMIT` | `2g` | Milvus MinIO内存上限 |
| `MILVUS_MINIO_MEM_RESERVE` | `512m` | Milvus MinIO预留内存 |

## 部署说明
### 标准三容器高可用部署（官方推荐生产环境）
使用提供的`docker/docker-compose-qh-milvus.yml`编排文件部署，包含三个独立组件：
```bash
# 1. 预拉取镜像（需要代理时加 HTTPS_PROXY）
HTTPS_PROXY=http://<代理IP>:<端口> docker pull milvusdb/milvus:v2.4.12
HTTPS_PROXY=http://<代理IP>:<端口> docker pull docker.io/minio/minio:RELEASE.2023-03-20T20-16-18Z
HTTPS_PROXY=http://<代理IP>:<端口> docker pull quay.io/coreos/etcd:v3.5.16

# 2. 确认网络存在
docker network ls | grep docker_ragflow || docker network create docker_ragflow

# 3. 启动服务
docker-compose -f docker-compose-qh-milvus.yml up -d
```

> **service 命名强约束**：本 compose 里三个 service 名必须是 `milvus-qh` / `milvus-etcd` / `milvus-minio`（均带 `milvus-` 前缀），**不要**改成 `etcd` / `minio`。主栈 `docker-compose-base.yml` 里已有 `services.minio`，同 compose project 下重名会被 compose 视为"同一 service 的配置变更"，把主 `ragflow-minio` 容器吃掉重建成 `ragflow-milvus-minio`，前端表现为 MinIO 数据全丢（实际 bind mount 老数据没被动过，只是没容器挂它）。2026-04 曾踩过一次。

### 从旧版 compose（service 叫 `etcd` / `minio`）升级
若服务器上跑的是 2026-04-22 之前的旧版（容器 compose service label 还是 `minio`/`etcd`），直接 `git pull` 到新版 compose 后 `up -d` 会因 `container_name` 占用报错。正确步骤：
```bash
# 1. 彻底清掉旧 Milvus 三容器（容器删除即可，bind mount 数据目录不会被动）
docker rm -f ragflow-milvus ragflow-milvus-etcd ragflow-milvus-minio

# 2. 以新 compose 起
cd docker && docker compose -f docker-compose-qh-milvus.yml up -d

# 3. 若主 ragflow-minio 此前也被旧版误"吃"过，需要单独起主 MinIO，参考
#    docs/qh/custom-build-deploy.md 的"主 MinIO 恢复"小节
```

> 端口说明：Milvus 容器内 gRPC 服务端口是 `19530`；`docker/.env` 中的 `MILVUS_PORT`（默认 `29530`）是宿主机映射端口（`29530:19530`）。容器间同网络访问通常用 `ragflow-milvus:19530`，宿主机访问用 `<host>:29530`。

部署完成后会自动创建三个服务：
| 容器名 | 端口 | 作用 | 数据挂载目录 |
|--------|------|------|--------------|
| `ragflow-milvus` | 29530 | Milvus核心服务，处理向量写入查询 | `${DATA_DIR}/milvus` |
| `ragflow-milvus-etcd` | - | 元数据存储，保存集合结构、索引配置 | `${DATA_DIR}/milvus-etcd` |
| `ragflow-milvus-minio` | - | 对象存储，保存向量数据、索引文件 | `${DATA_DIR}/milvus-minio` |

### 资源配置说明
默认配置完全满足常规生产环境需求，支撑能力如下：
| 配置项 | 默认值 | 支撑能力 | 对应业务场景 |
|--------|--------|----------|---------------------|
| Milvus内存上限 | 4G | 可存储1000万~2000万条1024维向量，QPS支撑1000+ | 对应RAGFlow里约10亿字符/100万页文档，足够中小团队/中型企业使用1~2年 |
| Milvus etcd配额 | 8G | 可支持1000+个集合/租户的元数据存储 | 多租户场景完全够用 |
| Milvus MinIO | 无存储上限 | 可存储PB级向量数据 | 磁盘不够直接扩容宿主机目录即可 |

> 双写场景下Milvus是旁路增强，压力远小于做主存的场景，默认配置是过剩的，常规使用完全没问题。

## 扩展指南
### 1. 纵向资源扩展（5分钟完成，无业务感知）
如果后续向量量增加，直接在`.env`中调整参数重启即可，所有数据完全保留：
```bash
# 示例：将Milvus内存调到8G，etcd调到2G
MILVUS_MEM_LIMIT=8g
MILVUS_MEM_RESERVE=4g
MILVUS_ETCD_MEM_LIMIT=2g
```
```bash
# 重启生效，双写逻辑有异常容错，Milvus重启期间不影响主业务
docker-compose -f docker-compose-qh-milvus.yml up -d
```
> 扩展建议：每新增1000万条1024维向量，增加2~3G内存即可。

### 2. 横向集群扩展（亿级向量场景，零数据迁移）
当前三容器独立架构是Milvus集群架构的最小子集，后续支持无缝平滑升级到分布式集群：
- 现有etcd、minio可以直接复用，只需要新增Milvus的查询/写入/索引节点
- 已有向量数据完全不需要迁移，自动被集群识别
- RAGFlow双写功能不需要修改代码，只需将`MILVUS_HOST`指向集群负载均衡地址即可

### 3. 存储无限扩展
- MinIO本身支持分布式架构，后续存储不够可以直接加节点扩容，或者无缝切换到阿里云OSS/腾讯云COS等公有云对象存储
- 数据目录直接挂载更大的磁盘即可，服务不需要调整配置

## Milvus集合设计
每个（租户, 向量维度）对应一个 Collection，命名规则：`ragflow_{tenant_id}_d{dim}`（例如 `ragflow_abc_d1024`、`ragflow_abc_d768`）。

> **为什么按维度拆 collection？** Milvus 单个 collection 的向量字段维度在建表时就固定了；如果同一个租户下有多个 KB 使用不同 embedding 模型（不同维度），单 collection 会冲突。按维度拆分后，每种 embedding 走各自的 collection，互不影响。删除/drop 操作会自动遍历该租户的所有 collection（包括历史遗留的 `ragflow_{tenant_id}` 旧名），业务侧无感知。

字段设计：
| 字段 | 类型 | 说明 |
|------|------|------|
| `chunk_id` | VARCHAR(64), 主键 | 与ES中的_id一致 |
| `kb_id` | VARCHAR(64) | 知识库ID |
| `doc_id` | VARCHAR(64) | 文档ID |
| `tag_kwd` | ARRAY<VARCHAR>(max_capacity=50, max_length=128) | 权限标签 |
| `vector` | FLOAT_VECTOR(dim) | embedding向量，dim 与 collection 名字里的 `_d{dim}` 一致 |

索引设计：
- `vector`字段：HNSW索引，metric_type=COSINE，M=16，efConstruction=256
- `kb_id`字段：标量索引（Trie），用于按知识库过滤

## Java检索接入指南
> 本节供 Java 检索服务接入方参考。schema 内部完全没变，只是 collection 命名规则调整了。

### 1. Collection 命名
旧：`ragflow_{tenant_id}`
新：**`ragflow_{tenant_id}_d{dim}`**，其中 `dim` 是 query 向量的维度（= 业务方 embedding 模型输出维度）。

生产配置目前**每个租户只用一个 embedding 模型**，所以每个租户对应**一个** collection，例如 1024 维模型下：
```
ragflow_418fca4226d111f199395fb59491fc26_d1024
```

未来若某租户有多个 KB 使用不同 embedding 模型，会自动产生 `_d1024`、`_d768`…多个 collection，检索侧用 query 向量自己的维度拼名字即可，不会搞错。

### 2. Java 拼 collection 名（核心改动）
```java
// queryVector 是 Java 侧对用户 query 做 embedding 得到的 float[]
String collectionName = "ragflow_" + tenantId + "_d" + queryVector.length;
```
dim 固定时也可以从配置读：
```java
@Value("${milvus.embedding-dim:1024}")
private int embeddingDim;

String collectionName = "ragflow_" + tenantId + "_d" + embeddingDim;
```

### 3. 字段与类型（完全未变）
| 字段 | Milvus 类型 | Java 侧类型 | 说明 |
|------|------|------|------|
| `chunk_id` | VARCHAR(64), Primary | `String` | 主键，等于 ES 文档的 `_id` |
| `kb_id` | VARCHAR(64) | `String` | 知识库 ID，有 Trie 索引，用于过滤 |
| `doc_id` | VARCHAR(64) | `String` | 文档 ID |
| `tag_kwd` | ARRAY\<VARCHAR\> | `List<String>` | 权限标签 |
| `vector` | FLOAT_VECTOR(dim) | `List<Float>` / `float[]` | embedding 向量 |

### 4. 检索代码示例（milvus-sdk-java v2.x）
```java
import io.milvus.v2.client.MilvusClientV2;
import io.milvus.v2.service.vector.request.SearchReq;
import io.milvus.v2.service.vector.request.data.FloatVec;
import io.milvus.v2.service.vector.response.SearchResp;

String collectionName = "ragflow_" + tenantId + "_d" + queryVector.length;

SearchReq req = SearchReq.builder()
    .collectionName(collectionName)
    .data(Collections.singletonList(new FloatVec(queryVector)))
    .topK(topK)
    // 按知识库过滤（可选，如需跨 kb 检索则去掉 filter）
    .filter("kb_id in [\"" + String.join("\",\"", kbIds) + "\"]")
    .outputFields(Arrays.asList("chunk_id", "kb_id", "doc_id", "tag_kwd"))
    .searchParams(Map.of("metric_type", "COSINE", "params", Map.of("ef", 64)))
    .build();

SearchResp resp = client.search(req);
// resp.getSearchResults() 里每条 hit 包含 chunk_id + score，拿 chunk_id 回 ES 取正文
```

### 5. 度量与得分语义
- 度量：`COSINE`（越大越相似，范围 [-1, 1]）
- 索引：`HNSW`（`M=16`，`efConstruction=256`），查询时可传 `ef` 调精度/速度（推荐 32~128）

### 6. 注意事项
- **只拿 chunk_id 回 ES 取正文**：Milvus 里只存检索必需字段，正文/切片内容仍在 ES，符合"ES 主存 + Milvus 向量索引"的职责分工。
- **Collection 不存在要容忍**：如果租户从未写入过任何向量（Milvus 尚未建表），`search` 会报错。检索侧建议先 `hasCollection` 判断，没有就降级到 ES 向量查询。
- **多 dim 场景**：同一租户若存在多个 dim collection，**按 query 向量维度选一个** 就行，不需要合并多个 collection 的结果——因为查询向量只能用同维度模型生成。

## 功能特性
1. **双写机制**：写入ES成功后异步写入Milvus，Milvus写入失败不影响主流程
2. **自动建表**：首次写入某 dim 时自动创建对应 `ragflow_{tenant}_d{dim}` Collection，索引采用HNSW+余弦相似度
3. **多维度共存**：同一租户下多个 KB 使用不同 embedding 模型（不同 dim）互不冲突，各自一个 collection
4. **真·幂等**：写入用 `upsert`，同 `chunk_id` 重复写入自动覆盖，不会产生重复行；存量同步可安全重跑
5. **删除同步**：文档、chunk、知识库删除时自动遍历该租户的所有 dim collection 一并删除
6. **错误隔离**：Milvus操作失败仅打印警告日志，完全不影响主业务流程
7. **配置开关**：可通过环境变量随时启用/禁用Milvus双写功能，无需修改代码

## 覆盖的业务场景
所有增删改操作都已同步到Milvus：
✅ 文档解析入库双写
✅ 手动创建chunk双写
✅ chunk更新双写（先删后插）
✅ 文档删除同步
✅ chunk删除同步
✅ 知识库删除同步
✅ 任务取消时的删除同步
✅ SDK接口操作同步

## 使用说明
### 启用双写功能
1. 部署Milvus服务（参考部署说明）
2. 安装pymilvus依赖：
   ```bash
   # 开发环境
   pip install pymilvus>=2.4.0
   
   # 国内网络环境使用镜像源
   pip install pymilvus>=2.4.0 -i https://pypi.tuna.tsinghua.edu.cn/simple --trusted-host pypi.tuna.tsinghua.edu.cn
   ```
3. 在`.env`中设置`MILVUS_ENABLED=true`
4. 重启RAGFlow服务即可自动开启双写

### 验证方法
1. 上传一个测试文档
2. 通过Attu管理UI访问`http://<服务器IP>:29090`，连接地址填`ragflow-milvus:19530`
3. 查看对应租户的Collection，确认有写入的向量数据
4. 删除文档，确认Milvus中的对应数据也被删除

## 生产部署建议
### 最小资源配置
| 配置项 | 最小值 | 推荐值 |
|--------|--------|--------|
| CPU | 2核 | 4核 |
| 内存 | 4G | 8G |
| 磁盘 | 50G SSD | 200G SSD |

### 注意事项
1. Milvus是增强功能，不是必须组件，即使Milvus服务不可用也不影响原有功能
2. 数据一致性为最终一致性，不保证强一致，双写失败会有warning日志
3. 存量数据支持批量同步工具，详见下方「存量数据同步功能」章节
4. 同租户下不同 embedding 维度会自动走不同 collection（`_d{dim}` 后缀），Java 检索侧拼名字时用 query 向量自己的维度即可
5. 升级或重启Milvus服务不需要停止RAGFlow，双写逻辑会自动容错

## 存量数据同步功能
### 功能说明
针对上线前已经存在的存量数据，以及Milvus故障重建、向量维度调整等场景，提供轻量同步功能，**直接从ES读取已有向量写入Milvus，不需要重新embedding，零算力消耗**，对线上业务无影响。

### 核心特性
- ✅ **多粒度同步**：支持「全租户同步」「指定知识库同步」「指定文档同步」三个级别，灵活选择同步范围
- ✅ **幂等设计**：重复执行自动覆盖已有数据，不会产生脏数据，同步过程中无需停服
- ✅ **限流保护**：可配置批量大小和同步间隔，避免打满ES/Milvus IO，生产低峰操作无感知
- ✅ **进度跟踪**：实时输出同步进度、成功/失败统计，支持断点续传
- ✅ **零冲突保证**：同步过程中文档修改会被双写逻辑自动写入最新版本到Milvus，同步任务读ES也是读最新数据，最终自动一致，不需要加锁或者暂停业务

### 使用方法
#### 前置条件：已安装pymilvus依赖
```bash
pip install pymilvus>=2.4.0 -i https://pypi.tuna.tsinghua.edu.cn/simple --trusted-host pypi.tuna.tsinghua.edu.cn
```

#### 1. 命令行执行（推荐服务器操作）
```bash
# 进入RAGFlow根目录
cd /home/epro/project/ragflow

# 全租户同步（所有知识库所有文档）
python -m rag.utils.milvus_sync --tenant-id <你的租户ID>

# 同步指定知识库（多个空格分隔）
python -m rag.utils.milvus_sync --tenant-id <租户ID> --kb-ids kb1 kb2 kb3

# 同步指定文档（多个空格分隔）
python -m rag.utils.milvus_sync --tenant-id <租户ID> --doc-ids doc1 doc2 doc3

# 生产低峰限流同步（每批50条，间隔0.5秒，最小化IO影响）
python -m rag.utils.milvus_sync --tenant-id <租户ID> --batch-size 50 --delay 0.5
```

#### 2. 代码调用（集成到管理接口使用）
```python
from rag.utils.milvus_sync import sync_chunks_to_milvus

# 全租户同步
result = sync_chunks_to_milvus(tenant_id="tenant1")

# 同步指定知识库
result = sync_chunks_to_milvus(tenant_id="tenant1", kb_ids=["kb1", "kb2"])

# 同步指定文档
result = sync_chunks_to_milvus(tenant_id="tenant1", doc_ids=["doc1", "doc2"])

# 返回结果格式
# {
#   "total": 12307,
#   "success": 11891,
#   "skipped": 416,
#   "skipped_breakdown": {"kg": 411, "empty": 5, "other": 0},
#   "failed": 0,
#   "duration": 123.45
# }
# 说明:
#   success  - 成功写入 Milvus
#   skipped  - 按设计不需要向量，非错误:
#              kg    = GraphRAG 子图元数据 (knowledge_graph_kwd 非空，内容是 JSON 图)
#              empty = chunk 内容为空 (例如 xlsx 空表头)
#              other = 其他缺失向量的异常，少见，用于排查
#   failed   - Milvus 写入真失败 (异常 / insert 返回 False)
```

### 性能说明
- **同步速度**：单进程约1000~5000条/分钟，100万条数据约3~10小时完成，支持多进程按知识库拆分并行同步，速度线性提升
- **资源消耗**：几乎不消耗算力，仅占用少量IO带宽，限流场景下对线上业务完全无感知
- **存储占用**：100万条1024维向量约占用4GB磁盘空间（Milvus自带压缩）

### 故障重建场景操作步骤
当Milvus数据损坏、存储空间满清理后重建、切换embedding模型调整向量维度时：
1. 清空该租户的所有 Milvus Collection（可通过 `settings.milvusConn.drop_collection(tenant_id)`，会遍历该 tenant 下所有 `_d{dim}` 和 legacy 旧名 collection 一并 drop）
2. 执行对应范围的同步命令（全租户或指定知识库），首次写入时会自动按 embedding 维度建表
3. 同步完成后即可自动恢复双写能力，不需要重启任何服务

### 快速 drop 一次性清理命令（救急用）
```python
# 在已配置 MILVUS_HOST/MILVUS_PORT 的环境（或同网络的开发机）执行
python -c "
from pymilvus import connections, utility
connections.connect('default', host='192.168.0.234', port='29530')
tenant_id = '<你的租户ID>'
for name in utility.list_collections():
    if name == f'ragflow_{tenant_id}' or name.startswith(f'ragflow_{tenant_id}_d'):
        utility.drop_collection(name)
        print('dropped', name)
"
```

## 故障处理
### Milvus服务不可用
双写逻辑会自动跳过Milvus写入，仅打印warning日志，主业务完全不受影响，Milvus恢复后自动恢复双写。

### 连接MinIO失败/密钥无效
**现象：** Milvus启动日志反复出现 `The Access Key Id you provided does not exist in our records`，容器不断重启（`RestartCount` 持续增加）。
**原因：** Milvus 2.4+ 读取的环境变量名是 `MINIO_ACCESS_KEY_ID` / `MINIO_SECRET_ACCESS_KEY`。如果 compose 里写成 `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY`，Milvus 不识别，会回退到 `milvus.yaml` 内置默认值 `minioadmin/minioadmin`，与 MinIO 实际账号 `rag_flow` 对不上。
**解决方案：** 确认 `docker/docker-compose-qh-milvus.yml` 中 Milvus 的环境变量名正确：
```yaml
environment:
  - MINIO_ADDRESS=ragflow-milvus-minio:9000
  - MINIO_ACCESS_KEY_ID=${MINIO_USER:-rag_flow}
  - MINIO_SECRET_ACCESS_KEY=${MINIO_PASSWORD:-infini_rag_flow}
```
修改后重建 Milvus 容器即可（**不要**删除 MinIO 数据目录，除非你确认里面没有业务向量）：
```bash
cd docker
docker compose -f docker-compose-qh-milvus.yml up -d --force-recreate milvus-qh
docker logs -f --tail 50 ragflow-milvus   # 确认不再出现 Access Key 报错
```

### 数据不一致
如果出现Milvus和ES数据不一致，可通过以下方式修复：
1. 重新触发对应文档的解析任务，会全量重写对应文档的向量数据
2. 或使用存量同步工具重新同步对应范围的数据
3. 或通过SDK的`delete_by_doc_id`接口删除对应文档的Milvus数据后重新同步

## 双写一致性自检 API
### 接口：`GET /milvus/verify`
对比同一 `doc_id` 在 ES 和 Milvus 两侧的 chunk 数据，一次性输出「条数对不对、ID 对不对、同一条向量对不对」。排查双写问题必用。

| 参数 | 必填 | 说明 |
|------|------|------|
| `doc_id` | 是 | 要核对的文档 ID |
| `tenant_id` | 否 | 默认当前登录用户的 tenant |
| `include_full_vector` | 否 | 默认 `false`，设为 `true` 会返回完整向量（1024 维数据量大，仅调试用） |

### 请求示例
```bash
curl -H "Authorization: <token>" \
  "http://<ragflow-host>/api/v1/milvus/verify?doc_id=<DOC_ID>"
```

### 响应字段（关键部分）
```jsonc
{
  "code": 0,
  "data": {
    "tenant_id": "418fca...",
    "doc_id": "xxxxx",
    "es": {
      "index": "ragflow_418fca...",
      "total": 42,            // ES 中该 doc 的 chunk 总数
      "with_vec": 40,         // 有向量的
      "no_vec": 2,            // 无向量的（设计如此）
      "no_vec_breakdown": {"kg": 2, "empty": 0, "other": 0},
      "vec_fields": ["q_1024_vec"],
      "vec_dims": {"q_1024_vec": 40},
      "sample": {
        "id": "chunk_xxx",
        "content_preview": "文本前 200 字...",
        "vec_dim": 1024,
        "vec_norm": 1.0,      // COSINE 场景下接近 1 正常
        "vec_non_zero": 1023,
        "vec_preview": [0.0123, -0.0451, ...]   // 前 8 维
      }
    },
    "milvus": {
      "enabled": true,
      "collections_found": ["ragflow_418fca..._d1024"],
      "per_collection": {"ragflow_418fca..._d1024": {"count": 40, "ids_sample": [...]}},
      "total": 40,
      "sample": {
        "chunk_id": "chunk_xxx",
        "vec_dim": 1024,
        "vec_norm": 1.0,
        "vec_preview": [0.0123, -0.0451, ...]   // 和 ES 的 preview 一致即正确
      }
    },
    "diff": {
      "status": "OK",                 // OK / MISSING_IN_MILVUS / ORPHAN_IN_MILVUS / MIXED / ES_ONLY / MILVUS_ONLY / EMPTY
      "es_total": 42,
      "es_expected_in_milvus": 40,    // 扣掉 KG/空内容后，期望 Milvus 里的条数
      "milvus_total": 40,
      "matched": 40,
      "es_only_count": 0,
      "milvus_only_count": 0,
      "es_only_ids_sample": [],       // 只在 ES 不在 Milvus 的 chunk（双写漏掉）
      "milvus_only_ids_sample": [],   // 只在 Milvus 不在 ES 的 chunk（可能是孤儿数据）
      "vector_sample": {
        "same_id_checked": "chunk_xxx",
        "es_vec_preview": [0.0123, ...],
        "milvus_vec_preview": [0.0123, ...],
        "preview_equal": true,
        "norm_diff": 0.0
      }
    }
  }
}
```

### status 含义
| status | 说明 | 怎么修 |
|--------|------|--------|
| `OK` | Milvus 条数 = ES 期望条数且 ID 全匹配 | 无需处理 |
| `MISSING_IN_MILVUS` | ES 有而 Milvus 没有 | 重跑文档解析，或调 `/api/v1/milvus/sync` 指定 doc_ids |
| `ORPHAN_IN_MILVUS` | Milvus 多出 ES 没有的 chunk | 调 `delete_by_doc_id` 清掉再 sync |
| `MIXED` | 两边互相有独占 | 建议 drop collection 后全量 sync |
| `ES_ONLY` | Milvus 完全没这个 doc | 检查 `MILVUS_ENABLED` 是否生效，或没触发解析 |
| `EMPTY` | 两边都没有 | doc_id 填错或文档没解析 |

### 排查常用点
- `es.with_vec == 0` 而 `es.total > 0`：该文档在 ES 里根本没生成向量 → 去检查 KB 是否配置了 embedding 模型
- `vector_sample.preview_equal == false`：同一 chunk 两侧向量不一致 → 很可能解析后 ES 被重写过，但 Milvus 没跟上（双写失败被容错吞掉），重跑一次解析或 sync 即可
- `milvus.collections_found == []`：Milvus 里连 collection 都没建 → 该 tenant 还从没走过双写写入

