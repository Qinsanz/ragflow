import { ButtonLoading } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Textarea } from '@/components/ui/textarea';
import { IModalProps } from '@/interfaces/common';
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

type EditExtModalProps = IModalProps<string> & {
  loading: boolean;
  initialValue: string;
};

export function EditExtModal({
  hideModal,
  onOk,
  loading,
  visible,
  initialValue,
}: EditExtModalProps) {
  const { t } = useTranslation();
  const [value, setValue] = useState<string>(initialValue || '');

  useEffect(() => {
    setValue(initialValue || '');
  }, [initialValue]);

  const handleOk = () => {
    onOk?.(value);
  };

  return (
    <Dialog open={visible} onOpenChange={hideModal}>
      <DialogContent className="max-w-[640px]">
        <DialogHeader>
          <DialogTitle>
            {t('fileManager.editExt', '编辑扩展参数（JSON / 文本）')}
          </DialogTitle>
        </DialogHeader>
        <div className="py-2 space-y-2">
          <Textarea
            value={value}
            onChange={(e) => setValue(e.target.value)}
            rows={12}
            placeholder={t(
              'fileManager.extJsonPlaceholder',
              '自由文本 / JSON / 长链接 ...',
            )}
            className="font-mono text-xs"
          />
          <div className="text-xs text-text-secondary">
            {t(
              'fileManager.extHelp',
              '存为单个 LONGTEXT 字段（MySQL 4GB · ES 全文子串可检索 · Milvus 上限 64KB 自动截断）。',
            )}{' '}
            {value && (
              <span>
                · {value.length} {t('fileManager.chars', '字符')}
              </span>
            )}
          </div>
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
