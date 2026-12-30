import { useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { ResourceIndex } from '../components/resource-index';
import { useCurrentWorkspace } from '@/app/infra/http';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import PipelineMigration, {
  migrationWorkspaceKey,
} from '@/app/home/pipelines/PipelineMigration';
import AgentDetailContent from './AgentDetailContent';

export default function AgentsPage() {
  const [searchParams] = useSearchParams();
  const detailId = searchParams.get('id');
  const workspace = useCurrentWorkspace();
  const { refreshPipelines } = useSidebarData();
  const [revision, setRevision] = useState(0);
  const scopeKey = migrationWorkspaceKey(workspace);

  return (
    <div className="flex h-full min-h-0 flex-col">
      {workspace && workspace.permissions.includes('resource.view') && (
        <PipelineMigration
          key={scopeKey}
          workspace={workspace}
          onComplete={() => {
            void refreshPipelines();
            setRevision((current) => current + 1);
          }}
        />
      )}
      <div className="flex-1 min-h-0">
        {detailId ? (
          <AgentDetailContent
            key={detailId}
            id={detailId}
            pipelineRevision={`${scopeKey}:${revision}`}
          />
        ) : (
          <ResourceIndex resource="pipelines" />
        )}
      </div>
    </div>
  );
}
