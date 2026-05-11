'use client';

import { zodResolver } from '@hookform/resolvers/zod';
import { useForm, useWatch } from 'react-hook-form';
import { z } from 'zod';

import { CrossLanguageFormField } from '@/components/cross-language-form-field';
import { FormContainer } from '@/components/form-container';
import {
  MetadataFilter,
  MetadataFilterSchema,
} from '@/components/metadata-filter';
import { RAGFlowFormItem } from '@/components/ragflow-form';
import {
  RerankFormFields,
  initialTopKValue,
  topKSchema,
} from '@/components/rerank';
import {
  SimilaritySliderFormField,
  initialSimilarityThresholdValue,
  initialVectorSimilarityWeightValue,
  similarityThresholdSchema,
  vectorSimilarityWeightSchema,
} from '@/components/similarity-slider';
import { TagSelector } from '@/components/tag-selector';
import { ButtonLoading } from '@/components/ui/button';
import {
  Form,
  FormControl,
  FormField,
  FormItem,
  FormMessage,
} from '@/components/ui/form';
import { Textarea } from '@/components/ui/textarea';
import { UseKnowledgeGraphFormField } from '@/components/use-knowledge-graph-item';
import {
  useFetchTagList,
  useTestRetrieval,
} from '@/hooks/use-knowledge-request';
import { ITestRetrievalRequestBody } from '@/interfaces/request/knowledge';
import { trim } from 'lodash';
import { Send } from 'lucide-react';
import { useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import { useParams } from 'react-router';

type TestingFormProps = Pick<
  ReturnType<typeof useTestRetrieval>,
  'loading' | 'refetch' | 'setValues'
>;

export default function TestingForm({
  loading,
  refetch,
  setValues,
}: TestingFormProps) {
  const { t } = useTranslation();
  const { id } = useParams();
  const knowledgeBaseId = id;

  const formSchema = z.object({
    question: z.string().min(1, {
      message: t('knowledgeDetails.testTextPlaceholder'),
    }),
    ...similarityThresholdSchema,
    ...vectorSimilarityWeightSchema,
    ...topKSchema,
    use_kg: z.boolean().optional(),
    kb_ids: z.array(z.string()).optional(),
    tags: z.array(z.string()).optional(),
    customer_tags: z.array(z.string()).optional(),
    ...MetadataFilterSchema,
  });

  const form = useForm<z.infer<typeof formSchema>>({
    resolver: zodResolver(formSchema),
    defaultValues: {
      ...initialSimilarityThresholdValue,
      ...initialVectorSimilarityWeightValue,
      ...initialTopKValue,
      use_kg: false,
      kb_ids: [knowledgeBaseId],
      tags: [],
      customer_tags: [],
    },
  });

  // 业务标签下拉:tag_kwd 聚合数据(默认)
  const { list: availableTags, loading: tagsLoading } = useFetchTagList(
    knowledgeBaseId,
    'tag_kwd',
  );
  // 客户标签下拉:独立 customer_tag_kwd 聚合数据,避免与业务标签串台
  const { list: availableCustomerTags, loading: customerTagsLoading } =
    useFetchTagList(knowledgeBaseId, 'customer_tag_kwd');

  const question = form.watch('question');

  const values = useWatch({ control: form.control });

  useEffect(() => {
    // 原代码用 as Required<...> 把 optional 强转必填,与 ITestRetrievalRequestBody
    // (字段全是 optional) 类型冲突。改成 unknown 中转,行为不变 — setValues 内部
    // 只读取已存在的字段。
    setValues(values as unknown as ITestRetrievalRequestBody);
  }, [setValues, values]);

  function onSubmit() {
    refetch();
  }

  return (
    <Form {...form}>
      <form
        className="size-full flex flex-col"
        onSubmit={form.handleSubmit(onSubmit)}
      >
        <div className="px-5 h-0 flex-1">
          <FormContainer className="p-5 h-full overflow-auto">
            <SimilaritySliderFormField
              isTooltipShown={true}
            ></SimilaritySliderFormField>
            <RerankFormFields></RerankFormFields>
            <UseKnowledgeGraphFormField name="use_kg"></UseKnowledgeGraphFormField>
            <CrossLanguageFormField
              name={'cross_languages'}
            ></CrossLanguageFormField>
            <RAGFlowFormItem name="tags" label={t('fileManager.tags')}>
              {(field) => (
                <TagSelector
                  value={field.value}
                  onChange={field.onChange}
                  availableTags={availableTags}
                  isLoading={tagsLoading}
                  placeholder={t('fileManager.selectTags', 'Select tags...')}
                />
              )}
            </RAGFlowFormItem>
            <RAGFlowFormItem
              name="customer_tags"
              label={t('fileManager.customerTags', '客户标签')}
            >
              {(field) => (
                <TagSelector
                  value={field.value}
                  onChange={field.onChange}
                  availableTags={availableCustomerTags}
                  isLoading={customerTagsLoading}
                  placeholder={t(
                    'fileManager.selectCustomerTags',
                    '选择客户标签...',
                  )}
                />
              )}
            </RAGFlowFormItem>
            {/* MetadataFilter 内部自带 tag_kwd TagSelector,与上面我加的「标签」
                重复(截图 #16 双重 Tag 输入)。hideTagSelector=true 让它只保留
                元数据/metadata 部分,标签 / 客户标签由 testing-form 上面那两个 RAGFlowFormItem 负责。 */}
            <MetadataFilter prefix="" hideTagSelector></MetadataFilter>
          </FormContainer>
        </div>

        <footer className="flex-0 p-5">
          <FormField
            control={form.control}
            name="question"
            render={({ field }) => (
              <FormItem>
                {/* <FormLabel>{t('knowledgeDetails.testText')}</FormLabel> */}
                <FormControl>
                  <Textarea {...field}></Textarea>
                </FormControl>

                <FormMessage />
              </FormItem>
            )}
          />

          <div className="mt-2.5 text-end">
            <ButtonLoading
              type="submit"
              disabled={!!!trim(question)}
              loading={loading}
            >
              {/* {!loading && <CirclePlay />} */}
              {t('knowledgeDetails.testingLabel')}
              <Send />
            </ButtonLoading>
          </div>
        </footer>
      </form>
    </Form>
  );
}
