# RAGFlow 镜像瘦身 / 发版优化方案

**日期**: 2026-05-12
**状态**: 待办，下次发版优化时执行
**当前情况**: `docker save` 压缩后约 3GB，基本满足现有更新需求；瘦身后可以进一步降低拷贝成本。

---

## 一、背景

测试环境可以直接拉代码打包；发布环境无法拉外网，目前走 `docker save` → scp → `docker load`，压缩后约 3GB。

讨论过的方向：
1. **镜像瘦身**（本文档主线）
2. 私有 registry 增量推送 —— 网络拓扑可行（开发→发布单向连通即可），但首次仍需推 8GB，且当前 3GB 拷贝已可接受，暂不实施
3. bind mount 源码 —— 紧急修补可考虑，业务代码更新只需 git diff

---

## 二、8GB 镜像组成估算

基于 `Dockerfile` 解读：

| 层 | 大小估算 | 是否运行期必需 |
|---|---|---|
| `.venv`（torch / onnxruntime / transformers 等） | 3-4GB | 必需，可瘦 |
| **texlive**（全套 LaTeX） | **~1.5GB** | ⚠ 大概率不需要 |
| **Rust 工具链 + build-essential + dev 头文件** | **~800MB** | ❌ 构建期才用 |
| DeepDoc 模型 + text_concat_xgb | ~1GB | 必需 |
| `default-jdk`（含 JDK） | ~500MB | 可换 JRE |
| Chrome + chromedriver | ~400MB | ⚠ 看是否真用 selenium |
| nltk_data / Tika jar / 字体 / 其他 | ~400MB | 必需 |

---

## 三、必做三项（确认能省 ~2.5GB，零风险）

### 1. Rust + build-essential + dev 头文件移出 production stage（省 ~800MB）

Dockerfile 第 105-118 行在 `base` stage 装 Rust；`base` 同时是 builder 和 production 的父，所以 cargo/rustc 跑进了生产镜像。dev 头文件（`libpython3-dev libgtk-4-1 libgbm-dev`）同理。

**改法**: 拆 stage —— `base` 只装运行期最小依赖；`builder` 在 base 之上加 Rust + dev 头文件用于编译 wheel；`production` 直接从 `base` 起，只拷 `.venv`，不带 builder 的工具链。

### 2. `default-jdk` → `default-jre-headless`（省 ~300MB）

Dockerfile 第 47 行 `apt install -y default-jdk` 改成 `default-jre-headless`。Tika 只需要 JRE 跑 server，不需要 JDK。

### 3. 砍 texlive（省 ~1.5GB） ⚠ 需先确认

Dockerfile 第 54 行 `apt install -y texlive` 是 LaTeX 全家桶。先确认使用情况：

```bash
docker exec docker-ragflow-qh bash -c "which pdflatex && grep -rn 'pdflatex\|texlive\|subprocess.*latex' /ragflow/api /ragflow/rag /ragflow/agent 2>/dev/null | head"
```

- 没结果 → 直接删 texlive 行
- 有 → 换 `texlive-base + texlive-latex-recommended`（~300MB）
- 极端不需要 → 留 `pdflatex` 单独包

---

## 四、可选三项（再省 ~1.5GB，要确认场景）

### 4. Chrome + chromedriver（省 ~400MB）

Dockerfile 第 140-147 行装 Chrome。selenium 抓 JS 渲染网页用。确认：

```bash
grep -rn 'selenium\|webdriver\|chromedriver' /ragflow/api /ragflow/rag /ragflow/agent | head
```

没实际调用就删 chrome 那两层。

### 5. PyTorch CPU-only 版本（省 ~1GB，前提是不用 GPU）

`torch` 默认包含 CUDA 库。CPU 推理环境可切：

```toml
# pyproject.toml
[[tool.uv.index]]
name = "pytorch-cpu"
url = "https://download.pytorch.org/whl/cpu"
explicit = true

[tool.uv.sources]
torch = { index = "pytorch-cpu" }
```

### 6. `.venv` 内部清理（省 ~300MB）

builder 拷贝 `.venv` 前加：

```dockerfile
RUN find /ragflow/.venv -depth \
        \( -type d -name "__pycache__" -o -type d -name "tests" -o -type d -name "test" \
           -o -name "*.pyc" -o -name "*.pyo" \) -exec rm -rf {} + 2>/dev/null || true
RUN find /ragflow/.venv -name "*.so" -exec strip --strip-unneeded {} + 2>/dev/null || true
```

---

## 五、动手前先跑的体检脚本

```bash
# 看每层多大
docker history ragflow:qh --no-trunc --format "table {{.Size}}\t{{.CreatedBy}}" | head -30

# 进容器看磁盘大头
docker exec docker-ragflow-qh bash -c "
  du -sh /ragflow/.venv /ragflow/rag/res /usr/share/texlive /opt/chrome /usr/lib/jvm /root/.cargo /usr/local/cargo 2>/dev/null | sort -h
"
```

**预期效果**: 必做三项完 ~6GB；加可选三项 ~3-4GB（save 压缩后可降到 1-2GB 以内）。

---

## 六、发版方式横向对比

| 方式 | 首次传输 | 后续传输（只改代码） | 备注 |
|---|---|---|---|
| `docker save / load`（当前） | 8GB（压缩 ~3GB） | 每次全量 8GB | 简单 |
| 私有 registry push/pull | 8GB | ~50MB（只传变化层） | 利用 layer 复用 |
| bind mount 源码 + restart | 8GB（镜像首发） | ~10MB（git diff） | `uv.lock` 变了仍需重建 |

**网络拓扑约束**: 开发环境可连发布环境，发布环境连不进开发环境 —— 这个方向**正好适配 registry**（registry 部署在发布侧、开发侧主动 push，单向连通即可）。但当前 3GB 拷贝可以接受，暂不搭建。

---

## 七、推荐执行顺序

1. 跑体检脚本，确认每块实际占用
2. 必做第 1 + 2 步（Rust 移出 + JDK→JRE），稳省 ~1.1GB，零风险
3. grep 确认 texlive / chrome 没用 → 砍掉
4. CPU 环境切 torch-cpu
5. `.venv` 清理收尾
6. 瘦身后再评估是否搭私库

---

## 相关文件

- `D:\ragflow\Dockerfile`
- `D:\ragflow\docker\docker-compose-qh.yml`
