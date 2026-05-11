import { useFetchUserInfo } from '@/hooks/use-user-setting-request';
import { PropsWithChildren } from 'react';

export function SharedBadge({ children }: PropsWithChildren) {
  const { data: userInfo } = useFetchUserInfo();

  if (typeof children === 'string' && userInfo.nickname === children) {
    return null;
  }

  // HomeCard 右下角 sharedBadge 跟 Time 共用一行的 flex 容器。
  // 不加约束时长字符 (如 "创建人名称测试A" / "超级管理员") 会被挤成单字竖排 (截图 #27/#28)。
  // - whitespace-nowrap + truncate + inline-block: 单行截断, 不再换行竖排
  // - max-w-[120px]: 给左侧 Time 留够空间, 超长省略号
  // - flex-none: 防止被父级 flex justify-between 压缩到极小
  // - title 属性: hover 显示完整文本
  return (
    <span
      title={typeof children === 'string' ? children : undefined}
      className="bg-bg-card rounded-sm px-1 text-xs whitespace-nowrap truncate inline-block max-w-[120px] flex-none"
    >
      {children}
    </span>
  );
}
