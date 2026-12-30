import { ExtensionCardVO } from './ExtensionCardVO';
import { useEffect, useRef, useState } from 'react';
import { Badge } from '@/components/ui/badge';
import { PluginCompatibilityBadge } from '@/app/home/plugins/components/plugin-compatibility/PluginCompatibilityNotice';
import { useTranslation } from 'react-i18next';
import { cn } from '@/lib/utils';
import {
  BugIcon,
  ExternalLink,
  Ellipsis,
  Trash,
  ArrowUp,
  Server,
  Sparkles,
  Puzzle,
  Upload,
  ShieldAlert,
  PowerOff,
  RotateCcw,
} from 'lucide-react';
import { getCloudServiceClientSync, systemInfo } from '@/app/infra/http';
import { useInstalledPluginIcon } from '@/app/infra/hooks/useInstalledPluginIcon';
import { Button } from '@/components/ui/button';
import styles from '../../plugins.module.css';
import { PluginRuntimeStatus } from '../extension-detail';
import { Card } from '@/components/ui/card';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';

type ExtensionCardComponentProps = {
  cardVO: ExtensionCardVO;
  canManage: boolean;
  onCardClick: () => void;
  onDeleteClick: (
    cardVO: ExtensionCardVO,
    trigger: HTMLButtonElement | null,
  ) => void;
  onUpgradeClick?: (
    cardVO: ExtensionCardVO,
    trigger: HTMLButtonElement | null,
  ) => void;
  /** Upload a debug-connected plugin to LangBot Space. */
  onUploadToSpace?: (cardVO: ExtensionCardVO) => void;
  /** Reinstall a plugin that was unloaded for Workspace inactivity. */
  onRestoreClick?: (cardVO: ExtensionCardVO) => void;
};

