import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { backendClient } from '@/app/infra/http';
import type {
  PluginTombstone,
  PluginTombstoneInfo,
} from '@/app/infra/entities/plugin';
import { extractI18nObject } from '@/i18n/I18nProvider';
import {
  pluginTaskKey,
  RESTORE_ALL_PLUGIN_NAME,
  usePluginInstallTasks,
} from '@/app/home/plugins/components/plugin-install-task';

/** An installed plugin that was unloaded because the Workspace went idle. */
export interface TombstonedPlugin {
  author: string;
  name: string;
  label: string;
  tombstone: PluginTombstone;
}

interface PluginTombstoneContextValue {
  /** `null` until loaded, or when the plugin system is unavailable. */
  info: PluginTombstoneInfo | null;
  tombstoned: TombstonedPlugin[];
  /** Days of inactivity that led to the latest unload, when known. */
  idleDays: number | null;
  refresh: () => Promise<void>;
  dismissNotice: () => Promise<void>;
  restore: (author: string, name: string) => Promise<void>;
  restoreAll: () => Promise<void>;
  /** A restore request is being submitted (not the task itself). */
  submitting: boolean;
}

const PluginTombstoneContext =
  createContext<PluginTombstoneContextValue | null>(null);

export function usePluginTombstone() {
  const ctx = useContext(PluginTombstoneContext);
  if (!ctx) {
    throw new Error(
      'usePluginTombstone must be used within PluginTombstoneProvider',
    );
  }
  return ctx;
}

function errorMessage(error: unknown): string {
  if (error instanceof Error) return error.message;
  if (typeof error === 'object' && error && 'msg' in error) {
    return String((error as { msg?: string }).msg || '');
  }
  return String(error ?? '');
}

/**
 * Workspace-wide state for idle plugin cleanup: the cleanup policy, the
 * dismissible "plugins were unloaded" notice and the unloaded plugins. Restores
 * go through the shared plugin task queue, so progress uses the install UI.
 */
export function PluginTombstoneProvider({
  children,
}: {
  children: React.ReactNode;
}) {
  const { t } = useTranslation();
  const {
    addTask,
    setSelectedTaskId,
    registerOnTaskComplete,
    unregisterOnTaskComplete,
  } = usePluginInstallTasks();
  const [info, setInfo] = useState<PluginTombstoneInfo | null>(null);
  const [tombstoned, setTombstoned] = useState<TombstonedPlugin[]>([]);
  const [submitting, setSubmitting] = useState(false);
  const requestId = useRef(0);

  const refresh = useCallback(async () => {
    const current = ++requestId.current;
    try {
      const nextInfo = await backendClient.getPluginTombstoneInfo();
      // Only list plugins when something can be unloaded or already was.
      let nextTombstoned: TombstonedPlugin[] = [];
      if (nextInfo.policy || nextInfo.notice_at) {
        const { plugins } = await backendClient.getPlugins();
        nextTombstoned = plugins
          .filter(
            (plugin) => plugin.status === 'tombstoned' && plugin.tombstone,
          )
          .map((plugin) => {
            const meta = plugin.manifest.manifest.metadata;
            return {
              author: meta.author ?? '',
              name: meta.name,
              label: extractI18nObject(meta.label) || meta.name,
              tombstone: plugin.tombstone as PluginTombstone,
            };
          });
      }
      if (current !== requestId.current) return;
      setInfo(nextInfo);
      setTombstoned(nextTombstoned);
    } catch {
      // Plugin system disabled/unreachable or an older Core: show nothing.
      if (current !== requestId.current) return;
      setInfo(null);
      setTombstoned([]);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  useEffect(() => {
    const onComplete = (
      _taskId: number,
      _success: boolean,
      _error?: string,
      operation?: string,
    ) => {
      // Restores clear tombstones; installs and upgrades can restart the
      // idle clock, so re-read the policy after any plugin task.
      if (operation) void refresh();
    };
    registerOnTaskComplete(onComplete);
    return () => unregisterOnTaskComplete(onComplete);
  }, [registerOnTaskComplete, unregisterOnTaskComplete, refresh]);

  const dismissNotice = useCallback(async () => {
    // Hide immediately; the server call only makes it stick.
    setInfo((prev) => (prev ? { ...prev, notice_at: null } : prev));
    try {
      const next = await backendClient.dismissPluginTombstoneNotice();
      setInfo(next);
    } catch (error) {
      toast.error(errorMessage(error) || t('pluginTombstone.dismissFailed'));
      void refresh();
    }
  }, [refresh, t]);

  const startRestore = useCallback(
    async (request: () => Promise<{ task_id: number }>, pluginName: string) => {
      setSubmitting(true);
      try {
        const { task_id: taskId } = await request();
        addTask({
          taskId,
          pluginName,
          source: 'local',
          extensionType: 'plugin',
          operation: 'restore',
        });
        setSelectedTaskId(pluginTaskKey(taskId, 'local', 'restore'));
      } catch (error) {
        toast.error(
          `${t('pluginTombstone.restoreFailed')} ${errorMessage(error)}`.trim(),
        );
      } finally {
        setSubmitting(false);
      }
    },
    [addTask, setSelectedTaskId, t],
  );

  const restore = useCallback(
    (author: string, name: string) =>
      startRestore(
        () => backendClient.restorePlugin(author, name),
        `${author}/${name}`,
      ),
    [startRestore],
  );

  const restoreAll = useCallback(
    () =>
      startRestore(
        () => backendClient.restoreAllPlugins(),
        RESTORE_ALL_PLUGIN_NAME,
      ),
    [startRestore],
  );

  const idleDays = useMemo(() => {
    for (const plugin of tombstoned) {
      if (plugin.tombstone.idle_days) return plugin.tombstone.idle_days;
    }
    return info?.policy?.idle_tombstone_days ?? null;
  }, [tombstoned, info]);

  const value = useMemo(
    () => ({
      info,
      tombstoned,
      idleDays,
      refresh,
      dismissNotice,
      restore,
      restoreAll,
      submitting,
    }),
    [
      info,
      tombstoned,
      idleDays,
      refresh,
      dismissNotice,
      restore,
      restoreAll,
      submitting,
    ],
  );

  return (
    <PluginTombstoneContext.Provider value={value}>
      {children}
    </PluginTombstoneContext.Provider>
  );
}
