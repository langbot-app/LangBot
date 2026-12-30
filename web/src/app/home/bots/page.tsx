import { Link, Navigate, useLocation, useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { systemInfo, useCurrentWorkspace } from '@/app/infra/http';
import { canStartWizard } from '@/app/wizard/access';
import BotDetailContent from './BotDetailContent';
import UpgradeChecksBanner from '@/app/home/components/upgrade-checks/UpgradeChecks';
import { useSidebarData } from '../components/home-sidebar/SidebarDataContext';
import { ResourceIndex } from '../components/resource-index';
import { NextBotStep, StartBot } from './bot-start';

export default function BotConfigPage() {
  const { t } = useTranslation();
  const [searchParams] = useSearchParams();
  const { state } = useLocation();
  const workspace = useCurrentWorkspace();
  const { bots } = useSidebarData();
  const detailId = searchParams.get('id');

  if (
    detailId === 'new' &&
    workspace &&
    !workspace.permissions.includes('resource.manage')
  )
    return <Navigate to="/home/bots" replace />;
  if (detailId) return <BotDetailContent key={detailId} id={detailId} />;

  const wizard = canStartWizard(workspace);
  const progress = wizard ? systemInfo.wizard_progress : null;
  const resume = !!(progress?.created_bot_uuid || progress?.selected_scenario);
  const highlighted =
    bots.find(
      (item) => item.id === (progress?.created_bot_uuid || state?.onboardedBot),
    ) ?? (bots.length === 1 ? bots[0] : undefined);

  return (
    <div className="flex h-full flex-col">
      <UpgradeChecksBanner />
      <ResourceIndex
        resource="bots"
        empty={
          workspace?.permissions.includes('resource.manage') ? (
            <StartBot resume={resume} />
          ) : undefined
        }
      >
        {highlighted && workspace?.permissions.includes('resource.manage') ? (
          <NextBotStep
            key={highlighted.id + ':' + highlighted.chatId}
            bot={highlighted}
            resume={resume && progress?.created_bot_uuid === highlighted.id}
          />
        ) : null}
        {bots.length > 0 &&
          resume &&
          (!highlighted || progress?.created_bot_uuid !== highlighted.id) && (
            <Link
              to="/wizard"
              className="mb-4 inline-flex text-sm font-medium text-(--lb-link) hover:underline"
            >
              {t('workspaceUx.resume')}
            </Link>
          )}
      </ResourceIndex>
    </div>
  );
}
