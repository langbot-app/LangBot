import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronUp, Laptop, Plus, RefreshCw, Loader2 } from 'lucide-react';
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';
import { Button } from '@/components/ui/button';
import { api, type RuntimeList } from './runtimePairing';
import SetupGuide from './SetupGuide';
import RuntimeCard from './RuntimeCard';
import { PairDialog, ManageDialog } from './RuntimeDialogs';

export default function RuntimesPage() {
  const workspace = useCurrentWorkspace();
  if (!workspace?.permissions.includes('resource.view')) return null;
  return (
    <RuntimeListView
      key={[
        workspace.workspace.uuid,
        workspace.membership.uuid,
        workspace.placement_generation,
        ...workspace.permissions,
      ].join('/')}
      workspaceUuid={workspace.workspace.uuid}
      canCreate={workspace.permissions.includes('resource.manage')}
    />
  );
}

type Action = { id: string; kind: 'revoke' | 'edit' | 'cancel' };

function RuntimeListView({
  workspaceUuid,
  canCreate,
}: {
  workspaceUuid: string;
  canCreate: boolean;
}) {
  const { t } = useTranslation();
  const [data, setData] = useState<RuntimeList>();
  const [failed, setFailed] = useState(false);
  const [pairing, setPairing] = useState(false);
  const [setup, setSetup] = useState(false);
  const [action, setAction] = useState<Action>();
  const [refreshing, setRefreshing] = useState(false);
  const request = useRef<AbortController | null>(null);
  const refresh = useCallback(
    async (silent = false) => {
      if (silent && request.current) return;
      request.current?.abort();
      const controller = new AbortController();
      request.current = controller;
      if (!silent) setRefreshing(true);
      try {
        const result = await backendClient.get<RuntimeList>(api, undefined, {
          workspaceUuid,
          signal: controller.signal,
        });
        if (!Array.isArray(result.items)) throw new Error();
        if (!controller.signal.aborted) {
          setData(result);
          setFailed(false);
        }
      } catch {
        if (!controller.signal.aborted) {
          setFailed(true);
        }
      } finally {
        if (request.current === controller) {
          request.current = null;
          setRefreshing(false);
        }
      }
    },
    [workspaceUuid],
  );

  useEffect(() => {
    void refresh();
    function check() {
      if (!document.hidden) void refresh(true);
    }
    const timer = window.setInterval(check, pairing ? 2500 : 12000);
    document.addEventListener('visibilitychange', check);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', check);
      request.current?.abort();
    };
  }, [refresh, pairing]);

  const items = data?.items ?? [];
  const selected = items.find((item) => item.runtime_id === action?.id);
  return (
    <div className="h-full overflow-y-auto">
      <div className="mx-auto flex w-full max-w-5xl flex-col gap-5 px-4 py-5 md:p-8">
        <header className="flex flex-wrap items-start justify-between gap-4">
          <div className="max-w-xl flex-1 basis-64 space-y-1">
            <h1 className="text-xl font-semibold">
              {t('runtimeMachines.tab')}
            </h1>
            <p className="text-sm text-muted-foreground">
              {t('runtimeMachines.description')}
            </p>
          </div>
          <div className="flex items-center gap-2">
            <Button
              variant="outline"
              size="icon"
              aria-label={t('common.refresh')}
              disabled={refreshing}
              onClick={() => void refresh()}
            >
              <RefreshCw className={refreshing ? 'animate-spin' : ''} />
            </Button>
            {data?.can_pair && items.length > 0 && (
              <Button
                data-testid="runtime-add"
                aria-expanded={setup}
                aria-controls={setup ? 'runtime-setup' : undefined}
                variant={setup ? 'outline' : 'default'}
                disabled={failed}
                onClick={() => setSetup(!setup)}
              >
                {setup ? <ChevronUp /> : <Plus />}
                {t(setup ? 'bots.collapse' : 'runtimeMachines.connect')}
              </Button>
            )}
          </div>
        </header>
        {data?.can_pair && !failed && (setup || !items.length) && (
          <SetupGuide onManual={() => setPairing(true)} />
        )}
        {failed ? (
          <div
            role="alert"
            className="rounded-lg border border-destructive/30 bg-destructive/5 p-4 text-sm text-destructive"
          >
            {t('runtimeMachines.loadFailed')}
          </div>
        ) : !data ? (
          <Loader2
            className="mx-auto my-14 size-6 animate-spin text-muted-foreground"
            aria-label={t('common.loading')}
          />
        ) : !items.length && !data.can_pair ? (
          <div className="flex flex-col items-center gap-3 rounded-xl border border-dashed px-5 py-16 text-center text-sm text-muted-foreground">
            <Laptop className="size-9" />
            <p>{t('runtimeMachines.empty')}</p>
          </div>
        ) : (
          items.map((item) => (
            <RuntimeCard
              key={item.runtime_id}
              sameName={items.some(
                (other) =>
                  other.name === item.name &&
                  other.runtime_id !== item.runtime_id,
              )}
              item={item}
              canCreate={canCreate}
              onAction={(kind) => setAction({ kind, id: item.runtime_id })}
            />
          ))
        )}
      </div>
      {pairing && data?.can_pair && (
        <PairDialog
          workspaceUuid={workspaceUuid}
          items={items}
          onClose={() => setPairing(false)}
        />
      )}
      {action && selected?.manageable && !failed && (
        <ManageDialog
          key={action.kind + action.id}
          workspaceUuid={workspaceUuid}
          item={selected}
          kind={action.kind}
          onClose={() => setAction(undefined)}
          onSaved={() => {
            setAction(undefined);
            void refresh();
          }}
        />
      )}
    </div>
  );
}
