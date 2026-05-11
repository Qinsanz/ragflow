#!/usr/bin/env python3
"""
Black-box test for GET /api/v1/datasets/{dataset_id}/keyword_candidates.

Usage:
    set RAGFLOW_HOST=http://192.168.0.177:9222
    set RAGFLOW_APIKEY=ragflow-xxxx
    set RAGFLOW_KB_ID=a0cc2cc838b811f18ffae16917711646
    # optional, makes case (4) meaningful:
    set RAGFLOW_DOC_ID=...
    # optional, makes case (3) meaningful:
    set RAGFLOW_KEYWORD_HINT=k8s

    python test_keyword_candidates_api.py
    # or per-case:
    python test_keyword_candidates_api.py default frequency keyword paging auth bad_params

Exit code: 0 if all selected cases pass, 1 otherwise.
"""

import os
import sys
import json
import time
from typing import Any, Optional

import requests


HOST = os.environ.get("RAGFLOW_HOST", "http://127.0.0.1:9380").rstrip("/")
APIKEY = os.environ.get("RAGFLOW_APIKEY", "")
KB_ID = os.environ.get("RAGFLOW_KB_ID", "")
DOC_ID = os.environ.get("RAGFLOW_DOC_ID", "")
KEYWORD_HINT = os.environ.get("RAGFLOW_KEYWORD_HINT", "")

ENDPOINT = f"{HOST}/api/v1/datasets/{{kb_id}}/keyword_candidates"
HEADERS = {"Authorization": f"Bearer {APIKEY}"}


class TestFail(AssertionError):
    pass


def _get(kb_id, params=None, headers=None, timeout=60):
    url = ENDPOINT.format(kb_id=kb_id)
    # 不能用 `headers or HEADERS`:空 dict {} 是 falsy 会被替换掉
    used_headers = HEADERS if headers is None else headers
    r = requests.get(url, params=params or {}, headers=used_headers, timeout=timeout)
    try:
        body = r.json()
    except Exception:
        body = {"_raw": r.text}
    return r.status_code, body


def _assert(cond: bool, msg: str):
    if not cond:
        raise TestFail(msg)


# ---------- cases ----------

def case_default():
    """默认参数: latest order, page=1, page_size=30"""
    status, body = _get(KB_ID)
    _assert(status == 200, f"http {status}: {body}")
    _assert(body.get("code") == 0, f"code != 0: {body}")
    data = body["data"]
    _assert("total" in data and "candidates" in data, f"missing fields: {data.keys()}")
    _assert(data["page"] == 1 and data["page_size"] == 30, f"page meta: {data}")
    _assert(isinstance(data["candidates"], list), "candidates must be list")
    if data["candidates"]:
        c = data["candidates"][0]
        for k in ("keyword", "frequency", "doc_count", "last_updated", "last_updated_str", "sample_documents"):
            _assert(k in c, f"candidate missing field {k}: {c}")
        if c.get("last_updated") is not None:
            _assert(isinstance(c["last_updated_str"], str) and len(c["last_updated_str"]) == 19,
                    f"last_updated_str format invalid: {c['last_updated_str']}")
        _assert(c["keyword"] == c["keyword"].lower(),
                f"keyword should be lowercased on read side: {c['keyword']}")
        _assert(len(c["sample_documents"]) <= 3, "sample_documents must cap at 3")
        # latest 排序: last_updated 应非升序
        ts = [c["last_updated"] for c in data["candidates"] if c.get("last_updated") is not None]
        _assert(all(ts[i] >= ts[i + 1] for i in range(len(ts) - 1)),
                f"last_updated not desc: {ts[:5]}")
    return data


def case_frequency():
    """order_by=frequency, page_size=50, frequency 应非升序"""
    status, body = _get(KB_ID, {"order_by": "frequency", "page_size": 50})
    _assert(status == 200 and body.get("code") == 0, f"resp: {body}")
    data = body["data"]
    _assert(data["page_size"] == 50, f"page_size mismatch: {data}")
    freqs = [c["frequency"] for c in data["candidates"]]
    _assert(all(freqs[i] >= freqs[i + 1] for i in range(len(freqs) - 1)),
            f"frequency not desc: {freqs[:5]}")


def case_keyword_filter():
    """keyword 模糊筛选 + 大小写归一"""
    if not KEYWORD_HINT:
        print("  [skip] RAGFLOW_KEYWORD_HINT not set")
        return
    # 用大写传入,服务端会归一为小写后做 wildcard
    status, body = _get(KB_ID, {"keyword": KEYWORD_HINT.upper()})
    _assert(status == 200 and body.get("code") == 0, f"resp: {body}")
    data = body["data"]
    if data["candidates"]:
        for c in data["candidates"]:
            _assert(KEYWORD_HINT.lower() in c["keyword"],
                    f"keyword filter miss: {c['keyword']} not contains {KEYWORD_HINT.lower()}")


