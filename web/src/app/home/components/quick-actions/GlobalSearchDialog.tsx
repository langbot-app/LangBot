import { type ReactNode, useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Bot,
  BookMarked,
  CalendarClock,
  LayoutDashboard,
  Plus,
  Puzzle,
  PlusCircle,
  Server,
  Settings,
  Sparkles,
  Workflow,
  Zap,
} from 'lucide-react';
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from '@/components/ui/command';
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog';
import { useCurrentWorkspace } from '@/app/infra/http';
import {
  useSidebarData,
  type SidebarEntityItem,
} from '@/app/home/components/home-sidebar/SidebarDataContext';
import {
  type SettingsSection,
  useSettingsNavItems,
} from '@/app/home/components/settings-dialog/SettingsDialog';
import {
  type SearchEntry,
  type SearchGroup,
  groupRanked,
  pushRecentKey,
  rankEntries,
} from './search-index';
import type { CreateOption } from './useCreateOptions';

type Target =
  | { kind: 'route'; route: string }
  | { kind: 'settings'; section: SettingsSection };

interface PaletteEntry extends SearchEntry {
  icon: ReactNode;
  /** Short muted text after the title, e.g. the entity type. */
  hint?: string;
  target: Target;
}

const RECENT_KEY_PREFIX = 'langbot_global_search_recent';
const ICON = 'size-4 shrink-0 text-blue-500';

function readRecent(storageKey: string): string[] {
  try {
    const parsed = JSON.parse(localStorage.getItem(storageKey) ?? '[]');
    return Array.isArray(parsed)
      ? parsed.filter((v) => typeof v === 'string')
      : [];
  } catch {
    return [];
  }
}

function EntityIcon({
  item,
  fallback,
}: {
  item: SidebarEntityItem;
  fallback: ReactNode;
}) {
  if (item.emoji) {
    return (
      <span className="flex size-4 shrink-0 items-center justify-center text-sm">
        {item.emoji}
      </span>
    );
  }
  if (item.iconURL) {
    return (
      <img
        src={item.iconURL}
        alt=""
        className="size-4 shrink-0 rounded-sm object-cover"
      />
    );
  }
  return <>{fallback}</>;
}

