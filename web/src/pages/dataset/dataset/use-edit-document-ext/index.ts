import message from '@/components/ui/message';
import { DocumentApiAction } from '@/hooks/use-document-request';
import { IDocumentInfo } from '@/interfaces/database/document';
import i18n from '@/locales/config';
import kbService from '@/services/knowledge-service';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { useCallback, useState } from 'react';

export type UseEditDocumentExtShowType = {
  showEditExtModal: (record: IDocumentInfo) => void;
};

export function useEditDocumentExt() {
  const queryClient = useQueryClient();
  const [visible, setVisible] = useState(false);
  const [initialExt, setInitialExt] = useState<string>('');
  const [currentDocumentId, setCurrentDocumentId] = useState<string>('');

  const {
    mutateAsync,
    data,
    isPending: loading,
  } = useMutation({
    mutationKey: ['updateDocumentExt'],
    mutationFn: async ({
      doc_id,
      ext_json,
    }: {
      doc_id: string;
      ext_json: string;
    }) => {
      const { data } = await kbService.document_update_ext({
        doc_id,
        ext_json,
      });
      return data.code;
    },
  });

  const showEditExtModal = useCallback((record: IDocumentInfo) => {
    setInitialExt(record.ext_json || '');
    setCurrentDocumentId(record.id);
    setVisible(true);
  }, []);

  const hideEditExtModal = useCallback(() => {
    setVisible(false);
  }, []);

  const onExtUpdateOk = useCallback(
    async (ext_json: string) => {
      const code = await mutateAsync({
        doc_id: currentDocumentId,
        ext_json,
      });
      if (code === 0) {
        message.success(i18n.t('message.modified'));
        queryClient.invalidateQueries({
          queryKey: [DocumentApiAction.FetchDocumentList],
        });
        hideEditExtModal();
      }
    },
    [currentDocumentId, mutateAsync, queryClient, hideEditExtModal],
  );

  return {
    editExtVisible: visible,
    initialExt,
    hideEditExtModal,
    onExtUpdateOk,
    showEditExtModal,
    editExtLoading: loading,
    data,
  };
}
