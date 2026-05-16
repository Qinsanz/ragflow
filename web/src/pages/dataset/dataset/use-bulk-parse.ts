/**
 * qh-fork(2026-05-16): 批量解析编排器 react-query hooks
 *
 * - useBulkParseStatus: 10s 自动轮询 KB 当前 active job 状态 + 全局排队
 * - useBulkParseStart:  开始批量解析
 * - useBulkParseStop:   停止批量解析
 */
import message from '@/components/ui/message';
import kbService from '@/services/knowledge-service';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { get } from 'lodash';
import { useTranslation } from 'react-i18next';

export interface IBulkParseJob {
  job_id: string;
  kb_id: string;
  user_id: string;
  created_at: number;
  updated_at: number;
  batch_size: number;
  batches: string[][];
  current_batch: number;
  total: number;
  done: number;
  failed: number;
  cancelled: number;
  status: 'queued' | 'running' | 'done' | 'stopped';
  queue_position: number;
  last_error: string | null;
}

export interface IBulkParseStatus {
  has_active_job: boolean;
  global_active_kb: string | null;
  global_queue: string[];
  job?: IBulkParseJob;
}

const BulkParseKeys = {
  status: 'bulkParseStatus',
} as const;

export function useBulkParseStatus(kbId: string | undefined) {
  return useQuery<IBulkParseStatus>({
    queryKey: [BulkParseKeys.status, kbId],
    enabled: !!kbId,
    refetchInterval: 10_000, // 10s 轮询
    refetchOnWindowFocus: true,
    queryFn: async () => {
      if (!kbId) {
        return {
          has_active_job: false,
          global_active_kb: null,
          global_queue: [],
        };
      }
      const res = await kbService.bulk_parse_status({ kb_id: kbId });
      const data = get(res, 'data.data');
      return (
        data ?? {
          has_active_job: false,
          global_active_kb: null,
          global_queue: [],
        }
      );
    },
  });
}

export function useBulkParseStart() {
  const queryClient = useQueryClient();
  const { t } = useTranslation();
  return useMutation({
    // 二选一:
    //   - statuses: 按状态拉全 KB doc (推荐, 支持 17000+, 上限 50000)
    //   - doc_ids:  调用方给定 doc 列表 (兼容, ≤ 1000)
    mutationFn: async (params: {
      kb_id: string;
      batch_size: number;
      statuses?: string[];
      doc_ids?: string[];
    }) => {
      const res = await kbService.bulk_parse_start(params);
      const code = get(res, 'data.code');
      const data = get(res, 'data.data');
      const msg = get(res, 'data.message');
      if (code !== 0) {
        message.error(msg || t('message.operationFailed'));
        throw new Error(msg || 'bulk_parse_start failed');
      }
      message.success(t('knowledgeDetails.bulkParseStarted', '批量解析已启动'));
      queryClient.invalidateQueries({
        queryKey: [BulkParseKeys.status, params.kb_id],
      });
      return data;
    },
  });
}

export function useBulkParseStop() {
  const queryClient = useQueryClient();
  const { t } = useTranslation();
  return useMutation({
    mutationFn: async (params: { kb_id: string; job_id?: string }) => {
      const res = await kbService.bulk_parse_stop(params);
      const code = get(res, 'data.code');
      const data = get(res, 'data.data');
      if (code !== 0) {
        message.error(get(res, 'data.message') || t('message.operationFailed'));
        throw new Error('bulk_parse_stop failed');
      }
      message.success(t('knowledgeDetails.bulkParseStopped', '批量解析已停止'));
      queryClient.invalidateQueries({
        queryKey: [BulkParseKeys.status, params.kb_id],
      });
      return data;
    },
  });
}
