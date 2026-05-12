"""
fix_milvus_d4096_delete.py
补救 switch_embedding_model 残留的 Milvus 旧维度 collection 清理。

报错原因:
  Milvus 2.4 要求 collection 必须先 load() 到内存才能 delete,而 ragflow 的
  _delete_by_expr 没有 load 这一步 (common/doc_store/milvus_conn.py:598)。
  对于从未被读写过的 collection (比如旧 d4096),delete 就会报
    code=101 collection not loaded

本脚本做的事:
  1. 找到该 tenant 下所有 _d{dim} collection
  2. 对每个 collection 先 load() 再按 kb_id 删
  3. 报告每个 collection 删了多少条

不会动 KB 配置 / document 表 / ES — 那些 switch_embedding_model 已经搞定。
"""
import argparse
import logging
import sys
import time

from common import settings as ragflow_settings
from pymilvus import Collection, utility

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("fix-milvus")


def parse_args():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tenant-id", required=True)
    ap.add_argument("--kb-ids", required=True, help="逗号分隔的 kb_id 列表")
    ap.add_argument("--dry-run", action="store_true")
    return ap.parse_args()


def main():
    args = parse_args()
    ragflow_settings.init_settings()

    m = ragflow_settings.milvusConn
    if not m or not getattr(m, "enabled", False):
        print("[ERR]","Milvus 连接未启用")
        sys.exit(2)
    m._ensure_connected()

    kb_ids = [s.strip() for s in args.kb_ids.split(",") if s.strip()]
    tenant_id = args.tenant_id

    # 找出该 tenant 下所有相关 collection
    collections = m._list_tenant_collections(tenant_id)
    print(f"tenant={tenant_id} 下找到 {len(collections)} 个 collection: {collections}")

    if not collections:
        print("没有 collection,什么也不用做")
        return

    for cname in collections:
        if not utility.has_collection(cname, using=m.alias):
            print("[WARN]",f"  {cname} 不存在,跳过")
            continue

        col = Collection(cname, using=m.alias)

        # load
        print(f"  [{cname}] loading ...")
        try:
            col.load()
            # load() 是异步的,等一下确保完成
            for _ in range(30):
                state = utility.load_state(cname, using=m.alias)
                if str(state).endswith("Loaded"):
                    break
                time.sleep(1)
        except Exception as e:
            print("[ERR]",f"  [{cname}] load 失败: {e}")
            continue

        before = col.num_entities
        print(f"  [{cname}] 当前 entities={before}")

        if args.dry_run:
            print(f"  [{cname}] DRY-RUN,跳过 delete")
            continue

        total_deleted = 0
        for kb_id in kb_ids:
            try:
                expr = f'kb_id == "{kb_id}"'
                res = col.delete(expr)
                n = res.delete_count if hasattr(res, "delete_count") else 0
                print(f"  [{cname}] kb={kb_id} 删除 {n} 条")
                total_deleted += n
            except Exception as e:
                print("[ERR]",f"  [{cname}] kb={kb_id} delete 失败: {e}")

        # flush 让删除立刻生效
        try:
            col.flush()
        except Exception:
            pass

        after = col.num_entities
        print(f"  [{cname}] 完成: 删除 {total_deleted} 条, entities {before} -> {after}")

    print()
    print("=== 完成 ===")
    print("如果 _d4096 collection 现在 num_entities=0 且不再使用,可以手动 drop:")
    print("  from pymilvus import utility")
    print(f"  utility.drop_collection('ragflow_{tenant_id}_d4096', using=...)")
    print("(留着也行,空 collection 不占资源)")


if __name__ == "__main__":
    main()
