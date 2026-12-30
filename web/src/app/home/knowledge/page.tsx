import { useSearchParams } from 'react-router-dom';
import { ResourceIndex } from '../components/resource-index';
import KBDetailContent from './KBDetailContent';
import { useCurrentWorkspace } from '@/app/infra/http';

export default function KnowledgePage() {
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

  return <ResourceIndex resource="knowledgeBases" />;
}
