"""
verify_doc_filter.py
批量验证 /v1/document/list 和 /v1/document/filter 接口的筛选行为是否一致。

使用场景: get_by_kb_id 重构后, 验证各种 tag/customer_tag/ext 筛选组合,
list 返回的总数应该跟 filter 侧栏给出的数字对得上。

可选触发 /v1/document/refresh_doc_fields 先回刷 has_user_tags 物化字段。

用法:
  python scripts/verify_doc_filter.py \
      --base http://192.168.0.177:9222 \
      --kb-id e2349626371b11f18ffae16917711646 \
      --token "ImU3ZjQxMDNl..." \
      --cookie "token-admin=...; token-user=...; session=..." \
      [--refresh]   # 测试前先刷物化字段
"""
import argparse
import json
import sys
from urllib import request, error


def fetch(url, body, headers, method="POST"):
    """Send request, return (status, json_body)"""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = request.Request(url, data=data, method=method, headers=headers)
    try:
        with request.urlopen(req, timeout=120) as resp:
            text = resp.read().decode("utf-8", "replace")
            return resp.status, json.loads(text) if text else {}
    except error.HTTPError as e:
        text = e.read().decode("utf-8", "replace") if hasattr(e, "read") else str(e)
        try:
            body = json.loads(text)
        except Exception:
            body = {"_raw": text[:500]}
        return e.code, body
    except Exception as e:
        return -1, {"_error": str(e)}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", required=True)
    ap.add_argument("--kb-id", required=True)
    ap.add_argument("--token", required=True, help="Authorization 头的值 (不要带 Bearer)")
    ap.add_argument("--cookie", default="")
    ap.add_argument("--refresh", action="store_true", help="测试前先调 /refresh_doc_fields 把 has_user_tags 刷一遍")
    args = ap.parse_args()

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json;charset=UTF-8",
        "Authorization": args.token,
    }
    if args.cookie:
        headers["Cookie"] = args.cookie

    base = args.base.rstrip("/")
    list_url    = f"{base}/v1/document/list?kb_id={args.kb_id}&keywords=&page_size=3&page=1"
    filter_url  = f"{base}/v1/document/filter"
    refresh_url = f"{base}/api/v1/maintenance/refresh_doc_fields_has_user_tags"

    # --- step 0: 可选 refresh ---
    if args.refresh:
        print("[0/3] POST refresh_doc_fields ...")
        status, rdata = fetch(refresh_url, {"kb_id": args.kb_id}, headers)
        print(f"  status={status}, body={json.dumps(rdata, ensure_ascii=False)[:200]}")
        print()

    # --- step 1: filter 侧栏官方计数 ---
    print(f"[1/3] POST filter counts ...")
    status, fdata = fetch(filter_url, {"kb_id": args.kb_id, "keywords": ""}, headers)
    if status != 200:
        print(f"  filter 接口 {status}: {fdata}")
        sys.exit(2)

    # 响应结构: {data: {total: N, filter: {empty_tags: {count: M}, ...}}}
    d = fdata.get("data") or {}
    total = d.get("total")
    f = d.get("filter") or {}
    empty_tags_cnt = (f.get("empty_tags") or {}).get("count")
    nonempty_tags  = (f.get("non_empty_tags") or {}).get("count")
    empty_ctags    = (f.get("empty_customer_tags") or {}).get("count")
    nonempty_ctags = (f.get("non_empty_customer_tags") or {}).get("count")
    empty_ext      = (f.get("empty_ext") or {}).get("count")
    nonempty_ext   = (f.get("non_empty_ext") or {}).get("count")
    tags_counter   = f.get("tags", {}) or {}
    ctags_counter  = f.get("customer_tags", {}) or {}

    print(f"  total                       : {total}")
    print(f"  empty_tags / non_empty_tags : {empty_tags_cnt} / {nonempty_tags}  (sum={(empty_tags_cnt or 0) + (nonempty_tags or 0)})")
    print(f"  empty_ctags / non_empty_ctags: {empty_ctags} / {nonempty_ctags}  (sum={(empty_ctags or 0) + (nonempty_ctags or 0)})")
    print(f"  empty_ext / non_empty_ext   : {empty_ext} / {nonempty_ext}  (sum={(empty_ext or 0) + (nonempty_ext or 0)})")
    if tags_counter:
        print(f"  tags 分布 (top 10):")
        for t, c in sorted(tags_counter.items(), key=lambda x: -x[1])[:10]:
            print(f"    {t!r:<60s} : {c}")
    print()

    # --- step 2: 看一份 list 响应里的 has_user_tags 物化字段是否在返回里 ---
    print(f"[2/3] sample list 响应里 has_user_tags 字段:")
    status, ldata = fetch(list_url, {}, headers)
    if status == 200:
        d = ldata.get("data") or {}
        sample_docs = d.get("docs", [])[:3]
        for doc in sample_docs:
            tags = doc.get("tags", [])
            print(f"  doc {doc.get('id')[:12]}...  has_user_tags={doc.get('has_user_tags')}  tags={tags}")
    print()

    # --- step 3: 跑各种筛选组合,对比 list 返回的 total ---
    print(f"[3/3] 比对 list 接口各种筛选 ...")
    print()
    cases = [
        ("无筛选 (基线)",                {}, total),
        ("has_empty_tags=true",          {"has_empty_tags": True}, empty_tags_cnt),
        ("has_non_empty_tags=true",      {"has_non_empty_tags": True}, nonempty_tags),
        ("has_empty_customer_tags",      {"has_empty_customer_tags": True}, empty_ctags),
        ("has_non_empty_customer_tags",  {"has_non_empty_customer_tags": True}, nonempty_ctags),
        ("has_empty_ext=true",           {"has_empty_ext": True}, empty_ext),
        ("has_non_empty_ext=true",       {"has_non_empty_ext": True}, nonempty_ext),
    ]
    top_tags = [t for t, _ in sorted(tags_counter.items(), key=lambda x: -x[1])[:2] if t]
    if top_tags:
        cases.append((
            f"tags IN [{top_tags[0]!r}]",
            {"tags": [top_tags[0]]},
            tags_counter[top_tags[0]],
        ))
    top_ctags = [t for t, _ in sorted(ctags_counter.items(), key=lambda x: -x[1])[:1] if t]
    if top_ctags:
        cases.append((
            f"customer_tags IN [{top_ctags[0]!r}]",
            {"customer_tags": [top_ctags[0]]},
            ctags_counter[top_ctags[0]],
        ))

    pass_count = 0
    fail_count = 0
    print(f"{'Case':<55s} {'expect':>8s} {'actual':>8s} {'verdict':>10s}")
    print("-" * 87)
    for name, body_extra, expect in cases:
        body = {
            "return_empty_metadata": False,
            "tags": [],
            "has_empty_tags": False,
            "has_non_empty_tags": False,
            "customer_tags": [],
            "has_empty_customer_tags": False,
            "has_non_empty_customer_tags": False,
            **body_extra,
        }
        status, ldata = fetch(list_url, body, headers)
        if status != 200:
            actual = f"HTTP{status}"
            verdict = "ERROR"
            fail_count += 1
        else:
            d = ldata.get("data") or {}
            actual = d.get("total")
            if expect is None:
                verdict = "?"
            elif actual == expect:
                verdict = "OK"
                pass_count += 1
            else:
                verdict = "MISMATCH"
                fail_count += 1
        print(f"{name:<55s} {str(expect):>8s} {str(actual):>8s} {verdict:>10s}")

    print()
    print(f"summary: {pass_count} pass, {fail_count} fail / mismatch")
    sys.exit(0 if fail_count == 0 else 1)


if __name__ == "__main__":
    main()
