"""
switch_embedding_model.py
切换 KB 的 embedding 模型 + 清掉 ES/Milvus 双写的旧向量。

**不动的东西**:document 表 (文件列表)、task 表、MinIO 里的原始文件,
              都保持原样。改完后去 UI 点"全部解析",ragflow 自带的
              clear_chunk_num_when_rerun 会自动归零 chunk_num/删 task,
              然后用新模型重新生成 chunk + 向量。

必须在 ragflow-server 容器里跑:
  docker cp scripts/switch_embedding_model.py ragflow-server:/ragflow/switch_embedding_model.py
  docker exec -it ragflow-server python /ragflow/switch_embedding_model.py \
    --kb-ids facee27c4ad011f1b64309feed90b974,3e9833be4ad111f1b64309feed90b974,485c10aa4ad111f1b64309feed90b974 \
    --embd-id text-embedding-v4 \
    --factory Tongyi-Qianwen \
    --dry-run

确认数字 OK 后去掉 --dry-run 真跑。
"""
import argparse
import logging
import sys
from datetime import datetime

# ragflow 自己的初始化路径,容器内 /ragflow 已经在 PYTHONPATH。
# 注意:只 import common.settings (api/settings.py 是空的) — 跟 api/ragflow_server.py 保持一致。
from common import settings as ragflow_settings
from rag.nlp import search
# 仅 import,不调用 init_database_tables — 那个会触发 migrate_db 的 ALTER TABLE
from api.db.db_models import DB, Knowledgebase, Document, TenantLLM
from api.db.services.knowledgebase_service import KnowledgebaseService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("switch-embd")


def parse_args():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--kb-ids", required=True, help="逗号分隔的 kb_id 列表")
    ap.add_argument("--embd-id", required=True, help="新 embedding 模型 llm_name,例如 text-embedding-v4")
    ap.add_argument("--factory", required=True, help="模型 factory,例如 Tongyi-Qianwen")
    ap.add_argument("--tenant-embd-id", type=int, default=None,
                    help="可选: tenant_llm.id;不传就按 (tenant_id, factory, llm_name) 自动找")
    ap.add_argument("--dry-run", action="store_true", help="只打印要做的操作,不写库不删向量")
    ap.add_argument("--yes", action="store_true", help="跳过交互确认")
    return ap.parse_args()


