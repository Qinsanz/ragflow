import { TagSelector } from '@/components/tag-selector';
import { ButtonLoading } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { useFetchTagList } from '@/hooks/use-knowledge-request';
import { IModalProps } from '@/interfaces/common';
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

type EditTagsModalProps = IModalProps<string[]> & {
  loading: boolean;
  initialValue: string[];
  knowledgeId: string;
  title?: string;
  /** 下拉数据源字段；默认 tag_kwd（业务标签）。客户标签调用方必须传 'customer_tag_kwd'，
   *  否则下拉里展示的是业务标签（与编辑客户标签语义不符） */
  tagField?: 'tag_kwd' | 'customer_tag_kwd';
};

export function EditTagsModal({
  hideModal,
  onOk,
  loading,
  visible,
  initialValue,
  knowledgeId,
  title,
  tagField = 'tag_kwd',
}: EditTagsModalProps) {
  const { t } = useTranslation();
  const { list: availableTags, loading: tagsLoading } = useFetchTagList(
    knowledgeId,
    tagField,
  );
  const [tags, setTags] = useState<string[]>(initialValue);

  useEffect(() => {
    setTags(initialValue);
  }, [initialValue]);

  const handleOk = () => {
    onOk(tags);
  };

  return (
    <Dialog open={visible} onOpenChange={hideModal}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>
            {title ?? t('document.editTags', 'Edit Tags')}
          </DialogTitle>
        </DialogHeader>
        <div className="py-4">
          <TagSelector
            value={tags}
            onChange={setTags}
            availableTags={availableTags}
            isLoading={tagsLoading}
            placeholder={t(
              'document.selectTagsPlaceholder',
              'Select or create tags...',
            )}
          />
        </div>
        <DialogFooter>
          <ButtonLoading type="submit" loading={loading} onClick={handleOk}>
            {t('common.save')}
          </ButtonLoading>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
