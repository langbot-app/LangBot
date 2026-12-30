import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  ArrowUpRight,
  ChevronDown,
  LayoutTemplate,
  Sparkles,
} from 'lucide-react';
import {
  backendClient,
  systemInfo,
  userInfo,
  useCurrentWorkspace,
} from '@/app/infra/http';
import type { LibraryWorkflow } from '@/app/infra/entities/space-share';
import { usableAssistantModels } from '@/app/home/components/assistant/assistant-models';
import MarketWorkflowCard from '@/app/home/workflows/market/MarketWorkflowCard';
import { useSpaceWebUrl } from '@/app/home/workflows/market/WorkflowLibraryDialog';
import { Button } from '@/components/ui/button';
import { Skeleton } from '@/components/ui/skeleton';

/** Whether the workspace assistant can take over here: it can run tools and has a model for it. */
export function useAssistantReady(): boolean {
  const workspace = useCurrentWorkspace();
  const allowed =
    !!userInfo?.account_uuid &&
    !!workspace?.permissions.includes('runtime.operate');
  const [ready, setReady] = useState(false);
  useEffect(() => {
    if (!allowed) return;
    let alive = true;
    backendClient
      .getProviderLLMModels()
      .then(({ models }) => {
        if (alive) setReady(usableAssistantModels(models).length > 0);
      })
      .catch(() => alive && setReady(false));
    return () => {
      alive = false;
    };
  }, [allowed]);
  return allowed && ready;
}

const FEATURED_TEMPLATES = 4;

/** On the done step: what to do next — keep going with the assistant, or start from a template. */
export function WizardNextSteps({
  assistantReady,
  busy,
  onAskAssistant,
  onUseTemplate,
}: {
  assistantReady: boolean;
  busy: boolean;
  onAskAssistant: () => void;
  onUseTemplate: (item: LibraryWorkflow) => void;
}) {
  const { t } = useTranslation();
  const spaceWebUrl = useSpaceWebUrl();
  const [expanded, setExpanded] = useState(false);
  const [templates, setTemplates] = useState<LibraryWorkflow[] | null>(null);

  useEffect(() => {
    if (!expanded || templates !== null) return;
    let alive = true;
    backendClient
      .listLibraryWorkflows({
        sort: 'popular',
        page: 1,
        page_size: FEATURED_TEMPLATES,
      })
      .then((res) => alive && setTemplates(res.workflows ?? []))
      .catch(() => alive && setTemplates([]));
    return () => {
      alive = false;
    };
  }, [expanded, templates]);

  const showTemplates = systemInfo.enable_marketplace;
  if (!assistantReady && !showTemplates) return null;

  return (
    <div data-testid="wizard-next-steps" className="space-y-2 text-left">
      {assistantReady && (
        <Button
          variant="outline"
          className="h-auto min-h-11 w-full whitespace-normal"
          disabled={busy}
          onClick={onAskAssistant}
          data-testid="wizard-next-assistant"
        >
          <Sparkles className="size-4 text-(--lb-link)" />
          {t('wizard.onboarding.refineTitle')}
        </Button>
      )}

      {showTemplates && (
        <details
          className="group/templates"
          onToggle={(event) => setExpanded(event.currentTarget.open)}
        >
          <summary className="flex cursor-pointer list-none items-center justify-center gap-2 pt-2 text-sm text-muted-foreground hover:text-foreground [&::-webkit-details-marker]:hidden">
            <LayoutTemplate className="size-4" />
            {t('wizard.onboarding.templatesTitle')}
            <ChevronDown className="size-4 group-open/templates:rotate-180" />
          </summary>
          <div className="mt-3 grid gap-2">
            {templates === null
              ? Array.from({ length: FEATURED_TEMPLATES }, (_, i) => (
                  <Skeleton key={i} className="h-[74px] w-full" />
                ))
              : templates.map((item) => (
                  <MarketWorkflowCard
                    key={`${item.author}/${item.name}`}
                    item={item}
                    compact
                    onClick={() => !busy && onUseTemplate(item)}
                  />
                ))}
            <Button
              asChild
              variant="link"
              size="sm"
              className="text-(--lb-link)"
            >
              <a
                href={`${spaceWebUrl}/templates`}
                target="_blank"
                rel="noopener noreferrer"
              >
                {t('wizard.onboarding.browseTemplates')}
                <ArrowUpRight className="size-3.5" />
              </a>
            </Button>
          </div>
        </details>
      )}
    </div>
  );
}
