export interface ITestRetrievalRequestBody {
  question: string;
  similarity_threshold: number;
  vector_similarity_weight: number;
  rerank_id?: string;
  top_k?: number;
  use_kg?: boolean;
  highlight?: boolean;
  kb_id?: string[];
  tags?: string[];
  // 客户标签过滤 — 后端 /chunk/retrieval_test 接受 customer_tags 入参,
  // 与 tags 平行 AND 过滤,空数组语义为"未打标"。
  customer_tags?: string[];
  meta_data_filter?: {
    logic?: string;
    method?: string;
    manual?: Array<{
      key: string;
      op: string;
      value: string;
    }>;
    semi_auto?: string[];
  };
}

export interface IFetchKnowledgeListRequestBody {
  owner_ids?: string[];
  // 外部创建人多选 IN 过滤(display-only,不影响权限)。后端 /v1/kb/list 接受
  // list[str] 或 "id1,id2" 字符串两种形态。
  create_by?: string[];
  create_by_name?: string[];
}

export interface IFetchKnowledgeListRequestParams {
  kb_id?: string;
  keywords?: string;
  page?: number;
  page_size?: number;
}

export interface IFetchDocumentListRequestBody {
  suffix?: string[];
  run_status?: string[];
  return_empty_metadata?: boolean;
  metadata?: Record<string, string[]>;
  tags?: string[];
  has_empty_tags?: boolean;
  has_non_empty_tags?: boolean;
  // customer_tags 与 tags 字段平行：Python 端 list_paginated_docs_v2 接受
  // customer_tags / has_empty_customer_tags / has_non_empty_customer_tags 同形态过滤
  customer_tags?: string[];
  has_empty_customer_tags?: boolean;
  has_non_empty_customer_tags?: boolean;
}