export default function ExtensionCardComponent({
  cardVO,
  canManage,
  onCardClick,
  onDeleteClick,
  onUpgradeClick,
  onUploadToSpace,
  onRestoreClick,
}: ExtensionCardComponentProps) {
  const { t } = useTranslation();
  const triggerRef = useRef<HTMLButtonElement>(null);
  const [dropdownOpen, setDropdownOpen] = useState(false);
  const [iconFailed, setIconFailed] = useState(false);
  const pluginIconURL = useInstalledPluginIcon(
    cardVO.type === 'plugin' ? cardVO.author : null,
    cardVO.type === 'plugin' ? cardVO.name : null,
    null,
    (cardVO.debug ? 'debug:' : '') + cardVO.version,
  );

  const FallbackIcon =
    cardVO.type === 'mcp'
      ? Server
      : cardVO.type === 'skill'
        ? Sparkles
        : Puzzle;
  const iconSrc = cardVO.type === 'plugin' ? pluginIconURL : cardVO.iconURL;
  const showFallback = iconFailed || !iconSrc;

  useEffect(() => {
    setIconFailed(false);
  }, [iconSrc]);
  // Debug plugins can always be uploaded to LangBot Space; surface the same
  // persistent red-dot reminder as an available plugin update.
  const hasSpaceUpload = cardVO.type === 'plugin' && !!cardVO.debug;
  const tombstoned = cardVO.type === 'plugin' && !!cardVO.tombstone;

  const pending =
    cardVO.type === 'plugin' && cardVO.permission_status?.pending_confirmation;
  const typeLabel = {
    plugin: t('market.typePlugin'),
    mcp: t('market.typeMCP'),
    skill: t('market.typeSkill'),
  }[cardVO.type];
  const source = {
    github: t('plugins.fromGithub'),
    local: t('plugins.fromLocal'),
    marketplace: t('plugins.fromMarketplace'),
  }[cardVO.install_source ?? ''];
  const subtitle =
    cardVO.type === 'plugin'
      ? [cardVO.author, cardVO.name].filter(Boolean).join('/')
      : cardVO.type === 'mcp'
        ? cardVO.mode?.toUpperCase()
        : cardVO.name !== cardVO.label
          ? cardVO.name
          : null;
  const description =
    cardVO.type === 'mcp' && !cardVO.description
      ? cardVO.tools
        ? t('mcp.toolCount', { count: cardVO.tools })
        : !cardVO.enabled
          ? t('extensionUx.disabledTools')
          : cardVO.runtimeStatus === 'connected'
            ? t('mcp.noToolsFound')
            : t('extensionUx.waitingTools')
      : cardVO.description;

  // An enabled server may still be starting or in error.
  const runtime = cardVO.enabled
    ? (cardVO.runtimeStatus ?? 'disconnected')
    : 'disabled';
  const status = {
    connected: { label: t('mcp.statusConnected'), color: 'bg-emerald-500' },
    connecting: { label: t('mcp.connecting'), color: 'bg-amber-500' },
    error: { label: t('mcp.statusError'), color: 'bg-destructive' },
    disconnected: {
      label: t('mcp.statusDisconnected'),
      color: 'bg-muted-foreground',
    },
    disabled: { label: t('mcp.statusDisabled'), color: 'bg-muted-foreground' },
  }[runtime];

  return (
    <Card
      className={cn(
        styles.catalogTile,
        'relative',
        cardVO.debug && 'ring-1 ring-amber-500/50',
        tombstoned && 'opacity-80',
      )}
    >
      <div className="flex items-center gap-3">
        {showFallback ? (
          <div
            className={cn(
              'flex size-10 shrink-0 items-center justify-center rounded-lg',
              'bg-background text-(--lb-link)',
              tombstoned && 'bg-muted text-muted-foreground',
            )}
          >
            <FallbackIcon className="size-5" />
          </div>
        ) : (
          <img
            src={iconSrc}
            alt=""
            className={cn(
              'size-10 shrink-0 rounded-xl object-contain',
              tombstoned && 'opacity-50 grayscale',
            )}
            onError={() => setIconFailed(true)}
          />
        )}
        <div className="min-w-0 flex-1">
          {subtitle && (
            <div
              className="truncate text-xs text-muted-foreground"
              title={subtitle}
            >
              {subtitle}
            </div>
          )}
          <button
            type="button"
            className="block w-full cursor-pointer text-left wrap-anywhere text-[17px] leading-snug font-semibold hover:text-(--lb-link) outline-none after:absolute after:inset-0 after:rounded-(--lb-radius-card) focus-visible:after:ring-2 focus-visible:after:ring-ring"
            title={cardVO.label}
            onClick={onCardClick}
          >
            {cardVO.label}
          </button>
        </div>
        {canManage && (
          <div className="relative -mr-1 flex shrink-0 items-center">
            <div className="flex items-center">
              {tombstoned && onRestoreClick && (
                <Tooltip>
                  <TooltipTrigger asChild>
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon"
                      className="text-amber-600 hover:bg-amber-500/10 hover:text-amber-700 dark:text-amber-400"
                      aria-label={t('pluginTombstone.restore')}
                      data-testid="plugin-tombstone-card-restore"
                      onClick={() => onRestoreClick(cardVO)}
                    >
                      <RotateCcw className="size-4" />
                    </Button>
                  </TooltipTrigger>
                  <TooltipContent side="left">
                    {t('pluginTombstone.restore')}
                  </TooltipContent>
                </Tooltip>
              )}
            </div>

            <div className="flex items-center justify-center">
              <DropdownMenu
                open={dropdownOpen}
                onOpenChange={(open) => {
                  setDropdownOpen(open);
                }}
              >
                <DropdownMenuTrigger asChild>
                  <Button
                    ref={triggerRef}
                    variant="ghost"
                    size="icon"
                    className="relative size-8 text-muted-foreground"
                    aria-label={t('common.actions')}
                  >
                    <Ellipsis className="size-4" />
                    {(cardVO.hasUpdate || hasSpaceUpload) && (
                      <span className="absolute top-0.5 right-0.5 size-2 rounded-full bg-destructive" />
                    )}
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent>
                  {tombstoned && onRestoreClick && (
                    <DropdownMenuItem
                      className="flex flex-row items-center justify-start gap-[0.4rem] cursor-pointer"
                      onClick={(e) => {
                        e.stopPropagation();
                        onRestoreClick(cardVO);
                        setDropdownOpen(false);
                      }}
                    >
                      <RotateCcw className="w-4 h-4" />
                      <span>{t('pluginTombstone.restore')}</span>
                    </DropdownMenuItem>
                  )}
                  {cardVO.type === 'plugin' && cardVO.debug && (
                    <DropdownMenuItem
                      className="relative flex flex-row items-center justify-start gap-[0.4rem] cursor-pointer"
                      onClick={(e) => {
                        e.stopPropagation();
                        onUploadToSpace?.(cardVO);
                        setDropdownOpen(false);
                      }}
                    >
                      <Upload className="w-4 h-4" />
                      <span>{t('plugins.spaceUpload.menuAction')}</span>
                      {/* Persistent red-dot reminder, matching the update dot. */}
                      <span className="ml-auto w-2 h-2 flex-shrink-0 rounded-full bg-destructive" />
                    </DropdownMenuItem>
                  )}
                  {cardVO.type === 'plugin' &&
                    !cardVO.debug &&
                    (cardVO.install_source === 'local' ||
                      cardVO.install_source === 'github') &&
                    onUploadToSpace && (
                      <DropdownMenuItem
                        className="flex flex-row items-center justify-start gap-[0.4rem] cursor-pointer"
                        onClick={(e) => {
                          e.stopPropagation();
                          onUploadToSpace(cardVO);
                          setDropdownOpen(false);
                        }}
                      >
                        <Upload className="w-4 h-4" />
                        <span>
                          {t('plugins.spaceUpload.shareInstalledAction')}
                        </span>
                      </DropdownMenuItem>
                    )}
                  {cardVO.type === 'plugin' &&
                    !tombstoned &&
                    cardVO.install_source === 'marketplace' && (
                      <DropdownMenuItem
                        className="flex flex-row items-center justify-start gap-[0.4rem] cursor-pointer"
                        onClick={(e) => {
                          e.stopPropagation();
                          if (onUpgradeClick) {
                            onUpgradeClick(cardVO, triggerRef.current);
                          }
                          setDropdownOpen(false);
                        }}
                      >
                        <ArrowUp className="w-4 h-4" />
                        <span>{t('plugins.update')}</span>
                        {cardVO.hasUpdate && (
                          <Badge className="ml-auto bg-red-500 hover:bg-red-500 text-white text-[0.6rem] px-1.5 py-0 h-4">
                            {t('plugins.new')}
                          </Badge>
                        )}
                      </DropdownMenuItem>
                    )}
                  {cardVO.type === 'plugin' &&
                    (cardVO.install_source === 'github' ||
                      cardVO.install_source === 'marketplace') && (
                      <DropdownMenuItem
                        className="flex flex-row items-center justify-start gap-[0.4rem] cursor-pointer"
                        onClick={(e) => {
                          e.stopPropagation();
                          if (cardVO.install_source === 'github') {
                            window.open(
                              cardVO.install_info?.github_url as string,
                              '_blank',
                            );
                          } else if (cardVO.install_source === 'marketplace') {
                            window.open(
                              getCloudServiceClientSync().getPluginMarketplaceURL(
                                systemInfo.cloud_service_url,
                                cardVO.author,
                                cardVO.name,
                              ),
                              '_blank',
                            );
                          }
                          setDropdownOpen(false);
                        }}
                      >
                        <ExternalLink className="w-4 h-4" />
                        <span>{t('plugins.viewSource')}</span>
                      </DropdownMenuItem>
                    )}
                  <DropdownMenuItem
                    className="flex flex-row items-center justify-start gap-[0.4rem] cursor-pointer text-red-600 focus:text-red-600"
                    onClick={(e) => {
                      e.stopPropagation();
                      onDeleteClick(cardVO, triggerRef.current);
                      setDropdownOpen(false);
                    }}
                  >
                    <Trash className="w-4 h-4" />
                    <span>
                      {cardVO.type === 'mcp'
                        ? t('mcp.deleteServer')
                        : cardVO.type === 'skill'
                          ? t('skills.delete')
                          : t('plugins.delete')}
                    </span>
                  </DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenu>
            </div>
          </div>
        )}
      </div>
      <p
        className="line-clamp-2 min-h-[2lh] text-sm leading-relaxed text-muted-foreground [overflow-wrap:anywhere]"
        title={description}
      >
        {description}
      </p>
      <div className="mt-auto flex flex-wrap items-center gap-x-3 gap-y-2 text-xs text-muted-foreground">
        <span className="inline-flex items-center gap-1.5">
          <FallbackIcon className="size-3.5" />
          {typeLabel}
        </span>
        {cardVO.type === 'plugin' && (
          <>
            {cardVO.version && (
              <span className="truncate tabular-nums">v{cardVO.version}</span>
            )}
            <PluginCompatibilityBadge compatibility={cardVO.compatibility} />
            {tombstoned && (
              <Badge status="warning" data-testid="plugin-tombstoned-badge">
                <PowerOff className="size-3" />
                {t('pluginTombstone.status')}
              </Badge>
            )}
            {pending && cardVO.permission_status?.compatibility_mode && (
              <span className="text-amber-800 dark:text-amber-300">
                {t('pluginPermissions.undeclared')}
              </span>
            )}
            {cardVO.debug ? (
              <>
                <span className="inline-flex items-center gap-1 text-amber-700 dark:text-amber-400">
                  <BugIcon className="size-3.5" />
                  {t('plugins.debugging')}
                </span>
                {canManage && onUploadToSpace && (
                  <button
                    type="button"
                    className="relative ml-auto inline-flex cursor-pointer items-center gap-1 text-foreground hover:underline"
                    onClick={() => onUploadToSpace(cardVO)}
                  >
                    <Upload className="size-3.5" />
                    {t('plugins.spaceUpload.menuAction')}
                  </button>
                )}
              </>
            ) : (
              !pending && source && <span>{source}</span>
            )}
            {pending ? (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                aria-label={t('pluginPermissions.reviewLabel')}
                className="relative ml-auto h-auto min-h-8 max-w-full gap-1.5 bg-amber-500/10 px-2 py-1 text-xs whitespace-normal text-amber-800 hover:bg-amber-500/20 hover:text-amber-900 dark:text-amber-300 dark:hover:text-amber-200"
                data-testid="plugin-permission-pending"
                onClick={onCardClick}
              >
                <ShieldAlert className="size-3.5 shrink-0" />
                {t('pluginPermissions.review')}
              </Button>
            ) : (
              !tombstoned &&
              !cardVO.debug && (
                <PluginRuntimeStatus
                  enabled={cardVO.enabled}
                  status={cardVO.status}
                />
              )
            )}
          </>
        )}
        {cardVO.type === 'mcp' && status && (
          <span className="ml-auto inline-flex items-center gap-1.5">
            <span className={cn('size-1.5 rounded-full', status.color)} />
            {status.label}
          </span>
        )}
      </div>
    </Card>
  );
}
