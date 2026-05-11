import { ButtonLoading } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import {
  useBulkUpdateKbCreator,
  useFetchKnowledgeList,
} from '@/hooks/use-knowledge-request';
import { IKnowledge } from '@/interfaces/database/knowledge';
import { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';

interface BulkEditCreatorDialogProps {
  open: boolean;
  hideModal: () => void;
}

/**
 * 批量编辑 KB 创建人字段:
 * - 顶部 create_by / create_by_name 两个输入
 * - 下方 KB checkbox 列表(支持全选 / 搜索)
 * - 点应用 → /v1/kb/bulk_update_creator
 *
 * 语义:
 * - 输入框留空 = "不动该字段"
 * - 显式想清空字段时勾上"清空 ID" / "清空名称"复选框
 */
export function BulkEditCreatorDialog({
  open,
  hideModal,
}: BulkEditCreatorDialogProps) {
  const { t } = useTranslation();
  const { list: kbs, loading: loadingList } = useFetchKnowledgeList();
  const { bulkUpdateCreator, loading: submitting } = useBulkUpdateKbCreator();

  const [createBy, setCreateBy] = useState('');
  const [createByName, setCreateByName] = useState('');
  const [clearCreateBy, setClearCreateBy] = useState(false);
  const [clearCreateByName, setClearCreateByName] = useState(false);
  const [keyword, setKeyword] = useState('');
  const [selectedIds, setSelectedIds] = useState<string[]>([]);

  const filteredKbs = useMemo(() => {
    const kw = keyword.trim().toLowerCase();
    const list = kbs || [];
    if (!kw) return list;
    return list.filter((kb: IKnowledge) =>
      (kb.name || '').toLowerCase().includes(kw),
    );
  }, [kbs, keyword]);

  const allSelected =
    filteredKbs.length > 0 &&
    filteredKbs.every((kb: IKnowledge) => selectedIds.includes(kb.id));

  const toggleAll = () => {
    if (allSelected) {
      const visibleIds = new Set(filteredKbs.map((kb: IKnowledge) => kb.id));
      setSelectedIds((prev) => prev.filter((id) => !visibleIds.has(id)));
    } else {
      const visibleIds = filteredKbs.map((kb: IKnowledge) => kb.id);
      setSelectedIds((prev) => Array.from(new Set([...prev, ...visibleIds])));
    }
  };

  const toggleOne = (id: string) => {
    setSelectedIds((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id],
    );
  };

  const canSubmit =
    selectedIds.length > 0 &&
    // 至少要改动一个字段 (输入非空 或 显式清空)
    (clearCreateBy ||
      clearCreateByName ||
      createBy.trim() !== '' ||
      createByName.trim() !== '');

  const handleSubmit = async () => {
    if (!canSubmit) return;
    const payload: {
      kb_ids: string[];
      create_by?: string | null;
      create_by_name?: string | null;
    } = { kb_ids: selectedIds };
    if (clearCreateBy) payload.create_by = '';
    else if (createBy.trim() !== '') payload.create_by = createBy.trim();
    if (clearCreateByName) payload.create_by_name = '';
    else if (createByName.trim() !== '')
      payload.create_by_name = createByName.trim();

    const res = await bulkUpdateCreator(payload);
    if (res?.code === 0) {
      hideModal();
    }
  };

  return (
    <Dialog open={open} onOpenChange={hideModal}>
      <DialogContent className="sm:max-w-[560px] focus-visible:!outline-none flex flex-col">
        <DialogHeader>
          <DialogTitle>
            {t('knowledgeList.bulkEditCreator', '批量编辑创建人')}
          </DialogTitle>
        </DialogHeader>
        <DialogDescription>
          {t(
            'knowledgeList.bulkEditCreatorTip',
            '输入框留空 = 保持原值不动；勾选"清空"复选框 = 把字段清空。display-only 字段，不影响权限。',
          )}
        </DialogDescription>

        <div className="space-y-4">
          <div className="space-y-2">
            <Label>{t('knowledgeList.createBy', '创建人 ID')}</Label>
            <Input
              placeholder={t(
                'knowledgeList.createByPlaceholder',
                '可选,外部用户 ID',
              )}
              value={createBy}
              disabled={clearCreateBy}
              onChange={(e) => setCreateBy(e.target.value)}
            />
            <label className="flex items-center gap-2 text-xs text-text-secondary cursor-pointer select-none">
              <Checkbox
                checked={clearCreateBy}
                onCheckedChange={(v) => setClearCreateBy(!!v)}
              />
              {t('knowledgeList.clearCreateBy', '清空创建人 ID (传 null)')}
            </label>
          </div>

          <div className="space-y-2">
            <Label>{t('knowledgeList.createByName', '创建人名称')}</Label>
            <Input
              placeholder={t(
                'knowledgeList.createByNamePlaceholder',
                '可选,展示替换 nickname',
              )}
              value={createByName}
              disabled={clearCreateByName}
              onChange={(e) => setCreateByName(e.target.value)}
            />
            <label className="flex items-center gap-2 text-xs text-text-secondary cursor-pointer select-none">
              <Checkbox
                checked={clearCreateByName}
                onCheckedChange={(v) => setClearCreateByName(!!v)}
              />
              {t('knowledgeList.clearCreateByName', '清空创建人名称 (传 null)')}
            </label>
          </div>

          <div className="space-y-2">
            <div className="flex items-center justify-between">
              <Label>
                {t('knowledgeList.applyTo', '应用到知识库')} (
                {selectedIds.length}/{filteredKbs.length})
              </Label>
              <button
                type="button"
                className="text-xs text-text-link hover:underline"
                onClick={toggleAll}
              >
                {allSelected
                  ? t('common.unselectAll', '取消全选')
                  : t('common.selectAll', '全选')}
              </button>
            </div>
            <Input
              placeholder={t('common.search', '搜索') + '...'}
              value={keyword}
              onChange={(e) => setKeyword(e.target.value)}
              className="h-8"
            />
            <div className="max-h-[260px] overflow-auto border border-border-button rounded-md p-2 space-y-1 scrollbar-auto">
              {loadingList && (
                <div className="text-xs text-text-secondary py-2 text-center">
                  {t('common.loading', '加载中...')}
                </div>
              )}
              {!loadingList && filteredKbs.length === 0 && (
                <div className="text-xs text-text-secondary py-2 text-center">
                  {t('common.empty', '无匹配项')}
                </div>
              )}
              {filteredKbs.map((kb: IKnowledge) => (
                <label
                  key={kb.id}
                  className="flex items-center gap-2 py-1 px-1 hover:bg-accent rounded cursor-pointer text-sm"
                >
                  <Checkbox
                    checked={selectedIds.includes(kb.id)}
                    onCheckedChange={() => toggleOne(kb.id)}
                  />
                  <span className="truncate flex-1">{kb.name}</span>
                  <span className="text-xs text-text-secondary flex-none">
                    {kb.nickname}
                  </span>
                </label>
              ))}
            </div>
          </div>
        </div>

        <DialogFooter>
          <ButtonLoading
            loading={submitting}
            disabled={!canSubmit}
            onClick={handleSubmit}
          >
            {t('common.apply', '应用')}
          </ButtonLoading>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
