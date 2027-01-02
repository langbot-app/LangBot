import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronDown, ChevronUp, RefreshCw } from 'lucide-react';
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';
import { Button } from '@/components/ui/button';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { REASONING_LEVEL_LABEL_KEYS } from '../components/reasoning/ReasoningLevelPicker';
import { api } from './runtimePairing';
import {
  type RuntimeCatalog,
  type RuntimeSelection,
  changeModel,
  concreteOption,
  modelEfforts,
  runtimeValues,
} from './runtimeModelOptions';

type Props = {
  runnerId: string;
  value: RuntimeSelection;
  onChange: (next: RuntimeSelection) => void;
};

export default function RuntimeOptions(props: Props) {
  const workspace = useCurrentWorkspace();
  if (!workspace) return null;
  const canQuery = workspace.permissions.includes('runtime.operate');
  return (
    <Options
      key={[
        workspace.workspace.uuid,
        workspace.membership.uuid,
        workspace.placement_generation,
        canQuery,
        props.runnerId,
      ].join('/')}
      workspaceUuid={canQuery ? workspace.workspace.uuid : ''}
      {...props}
    />
  );
}

function Options({
  runnerId,
  workspaceUuid,
  value = {},
  onChange,
}: Props & { workspaceUuid: string }) {
  const { t } = useTranslation();
  const [runtime, harness] = runnerId.slice('runtime:'.length).split('/');
  const [open, setOpen] = useState(false);
  const [refresh, setRefresh] = useState(0);
  // OpenCode's provider is part of its model ID. A filter alone never changes
  // the saved selection or sends a provider-only override.
  const openCode = harness === 'opencode';
  const [filter, setFilter] = useState<string>();
  const provider = value.provider ?? '';
  const model = value.model ?? '';
  const visibleProvider = filter ?? provider;
  const [result, setResult] = useState<{
    query: string;
    provider: string;
    options?: RuntimeCatalog;
  }>();
  const query = JSON.stringify([provider, model, refresh]);
  useEffect(() => {
    if (!workspaceUuid) return;
    const request = new AbortController();
    // Let the form settle before starting an external program, especially
    // during rapid runner changes and development Strict Mode remounts.
    const timer = window.setTimeout(() => {
      void backendClient
        .post<RuntimeCatalog>(
          api + '/' + encodeURIComponent(runtime) + '/options',
          { harness, provider, ...(model && { model }) },
          { workspaceUuid, signal: request.signal },
        )
        .then((options) => {
          if (!request.signal.aborted) setResult({ query, provider, options });
        })
        .catch(() => {
          if (!request.signal.aborted) setResult({ query, provider });
        });
    }, 180);
    return () => {
      window.clearTimeout(timer);
      request.abort();
    };
  }, [query, provider, model, runtime, harness, workspaceUuid]);

  const pending = !!workspaceUuid && result?.query !== query;
  const options = result?.options;
  const current = runtimeValues(value, pending ? undefined : options);
  const providers = options?.providers ?? [];
  // OpenCode identifies a provider for each model. Show the reported one
  // without narrowing the list until the user actually chooses a filter.
  const currentProvider =
    openCode && !pending
      ? options?.models.find((item) => item.id === current.model)?.provider
      : undefined;
  const filtering =
    visibleProvider !== provider && visibleProvider !== currentProvider;
  const models =
    result?.provider === provider
      ? (options?.models ?? []).filter(
          (item) =>
            !openCode || !visibleProvider || item.provider === visibleProvider,
        )
      : [];
  const efforts =
    !pending && options && !filtering ? modelEfforts(options, model) : [];
  const unreadable = t('runtimeMachines.unreadable');
  const loading = t('common.loading');
  const missing = pending ? loading : unreadable;
  function effortLabel(id: string) {
    const level =
      id === 'on' ? 'enabled' : id === 'off' || id === 'none' ? 'disabled' : id;
    const key =
      REASONING_LEVEL_LABEL_KEYS[
        level as keyof typeof REASONING_LEVEL_LABEL_KEYS
      ];
    return Object.hasOwn(REASONING_LEVEL_LABEL_KEYS, level) ? t(key) : id;
  }
  const summary =
    pending && !(current.model && current.effort)
      ? loading
      : !current.model && !current.effort
        ? t('runtimeMachines.bothUnreadable')
        : [
            openCode && current.model ? undefined : value.provider,
            current.model || t('runtimeMachines.modelUnreadable'),
            current.effort
              ? effortLabel(current.effort)
              : t('runtimeMachines.effortUnreadable'),
          ]
            .filter(Boolean)
            .join(' · ');

  function select(
    label: string,
    override: string | undefined,
    ids: string[],
    change: (id: string) => void,
    text: string,
    display = (id: string) => id,
  ) {
    const selected = override || '';
    return (
      <div className="min-w-0 space-y-1">
        <div className="text-xs text-muted-foreground">{label}</div>
        <Select
          disabled={!ids.length && !selected}
          value={'#' + selected}
          onValueChange={(id) => change(id.slice(1))}
        >
          <SelectTrigger aria-label={label} className="w-full min-w-0">
            <SelectValue>
              <span className="truncate">{text}</span>
            </SelectValue>
          </SelectTrigger>
          <SelectContent className="max-w-[min(28rem,90vw)]">
            {selected && (
              <SelectItem value="#">
                {t('runtimeMachines.clearOverride')}
              </SelectItem>
            )}
            {ids.map((id) => (
              <SelectItem key={id} value={'#' + id}>
                <span className="break-all">{display(id)}</span>
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
    );
  }
  const stale =
    !!options &&
    !pending &&
    ((provider && !providers.includes(provider)) ||
      (model &&
        model !== options.current_model &&
        !options.models.some((item) => item.id === model)) ||
      (!filtering &&
        value.effort &&
        value.effort !== options.current_effort &&
        !efforts.includes(value.effort)));
  const toggle = () => {
    setFilter(undefined);
    setOpen(!open);
  };
  return (
    <div className="min-w-0 space-y-3" data-testid="runtime-options">
      <div className="flex min-w-0 items-center gap-2">
        <Button
          variant="outline"
          type="button"
          className="min-w-0 flex-1 justify-between font-normal"
          disabled={!workspaceUuid}
          aria-expanded={open}
          onClick={toggle}
        >
          <span className="truncate" title={summary}>
            {summary}
          </span>
          {open ? <ChevronUp /> : <ChevronDown />}
        </Button>
        {open && (
          <Button
            type="button"
            variant="ghost"
            size="icon"
            disabled={pending}
            aria-label={t('common.refresh')}
            onClick={() => setRefresh((n) => n + 1)}
          >
            <RefreshCw className={pending ? 'animate-spin' : undefined} />
          </Button>
        )}
      </div>
      {open && (
        <div className="space-y-2" aria-busy={pending}>
          {(providers.length > 0 || visibleProvider) &&
            select(
              t('models.modelProvider'),
              visibleProvider,
              providers,
              (id) => {
                if (openCode) setFilter(id);
                else onChange(id ? { provider: id } : {});
              },
              visibleProvider ||
                currentProvider ||
                t('runtimeMachines.noProvider'),
            )}
          {select(
            t('models.modelName'),
            filtering ? '' : model,
            models.map((item) => item.id).filter(concreteOption),
            (id) => {
              if (options) {
                setFilter(undefined);
                onChange(changeModel(options, value, id, openCode));
              } else
                onChange(
                  value.provider && !openCode
                    ? { provider: value.provider }
                    : {},
                );
            },
            filtering ? t('models.selectModel') : current.model || missing,
          )}
          {select(
            t('models.reasoningLevel'),
            filtering ? '' : value.effort,
            efforts.filter(concreteOption),
            (id) => {
              const next = { ...value };
              if (id) next.effort = id;
              else delete next.effort;
              onChange(next);
            },
            !filtering && current.effort
              ? effortLabel(current.effort)
              : missing,
            effortLabel,
          )}
          <p
            role="status"
            className="text-xs text-muted-foreground empty:hidden"
          >
            {!pending && !options
              ? t('runtimeMachines.optionsFailed')
              : stale
                ? t('runtimeMachines.selectionMissing')
                : null}
          </p>
        </div>
      )}
    </div>
  );
}
