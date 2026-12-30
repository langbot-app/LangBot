import { Navigate, useSearchParams } from 'react-router-dom';
import SkillDetailContent from '@/app/home/skills/SkillDetailContent';

export default function SkillsPage() {
  const [params] = useSearchParams();
  const id =
    params.get('id') || (params.get('action') === 'create' ? 'new' : null);
  return id ? (
    <SkillDetailContent key={id} id={id} />
  ) : (
    <Navigate to="/home/add-extension" replace />
  );
}
