# RAGFlow 知识图谱边 `Weight` 字段说明

> **TL;DR** — Weight 是「这条关系被 LLM 累计认证过的总强度分」。它**不是概率、不是相似度、没有上限**；越大说明这条关系要么单次评分高，要么被多段文本反复印证，对检索是**利好**信号。

---

## 1. 官方权威定义

**Microsoft GraphRAG 官方文档**（RAGFlow 的 GraphRAG 实现直接 fork 自此项目）relationships 表字段说明：

> *Weight of the edge in the graph. This is summed from an LM-derived 'strength' measure for each relationship instance.*
>
> 图中边的权重，由 LLM 对每一次关系出现给出的"强度分"**累加**得到。

抽取阶段 prompt 让 LLM 输出 `relationship_strength`：

> *a numeric score indicating strength of the relationship between the source entity and target entity*

⚠️ **prompt 没有规定上限**。例子里给到 5–9，但模型给 10、14、20 都是合法的——不同模型脾气不同，DeepSeek、Qwen 给 10+ 很常见。

---

## 2. RAGFlow 代码里实际怎么算

| 阶段 | 代码位置 | 行为 |
|---|---|---|
| 单条关系初始 weight | `rag/graphrag/general/index.py:266` | `weight = float(record_attributes[-1]) if is_float_regex(...) else 1.0` 原样收 LLM 给的分，没数字兜底 1.0 |
| 同对实体多 chunk 命中 | `rag/graphrag/general/extractor.py:276` | `weight = sum([edge["weight"] for edge in edges_data])` **累加** |
| 实体合并/规约 | `rag/graphrag/general/extractor.py:311` | `edge0_attrs["weight"] += edge1_attrs["weight"]` 同样 **累加** |

**关键点：全程没有上限、没有归一化、没有平均。**

所以一条 `Weight: 14` 可能是：

1. LLM 一次性给了 14（强关系 + 模型不守 1–10 默认）
2. 两个 chunk 各打 7 累加 → 14
3. 三个 chunk 打 5+5+4 累加 → 14

三种 RAGFlow 不区分。

---

## 3. 怎么判断是「单次给高分」还是「多次累加」

看边记录里两个字段：

- **`source_id`** — 列出贡献该边的所有 chunk id，几个就被印证过几次
- **description 里的 `<SEP>` 分隔符** — summary 之前 description 是 `GRAPH_FIELD_SEP.join(...)` 拼接的，多段拼接后还会再过一次 LLM summary

实战里看一眼描述文字也能判断。比如：

> 球化和石墨化是在重叠温度范围内发生的竞争机制。**球化和石墨化是竞争机制**，球化优先发生在 1025°F 以上……

"球化和石墨化是…竞争机制"句式重复——典型的多 chunk description join + summary 留下的痕迹，基本可以判定是**累加**而非单次高分。

---

## 4. 前端可视化的坑（重要）

`web/src/pages/dataset/knowledge-graph/force-graph.tsx:135`

```ts
lineWidth: Math.min(weight * 4, 8)
```

线宽计算 = `min(weight × 4, 8)`，**封顶 8px**：

| weight | 实际线宽 |
|---|---|
| 1 | 4px |
| 2 | 8px ⬅ 已封顶 |
| 9 | 8px |
| 14 | 8px |

**结论：weight ≥ 2 的边，肉眼粗细一致**。要比较强弱必须 hover 看数字，不能看线粗。

---

## 5. 排序：数字越大 = 权重越高？

**在同一个知识库 + 同一个抽取模型的前提下：✅ 是的，可以这样理解。**

倒序排列就是「这条关系在本库里越被重视/印证」的顺序，RAGFlow 内部 PageRank 排序也用这个数当边权——直觉是对的。

但有几个**例外情况要注意**，跨场景比较时容易踩坑：

| 比较场景 | 能不能直接按 weight 大小排 | 原因 |
|---|---|---|
| 同库 + 同模型抽出来的边互相比 | ✅ 可以 | 尺度一致 |
| 同库不同时间增量抽取 | ⚠️ 偏差 | 老边累加次数多，新边天然偏小 |
| 切换抽取模型后再比 | ❌ 不能直接比 | DeepSeek 偏大、GPT-4 较保守，需重新归一化 |
| 跨知识库比 | ❌ 不能直接比 | 文档量大的库 weight 整体偏高（累加副作用） |
| 当作概率/置信度（0–1） | ❌ 不能 | 没上限，需自己 log 缩放或 min-max 归一化 |

简而言之：**「数字越大权重越高」在本库内成立**；要拿出去和别的库/别的模型比，先做归一化。

---

## 6. 怎么用这个数

| 用途 | 建议 |
|---|---|
| 找重要关系 | ✅ 直接按 weight 倒序排，权威关系会浮上来 |
| 检索排序 | ✅ RAGFlow 内部 PageRank 已经在用，weight 越大优先级越高 |
| 当作概率/置信度 | ❌ 不行，没上限，需自己 log 缩放或 min-max 归一化 |
| 跨知识库比较 | ⚠️ 不可直接比，文档量大的库 weight 整体偏高（累加副作用） |
| 可视化区分强弱 | ⚠️ 前端有显示上限，要靠数字而非粗细 |

---

## 7. 常见疑问

**Q: 看到 weight=14 / 20 这种"超标"数字，要不要修？**
A: 不用。prompt 没有 1–10 的硬约束，且大数字常常来自多 chunk 累加，是关系被反复印证的信号，对检索质量有正向贡献。

**Q: 不同模型抽出来的 weight 能直接比吗？**
A: 不能。每个模型对"强度"的尺度不一样（DeepSeek 偏大、GPT-4 较保守），同一知识库切换模型后 weight 分布会变。要对比建议先做归一化。

**Q: weight=1 是不是就该删？**
A: 别删。可能是 LLM 没给数字走兜底（1.0），也可能就是弱关系。能不能进检索结果是 PageRank + 相似度共同决定的，弱边照样可能在多跳路径里有用。

---

## 参考来源

- [Microsoft GraphRAG 官方文档 — Outputs（relationships.weight 定义）](https://microsoft.github.io/graphrag/index/outputs/)
- [RAGFlow 官方文档 — Construct knowledge graph](https://ragflow.io/docs/construct_knowledge_graph)
- [RAGFlow 官方博客 — How Our GraphRAG Reveals Hidden Relationships](https://ragflow.io/blog/ragflow-support-graphrag)
- [microsoft/graphrag GitHub](https://github.com/microsoft/graphrag)
- 中文实践：[RagFlow 知识图谱实践与优化方案探索（知乎）](https://zhuanlan.zhihu.com/p/1891156928022939096) / [学习 RAGFlow 的知识图谱功能（CSDN）](https://blog.csdn.net/WANGJUNAIJIAO/article/details/149916354)
- 代码佐证：
  - `rag/graphrag/general/graph_prompt.py:24`
  - `rag/graphrag/general/index.py:266`
  - `rag/graphrag/general/extractor.py:276`
  - `rag/graphrag/general/extractor.py:311`
  - `web/src/pages/dataset/knowledge-graph/force-graph.tsx:135`
