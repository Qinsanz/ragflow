import { FileIcon } from '@/components/icon-font';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { Switch } from '@/components/ui/switch';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import { useNavigatePage } from '@/hooks/logic-hooks/navigate-hooks';
import { useSetDocumentStatus } from '@/hooks/use-document-request';
import { IDocumentInfo } from '@/interfaces/database/document';
import { cn } from '@/lib/utils';
import { formatDate } from '@/utils/date';
import { ColumnDef } from '@tanstack/table-core';
import { ArrowUpDown } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { MetadataType } from '../components/metedata/constant';
import { ShowManageMetadataModalProps } from '../components/metedata/interface';
import {
  DatasetActionCell,
  UseEditDocumentCustomerTagsShowType,
} from './dataset-action-cell';
import { ParseDropdownButton, ParsingStatusCell } from './parsing-status-cell';
import { UseChangeDocumentParserShowType } from './use-change-document-parser';
import { UseEditDocumentExtShowType } from './use-edit-document-ext';
import { UseEditDocumentTagsShowType } from './use-edit-document-tags';
import { UseRenameDocumentShowType } from './use-rename-document';

type UseDatasetTableColumnsType = UseChangeDocumentParserShowType &
  UseRenameDocumentShowType &
  UseEditDocumentTagsShowType &
  UseEditDocumentCustomerTagsShowType &
  UseEditDocumentExtShowType & {
    showLog: (record: IDocumentInfo) => void;
    showManageMetadataModal: (config: ShowManageMetadataModalProps) => void;
  };

