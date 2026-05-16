/**
 * qh-fork(2026-05-16): 批量解析编排器工具栏
 *
 * 视觉:
 * - 无 active job: 一个 "▶ 批量解析" 按钮
 * - 有 active job (running/queued):
 *     - 进度条 (列表顶部全宽), 显示批次/百分比/状态
 *     - "停止" 按钮 (红色), 在进度条右侧
 *
 * 设计原则:
 * - 默认 batch_size=10, 可选 5/10/20
 * - 全局只 1 个 active job; 跨 KB 自动排队
 * - 停止 = 当前批次 RUNNING doc 全 CANCEL + 弃掉后续批次
 */
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Progress } from '@/components/ui/progress';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { useGetDocumentFilter } from '@/hooks/use-document-request';
import { Loader2, Play, Square } from 'lucide-react';
import { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  IBulkParseJob,
  useBulkParseStart,
  useBulkParseStatus,
  useBulkParseStop,
} from './use-bulk-parse';

interface BulkParseToolbarProps {
  kbId: string;
  /**
   * @deprecated 留参数兼容,实际计数走 useGetDocumentFilter.run_status (全 KB 真实数),
   *   提交时按 statuses 拉全 KB,不用 documents prop 的 id 列表了。
   */
  documents?: Array<{ id: string; run: string }>;
}

const STATUS_OPTIONS = [
  { value: '0', label: 'PENDING (待解析)' },
  { value: '4', label: 'FAIL (失败)' },
  { value: '2', label: 'CANCEL (已取消)' },
];

export function BulkParseToolbar({ kbId }: BulkParseToolbarProps) {
  const { data: status } = useBulkParseStatus(kbId);
  const job = status?.job;
  const hasActive =
    !!status?.has_active_job &&
    job?.status !== 'done' &&
    job?.status !== 'stopped';

  if (hasActive) {
    return <BulkParseProgress kbId={kbId} job={job!} />;
  }
  return <BulkParseStartButton kbId={kbId} status={status} />;
}

