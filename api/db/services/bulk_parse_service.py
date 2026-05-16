#
#  Copyright 2025 The InfiniFlow Authors. All Rights Reserved.
#  Licensed under the Apache License, Version 2.0 (the "License");
#
"""
批量解析编排器 (qh-fork 2026-05-16)

按 batch 分组排队解析 doc,前批完成才推下一批,避免一次性灌满 OCR 队列。

设计:
- 全局只允许 1 个 KB 在跑(跨 KB 排队,提示用户去暂停)
- 同一 KB 只能 1 个 active job (重复提交直接返回当前 job)
- 状态全存 Redis (ragflow REDIS_CONN, 跟 task queue 同一套), 不进 MySQL
- 推进逻辑由 task_executor 的 bulk_parse_orchestrator 异步驱动 (本文件只提供 SDK)

Redis key 设计:
  bulk_parse:global_active                → kb_id (当前活跃 KB,全局互斥)
  bulk_parse:queue                        → list,等待 KB 队列 [kb_id, ...]
  bulk_parse:{kb_id}:active               → job_id (KB 级互斥)
  bulk_parse:{kb_id}:{job_id}             → JSON job state
  bulk_parse:{kb_id}:{job_id}:lock        → orchestrator 推进锁 (SETNX EX 30)
"""

import json
import logging
import time
import uuid

from common.constants import TaskStatus
from rag.utils.redis_conn import REDIS_CONN

GLOBAL_ACTIVE_KEY = "bulk_parse:global_active"
GLOBAL_QUEUE_KEY = "bulk_parse:global_queue"
JOB_STATE_TTL = 86400  # 24h: 活跃 (queued/running) job 保留时长
SHORT_TTL = 3600       # 1h:  终态 (done/stopped) job, 让 UI 短期能查最近完成状态后清理


def _kb_active_key(kb_id: str) -> str:
    return f"bulk_parse:{kb_id}:active"


def _job_key(kb_id: str, job_id: str) -> str:
    return f"bulk_parse:{kb_id}:{job_id}"


def _job_lock_key(kb_id: str, job_id: str) -> str:
    return f"bulk_parse:{kb_id}:{job_id}:lock"


def get_global_active_kb() -> str:
    """全局当前活跃的 KB (None 表示没有 KB 在批量解析)。"""
    v = REDIS_CONN.get(GLOBAL_ACTIVE_KEY)
    if not v:
        return None
    return v.decode() if isinstance(v, bytes) else v


def get_global_queue() -> list:
    """全局等待队列里的 KB 列表 (按提交顺序)。"""
    try:
        items = REDIS_CONN.REDIS.lrange(GLOBAL_QUEUE_KEY, 0, -1) or []
        return [x.decode() if isinstance(x, bytes) else x for x in items]
    except Exception as e:
        logging.warning(f"bulk_parse get_global_queue: {e}")
        return []


def get_kb_active_job(kb_id: str) -> str:
    """KB 当前活跃 job_id (None 表示空闲)。"""
    v = REDIS_CONN.get(_kb_active_key(kb_id))
    if not v:
        return None
    return v.decode() if isinstance(v, bytes) else v


def get_job(kb_id: str, job_id: str) -> dict:
    """读 job 完整状态。"""
    v = REDIS_CONN.get(_job_key(kb_id, job_id))
    if not v:
        return None
    if isinstance(v, bytes):
        v = v.decode()
    try:
        return json.loads(v)
    except Exception as e:
        logging.warning(f"bulk_parse get_job parse failed: {e}")
        return None


def save_job(kb_id: str, job_id: str, job: dict, ttl: int = None) -> None:
    """
    写 job 状态,带 TTL。
    - active (queued/running): JOB_STATE_TTL 24h
    - terminal (done/stopped): SHORT_TTL 1h, 避免 redis 堆冷数据
    """
    if ttl is None:
        ttl = SHORT_TTL if job.get("status") in ("done", "stopped") else JOB_STATE_TTL
    REDIS_CONN.REDIS.set(_job_key(kb_id, job_id), json.dumps(job), ex=ttl)


