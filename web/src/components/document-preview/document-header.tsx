import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import { formatDate } from '@/utils/date';
import { formatBytes } from '@/utils/file-util';
import { useTranslation } from 'react-i18next';

type Props = {
  size: number;
  name: string;
  create_date: string;
  tags?: string[];
  className?: string;
};

export default ({ size, name, create_date, tags, className }: Props) => {
  const sizeName = formatBytes(size);
  const dateStr = formatDate(create_date);

  const { t } = useTranslation();

  return (
    <header className={className}>
      <h2 className="text-2xl font-semibold truncate">{name}</h2>
      <dl
        className="
        text-text-secondary text-sm flex flex-wrap items-center gap-y-2
        [&_dt]:after:content-[':'] [&_dt]:after:me-[.5ch]
        [&_dd]:me-[2ch]
      "
      >
        <dt>{t('chunk.size')}</dt>
        <dd>{sizeName}</dd>

        <dt>{t('chunk.uploadedTime')}</dt>
        <dd>{dateStr}</dd>

        {tags && tags.length > 0 && (
          <>
            <dt>{t('tags', 'Tags')}</dt>
            <dd className="flex flex-wrap gap-1">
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
            </dd>
          </>
        )}
      </dl>
    </header>
  );
};
