import message from '@/components/ui/message';
import { DocumentApiAction } from '@/hooks/use-document-request';
import kbService from '@/services/knowledge-service';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { useCallback, useState } from 'react';

export type UseBulkEditTagsShowType = {
  showBulkEditTagsModal: (documentIds: string[]) => void;
};

export function useBulkEditTags() {
  const queryClient = useQueryClient();
  const [visible, setVisible] = useState(false);
  const [selectedDocumentIds, setSelectedDocumentIds] = useState<string[]>([]);

  const {
    mutateAsync,
    data,
    isPending: loading,
  } = useMutation({
    mutationKey: ['bulkUpdateDocumentTags'],
    mutationFn: async ({
      doc_ids,
      tags,
      add_tags,
      remove_tags,
    }: {
      doc_ids: string[];
      tags?: string[];
      add_tags?: string[];
      remove_tags?: string[];
    }) => {
      const { data } = await kbService.bulkUpdateDocumentTags({
        doc_ids,
        tags,
        add_tags,
        remove_tags,
      });
      return data.code;
    },
  });

  const showBulkEditTagsModal = useCallback((documentIds: string[]) => {
    setSelectedDocumentIds(documentIds);
    setVisible(true);
  }, []);

  const hideBulkEditTagsModal = useCallback(() => {
    setVisible(false);
  }, []);

  const onTagsUpdateOk = useCallback(
    async (params: {
      tags?: string[];
      add_tags?: string[];
      remove_tags?: string[];
    }) => {
      const code = await mutateAsync({
        doc_ids: selectedDocumentIds,
        ...params,
      });
      if (code === 0) {
        message.success('Tags updated successfully');
        queryClient.invalidateQueries({
          queryKey: [DocumentApiAction.FetchDocumentList],
        });
        hideBulkEditTagsModal();
      }
    },
    [selectedDocumentIds, mutateAsync, queryClient, hideBulkEditTagsModal],
  );

  return {
    bulkEditTagsVisible: visible,
    selectedDocumentIds,
    hideBulkEditTagsModal,
    onTagsUpdateOk,
    showBulkEditTagsModal,
    bulkEditTagsLoading: loading,
    data,
  };
}
