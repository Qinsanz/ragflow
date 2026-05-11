import message from '@/components/ui/message';
import { DocumentApiAction } from '@/hooks/use-document-request';
import { IDocumentInfo } from '@/interfaces/database/document';
import i18n from '@/locales/config';
import kbService from '@/services/knowledge-service';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { useCallback, useState } from 'react';

export type TagFieldName = 'tags' | 'customer_tags';

export type UseEditDocumentTagsShowType = {
  showEditTagsModal: (record: IDocumentInfo) => void;
};

/**
 * 单文档编辑标签 hook。
 * @param field 'tags'（默认，业务标签）| 'customer_tags'（客户标签）。
 *              传 customer_tags 时：initialTags 取 record.customer_tags，
 *              并在 API 请求 body 里加 field=customer_tags 让后端切换列。
 */
export function useEditDocumentTags(field: TagFieldName = 'tags') {
  const queryClient = useQueryClient();
  const [visible, setVisible] = useState(false);
  const [initialTags, setInitialTags] = useState<string[]>([]);
  const [currentDocumentId, setCurrentDocumentId] = useState<string>('');

  const {
    mutateAsync,
    data,
    isPending: loading,
  } = useMutation({
    mutationKey: ['updateDocumentTags', field],
    mutationFn: async ({
      doc_id,
      tags,
    }: {
      doc_id: string;
      tags: string[];
    }) => {
      const payload: Record<string, any> = { doc_id, tags };
      // 兼容老 caller：field === 'tags' 时不必显式传，避免影响向后兼容
      if (field !== 'tags') {
        payload.field = field;
      }
      const { data } = await kbService.document_update_tags(payload);
      return data.code;
    },
  });

  const showEditTagsModal = useCallback(
    (record: IDocumentInfo) => {
      const initial =
        field === 'customer_tags'
          ? record.customer_tags || []
          : record.tags || [];
      setInitialTags(initial);
      setCurrentDocumentId(record.id);
      setVisible(true);
    },
    [field],
  );

  const hideEditTagsModal = useCallback(() => {
    setVisible(false);
  }, []);

  const onTagsUpdateOk = useCallback(
    async (tags: string[]) => {
      const code = await mutateAsync({ doc_id: currentDocumentId, tags });
      if (code === 0) {
        message.success(i18n.t('message.modified'));
        queryClient.invalidateQueries({
          queryKey: [DocumentApiAction.FetchDocumentList],
        });
        hideEditTagsModal();
      }
    },
    [currentDocumentId, mutateAsync, queryClient, hideEditTagsModal],
  );

  return {
    editTagsVisible: visible,
    initialTags,
    hideEditTagsModal,
    onTagsUpdateOk,
    showEditTagsModal,
    editTagsLoading: loading,
    data,
  };
}
