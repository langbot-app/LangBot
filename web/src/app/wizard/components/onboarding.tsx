import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  ArrowRight,
  ExternalLink,
  LayoutTemplate,
  Sparkles,
} from 'lucide-react';
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';
import type { LibraryWorkflow } from '@/app/infra/entities/space-share';
import { usableAssistantModels } from '@/app/home/components/assistant/assistant-models';
import MarketWorkflowCard from '@/app/home/workflows/market/MarketWorkflowCard';
import { useSpaceWebUrl } from '@/app/home/workflows/market/WorkflowLibraryDialog';
import { Button } from '@/components/ui/button';
import { Skeleton } from '@/components/ui/skeleton';

/** Whether the workspace assistant can take over here: it can run tools and has a model for it. */
export function useAssistantReady(): boolean {
  const workspace = useCurrentWorkspace();
  const allowed = workspace?.permissions.includes('runtime.operate') ?? false;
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
  const [templates, setTemplates] = useState<LibraryWorkflow[] | null>(null);

  useEffect(() => {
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
  }, []);

  const showTemplates = templates === null || templates.length > 0;
  if (!assistantReady && !showTemplates) return null;

  return (
    <div
      data-testid="wizard-next-steps"
      className="relative w-full max-w-3xl space-y-4 text-left"
    >
      <h3 className="text-sm font-medium text-muted-foreground">
        {t('wizard.onboarding.nextTitle')}
      </h3>

      {assistantReady && (
        <Button
          variant="outline"
          className="h-auto w-full justify-start gap-3 rounded-xl p-4 text-left whitespace-normal"
          disabled={busy}
          onClick={onAskAssistant}
          data-testid="wizard-next-assistant"
        >
          <span className="grid size-8 shrink-0 place-items-center rounded-lg bg-blue-500/10 text-blue-500">
            <Sparkles className="size-4" />
          </span>
          {t('wizard.onboarding.refineTitle')}
          <ArrowRight className="ml-auto size-4" />
        </Button>
      )}

      {showTemplates && (
        <div className="space-y-2">
          <div className="flex items-center gap-2">
            <LayoutTemplate className="size-4 text-muted-foreground" />
            <p className="text-sm font-medium">
              {t('wizard.onboarding.templatesTitle')}
            </p>
            <Button
              asChild
              variant="link"
              size="sm"
              className="ml-auto h-auto p-0 text-xs"
            >
              <a
                href={`${spaceWebUrl}/templates`}
                target="_blank"
                rel="noopener noreferrer"
              >
                {t('wizard.onboarding.browseTemplates')}
                <ExternalLink className="size-3" />
              </a>
            </Button>
          </div>
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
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
          </div>
        </div>
      )}
    </div>
  );
}
