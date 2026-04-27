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

type BulkEditExtModalProps = IModalProps<string> & {
  loading: boolean;
  count: number;
};

export function BulkEditExtModal({
  hideModal,
  onOk,
  loading,
  visible,
  count,
}: BulkEditExtModalProps) {
  const { t } = useTranslation();
  const [value, setValue] = useState<string>('');

  useEffect(() => {
    if (visible) {
      setValue('');
    }
  }, [visible]);

  const handleOk = () => {
    onOk?.(value);
  };

  return (
    <Dialog open={visible} onOpenChange={hideModal}>
      <DialogContent className="max-w-[640px]">
        <DialogHeader>
          <DialogTitle>
            {t('fileManager.bulkSetExt', '设置扩展参数（覆盖）')}
          </DialogTitle>
        </DialogHeader>
        <div className="space-y-2 py-2">
          <div className="text-xs text-text-secondary">
            {t('fileManager.bulkSetExtHelp', {
              defaultValue: '将覆盖 {{count}} 个文档的扩展参数。留空表示清空。',
              count,
            })}
          </div>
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
          {value && (
            <div className="text-xs text-text-secondary">
              {value.length} {t('fileManager.chars', '字符')}
            </div>
          )}
        </div>
        <DialogFooter>
          <ButtonLoading type="submit" loading={loading} onClick={handleOk}>
            {t('fileManager.bulkSetExtSubmit', '覆盖')}
          </ButtonLoading>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