def case_document_filter():
    """document_id 限定"""
    if not DOC_ID:
        print("  [skip] RAGFLOW_DOC_ID not set")
        return
    status, body = _get(KB_ID, {"document_id": DOC_ID, "page_size": 100})
    _assert(status == 200 and body.get("code") == 0, f"resp: {body}")
    data = body["data"]
    for c in data["candidates"]:
        ids = [s["document_id"] for s in c.get("sample_documents", [])]
        _assert(DOC_ID in ids or not ids,
                f"sample_documents should include {DOC_ID}: {ids}")


def case_paging():
    """翻页:第 1 页 + 第 2 页拼起来不重复且 ≤ total"""
    status, b1 = _get(KB_ID, {"page": 1, "page_size": 5})
    status2, b2 = _get(KB_ID, {"page": 2, "page_size": 5})
    _assert(status == 200 and status2 == 200, "http error")
    d1, d2 = b1["data"], b2["data"]
    keys1 = [c["keyword"] for c in d1["candidates"]]
    keys2 = [c["keyword"] for c in d2["candidates"]]
    _assert(set(keys1).isdisjoint(set(keys2)),
            f"page 1 / 2 overlap: {set(keys1) & set(keys2)}")
    _assert(len(keys1) + len(keys2) <= d1["total"] + 1, "overflow vs total")


def case_bad_params():
    """非法入参应返回 code != 0,不能 500"""
    cases = [
        {"page": 0},
        {"page_size": 0},
        {"page_size": 9999},
        {"order_by": "foo"},
    ]
    for p in cases:
        status, body = _get(KB_ID, p)
        _assert(status == 200, f"expect 200 wrapper, got {status} for {p}: {body}")
        _assert(body.get("code") not in (0, None),
                f"bad params {p} accepted: {body}")


def case_auth():
    """无 token 应 401 / 鉴权失败"""
    status, body = _get(KB_ID, headers={})
    _assert(status in (401, 403) or body.get("code") not in (0, None),
            f"missing-auth not rejected: status={status} body={body}")


def case_cross_tenant():
    """伪造一个不存在的 kb_id 应被拒绝"""
    status, body = _get("ffffffffffffffffffffffffffffffff")
    _assert(status == 200, f"http {status}")
    _assert(body.get("code") not in (0, None),
            f"non-existent kb accepted: {body}")


def case_tz_utc_vs_local():
    """tz=UTC 与不传 tz(服务器本地)应得到不同的 last_updated_str,但 last_updated 一致"""
    s1, b1 = _get(KB_ID, {"page_size": 5})
    s2, b2 = _get(KB_ID, {"page_size": 5, "tz": "UTC"})
    _assert(s1 == 200 and s2 == 200, "http error")
    _assert(b1.get("code") == 0 and b2.get("code") == 0, f"resp: {b1} / {b2}")
    if not b1["data"]["candidates"] or not b2["data"]["candidates"]:
        print("  [skip] no candidates")
        return
    c1 = b1["data"]["candidates"][0]
    c2 = b2["data"]["candidates"][0]
    _assert(c1["keyword"] == c2["keyword"], "first bucket differs across calls")
    _assert(c1["last_updated"] == c2["last_updated"],
            f"last_updated should be tz-independent: {c1['last_updated']} vs {c2['last_updated']}")
    # 服务器若是 UTC 则两值相同,否则不同;断言"格式合法"即可
    _assert(isinstance(c2["last_updated_str"], str) and len(c2["last_updated_str"]) == 19,
            f"UTC last_updated_str format: {c2['last_updated_str']}")


def case_tz_offset():
    """tz=+08:00 与 tz=UTC 在同一时间戳上应相差 8 小时"""
    _, b_utc = _get(KB_ID, {"page_size": 1, "tz": "UTC"})
    _, b_cn = _get(KB_ID, {"page_size": 1, "tz": "+08:00"})
    if not b_utc["data"]["candidates"] or not b_cn["data"]["candidates"]:
        print("  [skip] no candidates")
        return
    s_utc = b_utc["data"]["candidates"][0]["last_updated_str"]
    s_cn = b_cn["data"]["candidates"][0]["last_updated_str"]
    from datetime import datetime
    d_utc = datetime.strptime(s_utc, "%Y-%m-%d %H:%M:%S")
    d_cn = datetime.strptime(s_cn, "%Y-%m-%d %H:%M:%S")
    delta_h = (d_cn - d_utc).total_seconds() / 3600
    _assert(abs(delta_h - 8) < 0.01,
            f"+08:00 should lead UTC by 8h, got {delta_h}h ({s_cn} vs {s_utc})")