def main():
    args = parse_args()
    # 触发 docStoreConn / milvusConn 初始化 (DB 在 import db_models 时已建好连接)
    ragflow_settings.init_settings()

    docStoreConn = ragflow_settings.docStoreConn
    milvusConn = getattr(ragflow_settings, "milvusConn", None)

    kb_ids = [s.strip() for s in args.kb_ids.split(",") if s.strip()]
    if not kb_ids:
        log.error("--kb-ids 解析为空")
        sys.exit(2)

    # --- 1. 校验 KB 都存在,并且属于同一个 tenant ---
    kbs = []
    for kid in kb_ids:
        ok, kb = KnowledgebaseService.get_by_id(kid)
        if not ok:
            log.error(f"KB {kid} 不存在")
            sys.exit(2)
        kbs.append(kb)

    tenants = {kb.tenant_id for kb in kbs}
    if len(tenants) != 1:
        log.error(f"KB 跨 tenant: {tenants},请按 tenant 拆开跑")
        sys.exit(2)
    tenant_id = tenants.pop()
    log.info(f"tenant_id={tenant_id}, kb 数量={len(kbs)}")

    # --- 2. 找到 / 校验 tenant_embd_id ---
    if args.tenant_embd_id:
        tllm = TenantLLM.get_or_none(TenantLLM.id == args.tenant_embd_id)
        if not tllm:
            log.error(f"tenant_llm.id={args.tenant_embd_id} 不存在")
            sys.exit(2)
    else:
        tllm = TenantLLM.get_or_none(
            (TenantLLM.tenant_id == tenant_id)
            & (TenantLLM.llm_factory == args.factory)
            & (TenantLLM.llm_name == args.embd_id)
        )
        if not tllm:
            log.error(
                f"tenant_llm 里找不到 (tenant={tenant_id}, factory={args.factory}, "
                f"llm_name={args.embd_id});请先在 UI / SQL 里添加这个模型"
            )
            sys.exit(2)
    new_embd_id = f"{args.embd_id}@{args.factory}"
    log.info(f"new embd_id='{new_embd_id}', tenant_embd_id={tllm.id}")

    # --- 3. 统计 doc 数 (只用来展示,脚本不会动 doc 表) ---
    summary = []
    for kb in kbs:
        doc_cnt = Document.select().where(Document.kb_id == kb.id).count()
        summary.append((kb, doc_cnt))
        log.info(f"  KB {kb.id} ({kb.name}): docs={doc_cnt}, "
                 f"old embd_id={kb.embd_id}")

    print()
    print("=== 即将执行 ===")
    for kb, dc in summary:
        print(f"  - KB {kb.id} '{kb.name}'")
        print(f"      ES delete    : index=ragflow_{tenant_id}, kb_id={kb.id}  (清掉 {dc} 个 doc 的 chunk)")
        print(f"      Milvus delete: delete_by_kb_id (跨所有 d{{dim}} collection)")
        print(f"      KB.embd_id   : {kb.embd_id}  ->  {new_embd_id}")
        print(f"      KB.tenant_embd_id: {kb.tenant_embd_id}  ->  {tllm.id}")
    print("不会动: document 表 / task 表 / MinIO 文件")
    print()

    if args.dry_run:
        log.info("[DRY RUN] 未做任何修改。去掉 --dry-run 真跑。")
        return

    if not args.yes:
        ans = input("确认执行? 输入 yes 回车: ").strip()
        if ans != "yes":
            log.info("abort")
            return

    # --- 4. 真干 ---
    ts_ms = int(datetime.now().timestamp() * 1000)
    ts_dt = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    for kb, _ in summary:
        idx_nm = search.index_name(kb.tenant_id)
        log.info(f"[{kb.id}] 删 ES chunk in {idx_nm} ...")
        try:
            docStoreConn.delete({"kb_id": kb.id}, idx_nm, kb.id)
        except Exception as e:
            log.error(f"  ES delete 失败: {e}")

        if milvusConn and getattr(milvusConn, "enabled", False):
            log.info(f"[{kb.id}] 删 Milvus chunk ...")
            try:
                deleted = milvusConn.delete_by_kb_id(kb.tenant_id, kb.id)
                log.info(f"  Milvus 删除: {deleted}")
            except Exception as e:
                log.error(f"  Milvus delete 失败: {e}")
        else:
            log.info("Milvus 连接未启用,跳过")

        n_kb = (Knowledgebase
                .update(embd_id=new_embd_id,
                        tenant_embd_id=tllm.id,
                        update_time=ts_ms,
                        update_date=ts_dt)
                .where(Knowledgebase.id == kb.id)
                .execute())
        log.info(f"[{kb.id}] KB 配置已更新 ({n_kb} 行)")

    print()
    print("=== 完成 ===")
    print("下一步:")
    print("  1. 去 UI 每个 KB 选中所有文档点 \"重新解析\";或调 API:")
    print("     POST /v1/document/run  body={\"doc_ids\":[...], \"run\":\"1\", \"delete\":true}")
    print("     (delete=true 会触发 clear_chunk_num_when_rerun 自动归零 chunk_num/删 task)")
    print("  2. worker 会用新模型 (text-embedding-v4, dim=1024) 重新生成 chunk + 向量,")
    print("     Milvus 会自动建一个新的 ragflow_<tenant>_d1024 collection。")
    print()
    print("注: KB.chunk_num/token_num 的统计会在重新解析时由 increment_chunk_num 累加,")
    print("    所以解析完成前 UI 上的 chunk 数会显示为旧值,完成后才会刷新。")


if __name__ == "__main__":
    try:
        main()
    finally:
        try:
            DB.close()
        except Exception:
            pass
