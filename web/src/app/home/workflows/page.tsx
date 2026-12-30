import { useNavigate, useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import AgentCreateContent from '@/app/home/agents/components/AgentCreateContent';
import WorkflowDetailContent from './WorkflowDetailContent';

export default function WorkflowPage() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { refreshPipelines } = useSidebarData();
  const [searchParams] = useSearchParams();
  const detailId = searchParams.get('id');

  if (detailId === 'new') {
    return (
      <AgentCreateContent
        allowedKinds={['workflow']}
        onCreated={(id) => {
          void refreshPipelines();
          navigate(`/home/workflows?id=${encodeURIComponent(id)}`);
        }}
      />
    );
  }

  if (detailId) {
    return <WorkflowDetailContent id={detailId} />;
  }

  return (
    <div className="flex h-full items-center justify-center text-muted-foreground">
      <p>{t('workflows.selectFromSidebar')}</p>
    </div>
  );
}
