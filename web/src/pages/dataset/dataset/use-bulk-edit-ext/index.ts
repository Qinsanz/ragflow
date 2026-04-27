import message from '@/components/ui/message';
import { DocumentApiAction } from '@/hooks/use-document-request';
import kbService from '@/services/knowledge-service';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { useCallback, useState } from 'react';

export type UseBulkEditExtShowType = {
  showBulkEditExtModal: (documentIds: string[]) => void;
};

export function useBulkEditExt() {
  const queryClient = useQueryClient();
  const [visible, setVisible] = useState(false);
  const [selectedDocumentIds, setSelectedDocumentIds] = useState<string[]>([]);

  const {
    mutateAsync,
    data,
    isPending: loading,
  } = useMutation({
    mutationKey: ['bulkUpdateDocumentExt'],
    mutationFn: async ({
      doc_ids,
      ext_json,
    }: {
      doc_ids: string[];
      ext_json: string;
    }) => {
      const { data } = await kbService.bulkUpdateDocumentExt({
        doc_ids,
        ext_json,
      });
      return data.code;
    },
  });

  const showBulkEditExtModal = useCallback((documentIds: string[]) => {
    setSelectedDocumentIds(documentIds);
    setVisible(true);
  }, []);

  const hideBulkEditExtModal = useCallback(() => {
    setVisible(false);
  }, []);

  const onExtUpdateOk = useCallback(
    async (ext_json: string) => {
      const code = await mutateAsync({
        doc_ids: selectedDocumentIds,
        ext_json,
      });
      if (code === 0) {
        message.success('Extension updated successfully');
        queryClient.invalidateQueries({
          queryKey: [DocumentApiAction.FetchDocumentList],
        });
        hideBulkEditExtModal();
      }
    },
    [selectedDocumentIds, mutateAsync, queryClient, hideBulkEditExtModal],
  );

  return {
    bulkEditExtVisible: visible,
    selectedDocumentIds,
    hideBulkEditExtModal,
    onExtUpdateOk,
    showBulkEditExtModal,
    bulkEditExtLoading: loading,
    data,
  };
}