/** —— 启动按钮 + Dialog —— */
function BulkParseStartButton({
  kbId,
  status,
}: {
  kbId: string;
  status?: { global_active_kb: string | null; global_queue: string[] };
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [selectedStatuses, setSelectedStatuses] = useState<string[]>([
    '0',
    '4',
  ]);
  const [batchSize, setBatchSize] = useState<number>(10);
  const { mutateAsync: startBulk, isPending } = useBulkParseStart();
  // 复用筛选下拉的同源计数 — 跟左侧 "状态" 筛选完全一致 (全 KB,不是当前页)
  const { filter } = useGetDocumentFilter();
  const runStatusCounts: Record<string, number> = useMemo(
    () => (filter?.run_status as unknown as Record<string, number>) || {},
    [filter?.run_status],
  );

  // 选中状态的真实 doc 总数 (全 KB)
  const eligibleCount = useMemo(
    () =>
      selectedStatuses.reduce(
        (sum, s) => sum + (Number(runStatusCounts[s]) || 0),
        0,
      ),
    [selectedStatuses, runStatusCounts],
  );
  const batches = Math.ceil(eligibleCount / batchSize);

  const otherKbBusy =
    status?.global_active_kb && status.global_active_kb !== kbId;

  const toggleStatus = (s: string) => {
    setSelectedStatuses((curr) =>
      curr.includes(s) ? curr.filter((x) => x !== s) : [...curr, s],
    );
  };

  const handleSubmit = async () => {
    if (eligibleCount === 0) return;
    try {
      // 按状态拉全 KB doc (后端单次 SQL, 上限 50000, 无 1000 限制)
      await startBulk({
        kb_id: kbId,
        statuses: selectedStatuses,
        batch_size: batchSize,
      });
      setOpen(false);
    } catch {
      /* 错误已 message.error */
    }
  };

  return (
    <>
      <Button variant="outline" size="default" onClick={() => setOpen(true)}>
        <Play className="size-4" />
        {t('knowledgeDetails.bulkParse', '批量解析')}
      </Button>

      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="max-w-[520px]">
          <DialogHeader>
            <DialogTitle>
              {t('knowledgeDetails.bulkParseTitle', '批量解析任务')}
            </DialogTitle>
            <DialogDescription>
              {t(
                'knowledgeDetails.bulkParseDesc',
                '按批次自动派发解析任务, 前一批完成后才开始下一批,避免一次性灌满 OCR 队列。',
              )}
            </DialogDescription>
          </DialogHeader>

          <div className="space-y-4 py-2">
            {/* 状态筛选 */}
            <div>
              <div className="mb-2 text-sm font-medium">
                {t('knowledgeDetails.bulkParseStatus', '选择要解析的文件状态')}
              </div>
              <div className="flex flex-wrap gap-2">
                {STATUS_OPTIONS.map((s) => {
                  const checked = selectedStatuses.includes(s.value);
                  const count = Number(runStatusCounts[s.value]) || 0;
                  return (
                    <label
                      key={s.value}
                      className={`flex items-center gap-2 px-3 py-1.5 rounded border cursor-pointer text-sm transition-colors ${
                        checked
                          ? 'bg-primary/10 border-primary text-primary'
                          : 'bg-background border-border hover:border-primary/50'
                      }`}
                    >
                      <input
                        type="checkbox"
                        checked={checked}
                        onChange={() => toggleStatus(s.value)}
                        className="size-3.5"
                      />
                      {s.label}
                      <span className="text-muted-foreground">({count})</span>
                    </label>
                  );
                })}
              </div>
            </div>

            {/* batch size */}
            <div>
              <div className="mb-2 text-sm font-medium">
                {t('knowledgeDetails.bulkParseBatchSize', '每批文件数')}
              </div>
              <Select
                value={String(batchSize)}
                onValueChange={(v) => setBatchSize(Number(v))}
              >
                <SelectTrigger className="w-[180px]">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="5">5 个 / 批 (最稳)</SelectItem>
                  <SelectItem value="10">10 个 / 批 (推荐)</SelectItem>
                  <SelectItem value="20">20 个 / 批 (吞吐高)</SelectItem>
                </SelectContent>
              </Select>
              <p className="text-xs text-muted-foreground mt-1.5">
                {t(
                  'knowledgeDetails.bulkParseBatchHint',
                  '注:此参数只控制每批 doc 数量,不影响 OCR 真实并发(由后端硬性上限决定)',
                )}
              </p>
            </div>

            {/* 预期影响 */}
            <div className="rounded border border-border bg-muted/30 p-3 text-sm">
              <div>
                {t('knowledgeDetails.bulkParseSummary', '将解析')}
                <span className="font-semibold text-primary mx-1">
                  {eligibleCount}
                </span>
                {t('knowledgeDetails.bulkParseSummary2', '个文件')},{' '}
                {t('knowledgeDetails.bulkParseSummary3', '共')}
                <span className="font-semibold text-primary mx-1">
                  {batches}
                </span>
                {t('knowledgeDetails.bulkParseSummary4', '批')}
              </div>
              {otherKbBusy && (
                <div className="mt-2 text-amber-600 dark:text-amber-400">
                  ⚠{' '}
                  {t(
                    'knowledgeDetails.bulkParseOtherKbBusy',
                    '另一个 KB 正在批量解析,提交后本任务将进入等待队列',
                  )}
                </div>
              )}
            </div>
          </div>

          <DialogFooter>
            <Button variant="outline" onClick={() => setOpen(false)}>
              {t('common.cancel', '取消')}
            </Button>
            <Button
              onClick={handleSubmit}
              disabled={eligibleCount === 0 || isPending}
            >
              {isPending && <Loader2 className="size-4 mr-1 animate-spin" />}
              {t('knowledgeDetails.bulkParseStart', '开始解析')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}

/** —— 进度条 + 停止按钮 —— */
function BulkParseProgress({
  kbId,
  job,
}: {
  kbId: string;
  job: IBulkParseJob;
}) {
  const { t } = useTranslation();
  const [confirmOpen, setConfirmOpen] = useState(false);
  const { mutateAsync: stopBulk, isPending: stopping } = useBulkParseStop();

  const percent = job.total > 0 ? Math.round((job.done / job.total) * 100) : 0;
  const isQueued = job.status === 'queued';

  const handleStop = async () => {
    try {
      await stopBulk({ kb_id: kbId, job_id: job.job_id });
      setConfirmOpen(false);
    } catch {
      /* err msg already shown */
    }
  };

  const statusLabel = isQueued
    ? `${t('knowledgeDetails.bulkParseQueued', '等待中')} (#${job.queue_position})`
    : `${t('knowledgeDetails.bulkParseRunning', '解析中')} · 第 ${job.current_batch + 1}/${job.batches.length} 批`;

  return (
    <div className="flex items-center gap-3 w-full px-3 py-2 bg-primary/5 border border-primary/30 rounded-md">
      <div className="flex-1 min-w-0">
        <div className="flex items-center justify-between text-sm mb-1">
          <span className="font-medium text-primary">
            {t('knowledgeDetails.bulkParseTitle', '批量解析任务')}
          </span>
          <span className="text-muted-foreground tabular-nums">
            {job.done}/{job.total} ({percent}%)
            {job.failed > 0 && (
              <span className="ml-2 text-destructive">
                · {job.failed} {t('knowledgeDetails.failed', '失败')}
              </span>
            )}
          </span>
        </div>
        <Progress value={percent} className="h-2" />
        <div className="text-xs text-muted-foreground mt-1">{statusLabel}</div>
      </div>
      <Button
        variant="destructive"
        size="sm"
        onClick={() => setConfirmOpen(true)}
        disabled={stopping}
      >
        {stopping ? (
          <Loader2 className="size-4 animate-spin" />
        ) : (
          <Square className="size-4" />
        )}
        {t('knowledgeDetails.bulkParseStopBtn', '停止')}
      </Button>

      <AlertDialog open={confirmOpen} onOpenChange={setConfirmOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              {t('knowledgeDetails.bulkParseStopConfirm', '停止批量解析')}
            </AlertDialogTitle>
            <AlertDialogDescription>
              {t(
                'knowledgeDetails.bulkParseStopHint',
                '当前批次正在解析的文件将被取消(CANCEL),待派发批次直接丢弃。已完成的文件不受影响。',
              )}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t('common.cancel', '取消')}</AlertDialogCancel>
            <AlertDialogAction
              onClick={handleStop}
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
            >
              {t('knowledgeDetails.bulkParseStopBtn', '停止')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}