def create_job(kb_id: str, doc_ids: list, batch_size: int, user_id: str) -> dict:
    """
    创建批量解析 job,返回 job state dict。

    返回字段:
      job_id, kb_id, user_id, created_at, batch_size, batches (list of list of doc_id),
      current_batch (int), total, done, failed, status (queued/running/done/stopped/error),
      queue_position (全局排队位置, 0=正在跑)
    """
    if not doc_ids:
        raise ValueError("doc_ids 不能为空")
    if batch_size < 1 or batch_size > 50:
        raise ValueError("batch_size 必须在 1-50 之间")

    # KB 互斥检查
    existing_job_id = get_kb_active_job(kb_id)
    if existing_job_id:
        existing = get_job(kb_id, existing_job_id)
        if existing and existing.get("status") in ("queued", "running"):
            raise RuntimeError(f"当前 KB 已有进行中的批量任务 (job_id={existing_job_id}), 请先停止或等待完成")

    # 分批
    batches = [doc_ids[i:i + batch_size] for i in range(0, len(doc_ids), batch_size)]

    job_id = uuid.uuid4().hex[:12]
    now_ts = int(time.time())

    # 决定初始状态:全局活跃为空 → 立即 running,否则进队列
    global_active = get_global_active_kb()
    if not global_active:
        status = "running"
        queue_position = 0
        REDIS_CONN.REDIS.set(GLOBAL_ACTIVE_KEY, kb_id)
    else:
        status = "queued"
        # 加入全局队列尾部, 算位置
        REDIS_CONN.REDIS.rpush(GLOBAL_QUEUE_KEY, kb_id)
        queue_position = len(get_global_queue())

    job = {
        "job_id": job_id,
        "kb_id": kb_id,
        "user_id": user_id,
        "created_at": now_ts,
        "updated_at": now_ts,
        "batch_size": batch_size,
        "batches": batches,
        "current_batch": 0,
        "total": len(doc_ids),
        "done": 0,
        "failed": 0,
        "cancelled": 0,
        "status": status,
        "queue_position": queue_position,
        "last_error": None,
    }
    save_job(kb_id, job_id, job)
    REDIS_CONN.REDIS.set(_kb_active_key(kb_id), job_id, ex=JOB_STATE_TTL)
    logging.info(f"[bulk_parse] created job kb={kb_id} job={job_id} total={len(doc_ids)} batches={len(batches)} status={status}")
    return job


def stop_job(kb_id: str, job_id: str = None) -> dict:
    """
    停止 KB 的批量任务。
    - 把当前批次的 doc 全部 cancel (run='2')
    - 清队列里待处理批次
    - 释放全局活跃锁, 推进队列下一个 KB
    返回:{cancelled_pending_docs, cancelled_current_batch_docs, job_id, next_kb}
    """
    # 找 job_id (caller 没传就读 active)
    if not job_id:
        job_id = get_kb_active_job(kb_id)
    if not job_id:
        return {"cancelled_pending_docs": 0, "cancelled_current_batch_docs": 0, "job_id": None, "next_kb": None}

    job = get_job(kb_id, job_id)
    if not job:
        return {"cancelled_pending_docs": 0, "cancelled_current_batch_docs": 0, "job_id": job_id, "next_kb": None}

    if job.get("status") in ("done", "stopped"):
        # 已经停了, 幂等返回
        return {"cancelled_pending_docs": 0, "cancelled_current_batch_docs": 0, "job_id": job_id, "next_kb": None}

    # 收集待 cancel 的 doc:当前批 + 未派发批次
    current_idx = job.get("current_batch", 0)
    pending_doc_ids = []
    for batch_docs in job.get("batches", [])[current_idx + 1:]:
        pending_doc_ids.extend(batch_docs)

    current_batch_docs = job.get("batches", [])[current_idx] if current_idx < len(job.get("batches", [])) else []

    # 标记 stopped
    job["status"] = "stopped"
    job["updated_at"] = int(time.time())
    save_job(kb_id, job_id, job)

    # 清 KB active key
    REDIS_CONN.REDIS.delete(_kb_active_key(kb_id))

    # 处理全局活跃 / 等待队列:
    #  - 如果 stop 的是全局活跃 KB → 释放 global_active + promote 队列下一个
    #  - 如果 stop 的是等待队列里的 KB → 仅从 queue 移除它,不动 global_active
    was_global_active = get_global_active_kb() == kb_id
    next_kb = None
    if was_global_active:
        REDIS_CONN.REDIS.delete(GLOBAL_ACTIVE_KEY)
        next_kb = _promote_next_kb_in_queue()
    else:
        # 从全局队列里移除自己 (LREM count=0 删所有匹配项)
        try:
            REDIS_CONN.REDIS.lrem(GLOBAL_QUEUE_KEY, 0, kb_id)
        except Exception as e:
            logging.warning(f"[bulk_parse] lrem queue {kb_id} failed: {e}")

    logging.info(f"[bulk_parse] stopped job kb={kb_id} job={job_id} pending={len(pending_doc_ids)} current_batch_size={len(current_batch_docs)} next_kb={next_kb}")
    return {
        "cancelled_pending_docs": len(pending_doc_ids),
        "cancelled_current_batch_docs": len(current_batch_docs),
        "current_batch_doc_ids": current_batch_docs,
        "pending_doc_ids": pending_doc_ids,
        "job_id": job_id,
        "next_kb": next_kb,
    }


