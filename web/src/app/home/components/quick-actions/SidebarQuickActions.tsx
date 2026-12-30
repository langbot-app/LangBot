import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';
import { Plus, Search } from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import { useSidebar } from '@/components/ui/sidebar';
import { cn } from '@/lib/utils';
import { WorkspaceQuotaTooltip } from '@/app/home/components/workspace-quota/WorkspaceQuotaTooltip';
import type { SettingsSection } from '@/app/home/components/settings-dialog/SettingsDialog';
import GlobalSearchDialog from './GlobalSearchDialog';
import { type CreateOption, useCreateOptions } from './useCreateOptions';

const isMac =
  typeof navigator !== 'undefined' &&
  /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);

function CreateTile({
  option,
  onPick,
}: {
  option: CreateOption;
  onPick: (option: CreateOption) => void;
}) {
  const disabled = option.quota?.disabled ?? false;
  const primary = option.tier === 'primary';
  const tile = (
    <button
      type="button"
      disabled={disabled}
      data-create-option={option.id}
      onClick={() => onPick(option)}
      className={cn(
        'group/tile flex w-full items-center rounded-lg text-foreground transition-colors hover:bg-accent focus-visible:bg-accent focus-visible:outline-2 focus-visible:outline-ring disabled:pointer-events-none disabled:opacity-40',
        primary
          ? 'flex-col justify-center gap-1.5 bg-muted px-2 py-3'
          : 'flex-col justify-center gap-1 px-1 py-2',
      )}
    >
      <span
        className={cn(
          'flex items-center justify-center rounded-md bg-blue-500/10 text-blue-600 transition-colors group-hover/tile:bg-blue-500 group-hover/tile:text-white dark:text-blue-400',
          primary ? 'size-8' : 'size-7',
        )}
      >
        {option.icon}
      </span>
      <span
        className={cn(
          'max-w-full truncate',
          primary ? 'text-xs font-medium' : 'text-[11px] text-muted-foreground',
        )}
      >
        {option.label}
      </span>
    </button>
  );
  if (!option.quota) return tile;
  return (
    <WorkspaceQuotaTooltip
      quota={option.quota}
      resource={option.label}
      side="right"
    >
      {tile}
    </WorkspaceQuotaTooltip>
  );
}

/**
 * Sidebar row under the workspace switcher: a square search button (opens the
 * global search palette, also on ⌘K / Ctrl+K) and a wide "New" button that
 * pops a tile menu of everything the member can create.
 */
export default function SidebarQuickActions({
  onOpenSettings,
}: {
  onOpenSettings: (section: SettingsSection) => void;
}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { isMobile, setOpenMobile, state } = useSidebar();
  const { canCreate, options } = useCreateOptions();
  const [searchOpen, setSearchOpen] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const collapsed = state === 'collapsed' && !isMobile;
  const shortcut = isMac ? '⌘K' : 'Ctrl K';

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (
        event.key.toLowerCase() === 'k' &&
        (event.metaKey || event.ctrlKey) &&
        !event.altKey &&
        !event.shiftKey
      ) {
        event.preventDefault();
        setSearchOpen((open) => !open);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, []);

  function go(route: string) {
    navigate(route);
    if (isMobile) setOpenMobile(false);
  }

  function pick(option: CreateOption) {
    setCreateOpen(false);
    go(option.route);
  }

  const primary = options.filter((option) => option.tier === 'primary');
  const extensions = options.filter((option) => option.tier === 'extension');

  const searchButton = (
    <Button
      type="button"
      variant={collapsed ? 'ghost' : 'outline'}
      size="icon"
      aria-label={t('sidebar.search')}
      aria-keyshortcuts={isMac ? 'Meta+K' : 'Control+K'}
      data-testid="sidebar-search-button"
      onClick={() => setSearchOpen(true)}
      className={cn(
        'size-9 shrink-0 bg-background text-muted-foreground hover:text-foreground group-data-[collapsible=icon]:bg-transparent group-data-[collapsible=icon]:hover:bg-sidebar-accent group-data-[collapsible=icon]:size-10',
        !canCreate &&
          'w-full justify-start gap-2 px-2.5 group-data-[collapsible=icon]:justify-center group-data-[collapsible=icon]:px-0',
      )}
    >
      <Search className="size-4 group-data-[collapsible=icon]:size-5" />
      {!canCreate && (
        <>
          <span className="text-sm group-data-[collapsible=icon]:hidden">
            {t('sidebar.search')}
          </span>
          <kbd className="ml-auto text-[10px] font-sans text-muted-foreground group-data-[collapsible=icon]:hidden">
            {shortcut}
          </kbd>
        </>
      )}
    </Button>
  );

  return (
    <>
      <div
        className="flex items-center gap-2 px-3 py-1 group-data-[collapsible=icon]:flex-col group-data-[collapsible=icon]:gap-1 group-data-[collapsible=icon]:px-0"
        data-testid="sidebar-quick-actions"
      >
        <Tooltip>
          <TooltipTrigger asChild>{searchButton}</TooltipTrigger>
          <TooltipContent side={collapsed ? 'right' : 'bottom'}>
            {t('sidebar.search')}
            <span className="ml-2 opacity-70">{shortcut}</span>
          </TooltipContent>
        </Tooltip>

        {canCreate && (
          <Popover open={createOpen} onOpenChange={setCreateOpen}>
            <PopoverTrigger asChild>
              <Button
                type="button"
                variant={collapsed ? 'ghost' : 'outline'}
                aria-label={t('sidebar.create')}
                title={collapsed ? t('sidebar.create') : undefined}
                data-testid="sidebar-create-button"
                className="h-9 min-w-0 flex-1 justify-center gap-1.5 bg-background px-2.5 group-data-[collapsible=icon]:bg-transparent group-data-[collapsible=icon]:hover:bg-sidebar-accent group-data-[collapsible=icon]:size-10 group-data-[collapsible=icon]:data-[state=open]:bg-sidebar-accent group-data-[collapsible=icon]:flex-none group-data-[collapsible=icon]:px-0"
              >
                <Plus className="size-4 text-(--lb-link) group-data-[collapsible=icon]:size-5" />
                <span className="truncate group-data-[collapsible=icon]:hidden">
                  {t('sidebar.create')}
                </span>
              </Button>
            </PopoverTrigger>
            <PopoverContent
              side={collapsed ? 'right' : 'bottom'}
              align="start"
              sideOffset={6}
              className="w-64 p-2"
              data-testid="sidebar-create-menu"
            >
              <div className="grid grid-cols-2 gap-1.5">
                {primary.map((option) => (
                  <CreateTile key={option.id} option={option} onPick={pick} />
                ))}
              </div>
              {extensions.length > 0 && (
                <>
                  <div className="my-2 flex items-center gap-2 px-1 text-[11px] text-muted-foreground">
                    <span>{t('sidebar.extensions')}</span>
                  </div>
                  <div className="grid grid-cols-3 gap-1">
                    {extensions.map((option) => (
                      <CreateTile
                        key={option.id}
                        option={option}
                        onPick={pick}
                      />
                    ))}
                  </div>
                </>
              )}
            </PopoverContent>
          </Popover>
        )}
      </div>

      <GlobalSearchDialog
        open={searchOpen}
        onOpenChange={setSearchOpen}
        createOptions={options}
        onNavigate={go}
        onOpenSettings={onOpenSettings}
      />
    </>
  );
}
