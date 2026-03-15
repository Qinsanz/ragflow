import {
  FilterCollection,
  FilterType,
} from '@/components/list-filter-bar/interface';
import { useTranslate } from '@/hooks/common-hooks';
import { useGetDocumentFilter } from '@/hooks/use-document-request';
import { useMemo } from 'react';

export const EMPTY_METADATA_FIELD = 'empty_metadata';
export const EMPTY_TAGS_FIELD = 'empty_tags';
export const NON_EMPTY_TAGS_FIELD = 'non_empty_tags';

export function useSelectDatasetFilters() {
  const { t } = useTranslate('knowledgeDetails');
  const { filter, onOpenChange } = useGetDocumentFilter();

  const fileTypes = useMemo(() => {
    if (filter.suffix) {
      return Object.keys(filter.suffix).map((x) => ({
        id: x,
        label: x.toUpperCase(),
        count: filter.suffix[x],
      }));
    }
  }, [filter.suffix]);
  const fileStatus = useMemo(() => {
    let list = [] as FilterType[];
    if (filter.run_status) {
      list = Object.keys(filter.run_status).map((x) => ({
        id: x,
        label: t(`runningStatus${x}`),
        count: filter.run_status[x as unknown as number],
      }));
    }
    return list;
  }, [filter.run_status, t]);
  const tags = useMemo(() => {
    if (filter.tags) {
      return Object.keys(filter.tags).map((x) => ({
        id: x,
        label: x,
        count: filter.tags[x],
      }));
    }
    return [];
  }, [filter.tags]);

  const filters: FilterCollection[] = useMemo(() => {
    return [
      { field: 'type', label: t('fileType', 'File Type'), list: fileTypes },
      { field: 'run', label: t('status', 'Status'), list: fileStatus },
      {
        field: 'tags',
        label: t('tags', 'Tags'),
        list: [
          {
            id: EMPTY_TAGS_FIELD,
            label: t('emptyTags', 'No tags'),
            count: filter.empty_tags?.count ?? 0,
          },
          {
            id: NON_EMPTY_TAGS_FIELD,
            label: t('nonEmptyTags', 'Has tags'),
            count: filter.non_empty_tags?.count ?? 0,
          },
          ...tags,
        ],
        canSearch: true,
      },
    ] as FilterCollection[];
  }, [
    fileStatus,
    fileTypes,
    tags,
    t,
    filter.empty_tags,
    filter.non_empty_tags,
  ]);

  const filterGroup = {
    [t('systemAttribute')]: ['type', 'run', 'tags'],
  };
  return { filters, onOpenChange, filterGroup };
}