def _promote_next_kb_in_queue() -> str:
    """全局活跃 KB 退出时, 从等待队列里 pop 下一个 KB 设为活跃, 返回它的 kb_id。"""
    try:
        next_raw = REDIS_CONN.REDIS.lpop(GLOBAL_QUEUE_KEY)
        if not next_raw:
            return None
        next_kb = next_raw.decode() if isinstance(next_raw, bytes) else next_raw
        REDIS_CONN.REDIS.set(GLOBAL_ACTIVE_KEY, next_kb)

        # 把 next_kb 的 active job 状态从 queued 改 running
        next_job_id = get_kb_active_job(next_kb)
        if next_job_id:
            next_job = get_job(next_kb, next_job_id)
            if next_job and next_job.get("status") == "queued":
                next_job["status"] = "running"
                next_job["queue_position"] = 0
                next_job["updated_at"] = int(time.time())
                save_job(next_kb, next_job_id, next_job)
        return next_kb
    except Exception as e:
        logging.warning(f"[bulk_parse] promote next kb failed: {e}")
        return None


def list_all_active_kbs() -> list:
    """qh-fork(2026-05-16): 列出所有当前有 active job 的 KB,
    给 /bulk_parse/cancel_all 紧急灭火接口枚举用。"""
    try:
        keys = REDIS_CONN.REDIS.keys("bulk_parse:*:active") or []
        out = []
        for k in keys:
            k = k.decode() if isinstance(k, bytes) else k
            # bulk_parse:{kb_id}:active
            parts = k.split(":")
            if len(parts) == 3 and parts[0] == "bulk_parse" and parts[2] == "active":
                out.append(parts[1])
        return out
    except Exception as e:
        logging.warning(f"[bulk_parse] list_all_active_kbs failed: {e}")
        return []


def get_kb_status(kb_id: str) -> dict:
    """前端轮询用 — 返回当前 KB 的 active job 状态 + 全局排队信息。"""
    job_id = get_kb_active_job(kb_id)
    if not job_id:
        return {
            "has_active_job": False,
            "global_active_kb": get_global_active_kb(),
            "global_queue": get_global_queue(),
        }
    job = get_job(kb_id, job_id)
    if not job:
        return {
            "has_active_job": False,
            "global_active_kb": get_global_active_kb(),
            "global_queue": get_global_queue(),
        }

    # 重算 queue_position (可能上游 KB 完成时位置变了)
    if job.get("status") == "queued":
        try:
            queue = get_global_queue()
            job["queue_position"] = queue.index(kb_id) + 1 if kb_id in queue else 0
        except Exception:
            pass

    return {
        "has_active_job": True,
        "global_active_kb": get_global_active_kb(),
        "global_queue": get_global_queue(),
        "job": job,
    }