export default function GlobalSearchDialog({
  open,
  onOpenChange,
  createOptions,
  onNavigate,
  onOpenSettings,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  createOptions: CreateOption[];
  onNavigate: (route: string) => void;
  onOpenSettings: (section: SettingsSection) => void;
}) {
  const { t } = useTranslation();
  const data = useSidebarData();
  const workspace = useCurrentWorkspace();
  const { navItems: settingsItems } = useSettingsNavItems();
  const [query, setQuery] = useState('');
  const recentStorageKey = `${RECENT_KEY_PREFIX}:${workspace?.workspace.uuid ?? 'default'}`;
  const [recent, setRecent] = useState<string[]>([]);

  useEffect(() => {
    if (open) {
      setQuery('');
      setRecent(readRecent(recentStorageKey));
    }
  }, [open, recentStorageKey]);

  const groupLabel: Record<SearchGroup | 'recent', string> = {
    recent: t('sidebar.searchGroups.recent'),
    page: t('sidebar.searchGroups.page'),
    bot: t('bots.title'),
    agent: t('agents.title'),
    knowledge: t('knowledge.title'),
    extension: t('sidebar.extensions'),
    pluginPage: t('sidebar.pluginPages'),
    settings: t('settingsDialog.title'),
    action: t('sidebar.create'),
  };

  const entries = useMemo<PaletteEntry[]>(() => {
    const list: PaletteEntry[] = [];
    const pages: Array<[string, string, ReactNode, string, string[]]> = [
      [
        'monitoring',
        t('monitoring.title'),
        <LayoutDashboard className={ICON} />,
        '/home/monitoring',
        ['dashboard', 'monitoring'],
      ],
      [
        'schedules',
        t('schedules.title'),
        <CalendarClock className={ICON} />,
        '/home/schedules',
        ['schedules', 'cron'],
      ],
      [
        'extensions',
        t('sidebar.installedPlugins'),
        <Puzzle className={ICON} />,
        '/home/extensions',
        [t('sidebar.extensions'), 'extensions', 'plugins'],
      ],
      [
        'add-extension',
        t('sidebar.addExtension'),
        <PlusCircle className={ICON} />,
        '/home/add-extension',
        [t('sidebar.pluginMarket'), 'marketplace', 'install'],
      ],
      [
        'wizard',
        t('sidebar.quickStart'),
        <Zap className={ICON} />,
        '/wizard',
        ['wizard', 'quick start'],
      ],
    ];
    for (const [id, title, icon, route, keywords] of pages) {
      list.push({
        key: `page:${id}`,
        group: 'page',
        title,
        keywords,
        icon,
        target: { kind: 'route', route },
      });
    }

    for (const bot of data.bots) {
      list.push({
        key: `bot:${bot.id}`,
        group: 'bot',
        title: bot.name,
        keywords: [t('bots.title'), 'bot', bot.description ?? '', bot.id],
        updatedAt: bot.updatedAt,
        icon: <EntityIcon item={bot} fallback={<Bot className={ICON} />} />,
        hint: bot.enabled === false ? t('sidebar.searchDisabled') : undefined,
        target: {
          kind: 'route',
          route: `/home/bots?id=${encodeURIComponent(bot.id)}`,
        },
      });
    }

    const kindLabel: Record<NonNullable<SidebarEntityItem['kind']>, string> = {
      agent: t('agents.kindBadgeAgent'),
      pipeline: t('agents.kindBadgePipeline'),
      event_processor: t('agents.eventProcessor.configurations'),
      command_processor: t('agents.commandProcessor.type'),
      workflow: t('workflows.title'),
    };
    for (const agent of data.pipelines) {
      const isWorkflow = agent.kind === 'workflow';
      const kind = agent.kind ? kindLabel[agent.kind] : undefined;
      list.push({
        key: `agent:${agent.id}`,
        group: 'agent',
        title: agent.name,
        keywords: [
          t('agents.title'),
          kind ?? '',
          agent.kind ?? '',
          'agent',
          agent.description ?? '',
          agent.id,
        ],
        updatedAt: agent.updatedAt,
        icon: (
          <EntityIcon item={agent} fallback={<Workflow className={ICON} />} />
        ),
        hint: kind,
        target: {
          kind: 'route',
          route: isWorkflow
            ? `/home/workflows?id=${encodeURIComponent(agent.id)}`
            : `/home/agents?id=${encodeURIComponent(agent.id)}`,
        },
      });
    }

    for (const kb of data.knowledgeBases) {
      list.push({
        key: `knowledge:${kb.id}`,
        group: 'knowledge',
        title: kb.name,
        keywords: [t('knowledge.title'), 'knowledge', kb.description ?? ''],
        updatedAt: kb.updatedAt,
        icon: (
          <EntityIcon item={kb} fallback={<BookMarked className={ICON} />} />
        ),
        target: {
          kind: 'route',
          route: `/home/knowledge?id=${encodeURIComponent(kb.id)}`,
        },
      });
    }

    const extensionSources: Array<
      [SidebarEntityItem[], string, string, ReactNode, string]
    > = [
      [
        data.plugins,
        'plugin',
        t('sidebar.createPlugin'),
        <Puzzle className={ICON} />,
        '/home/extensions',
      ],
      [
        data.mcpServers,
        'mcp',
        t('mcp.title'),
        <Server className={ICON} />,
        '/home/mcp',
      ],
      [
        data.skills,
        'skill',
        t('skills.title'),
        <Sparkles className={ICON} />,
        '/home/skills',
      ],
    ];
    for (const [items, type, label, icon, prefix] of extensionSources) {
      for (const item of items) {
        list.push({
          key: `extension:${type}:${item.id}`,
          group: 'extension',
          title: item.name,
          keywords: [
            t('sidebar.extensions'),
            label,
            type,
            item.description ?? '',
            item.id,
          ],
          icon:
            type === 'plugin' ? (
              <EntityIcon item={item} fallback={icon} />
            ) : (
              icon
            ),
          hint: label,
          target: {
            kind: 'route',
            route: `${prefix}?id=${encodeURIComponent(item.id)}`,
          },
        });
      }
    }

    for (const page of data.pluginPages) {
      list.push({
        key: `pluginPage:${page.id}`,
        group: 'pluginPage',
        title: page.name,
        keywords: [page.pluginLabel, page.pluginName, t('sidebar.pluginPages')],
        icon: page.pluginIconURL ? (
          <img
            src={page.pluginIconURL}
            alt=""
            className="size-4 shrink-0 rounded-sm object-cover"
          />
        ) : (
          <Puzzle className={ICON} />
        ),
        hint: page.pluginLabel,
        target: {
          kind: 'route',
          route: `/home/plugin-pages?id=${encodeURIComponent(page.id)}`,
        },
      });
    }

    for (const item of settingsItems) {
      list.push({
        key: `settings:${item.id}`,
        group: 'settings',
        title: item.label,
        keywords: [
          item.title,
          item.description,
          t('settingsDialog.title'),
          'settings',
        ],
        icon: <Settings className={ICON} />,
        hint: t('settingsDialog.title'),
        target: { kind: 'settings', section: item.id },
      });
    }

    for (const option of createOptions) {
      if (option.quota?.disabled) continue;
      list.push({
        key: `action:create:${option.id}`,
        group: 'action',
        title: t('sidebar.createItem', { name: option.label }),
        keywords: [
          option.label,
          option.id,
          t('sidebar.create'),
          'new',
          'create',
        ],
        // Keep "New Bot" below the bots themselves when typing "bot".
        weight: 0.6,
        icon: <Plus className={ICON} />,
        target: { kind: 'route', route: option.route },
      });
    }
    return list;
  }, [data, settingsItems, createOptions, t]);

  const byKey = useMemo(
    () => new Map(entries.map((entry) => [entry.key, entry])),
    [entries],
  );

  const sections = useMemo(() => {
    if (query.trim()) {
      return groupRanked(rankEntries(query, entries)).map((section) => ({
        id: section.group as SearchGroup | 'recent',
        entries: section.entries,
      }));
    }
    const recentEntries = recent
      .map((key) => byKey.get(key))
      .filter((entry): entry is PaletteEntry => Boolean(entry));
    const result: Array<{
      id: SearchGroup | 'recent';
      entries: PaletteEntry[];
    }> = [];
    if (recentEntries.length > 0) {
      result.push({ id: 'recent', entries: recentEntries });
    }
    result.push({
      id: 'page',
      entries: entries.filter(
        (entry) =>
          entry.group === 'page' &&
          !recentEntries.some((recentEntry) => recentEntry.key === entry.key),
      ),
    });
    return result;
  }, [query, entries, recent, byKey]);

  function select(entry: PaletteEntry) {
    const next = pushRecentKey(recent, entry.key);
    try {
      localStorage.setItem(recentStorageKey, JSON.stringify(next));
    } catch {
      // Recent items are a convenience; storage failures are fine.
    }
    onOpenChange(false);
    if (entry.target.kind === 'route') onNavigate(entry.target.route);
    else onOpenSettings(entry.target.section);
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        hideCloseButton
        className="top-[12vh] translate-y-0 gap-0 overflow-hidden p-0 sm:max-w-xl"
        data-testid="global-search-dialog"
      >
        <DialogTitle className="sr-only">{t('sidebar.search')}</DialogTitle>
        <Command shouldFilter={false} loop className="rounded-lg">
          <CommandInput
            value={query}
            onValueChange={setQuery}
            placeholder={t('sidebar.searchPlaceholder')}
            className="h-12 text-base sm:text-sm"
          />
          <CommandList className="max-h-[min(60vh,420px)] p-1">
            <CommandEmpty className="py-10 text-center text-sm text-muted-foreground">
              {t('sidebar.searchEmpty')}
            </CommandEmpty>
            {sections.map((section) => (
              <CommandGroup key={section.id} heading={groupLabel[section.id]}>
                {section.entries.map((entry) => (
                  <CommandItem
                    key={`${section.id}:${entry.key}`}
                    value={`${section.id}:${entry.key}`}
                    onSelect={() => select(entry)}
                    className="gap-2.5 py-2"
                  >
                    {entry.icon}
                    <span className="min-w-0 truncate">{entry.title}</span>
                    {entry.hint && (
                      <span className="ml-auto shrink-0 pl-2 text-xs text-muted-foreground">
                        {entry.hint}
                      </span>
                    )}
                  </CommandItem>
                ))}
              </CommandGroup>
            ))}
          </CommandList>
          <div className="hidden items-center gap-4 border-t px-3 py-2 text-xs text-muted-foreground sm:flex">
            <span className="flex items-center gap-1">
              <kbd className="rounded border bg-muted px-1 font-sans">↑↓</kbd>
              {t('sidebar.searchKeySelect')}
            </span>
            <span className="flex items-center gap-1">
              <kbd className="rounded border bg-muted px-1 font-sans">↵</kbd>
              {t('sidebar.searchKeyOpen')}
            </span>
            <span className="flex items-center gap-1">
              <kbd className="rounded border bg-muted px-1 font-sans">esc</kbd>
              {t('sidebar.searchKeyClose')}
            </span>
          </div>
        </Command>
      </DialogContent>
    </Dialog>
  );
}
