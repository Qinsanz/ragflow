import message from '@/components/ui/message';
import { DocumentApiAction } from '@/hooks/use-document-request';
import { IDocumentInfo } from '@/interfaces/database/document';
import i18n from '@/locales/config';
import kbService from '@/services/knowledge-service';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { useCallback, useState } from 'react';

export type UseEditDocumentTagsShowType = {
  showEditTagsModal: (record: IDocumentInfo) => void;
};

export function useEditDocumentTags() {
  const queryClient = useQueryClient();
  const [visible, setVisible] = useState(false);
  const [initialTags, setInitialTags] = useState<string[]>([]);
  const [currentDocumentId, setCurrentDocumentId] = useState<string>('');

  const {
    mutateAsync,
    data,
    isPending: loading,
  } = useMutation({
    mutationKey: ['updateDocumentTags'],
    mutationFn: async ({
      doc_id,
      tags,
    }: {
      doc_id: string;
      tags: string[];
    }) => {
      const { data } = await kbService.document_update_tags({ doc_id, tags });
      return data.code;
    },
  });

  const showEditTagsModal = useCallback((record: IDocumentInfo) => {
    setInitialTags(record.tags || []);
    setCurrentDocumentId(record.id);
    setVisible(true);
  }, []);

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
