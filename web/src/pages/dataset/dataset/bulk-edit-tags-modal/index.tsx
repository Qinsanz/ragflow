import { TagSelector } from '@/components/tag-selector';
import { ButtonLoading } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Label } from '@/components/ui/label';
import { RadioGroup, RadioGroupItem } from '@/components/ui/radio-group';
import { useFetchTagList } from '@/hooks/use-knowledge-request';
import { IModalProps } from '@/interfaces/common';
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

type BulkEditTagsModalProps = IModalProps<{
  tags?: string[];
  add_tags?: string[];
  remove_tags?: string[];
}> & {
  loading: boolean;
  knowledgeId: string;
  /** 模态框标题前缀（如「批量编辑客户标签」），不传则用默认 i18n key */
  titlePrefix?: string;
  /** 下拉数据源字段；默认 tag_kwd（业务标签）。批量编辑客户标签必须传
   *  'customer_tag_kwd'，否则下拉错把业务标签当客户标签 */
  tagField?: 'tag_kwd' | 'customer_tag_kwd';
};

type OperationMode = 'set' | 'add' | 'remove';

export function BulkEditTagsModal({
  hideModal,
  onOk,
  loading,
  visible,
  knowledgeId,
  titlePrefix,
  tagField = 'tag_kwd',
}: BulkEditTagsModalProps) {
  const { t } = useTranslation();
  const { list: availableTags, loading: tagsLoading } = useFetchTagList(
    knowledgeId,
    tagField,
  );
  const [mode, setMode] = useState<OperationMode>('set');
  const [selectedTags, setSelectedTags] = useState<string[]>([]);

  useEffect(() => {
    if (visible) {
      setSelectedTags([]);
      setMode('set');
    }
  }, [visible]);

  const handleOk = () => {
    if (mode === 'set') {
      onOk({ tags: selectedTags });
    } else if (mode === 'add') {
      onOk({ add_tags: selectedTags });
    } else {
      onOk({ remove_tags: selectedTags });
    }
  };

  const getModalTitle = () => {
    if (titlePrefix) {
      // 自定义前缀（如"批量编辑客户标签"），按操作模式追加后缀
      if (mode === 'set') return `${titlePrefix} - ${t('common.set', 'Set')}`;
      if (mode === 'add') return `${titlePrefix} - ${t('common.add', 'Add')}`;
      return `${titlePrefix} - ${t('common.remove', 'Remove')}`;
    }
    if (mode === 'set') {
      return t('fileManager.bulkSetTags', 'Set Tags');
    } else if (mode === 'add') {
      return t('fileManager.bulkAddTags', 'Add Tags');
    } else {
      return t('fileManager.bulkRemoveTags', 'Remove Tags');
    }
  };

  const getSubmitButtonText = () => {
    if (mode === 'set') {
      return t('fileManager.bulkSetTags', 'Set Tags');
    } else if (mode === 'add') {
      return t('common.add', 'Add');
    } else {
      return t('common.remove', 'Remove');
    }
  };

  return (
    <Dialog open={visible} onOpenChange={hideModal}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{getModalTitle()}</DialogTitle>
        </DialogHeader>
        <div className="space-y-4 py-4">
          <div>
            <Label className="mb-2 block">
              {t('fileManager.operationMode', 'Operation Mode')}
            </Label>
            <RadioGroup
              value={mode}
              onValueChange={(value) => setMode(value as OperationMode)}
              className="flex flex-col space-y-2"
            >
              <div className="flex items-center space-x-2">
                <RadioGroupItem value="set" id="set" />
                <Label htmlFor="set">
                  {t('fileManager.setMode', 'Replace all tags')}
                </Label>
              </div>
              <div className="flex items-center space-x-2">
                <RadioGroupItem value="add" id="add" />
                <Label htmlFor="add">
                  {t('fileManager.addMode', 'Add to existing tags')}
                </Label>
              </div>
              <div className="flex items-center space-x-2">
                <RadioGroupItem value="remove" id="remove" />
                <Label htmlFor="remove">
                  {t('fileManager.removeMode', 'Remove from existing tags')}
                </Label>
              </div>
            </RadioGroup>
          </div>
          <div>
            <Label className="mb-2 block">
              {t('fileManager.selectTags', 'Select Tags')}
            </Label>
            <TagSelector
              value={selectedTags}
              onChange={setSelectedTags}
              availableTags={availableTags}
              isLoading={tagsLoading}
              placeholder={t(
                'fileManager.selectTagsPlaceholder',
                'Select or create tags...',
              )}
            />
          </div>
        </div>
        <DialogFooter>
          <ButtonLoading
            type="submit"
            loading={loading}
            onClick={handleOk}
            disabled={selectedTags.length === 0}
          >
            {getSubmitButtonText()}
          </ButtonLoading>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
