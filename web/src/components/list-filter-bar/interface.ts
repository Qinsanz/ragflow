export type FilterType = {
  id: string;
  field?: string;
  label: string | JSX.Element;
  list?: FilterType[];
  value?: string | string[];
  count?: number;
  canSearch?: boolean;
};
export type FilterCollection = {
  field: string;
  label: string;
  list: FilterType[];
  canSearch?: boolean;
  // qh-fork(2026-05-15): true 表示搜索框里输入的任意值都允许作为筛选项 (典型场景: tags / customer_tags
  // 由用户自由编辑, 大 KB 可能有数千 unique 值, 前端只展示 top N, 输入框输入的 token 直接当一个候选)。
  acceptCustomValues?: boolean;
};
export type FilterValue = Record<
  string,
  Array<string> | Record<string, Array<string>>
>;
export type FilterChange = (value: FilterValue) => void;