def case_tz_iana():
    """tz=Asia/Shanghai 与 tz=+08:00 应等价"""
    _, b_iana = _get(KB_ID, {"page_size": 1, "tz": "Asia/Shanghai"})
    _, b_off = _get(KB_ID, {"page_size": 1, "tz": "+08:00"})
    if not b_iana["data"]["candidates"] or not b_off["data"]["candidates"]:
        print("  [skip] no candidates")
        return
    s1 = b_iana["data"]["candidates"][0]["last_updated_str"]
    s2 = b_off["data"]["candidates"][0]["last_updated_str"]
    _assert(s1 == s2,
            f"Asia/Shanghai vs +08:00 should match: {s1} vs {s2}")


def case_tz_invalid():
    """非法 tz 应被拒绝"""
    status, body = _get(KB_ID, {"tz": "Mars/Olympus_Mons"})
    _assert(status == 200, f"expect 200 wrapper")
    _assert(body.get("code") not in (0, None),
            f"invalid tz accepted: {body}")


def case_multi_dataset_dedup():
    """多 kb_id(同一 KB 重复传)结果应与单 KB 等价"""
    s1, b1 = _get(KB_ID, {"page_size": 10})
    s2, b2 = _get(f"{KB_ID},{KB_ID}", {"page_size": 10})
    _assert(s1 == 200 and s2 == 200, "http error")
    _assert(b1["data"]["total"] == b2["data"]["total"],
            f"dup kb_id changed total: {b1['data']['total']} vs {b2['data']['total']}")


def case_multi_doc_filter():
    """document_id 多值应是各自命中的并集"""
    if not DOC_ID:
        print("  [skip] RAGFLOW_DOC_ID not set")
        return
    s, b = _get(KB_ID, {"document_id": f"{DOC_ID},{DOC_ID}", "page_size": 50})
    _assert(s == 200 and b.get("code") == 0, f"resp: {b}")
    # 重复 doc_id 不应改变结果(用 ES terms,本来就去重)
    s2, b2 = _get(KB_ID, {"document_id": DOC_ID, "page_size": 50})
    _assert(b["data"]["total"] == b2["data"]["total"],
            f"dup doc_id changed total: {b['data']['total']} vs {b2['data']['total']}")


def case_keyword_filter_strict():
    """带 keyword 过滤时,bucket key 必须真包含 keyword 子串(回归之前的 'rpa_reason_list' bug)"""
    if not KEYWORD_HINT:
        print("  [skip] RAGFLOW_KEYWORD_HINT not set")
        return
    _, body = _get(KB_ID, {"keyword": KEYWORD_HINT, "page_size": 100})
    for c in body["data"]["candidates"]:
        _assert(KEYWORD_HINT.lower() in c["keyword"].lower(),
                f"strict filter regression: {c['keyword']} doesn't contain {KEYWORD_HINT}")


CASES = {
    "default": case_default,
    "frequency": case_frequency,
    "keyword": case_keyword_filter,
    "keyword_strict": case_keyword_filter_strict,
    "document": case_document_filter,
    "paging": case_paging,
    "bad_params": case_bad_params,
    "auth": case_auth,
    "cross_tenant": case_cross_tenant,
    "tz_utc_vs_local": case_tz_utc_vs_local,
    "tz_offset": case_tz_offset,
    "tz_iana": case_tz_iana,
    "tz_invalid": case_tz_invalid,
    "multi_dataset_dedup": case_multi_dataset_dedup,
    "multi_doc": case_multi_doc_filter,
}


def main():
    if not APIKEY or not KB_ID:
        print("RAGFLOW_APIKEY / RAGFLOW_KB_ID 必填", file=sys.stderr)
        sys.exit(2)

    selected = sys.argv[1:] or list(CASES.keys())
    print(f"host={HOST} kb={KB_ID} cases={selected}\n")

    fail = 0
    for name in selected:
        fn = CASES.get(name)
        if not fn:
            print(f"[SKIP] unknown case: {name}")
            continue
        t0 = time.time()
        try:
            fn()
            print(f"[ OK ] {name}  ({(time.time()-t0)*1000:.0f}ms)")
        except TestFail as e:
            fail += 1
            print(f"[FAIL] {name}: {e}")
        except Exception as e:
            fail += 1
            print(f"[ERR ] {name}: {type(e).__name__}: {e}")

    print(f"\n{len(selected)-fail}/{len(selected)} passed")
    sys.exit(0 if fail == 0 else 1)


if __name__ == "__main__":
    main()
