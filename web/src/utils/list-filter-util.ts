export type FilterType = {
  id: string;
  label: string;
  count: number;
};

export function groupListByType<T extends Record<string, any>>(
  list: T[],
  idField: string,
  labelField: string,
) {
  const fileTypeList: FilterType[] = [];
  list.forEach((x) => {
    const item = fileTypeList.find((y) => y.id === x[idField]);
    if (!item) {
      fileTypeList.push({ id: x[idField], label: x[labelField], count: 1 });
    } else {
      item.count += 1;
    }
  });

  return fileTypeList;
}

export function groupListByArray<T extends Record<string, any>>(
  list: T[],
  idField: string,
) {
  const fileTypeList: FilterType[] = [];
  list.forEach((x) => {
    if (Array.isArray(x[idField])) {
      x[idField].forEach((j) => {
        const item = fileTypeList.find((i) => i.id === j);
        if (!item) {
          fileTypeList.push({ id: j, label: j, count: 1 });
        } else {
          item.count += 1;
        }
      });
    }
  });

  return fileTypeList;
}

export function buildOwnersFilter<T extends Record<string, any>>(
  list: T[],
  nickName?: string,
) {
  const owners = groupListByType(list, 'tenant_id', nickName || 'nickname');

  return { field: 'owner', list: owners, label: 'Owner' };
}

/**
 * 按 KB 列表里的某个字段聚合可选筛选项,空值/null 自动跳过。
 * 用于 create_by / create_by_name 这类"外部 caller 可选传入,不一定每个 KB 都有值"的字段。
 */
export function groupListByTypeSkipEmpty<T extends Record<string, any>>(
  list: T[],
  idField: string,
  labelField: string,
) {
  const out: FilterType[] = [];
  list.forEach((x) => {
    const id = x[idField];
    if (id === null || id === undefined || id === '') return;
    const label = x[labelField] || id;
    const item = out.find((y) => y.id === id);
    if (!item) {
      out.push({ id: String(id), label: String(label), count: 1 });
    } else {
      item.count += 1;
    }
  });
  return out;
}

export function buildCreateByFilter<T extends Record<string, any>>(
  list: T[],
  label = 'Create By',
) {
  return {
    field: 'create_by',
    list: groupListByTypeSkipEmpty(list, 'create_by', 'create_by'),
    label,
    canSearch: true,
  };
}

export function buildCreateByNameFilter<T extends Record<string, any>>(
  list: T[],
  label = 'Create By Name',
) {
  return {
    field: 'create_by_name',
    list: groupListByTypeSkipEmpty(list, 'create_by_name', 'create_by_name'),
    label,
    canSearch: true,
  };
}
