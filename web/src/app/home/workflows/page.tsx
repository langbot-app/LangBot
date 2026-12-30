import { useNavigate, useSearchParams } from 'react-router-dom';
import { ResourceIndex } from '../components/resource-index';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import AgentCreateContent from '@/app/home/agents/components/AgentCreateContent';
import WorkflowDetailContent from './WorkflowDetailContent';

export default function WorkflowPage() {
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

  return <ResourceIndex resource="pipelines" initialKind="workflow" />;
}
