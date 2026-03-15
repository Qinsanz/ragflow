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
};

export function EditTagsModal({
  hideModal,
  onOk,
  loading,
  visible,
  initialValue,
  knowledgeId,
}: EditTagsModalProps) {
  const { t } = useTranslation();
  const { list: availableTags, loading: tagsLoading } =
    useFetchTagList(knowledgeId);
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
          <DialogTitle>{t('document.editTags', 'Edit Tags')}</DialogTitle>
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
