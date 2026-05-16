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
export const EMPTY_CUSTOMER_TAGS_FIELD = 'empty_customer_tags';
export const NON_EMPTY_CUSTOMER_TAGS_FIELD = 'non_empty_customer_tags';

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
  // qh-fork(2026-05-15): 大 KB 可能有数千 unique tag, 老代码 spread 全部进 checkbox list
  // → 浏览器渲染 thousands of DOM 节点直接卡死。改成按 count 排序后只取 top 50,
  // 配合 canSearch 输入框在 displayed 50 内本地过滤。要找 top 50 之外的标签暂不支持
  // (将来加 backend autocomplete API 时再扩)。
  const TAG_DISPLAY_LIMIT = 50;
  const tags = useMemo(() => {
    if (filter.tags) {
      return Object.keys(filter.tags)
        .map((x) => ({
          id: x,
          label: x,
          count: filter.tags[x],
        }))
        .sort((a, b) => (b.count || 0) - (a.count || 0))
        .slice(0, TAG_DISPLAY_LIMIT);
    }
    return [];
  }, [filter.tags]);

  // 客户标签：同上的 top-N 截断, 避免大 KB 数千 customer_tag 把页面挤死。
  const customerTags = useMemo(() => {
    if (filter.customer_tags) {
      return Object.keys(filter.customer_tags)
        .map((x) => ({
          id: x,
          label: x,
          count: (filter.customer_tags as Record<string, number>)[x],
        }))
        .sort((a, b) => (b.count || 0) - (a.count || 0))
        .slice(0, TAG_DISPLAY_LIMIT);
    }
    return [];
  }, [filter.customer_tags]);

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
        acceptCustomValues: true,
      },
      {
        field: 'customer_tags',
        label: t('customerTags', '客户标签'),
        list: [
          {
            id: EMPTY_CUSTOMER_TAGS_FIELD,
            label: t('emptyCustomerTags', '无客户标签'),
            count: filter.empty_customer_tags?.count ?? 0,
          },
          {
            id: NON_EMPTY_CUSTOMER_TAGS_FIELD,
            label: t('nonEmptyCustomerTags', '有客户标签'),
            count: filter.non_empty_customer_tags?.count ?? 0,
          },
          ...customerTags,
        ],
        canSearch: true,
        acceptCustomValues: true,
      },
    ] as FilterCollection[];
  }, [
    fileStatus,
    fileTypes,
    tags,
    customerTags,
    t,
    filter.empty_tags,
    filter.non_empty_tags,
    filter.empty_customer_tags,
    filter.non_empty_customer_tags,
  ]);

  const filterGroup = {
    [t('systemAttribute')]: ['type', 'run', 'tags', 'customer_tags'],
  };
  return { filters, onOpenChange, filterGroup };
}
