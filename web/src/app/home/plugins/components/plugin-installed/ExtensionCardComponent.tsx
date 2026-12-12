import { ExtensionCardVO, ExtensionType } from './ExtensionCardVO';
import { useEffect, useState } from 'react';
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
  onCardClick: () => void;
  onDeleteClick: (cardVO: ExtensionCardVO) => void;
  onUpgradeClick?: (cardVO: ExtensionCardVO) => void;
  /** Upload a debug-connected plugin to LangBot Space. */
  onUploadToSpace?: (cardVO: ExtensionCardVO) => void;
  /** Reinstall a plugin that was unloaded for Workspace inactivity. */
  onRestoreClick?: (cardVO: ExtensionCardVO) => void;
};

export default function ExtensionCardComponent({
  cardVO,
  onCardClick,
  onDeleteClick,
  onUpgradeClick,
  onUploadToSpace,
  onRestoreClick,
}: ExtensionCardComponentProps) {
  const { t } = useTranslation();
  const [dropdownOpen, setDropdownOpen] = useState(false);
  const [iconFailed, setIconFailed] = useState(false);
  const pluginIconURL = useInstalledPluginIcon(
    cardVO.type === 'plugin' ? cardVO.author : null,
    cardVO.type === 'plugin' ? cardVO.name : null,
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

  const getTypeLabel = (type: ExtensionType) => {
    switch (type) {
      case 'mcp':
        return 'MCP';
      case 'skill':
        return t('common.skill');
      default:
        return t('market.typePlugin');
    }
  };

  const getTypeIcon = (type: ExtensionType) => {
    switch (type) {
      case 'mcp':
        return Server;
      case 'skill':
        return Sparkles;
      default:
        return Puzzle;
    }
  };

  const renderTypeBadge = (type: ExtensionType) => {
    const TypeIcon = getTypeIcon(type);
    return (
      <Badge
        variant="outline"
        className="flex-shrink-0 gap-1.5 border-blue-200 bg-blue-50/60 text-[0.7rem] text-blue-700 dark:border-blue-500/40 dark:bg-blue-500/10 dark:text-blue-300"
      >
        <TypeIcon className="size-3.5" />
        {getTypeLabel(type)}
      </Badge>
    );
  };

  const renderPluginContent = () => (
    <>
      <div className="text-[0.7rem] text-muted-foreground truncate w-full">
        {cardVO.author} / {cardVO.name}
      </div>
      <div className="flex flex-row items-center justify-start gap-[0.4rem] flex-wrap max-w-full">
        <div className="text-[1.2rem] text-foreground truncate max-w-[10rem]">
          {cardVO.label}
        </div>
        <Badge variant="outline" className="text-[0.7rem] flex-shrink-0">
          v{cardVO.version}
        </Badge>
        {renderTypeBadge(cardVO.type)}
        <PluginCompatibilityBadge compatibility={cardVO.compatibility} />
        {tombstoned && (
          <Badge
            variant="outline"
            className="flex-shrink-0 gap-1 border-amber-500/60 bg-amber-500/10 text-[0.7rem] text-amber-700 dark:text-amber-300"
            data-testid="plugin-tombstoned-badge"
          >
            <PowerOff className="size-3" />
            {t('pluginTombstone.status')}
          </Badge>
        )}
        {!cardVO.debug && (
          <>
            {cardVO.install_source === 'github' && (
              <Badge
                variant="outline"
                className="text-[0.7rem] border-blue-400 text-blue-400 flex-shrink-0"
              >
                {t('plugins.fromGithub')}
              </Badge>
            )}
            {cardVO.install_source === 'local' && (
              <Badge
                variant="outline"
                className="text-[0.7rem] border-green-400 text-green-400 flex-shrink-0"
              >
                {t('plugins.fromLocal')}
              </Badge>
            )}
            {cardVO.install_source === 'marketplace' && (
              <Badge
                variant="outline"
                className="text-[0.7rem] border-purple-400 text-purple-400 flex-shrink-0"
              >
                {t('plugins.fromMarketplace')}
              </Badge>
            )}
          </>
        )}
      </div>
      <div className="text-[0.8rem] text-muted-foreground line-clamp-2 w-full">
        {cardVO.description}
      </div>
    </>
  );

  const renderMCPContent = () => (
    <>
      <div className="text-[0.7rem] text-muted-foreground truncate w-full">
        MCP Server
      </div>
      <div className="flex flex-row items-center justify-start gap-[0.4rem] flex-wrap max-w-full">
        <div className="text-[1.2rem] text-foreground truncate max-w-[10rem]">
          {cardVO.label}
        </div>
        {renderTypeBadge('mcp')}
        {cardVO.mode && (
          <Badge
            variant="outline"
            className="text-[0.7rem] border-gray-400 text-gray-600 dark:text-gray-300 flex-shrink-0"
          >
            {cardVO.mode.toUpperCase()}
          </Badge>
        )}
        {(() => {
          // Reflect the real runtime status, not just the enabled flag.
          // A server can be enabled but still CONNECTING or in ERROR — showing
          // "Connected" in those cases is misleading.
          const runtime = cardVO.enabled
            ? (cardVO.runtimeStatus ?? 'connecting')
            : 'disabled';
          const badgeClass: Record<string, string> = {
            connected: 'border-green-400 text-green-600 dark:text-green-400',
            connecting: 'border-amber-400 text-amber-600 dark:text-amber-400',
            error: 'border-red-400 text-red-600 dark:text-red-400',
            disabled: 'border-gray-400 text-gray-600 dark:text-gray-300',
          };
          const badgeLabel: Record<string, string> = {
            connected: t('mcp.statusConnected'),
            connecting: t('mcp.connecting'),
            error: t('mcp.statusError'),
            disabled: t('mcp.statusDisabled'),
          };
          return (
            <Badge
              variant="outline"
              className={`text-[0.7rem] flex-shrink-0 ${badgeClass[runtime] ?? badgeClass.disabled}`}
            >
              {badgeLabel[runtime] ?? badgeLabel.disabled}
            </Badge>
          );
        })()}
      </div>
      <div className="text-[0.8rem] text-muted-foreground line-clamp-2 w-full">
        {cardVO.description ||
          (cardVO.tools !== undefined && cardVO.tools > 0
            ? t('mcp.toolCount', { count: cardVO.tools })
            : t('mcp.noToolsFound'))}
      </div>
    </>
  );

  const renderSkillContent = () => (
    <>
      <div className="text-[0.7rem] text-muted-foreground truncate w-full">
        Skill
      </div>
      <div className="flex flex-row items-center justify-start gap-[0.4rem] flex-wrap max-w-full">
        <div className="text-[1.2rem] text-foreground truncate max-w-[10rem]">
          {cardVO.label}
        </div>
        {renderTypeBadge('skill')}
      </div>
      <div className="text-[0.8rem] text-muted-foreground line-clamp-2 w-full">
        {cardVO.description}
      </div>
    </>
  );

  return (
    <>
      <Card
        className={cn(
          'w-full h-[10rem] cursor-pointer relative p-0 gap-0 shadow-xs transition-all duration-200 hover:shadow-md overflow-hidden flex flex-col',
          cardVO.debug
            ? 'border-amber-500/40 dark:border-amber-500/35 hover:border-amber-500/70 dark:hover:border-amber-500/60'
            : '',
          tombstoned && 'border-dashed bg-muted/40',
        )}
        onClick={() => onCardClick()}
      >
        {cardVO.debug && (
          <div className="w-full h-7 px-4 bg-gradient-to-r from-amber-500/15 via-amber-500/10 to-amber-500/5 dark:from-amber-500/20 dark:via-amber-500/15 dark:to-transparent border-b border-amber-500/20 dark:border-amber-500/30 text-amber-800 dark:text-amber-200 text-xs font-medium flex items-center justify-between flex-shrink-0 select-none">
            <div className="flex items-center gap-1.5 min-w-0">
              <BugIcon className="size-3.5 text-amber-600 dark:text-amber-400 flex-shrink-0" />
              <span className="font-medium text-[0.72rem] tracking-wide truncate">
                {t('plugins.debugging')}
              </span>
              <span className="relative flex size-1.5 flex-shrink-0 ml-0.5">
                <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-amber-400 opacity-75" />
                <span className="relative inline-flex size-1.5 rounded-full bg-amber-500" />
              </span>
            </div>

            {cardVO.type === 'plugin' && onUploadToSpace && (
              <button
                type="button"
                className="inline-flex items-center gap-1 text-[0.7rem] font-medium text-amber-700 hover:text-amber-950 dark:text-amber-300 dark:hover:text-amber-100 transition-colors cursor-pointer group -mr-1 px-1.5 py-0.5 rounded hover:bg-amber-500/15 dark:hover:bg-amber-500/20"
                onClick={(e) => {
                  e.stopPropagation();
                  onUploadToSpace(cardVO);
                }}
              >
                <Upload className="size-3 transition-transform group-hover:-translate-y-0.5" />
                <span>{t('plugins.spaceUpload.menuAction')}</span>
              </button>
            )}
          </div>
        )}

        <div
          className={cn(
            'w-full flex flex-row items-start justify-start gap-[1.2rem]',
            cardVO.debug
              ? 'flex-1 min-h-0 px-5 pt-2.5 pb-3.5'
              : 'h-full py-5 px-5',
          )}
        >
          {showFallback ? (
            <div className="w-16 h-16 flex-shrink-0 flex items-center justify-center">
              <FallbackIcon
                className={cn(
                  'w-12 h-12 text-blue-500',
                  tombstoned && 'text-muted-foreground',
                )}
              />
            </div>
          ) : (
            <img
              src={iconSrc}
              alt="extension icon"
              className={cn(
                'w-16 h-16 rounded-[8%] flex-shrink-0',
                tombstoned && 'opacity-50 grayscale',
              )}
              onError={() => setIconFailed(true)}
            />
          )}

          <div className="flex-1 min-w-0 h-full flex flex-col items-start justify-between gap-[0.6rem]">
            <div className="flex flex-col items-start justify-start w-full min-w-0 flex-1 overflow-hidden">
              {cardVO.type === 'plugin' && renderPluginContent()}
              {cardVO.type === 'mcp' && renderMCPContent()}
              {cardVO.type === 'skill' && renderSkillContent()}
            </div>
          </div>

          <div
            className="flex flex-col items-center justify-between h-full relative z-20 flex-shrink-0"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-center">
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
              {cardVO.type === 'plugin' &&
                cardVO.permission_status?.pending_confirmation && (
                  <Tooltip>
                    <TooltipTrigger asChild>
                      <button
                        type="button"
                        className="flex size-8 items-center justify-center rounded-md text-amber-600 transition-colors hover:bg-amber-500/10 dark:text-amber-400"
                        aria-label={t('pluginPermissions.pending')}
                        data-testid="plugin-permission-pending"
                        onClick={() => onCardClick()}
                      >
                        <ShieldAlert className="size-4" />
                      </button>
                    </TooltipTrigger>
                    <TooltipContent side="left">
                      {t('pluginPermissions.pending')}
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
                  <div className="relative">
                    <Button variant="ghost" size="icon">
                      <Ellipsis className="w-4 h-4" />
                    </Button>
                    {(cardVO.hasUpdate || hasSpaceUpload) && (
                      <div className="absolute -top-0.5 -right-0.5 w-2.5 h-2.5 bg-destructive rounded-full border-2 border-card"></div>
                    )}
                  </div>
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
                            onUpgradeClick(cardVO);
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
                      onDeleteClick(cardVO);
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
        </div>
      </Card>
    </>
  );
}
