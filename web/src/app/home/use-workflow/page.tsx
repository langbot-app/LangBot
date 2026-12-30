import { useEffect, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import TemplateImportError from '@/app/home/components/processor-detail/TemplateImportError';
import { Loader2 } from 'lucide-react';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';
import type { LibraryWorkflow } from '@/app/infra/entities/space-share';
import type { PipelineConfigTab } from '@/app/infra/entities/pipeline';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import { MarketWorkflowPreview } from '@/app/home/workflows/market/WorkflowLibraryDialog';
import { templateModels } from '@/app/home/workflows/market/useTemplateModels';
import { bindTemplate, pickLocale } from '@/app/home/workflows/lib/market';
import { normalize } from '@/app/home/workflows/lib/layout';

function parseRef(value: string | null) {
  const [author, name, ...rest] = (value ?? '')
    .split('/')
    .map((part) => part.trim());
  return author && name && rest.length === 0 ? { author, name } : null;
}

/**
 * Landing page for "use this workflow" links from the LangBot Space template
 * market (LANG-816): `/home/use-workflow?workflow=<author>/<name>`. Creates a
 * disabled copy in this Workspace and opens it in the editor.
 */
export default function UseWorkflowPage() {
  const { t, i18n } = useTranslation();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const ref = parseRef(searchParams.get('workflow'));
  const workspace = useCurrentWorkspace();
  const [attempt, setAttempt] = useState(0);
  const canManage = workspace?.permissions.includes('resource.manage') ?? false;
  const { refreshPipelines } = useSidebarData();
  const [item, setItem] = useState<LibraryWorkflow | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    setItem(null);
    setError('');
    if (!ref) return;
    let alive = true;
    backendClient
      .getLibraryWorkflow(ref.author, ref.name)
      .then((res) => {
        if (!alive) return;
        if (res?.workflow?.graph) setItem(res.workflow);
        else setError(t('workflows.market.notFound'));
      })
      .catch(() => alive && setError(t('workflows.market.loadError')));
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ref?.author, ref?.name, attempt]);

  const create = async () => {
    if (!item?.graph) return;
    setBusy(true);
    try {
      const [llm, tts, asr, metadata] = await Promise.allSettled([
        backendClient.getProviderLLMModels(),
        backendClient.getProviderTTSModels(),
        backendClient.getProviderASRModels(),
        backendClient.getAgentMetadata(),
      ]);
      const runners: PipelineConfigTab | null =
        metadata.status === 'fulfilled'
          ? (metadata.value.runner_config ?? null)
          : null;
      const { graph, unfilled } = bindTemplate(
        item.graph,
        templateModels({
          models: llm.status === 'fulfilled' ? (llm.value?.models ?? []) : [],
          ttsModels:
            tts.status === 'fulfilled' ? (tts.value?.models ?? []) : [],
          asrModels:
            asr.status === 'fulfilled' ? (asr.value?.models ?? []) : [],
        }),
        runners,
      );
      const label = pickLocale(item.label, i18n.language) || item.name;
      const created = await backendClient.createWorkflow({
        name: label,
        description: pickLocale(item.description, i18n.language),
        emoji: item.emoji || '🧭',
        graph: normalize(graph),
        ...(item.timezone ? { timezone: item.timezone } : {}),
      });
      void backendClient
        .trackLibraryWorkflowUse(item.author, item.name, unfilled.length > 0)
        .catch(() => {});
      refreshPipelines();
      toast.success(
        t('workflows.market.created', { name: label }),
        unfilled.length > 0
          ? {
              description: t('workflows.market.unfilled', {
                count: unfilled.length,
              }),
            }
          : undefined,
      );
      navigate(
        `/home/workflows?id=${encodeURIComponent(created.workflow.uuid)}`,
        { replace: true },
      );
    } catch (e) {
      toast.error((e as { msg?: string })?.msg || String(e));
    } finally {
      setBusy(false);
    }
  };

  if (!ref || error) {
    return (
      <TemplateImportError
        title={ref ? t('common.loadFailedTitle') : t('usePrompt.invalidLink')}
        description={error || t('workflows.market.notFound')}
        onRetry={ref ? () => setAttempt((n) => n + 1) : undefined}
      />
    );
  }

  return (
    <div
      className="mx-auto flex h-full min-w-0 w-full max-w-5xl flex-col gap-4 overflow-y-auto p-4 md:p-6"
      data-testid="use-workflow-page"
    >
      <div>
        <h1 className="text-lg font-semibold">
          {t('workflows.market.useTitle')}
        </h1>
        {canManage && item && (
          <p className="text-sm text-muted-foreground">
            {t('workflows.market.useHint')}
          </p>
        )}
      </div>
      {!canManage && item && (
        <Alert>
          <AlertDescription>
            {t('workflows.market.noPermission')}
          </AlertDescription>
        </Alert>
      )}
      {!item && (
        <div className="grid flex-1 place-items-center">
          <Loader2 className="size-5 animate-spin text-muted-foreground" />
        </div>
      )}
      {item && (
        <MarketWorkflowPreview
          item={item}
          busy={busy}
          useLabel={t('workflows.market.createFromTemplate')}
          onUse={canManage ? () => void create() : undefined}
        />
      )}
    </div>
  );
}
