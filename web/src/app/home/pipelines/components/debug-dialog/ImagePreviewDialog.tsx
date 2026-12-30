import { useLayoutEffect } from 'react';
import { useTranslation } from 'react-i18next';
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog';

interface ImagePreviewDialogProps {
  open: boolean;
  imageUrl: string;
  onClose: () => void;
}

export default function ImagePreviewDialog({
  open,
  imageUrl,
  onClose,
}: ImagePreviewDialogProps) {
  const { t } = useTranslation();
  const visible = open && Boolean(imageUrl);

  // The parent sheet still owns Radix's Escape listener during the opening frame.
  // Scope Escape to this preview from its first paint.
  useLayoutEffect(() => {
    if (!visible) return;
    const closePreview = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.isComposing || event.defaultPrevented)
        return;
      event.preventDefault();
      event.stopPropagation();
      onClose();
    };
    window.addEventListener('keydown', closePreview, true);
    return () => window.removeEventListener('keydown', closePreview, true);
  }, [visible, onClose]);

  if (!visible) return null;

  return (
    <Dialog open onOpenChange={(next) => !next && onClose()}>
      <DialogContent
        aria-describedby={undefined}
        className="w-fit min-w-36 max-w-[94vw] gap-3 p-3 sm:max-w-[90vw]"
      >
        <DialogTitle className="px-1 pe-8 text-sm">
          {t('knowledge.documentsTab.image')}
        </DialogTitle>
        <img
          src={imageUrl}
          referrerPolicy="no-referrer"
          alt={t('common.preview')}
          className="max-h-[calc(90dvh-5rem)] max-w-full justify-self-center rounded-lg object-contain"
        />
      </DialogContent>
    </Dialog>
  );
}
