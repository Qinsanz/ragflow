import { FilterCollection } from '@/components/list-filter-bar/interface';
import { useFetchKnowledgeList } from '@/hooks/use-knowledge-request';
import {
  buildCreateByFilter,
  buildCreateByNameFilter,
  buildOwnersFilter,
} from '@/utils/list-filter-util';

export function useSelectOwners() {
  const { list } = useFetchKnowledgeList();

  // 三个 filter group:
  //   - Owner (tenant_id 维度, 老逻辑保留)
  //   - 创建人 ID (create_by, 外部 caller 传入)
  //   - 创建人名称 (create_by_name, 外部 caller 传入)
  // 后两个 list 为空时 filter-popover 仍会渲染分组标题 + 搜索框, 不影响 UX。
  const filters: FilterCollection[] = [
    buildOwnersFilter(list),
    buildCreateByFilter(list, '创建人 ID') as FilterCollection,
    buildCreateByNameFilter(list, '创建人名称') as FilterCollection,
  ];

  return filters;
}
