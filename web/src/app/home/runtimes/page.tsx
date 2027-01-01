import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronUp, Plus, RefreshCw, Loader2 } from 'lucide-react';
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
  // Snapshot IDs on explicit entry. Polling, reconnects and pending requests
  // must not dismiss an in-progress setup or reset its form fields.
  const [existingIds, setExistingIds] = useState<Set<string>>();
  const adding = existingIds !== undefined;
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
          setExistingIds((ids) => {
            if (!ids || !result.can_pair) return undefined;
            const connected = result.items.some(
              (item) =>
                item.mine &&
                item.paired &&
                item.online &&
                item.status === 'online' &&
                !ids.has(item.runtime_id),
            );
            return connected ? undefined : ids;
          });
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
    const timer = window.setInterval(check, adding || pairing ? 2500 : 12000);
    document.addEventListener('visibilitychange', check);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', check);
      request.current?.abort();
    };
  }, [refresh, adding, pairing]);

  const items = data?.items ?? [];
  const selected = items.find((item) => item.runtime_id === action?.id);
  return (
    <div className="h-full overflow-y-auto">
      <div className="mx-auto flex w-full max-w-5xl flex-col gap-5 px-4 py-5 md:p-8">
        <header className="flex flex-wrap items-center justify-between gap-4">
          <h1 className="text-xl font-semibold">{t('runtimeMachines.tab')}</h1>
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
            {data?.can_pair && (
              <Button
                data-testid="runtime-add"
                aria-expanded={adding}
                aria-controls={adding ? 'runtime-setup' : undefined}
                variant={adding ? 'outline' : 'default'}
                disabled={failed && !adding}
                onClick={() =>
                  setExistingIds(
                    adding
                      ? undefined
                      : new Set(items.map((item) => item.runtime_id)),
                  )
                }
              >
                {adding ? <ChevronUp /> : <Plus />}
                {t(adding ? 'bots.collapse' : 'runtimeMachines.add')}
              </Button>
            )}
          </div>
        </header>
        {data?.can_pair && adding && (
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
        ) : !items.length && !adding ? (
          <p
            data-testid="runtime-empty"
            className="py-14 text-center text-sm text-muted-foreground"
          >
            {t('runtimeMachines.empty')}
          </p>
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
