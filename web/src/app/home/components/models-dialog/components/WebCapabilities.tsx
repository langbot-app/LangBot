import { useTranslation } from 'react-i18next';
import { Badge } from '@/components/ui/badge';

export default function WebCapabilities({
  abilities = [],
}: {
  abilities?: string[];
}) {
  const { t } = useTranslation();
  return (
    <>
      {abilities.includes('web_search') && (
        <Badge variant="outline">{t('models.webSearchAbility')}</Badge>
      )}
      {abilities.includes('url_context') && (
        <Badge variant="outline">{t('models.urlContextAbility')}</Badge>
      )}
    </>
  );
}