export function useDatasetTableColumns({
  showChangeParserModal,
  showRenameModal,
  showManageMetadataModal,
  showLog,
  showEditTagsModal,
  showEditCustomerTagsModal,
  showEditExtModal,
}: UseDatasetTableColumnsType) {
  const { t } = useTranslation('translation', {
    keyPrefix: 'knowledgeDetails',
  });
  // const { dataSourceInfo } = useDataSourceInfo();
  const { navigateToChunkParsedResult } = useNavigatePage();
  const { setDocumentStatus } = useSetDocumentStatus();

  const columns: ColumnDef<IDocumentInfo>[] = [
    {
      id: 'select',
      header: ({ table }) => (
        <Checkbox
          checked={
            table.getIsAllPageRowsSelected() ||
            (table.getIsSomePageRowsSelected() && 'indeterminate')
          }
          onCheckedChange={(value) => table.toggleAllPageRowsSelected(!!value)}
          aria-label="Select all"
        />
      ),
      cell: ({ row }) => (
        <Checkbox
          checked={row.getIsSelected()}
          onCheckedChange={(value) => row.toggleSelected(!!value)}
          aria-label="Select row"
        />
      ),
      enableSorting: false,
      enableHiding: false,
    },
    {
      accessorKey: 'name',
      header: ({ column }) => {
        return (
          <div className="flex items-center gap-1">
            {t('name')}

            <Button
              variant="ghost"
              size="icon-xs"
              onClick={() =>
                column.toggleSorting(column.getIsSorted() === 'asc')
              }
            >
              <ArrowUpDown />
            </Button>
          </div>
        );
      },
      meta: { cellClassName: 'max-w-[20vw]' },
      cell: ({ row }) => {
        const name: string = row.getValue('name');

        return (
          <Tooltip>
            <TooltipTrigger asChild>
              <div
                className="flex items-center gap-2 cursor-pointer"
                onClick={navigateToChunkParsedResult(
                  row.original.id,
                  row.original.kb_id,
                )}
              >
                <FileIcon name={name}></FileIcon>
                <span className={cn('truncate')}>{name}</span>
              </div>
            </TooltipTrigger>
            <TooltipContent>
              <p>{name}</p>
            </TooltipContent>
          </Tooltip>
        );
      },
    },
    {
      accessorKey: 'create_time',
      header: ({ column }) => {
        return (
          <div className="flex items-center gap-1">
            {t('uploadDate')}

            <Button
              variant="ghost"
              size="icon-xs"
              onClick={() =>
                column.toggleSorting(column.getIsSorted() === 'asc')
              }
            >
              <ArrowUpDown />
            </Button>
          </div>
        );
      },
      cell: ({ row }) => (
        <time
          className="lowercase"
          dateTime={new Date(row.getValue('create_time')).toISOString()}
        >
          {formatDate(row.getValue('create_time'))}
        </time>
      ),
    },
    /*
    {
      accessorKey: 'source_from',
      header: t('source'),
      cell: ({ row }) => (
        <div className="text-text-primary">
          {row.original.source_type === 'local' ||
          row.original.source_type === '' ? (
            <div className="bg-accent-primary-5 w-6 h-6 rounded-full flex items-center justify-center">
              <MonitorUp className="text-accent-primary" size={16} />
            </div>
          ) : (
            <div className="w-6 h-6 flex items-center justify-center">
              {
                dataSourceInfo[
                  row.original.source_type as keyof typeof dataSourceInfo
                ]?.icon
              }
            </div>
          )}
        </div>
      ),
    },
    */
    {
      accessorKey: 'status',
      header: t('enabled'),
      cell: ({ row }) => {
        const id = row.original.id;
        return (
          <Switch
            checked={row.getValue('status') === '1'}
            onCheckedChange={(e) => {
              setDocumentStatus({ status: e, documentId: id });
            }}
          />
        );
      },
    },
    {
      accessorKey: 'chunk_num',
      header: t('chunkNumber'),
      cell: ({ row }) => (
        <div className="capitalize">{row.getValue('chunk_num')}</div>
      ),
    },
    {
      accessorKey: 'meta_fields',
      header: t('metadata.metadata'),
      cell: ({ row }) => {
        const length = Object.keys(row.getValue('meta_fields') || {}).length;
        return (
          <Button
            variant="static"
            size="auto"
            onClick={() => {
              showManageMetadataModal({
                isEditField: false,
                isCanAdd: true,
                isAddValue: true,
                type: MetadataType.UpdateSingle,
                record: row.original,
                title: (
                  <div className="flex flex-col gap-2 w-full">
                    <div className="text-base font-normal">
                      {t('metadata.editMetadata')}
                    </div>
                  </div>
                ),
                secondTitle: (
                  <div className="w-full flex gap-1 text-sm text-text-secondary">
                    <FileIcon name={row.original.name}></FileIcon>
                    <div className="truncate">{row.original.name}</div>
                  </div>
                ),
                isDeleteSingleValue: true,
                documentIds: [row.original.id],
              });
            }}
          >
            {length + ' fields'}
          </Button>
        );
      },
    },
    {
      accessorKey: 'tags',
      header: t('tags', 'Tags'),
      meta: { cellClassName: 'max-w-[15vw]' },
      cell: ({ row }) => {
        const tags = row.getValue('tags') as string[];
        if (!tags || tags.length === 0) {
          return <div className="text-text-secondary text-xs">-</div>;
        }
        return (
          <div className="flex flex-wrap gap-1">
            {tags.slice(0, 3).map((tag) => (
              <Tooltip key={tag}>
                <TooltipTrigger asChild>
                  <span className="inline-flex items-center rounded-full border px-2 py-0.5 text-xs bg-bg-card text-text-secondary">
                    {tag.length > 10 ? tag.slice(0, 10) + '...' : tag}
                  </span>
                </TooltipTrigger>
                <TooltipContent>{tag}</TooltipContent>
              </Tooltip>
            ))}
            {tags.length > 3 && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <span className="inline-flex items-center rounded-full border px-2 py-0.5 text-xs bg-bg-card text-text-secondary">
                    +{tags.length - 3}
                  </span>
                </TooltipTrigger>
                <TooltipContent>{tags.slice(3).join(', ')}</TooltipContent>
              </Tooltip>
            )}
          </div>
        );
      },
    },
    {
      accessorKey: 'customer_tags',
      header: t('customerTags', '客户标签'),
      meta: { cellClassName: 'max-w-[15vw]' },
      cell: ({ row }) => {
        const tags = row.getValue('customer_tags') as string[] | undefined;
        if (!tags || tags.length === 0) {
          return <div className="text-text-secondary text-xs">-</div>;
        }
        return (
          <div className="flex flex-wrap gap-1">
            {tags.slice(0, 3).map((tag) => (
              <Tooltip key={tag}>
                <TooltipTrigger asChild>
                  <span className="inline-flex items-center rounded-full border px-2 py-0.5 text-xs bg-bg-card text-text-secondary">
                    {tag.length > 10 ? tag.slice(0, 10) + '...' : tag}
                  </span>
                </TooltipTrigger>
                <TooltipContent>{tag}</TooltipContent>
              </Tooltip>
            ))}
            {tags.length > 3 && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <span className="inline-flex items-center rounded-full border px-2 py-0.5 text-xs bg-bg-card text-text-secondary">
                    +{tags.length - 3}
                  </span>
                </TooltipTrigger>
                <TooltipContent>{tags.slice(3).join(', ')}</TooltipContent>
              </Tooltip>
            )}
          </div>
        );
      },
    },
    {
      accessorKey: 'ext_json',
      header: t('extJson', '扩展'),
      meta: { cellClassName: 'max-w-[15vw]' },
      cell: ({ row }) => {
        const value = (row.getValue('ext_json') as string) || '';
        if (!value) {
          return <div className="text-text-secondary text-xs">-</div>;
        }
        const preview = value.length > 30 ? value.slice(0, 30) + '…' : value;
        const tooltip = value.length > 800 ? value.slice(0, 800) + '…' : value;
        return (
          <Tooltip>
            <TooltipTrigger asChild>
              <span
                className="inline-block max-w-full truncate text-xs text-text-secondary cursor-pointer"
                onClick={() => showEditExtModal(row.original)}
                title={value}
              >
                {preview}
              </span>
            </TooltipTrigger>
            <TooltipContent className="max-w-[40vw] whitespace-pre-wrap break-all font-mono text-xs">
              {tooltip}
            </TooltipContent>
          </Tooltip>
        );
      },
    },
    {
      accessorKey: 'run',
      header: t('Parse'),
      // meta: { cellClassName: 'min-w-[20vw]' },
      cell: ({ row }) => {
        return (
          <ParseDropdownButton
            record={row.original}
            showChangeParserModal={showChangeParserModal}
          />
        );
      },
    },
    {
      id: 'run-status',
      header: '',
      cell: ({ row }) => {
        return (
          <ParsingStatusCell
            record={row.original}
            showChangeParserModal={showChangeParserModal}
            showLog={showLog}
          />
        );
      },
    },
    {
      id: 'actions',
      header: t('action'),
      enableHiding: false,
      cell: ({ row }) => {
        const record = row.original;

        return (
          <DatasetActionCell
            record={record}
            showRenameModal={showRenameModal}
            showEditTagsModal={showEditTagsModal}
            showEditCustomerTagsModal={showEditCustomerTagsModal}
            showEditExtModal={showEditExtModal}
          />
        );
      },
    },
  ];

  return columns;
}
