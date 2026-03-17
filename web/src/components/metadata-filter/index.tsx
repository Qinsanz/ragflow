import { DatasetMetadata } from '@/constants/chat';
import { useTranslate } from '@/hooks/common-hooks';
import { useFetchTagListByKnowledgeIds } from '@/hooks/use-knowledge-request';
import { useEffect, useState } from 'react';
import { useFormContext, useWatch } from 'react-hook-form';
import { z } from 'zod';
import { SelectWithSearch } from '../originui/select-with-search';
import { RAGFlowFormItem } from '../ragflow-form';
import { TagSelector } from '../tag-selector';
import { MetadataFilterConditions } from './metadata-filter-conditions';
import { MetadataSemiAutoFields } from './metadata-semi-auto-fields';

type MetadataFilterProps = {
  prefix?: string;
  canReference?: boolean;
};

export const MetadataFilterSchema = {
  meta_data_filter: z
    .object({
      logic: z.string().optional(),
      method: z.string().optional(),
      manual: z
        .array(
          z.object({
            key: z.string(),
            op: z.string(),
            value: z.union([z.string(), z.array(z.string())]),
          }),
        )
        .optional(),
      semi_auto: z
        .array(
          z.union([
            z.string(),
            z.object({
              key: z.string(),
              op: z.string().optional(),
            }),
          ]),
        )
        .optional(),
      tag_kwd: z.array(z.string()).optional(),
    })
    .optional(),
};

export function MetadataFilter({
  prefix = '',
  canReference,
  hideTagSelector = false,
}: MetadataFilterProps & { hideTagSelector?: boolean }) {
  const { t } = useTranslate('chat');
  const form = useFormContext();

  const methodName = prefix + 'meta_data_filter.method';

  const kbIds: string[] = useWatch({
    control: form.control,
    name: prefix + 'kb_ids',
  });
  const metadata = useWatch({
    control: form.control,
    name: methodName,
  });
  const hasKnowledge = Array.isArray(kbIds) && kbIds.length > 0;

  const {
    list: availableTags,
    loading: tagsLoading,
    setKnowledgeIds,
  } = useFetchTagListByKnowledgeIds();

  const [prevKbIds, setPrevKbIds] = useState<string[]>([]);

  // Update knowledge ids when kbIds changes
  useEffect(() => {
    if (hasKnowledge && JSON.stringify(kbIds) !== JSON.stringify(prevKbIds)) {
      setKnowledgeIds(kbIds);
      setPrevKbIds(kbIds);
    }
  }, [kbIds, prevKbIds, setKnowledgeIds, hasKnowledge]);

  const MetadataOptions = Object.values(DatasetMetadata).map((x) => {
    return {
      value: x,
      label: t(`meta.${x}`),
    };
  });

  return (
    <>
      {hasKnowledge && (
        <RAGFlowFormItem
          label={t('metadata')}
          name={methodName}
          tooltip={t('metadataTip')}
        >
          <SelectWithSearch
            options={MetadataOptions}
            triggerClassName="!bg-bg-input"
          />
        </RAGFlowFormItem>
      )}
      {hasKnowledge && !hideTagSelector && (
        <RAGFlowFormItem
          name={`${prefix}meta_data_filter.tag_kwd`}
          label={t('fileManager.tags', 'Tags')}
        >
          {(field) => (
            <TagSelector
              value={field.value || []}
              onChange={field.onChange}
              availableTags={availableTags}
              isLoading={tagsLoading}
              placeholder={t('fileManager.selectTags', 'Select tags...')}
            />
          )}
        </RAGFlowFormItem>
      )}
      {hasKnowledge && metadata === DatasetMetadata.Manual && (
        <MetadataFilterConditions
          kbIds={kbIds}
          prefix={prefix}
          canReference={canReference}
        ></MetadataFilterConditions>
      )}
      {hasKnowledge && metadata === DatasetMetadata.SemiAutomatic && (
        <MetadataSemiAutoFields
          kbIds={kbIds}
          prefix={prefix}
        ></MetadataSemiAutoFields>
      )}
    </>
  );
}
