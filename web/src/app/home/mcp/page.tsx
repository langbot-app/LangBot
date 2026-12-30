import { Navigate, useSearchParams } from 'react-router-dom';
import MCPDetailContent from './MCPDetailContent';

export default function MCPPage() {
  const [searchParams] = useSearchParams();
  const detailId = searchParams.get('id');
  return detailId ? (
    <MCPDetailContent key={detailId} id={detailId} />
  ) : (
    <Navigate to="/home/extensions" replace />
  );
}
