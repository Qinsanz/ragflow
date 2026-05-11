import { TagSelector } from '@/components/tag-selector';
import { ButtonLoading } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Textarea } from '@/components/ui/textarea';
import { useFetchTagList } from '@/hooks/use-knowledge-request';
import { IModalProps } from '@/interfaces/common';
import { zodResolver } from '@hookform/resolvers/zod';
import { TFunction } from 'i18next';
import { useForm } from 'react-hook-form';
import { useTranslation } from 'react-i18next';
import { z } from 'zod';
import { FileUploader } from '../file-uploader';
import { RAGFlowFormItem } from '../ragflow-form';
import { Form } from '../ui/form';
import { Switch } from '../ui/switch';

function buildUploadFormSchema(t: TFunction) {
  const FormSchema = z.object({
    parseOnCreation: z.boolean().optional(),
    tags: z.array(z.string()).optional(),
    customer_tags: z.array(z.string()).optional(),
    ext_json: z.string().optional(),
    // Update schema to allow files with path property to handle folder uploads
    fileList: z
      .array(
        z.instanceof(File).or(
          z.object({
            file: z.instanceof(File),
            path: z.string(), // Store the relative path for files in folders
          }),
        ),
      )
      .min(1, { message: t('fileManager.pleaseUploadAtLeastOneFile') }),
  });

  return FormSchema;
}

export type UploadFormSchemaType = z.infer<
  ReturnType<typeof buildUploadFormSchema>
>;

const UploadFormId = 'UploadFormId';

type UploadFormProps = {
  submit: (values?: UploadFormSchemaType) => void;
  showParseOnCreation?: boolean;
};

function UploadForm({ submit, showParseOnCreation }: UploadFormProps) {
  const { t } = useTranslation();
  const FormSchema = buildUploadFormSchema(t);
  const { list: availableTags, loading: tagsLoading } = useFetchTagList();
  // 客户标签下拉数据独立：不复用业务标签，否则用户在客户标签里看到的全是业务标签条目，
  // 与"编辑客户标签"语义不符（与 EditTagsModal/BulkEditTagsModal 同款 tagField 设计）。
  const { list: availableCustomerTags, loading: customerTagsLoading } =
    useFetchTagList(undefined, 'customer_tag_kwd');

  type UploadFormSchemaType = z.infer<typeof FormSchema>;
  const form = useForm<UploadFormSchemaType>({
    resolver: zodResolver(FormSchema),
    defaultValues: {
      parseOnCreation: false,
      tags: [],
      customer_tags: [],
      ext_json: '',
      fileList: [],
    },
  });

  return (
    <Form {...form}>
      <form
        onSubmit={form.handleSubmit(submit)}
        id={UploadFormId}
        className="space-y-4"
      >
        {showParseOnCreation && (
          <RAGFlowFormItem
            name="parseOnCreation"
            label={t('fileManager.parseOnCreation')}
          >
            {(field) => (
              <Switch
                data-testid="parse-on-creation-toggle"
                onCheckedChange={field.onChange}
                checked={field.value}
              />
            )}
          </RAGFlowFormItem>
        )}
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
                '选择或新建客户标签...',
              )}
            />
          )}
        </RAGFlowFormItem>
        <RAGFlowFormItem
          name="ext_json"
          label={t('fileManager.extJson', '扩展参数（JSON / 文本）')}
        >
          {(field) => (
            <Textarea
              {...field}
              rows={4}
              placeholder={t(
                'fileManager.extJsonPlaceholder',
                '自由文本 / JSON / 长链接 ...',
              )}
            />
          )}
        </RAGFlowFormItem>
        <RAGFlowFormItem name="fileList" label={''}>
          {(field) => (
            <FileUploader
              value={field.value}
              onValueChange={field.onChange}
              accept={{}}
              data-testid="dataset-upload-dropzone"
            />
          )}
        </RAGFlowFormItem>
      </form>
    </Form>
  );
}

type FileUploadDialogProps = IModalProps<UploadFormSchemaType> &
  Pick<UploadFormProps, 'showParseOnCreation'>;
export function FileUploadDialog({
  hideModal,
  onOk,
  loading,
  showParseOnCreation = false,
}: FileUploadDialogProps) {
  const { t } = useTranslation();

  return (
    <Dialog open onOpenChange={hideModal}>
      <DialogContent data-testid="dataset-upload-modal">
        <DialogHeader>
          <DialogTitle>{t('fileManager.uploadFile')}</DialogTitle>
        </DialogHeader>
        {/* <Tabs defaultValue="account">
          <TabsList className="grid w-full grid-cols-2 mb-4">
            <TabsTrigger value="account">{t('fileManager.local')}</TabsTrigger>
            <TabsTrigger value="password">{t('fileManager.s3')}</TabsTrigger>
          </TabsList>
          <TabsContent value="account">
            <UploadForm
              submit={onOk!}
              showParseOnCreation={showParseOnCreation}
            ></UploadForm>
          </TabsContent>
          <TabsContent value="password">{t('common.comingSoon')}</TabsContent>
        </Tabs> */}
        <UploadForm submit={onOk!} showParseOnCreation={showParseOnCreation} />
        <DialogFooter>
          <ButtonLoading type="submit" loading={loading} form={UploadFormId}>
            {t('common.save')}
          </ButtonLoading>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
