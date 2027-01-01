import { useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import KBDetailContent from './KBDetailContent';
import { useCurrentWorkspace } from '@/app/infra/http';

export default function KnowledgePage() {
  const { t } = useTranslation();
  const [searchParams] = useSearchParams();
  const detailId = searchParams.get('id');
  const workspace = useCurrentWorkspace();

  if (detailId) {
    return (
      <KBDetailContent
        key={`${workspace?.workspace.uuid}-${workspace?.placement_generation}-${detailId}`}
        id={detailId}
      />
    );
  }

  return (
    <div className="flex h-full items-center justify-center text-muted-foreground">
      <p>{t('knowledge.selectFromSidebar')}</p>
    </div>
  );
}
