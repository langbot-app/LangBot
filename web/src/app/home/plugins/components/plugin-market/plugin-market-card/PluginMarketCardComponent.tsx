import { spaceLink } from '@/lib/space-link';
import { CertifiedPluginBadge } from '@/components/market/CertifiedPluginBadge';
import { PluginMarketCardVO } from './PluginMarketCardVO';
import { useState, useEffect } from 'react';
import { useNavigate } from 'react-router-dom';
import { cn } from '@/lib/utils';
import styles from '../../../plugins.module.css';
import { useTranslation } from 'react-i18next';
import PluginComponentList from '../PluginComponentList';
import { Badge } from '@/components/ui/badge';
import {
  Github,
  Download,
  Tag,
  Info,
  Package,
  ExternalLink,
  Heart,
  Loader2,
  Check,
  ArrowUp,
} from 'lucide-react';
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import { Button } from '@/components/ui/button';
import { toast } from 'sonner';
import {
  getMarketplaceExtensionLiked,
  marketplaceExtensionKey,
  subscribeMarketplaceLikeChanges,
  toggleMarketplaceExtensionLike,
} from '../marketplace-likes';

import { uiLocale } from '@/i18n/locale';
export default function PluginMarketCardComponent({
  cardVO,
  onInstall,
  tagNames = {},
  showTypeBadge = true,
  installDisabled = false,
  installDisabledTooltip,
}: {
  cardVO: PluginMarketCardVO;
  onInstall?: (cardVO: PluginMarketCardVO) => void;
  tagNames?: Record<string, string>;
  showTypeBadge?: boolean;
  installDisabled?: boolean;
  installDisabledTooltip?: string;
}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [iconFailed, setIconFailed] = useState(!cardVO.iconURL);
  const [liked, setLiked] = useState(false);
  const [likeCount, setLikeCount] = useState(cardVO.likeCount);
  const [isLiking, setIsLiking] = useState(false);

  const pluginDetailUrl = spaceLink(
    `https://space.langbot.app/market/${encodeURIComponent(cardVO.author)}/${encodeURIComponent(cardVO.pluginName)}`,
    'plugin_card',
  );

  const isDeprecated = (() => {
    if (!cardVO.components) return false;
    const keys = Object.keys(cardVO.components);
    return keys.length > 0 && keys.every((k) => k === 'KnowledgeRetriever');
  })();

  const isInstalled = !!cardVO.installed;
  const hasUpdate = !!cardVO.hasUpdate;

  const typeLabel =
    cardVO.type === 'mcp'
      ? t('market.typeMCP')
      : cardVO.type === 'skill'
        ? t('market.typeSkill')
        : t('market.typePlugin');
  const typeDotClass =
    cardVO.type === 'mcp'
      ? 'bg-sky-500/70'
      : cardVO.type === 'skill'
        ? 'bg-emerald-500/70'
        : 'bg-violet-500/70';

  useEffect(() => {
    setIconFailed(!cardVO.iconURL);
  }, [cardVO.iconURL]);

  useEffect(() => {
    setLikeCount(cardVO.likeCount);
  }, [cardVO.likeCount]);

  useEffect(() => {
    let cancelled = false;
    getMarketplaceExtensionLiked(cardVO.type, cardVO.author, cardVO.pluginName)
      .then((value) => {
        if (!cancelled) setLiked(value);
      })
      .catch(() => {
        // The count still renders if the viewer-state request is unavailable.
      });
    return () => {
      cancelled = true;
    };
  }, [cardVO.author, cardVO.pluginName, cardVO.type]);

  useEffect(() => {
    const key = marketplaceExtensionKey(
      cardVO.type,
      cardVO.author,
      cardVO.pluginName,
    );
    return subscribeMarketplaceLikeChanges((change) => {
      if (change.key !== key) return;
      setLiked(change.liked);
      setLikeCount(change.likeCount);
    });
  }, [cardVO.author, cardVO.pluginName, cardVO.type]);

  const handleInstallClick = () => {
    if (isInstalled) {
      const mcp = cardVO.type === 'mcp';
      const id = [cardVO.author, cardVO.pluginName].join(mcp ? '__' : '/');
      navigate(
        '/home/' +
          (mcp ? 'mcp' : 'extensions') +
          '?id=' +
          encodeURIComponent(id),
      );
    } else if (!installDisabled) {
      onInstall?.(cardVO);
    }
  };

  const handleLikeClick = async (
    event: React.MouseEvent<HTMLButtonElement>,
  ) => {
    event.preventDefault();
    event.stopPropagation();
    if (isLiking) return;
    setIsLiking(true);
    try {
      const change = await toggleMarketplaceExtensionLike(
        cardVO.type,
        cardVO.author,
        cardVO.pluginName,
        !liked,
      );
      setLiked(change.liked);
      setLikeCount(change.likeCount);
    } catch {
      toast.error(t('market.likeFailed'));
    } finally {
      setIsLiking(false);
    }
  };

  const disabled = !isInstalled && installDisabled;
  const label = t(isInstalled ? 'market.installedCard' : 'market.installCard', {
    name: cardVO.label,
  });
  const tags = cardVO.tags?.map((tag) => tagNames[tag] || tag) ?? [];
  const hasComponents = !!Object.keys(cardVO.components || {}).length;

  // A stretched button keeps secondary links and likes independent, including
  // keyboard activation and the disabled state for workspaces at quota.
  const cardContent = (
    <article
      role={disabled ? 'group' : undefined}
      tabIndex={disabled ? 0 : undefined}
      aria-disabled={disabled || undefined}
      aria-label={disabled ? label : undefined}
      className={cn(
        styles.catalogTile,
        'relative flex flex-col justify-between',
        disabled && 'opacity-70',
      )}
    >
      <div className="flex min-w-0 items-start gap-3">
        {iconFailed ? (
          <div className="grid size-10 shrink-0 place-items-center rounded-xl bg-background text-muted-foreground">
            <Package className="size-6" />
          </div>
        ) : (
          <img
            src={cardVO.iconURL}
            alt=""
            className="size-10 shrink-0 rounded-xl object-cover"
            loading="lazy"
            decoding="async"
            fetchPriority="low"
            onError={() => setIconFailed(true)}
          />
        )}
        <div className="min-w-0 flex-1">
          <p
            title={cardVO.pluginId}
            className="truncate text-xs text-muted-foreground"
          >
            {cardVO.pluginId}
          </p>
          <div className="flex flex-wrap items-center gap-x-1.5 gap-y-1">
            <button
              type="button"
              disabled={disabled}
              aria-disabled={disabled}
              aria-label={label}
              onClick={handleInstallClick}
              title={cardVO.label}
              className="min-w-0 line-clamp-2 wrap-anywhere text-left text-[17px] font-semibold leading-snug outline-none after:absolute after:inset-0 after:rounded-(--lb-radius-card) hover:text-(--lb-link) focus-visible:after:ring-2 focus-visible:after:ring-ring disabled:cursor-not-allowed"
            >
              {cardVO.label}
            </button>
            {showTypeBadge && cardVO.type && (
              <Badge
                variant="secondary"
                className="h-5 max-w-20 shrink-0 gap-1 bg-background px-1.5 text-[11px] font-normal text-muted-foreground"
              >
                <span
                  className={cn('size-1.5 shrink-0 rounded-full', typeDotClass)}
                />
                <span className="truncate">{typeLabel}</span>
              </Badge>
            )}
            {cardVO.certificationStatus === 'issued' && (
              <CertifiedPluginBadge compact />
            )}
          </div>
        </div>
        <Button
          asChild
          variant="ghost"
          size="icon"
          className="relative -mr-1 -mt-1 size-8 text-muted-foreground"
        >
          <a
            href={pluginDetailUrl}
            target="_blank"
            rel="noopener noreferrer"
            title={t('market.viewDetails')}
            aria-label={t('market.viewDetails')}
          >
            <ExternalLink aria-hidden />
          </a>
        </Button>
      </div>
      <p
        className="line-clamp-2 min-h-[2lh] text-sm leading-relaxed text-muted-foreground wrap-anywhere"
        title={cardVO.description}
      >
        {cardVO.description}
      </p>
      <div className="mt-auto flex flex-wrap items-center gap-x-2 gap-y-1">
        {hasUpdate || isInstalled ? (
          <span
            className={cn(
              'inline-flex items-center gap-1 text-xs font-medium',
              hasUpdate
                ? 'text-amber-700 dark:text-amber-400'
                : 'text-emerald-700 dark:text-emerald-400',
            )}
          >
            {hasUpdate ? (
              <ArrowUp className="size-4" />
            ) : (
              <Check className="size-4" />
            )}
            {t(hasUpdate ? 'market.updateAvailable' : 'market.installed')}
          </span>
        ) : (
          <span className="inline-flex items-center gap-1.5 text-sm font-medium tabular-nums text-(--lb-link)">
            <Download className="size-4" aria-label={t('market.downloads')} />
            {cardVO.installCount?.toLocaleString(uiLocale()) ?? '0'}
          </span>
        )}
        <Button
          variant="ghost"
          size="sm"
          type="button"
          aria-label={t(liked ? 'market.unlike' : 'market.like')}
          aria-pressed={liked}
          disabled={isLiking}
          onClick={handleLikeClick}
          className="relative h-7 gap-1 px-1.5 text-xs text-muted-foreground hover:bg-background hover:text-rose-500 aria-pressed:text-rose-500"
        >
          {isLiking ? (
            <Loader2 className="animate-spin" />
          ) : (
            <Heart fill={liked ? 'currentColor' : 'none'} />
          )}
          {likeCount.toLocaleString(uiLocale())}
        </Button>
        {cardVO.githubURL && /^https?:\/\//i.test(cardVO.githubURL) && (
          <Button
            asChild
            variant="ghost"
            size="icon"
            className="relative size-7 text-muted-foreground"
          >
            <a
              href={cardVO.githubURL}
              target="_blank"
              rel="noopener noreferrer"
              title="GitHub"
              aria-label="GitHub"
            >
              <Github />
            </a>
          </Button>
        )}
        {isDeprecated && (
          <Badge
            variant="outline"
            className="relative text-xs text-destructive"
            title={t('market.deprecatedTooltip')}
          >
            <Info className="size-3" />
            {t('market.deprecated')}
          </Badge>
        )}
        {tags.length > 0 && (
          <span
            className="inline-flex min-w-0 flex-1 items-center gap-1 text-xs text-muted-foreground"
            title={tags.join(', ')}
          >
            <Tag className="size-3 shrink-0" />
            <span className="truncate">{tags[0]}</span>
            {tags.length > 1 && <span>+{tags.length - 1}</span>}
          </span>
        )}
        {hasComponents && cardVO.components && (
          <div className="ml-auto flex min-w-0 flex-wrap items-center justify-end gap-1 text-muted-foreground [&_svg]:size-3.5">
            <PluginComponentList
              components={cardVO.components}
              showComponentName={false}
              showTitle={false}
              useBadge={true}
              t={t}
            />
          </div>
        )}
      </div>
    </article>
  );
  if (!disabled || !installDisabledTooltip) return cardContent;

  return (
    <TooltipProvider delayDuration={200}>
      <Tooltip>
        <TooltipTrigger asChild>{cardContent}</TooltipTrigger>
        <TooltipContent side="top" className="max-w-72 text-left">
          {installDisabledTooltip}
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}
