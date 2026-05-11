import { ConfirmDeleteDialog } from '@/components/confirm-delete-dialog';
import { Button } from '@/components/ui/button';
import {
  HoverCard,
  HoverCardContent,
  HoverCardTrigger,
} from '@/components/ui/hover-card';
import { DocumentType } from '@/constants/knowledge';
import { useRemoveDocument } from '@/hooks/use-document-request';
import { IDocumentInfo } from '@/interfaces/database/document';
import { formatFileSize } from '@/utils/common-util';
import { formatDate } from '@/utils/date';
import { downloadDocument } from '@/utils/file-util';
import {
  Braces,
  Download,
  Eye,
  PenLine,
  Tag,
  Tags,
  Trash2,
} from 'lucide-react';
import { useCallback } from 'react';
import { useTranslation } from 'react-i18next';
import { UseEditDocumentExtShowType } from './use-edit-document-ext';
import { UseEditDocumentTagsShowType } from './use-edit-document-tags';
import { UseRenameDocumentShowType } from './use-rename-document';
import { isParserRunning } from './utils';

// 单文档行内动作 - customer_tags 入口
export type UseEditDocumentCustomerTagsShowType = {
  showEditCustomerTagsModal: (
    record: import('@/interfaces/database/document').IDocumentInfo,
  ) => void;
};

const Fields = ['name', 'size', 'type', 'create_time', 'update_time'];

const FunctionMap = {
  size: formatFileSize,
  create_time: formatDate,
  update_time: formatDate,
};

export function DatasetActionCell({
  record,
  showRenameModal,
  showEditTagsModal,
  showEditCustomerTagsModal,
  showEditExtModal,
}: { record: IDocumentInfo } & UseRenameDocumentShowType &
  UseEditDocumentTagsShowType &
  UseEditDocumentCustomerTagsShowType &
  UseEditDocumentExtShowType) {
  const { t } = useTranslation();
  const { id, run, type } = record;
  const isRunning = isParserRunning(run);
  const isVirtualDocument = type === DocumentType.Virtual;

  const { removeDocument } = useRemoveDocument();

  const onDownloadDocument = useCallback(() => {
    downloadDocument({
      id,
      filename: record.name,
    });
  }, [id, record.name]);

  const handleRemove = useCallback(() => {
    removeDocument(id);
  }, [id, removeDocument]);

  const handleRename = useCallback(() => {
    showRenameModal(record);
  }, [record, showRenameModal]);

  const handleEditTags = useCallback(() => {
    showEditTagsModal(record);
  }, [record, showEditTagsModal]);

  const handleEditCustomerTags = useCallback(() => {
    showEditCustomerTagsModal(record);
  }, [record, showEditCustomerTagsModal]);

  const handleEditExt = useCallback(() => {
    showEditExtModal(record);
  }, [record, showEditExtModal]);

  return (
    <div
      className="
      flex gap-2 items-center opacity-0
      transition-opacity group-hover:opacity-100 group-focus-within:opacity-100"
    >
      <Button
        size="icon-xs"
        variant="ghost"
        disabled={isRunning}
        onClick={handleRename}
      >
        <PenLine className="size-[1em]" />
      </Button>
      <Button
        size="icon-xs"
        variant="ghost"
        disabled={isRunning}
        onClick={handleEditTags}
        title={t('document.editTags', '编辑标签')}
      >
        <Tag className="size-[1em]" />
      </Button>
      <Button
        size="icon-xs"
        variant="ghost"
        disabled={isRunning}
        onClick={handleEditCustomerTags}
        title={t('document.editCustomerTags', '编辑客户标签')}
      >
        <Tags className="size-[1em]" />
      </Button>
      <Button
        size="icon-xs"
        variant="ghost"
        disabled={isRunning}
        onClick={handleEditExt}
        title="编辑扩展参数"
      >
        <Braces className="size-[1em]" />
      </Button>
      <HoverCard>
        <HoverCardTrigger>
          <Button size="icon-xs" variant="ghost" disabled={isRunning}>
            <Eye className="size-[1em]" />
          </Button>
        </HoverCardTrigger>
        <HoverCardContent className="w-[40vw] max-h-[40vh] overflow-auto">
          <ul className="space-y-2">
            {Object.entries(record)
              .filter(([key]) => Fields.some((x) => x === key))

              .map(([key, value], idx) => {
                return (
                  <li key={idx} className="flex gap-2">
                    {key}:
                    <div>
                      {key in FunctionMap
                        ? FunctionMap[key as keyof typeof FunctionMap](value)
                        : value}
                    </div>
                  </li>
                );
              })}
          </ul>
        </HoverCardContent>
      </HoverCard>

      {isVirtualDocument || (
        <Button
          size="icon-xs"
          variant="ghost"
          onClick={onDownloadDocument}
          disabled={isRunning}
        >
          <Download className="size-[1em]" />
        </Button>
      )}
      <ConfirmDeleteDialog onOk={handleRemove}>
        <Button
          data-testid="document-delete"
          size="icon-xs"
          variant="ghost"
          disabled={isRunning}
        >
          <Trash2 className="size-[1em]" />
        </Button>
      </ConfirmDeleteDialog>
    </div>
  );
}
