import { useEffect, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import {
  ArrowTopRightIcon,
  ChatBubbleIcon,
  CheckIcon,
  CopyIcon,
  DiscordLogoIcon,
  GitHubLogoIcon,
  HeartFilledIcon,
  LightningBoltIcon,
  Share2Icon,
  StarIcon,
} from '@radix-ui/react-icons';
import { RiBilibiliFill, RiTiktokFill, RiTwitterXFill } from '@remixicon/react';
import { Button } from '@/components/ui/button';
import {
  Tooltip,
  TooltipTrigger,
  TooltipContent,
} from '@/components/ui/tooltip';
import { copyToClipboard } from '@/app/utils/clipboard';
import { getCloudServiceClientSync, systemInfo } from '@/app/infra/http';
import { spaceLink } from '@/lib/space-link';
import langbotIcon from '@/app/assets/langbot-logo.webp';
import {
  changelogLocaleFor,
  changelogPageUrl,
} from '@/app/infra/http/LangBotChangelog';
import { PanelBody } from './panel-layout';
import { Badge } from '@/components/ui/badge';
import {
  Card,
  CardHeader,
  CardTitle,
  CardDescription,
  CardFooter,
} from '@/components/ui/card';
import {
  ItemGroup,
  Item,
  ItemTitle,
  ItemMedia,
  ItemContent,
  ItemDescription,
  ItemActions,
} from '@/components/ui/item';

function ExternalAction({
  href,
  children,
  primary = false,
}: {
  href: string;
  children: ReactNode;
  primary?: boolean;
}) {
  return (
    <Button
      asChild
      size="sm"
      variant={primary ? 'default' : 'outline'}
      className="max-sm:text-xs max-sm:gap-1 max-sm:has-[>svg]:px-2"
    >
      <a href={href} target="_blank" rel="noopener noreferrer">
        {children}
        <ArrowTopRightIcon className="size-3.5 opacity-70" />
      </a>
    </Button>
  );
}

function SupportRow({
  icon,
  title,
  description,
  children,
}: {
  icon: ReactNode;
  title: string;
  description?: ReactNode;
  children: ReactNode;
}) {
  return (
    <Item role="listitem" size="sm" className="rounded-none border-0">
      <ItemMedia variant="icon">{icon}</ItemMedia>
      <ItemContent className="min-w-0 max-sm:basis-1/2">
        <ItemTitle>{title}</ItemTitle>
        {description && (
          <ItemDescription className="line-clamp-none text-xs text-pretty">
            {description}
          </ItemDescription>
        )}
      </ItemContent>
      <ItemActions className="flex-wrap max-sm:basis-full">
        {children}
      </ItemActions>
    </Item>
  );
}

const xUrl = 'https://x.com/langbotapp';
const discordUrl = 'https://discord.gg/wdNEHETs87';

function SocialActions({ chinese }: { chinese: boolean }) {
  const { t } = useTranslation();
  if (!chinese) {
    return (
      <>
        <ExternalAction href={xUrl}>X @langbotapp</ExternalAction>
        <ExternalAction href={discordUrl}>
          <DiscordLogoIcon /> Discord
        </ExternalAction>
      </>
    );
  }

  const featured = [
    {
      label: t('supportLangBot.douyin'),
      href: 'https://v.douyin.com/SuPns2rcrxI/',
      icon: <RiTiktokFill />,
    },
    {
      label: t('supportLangBot.bilibili'),
      href: 'https://b23.tv/TMCIVlJ',
      icon: <RiBilibiliFill className="text-[#fb7299]" />,
    },
  ];
  const compact = [
    { label: 'X @langbotapp', href: xUrl, icon: <RiTwitterXFill /> },
    { label: 'Discord', href: discordUrl, icon: <DiscordLogoIcon /> },
  ];

  return (
    <div className="flex max-w-full flex-wrap items-center gap-1 sm:gap-2">
      {featured.map(({ href, label, icon }) => (
        <Button
          key={href}
          asChild
          variant="outline"
          size="sm"
          className="max-sm:gap-1 max-sm:has-[>svg]:px-1.5 max-sm:text-xs"
        >
          <a href={href} target="_blank" rel="noopener noreferrer">
            {icon}
            {label}
          </a>
        </Button>
      ))}
      <div className="flex items-center">
        {compact.map(({ label, href, icon }) => (
          <Tooltip key={href}>
            <TooltipTrigger asChild>
              <Button
                asChild
                variant="ghost"
                size="icon"
                className="size-8 text-muted-foreground"
              >
                <a
                  href={href}
                  aria-label={label}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  {icon}
                </a>
              </Button>
            </TooltipTrigger>
            <TooltipContent>{label}</TooltipContent>
          </Tooltip>
        ))}
      </div>
    </div>
  );
}

function ShareRow() {
  const { t } = useTranslation();
  const [result, setResult] = useState<'copied' | 'failed' | null>(null);
  const message = t('supportLangBot.post') + ' https://langbot.app';

  useEffect(() => {
    if (result !== 'copied') return;
    const timeout = window.setTimeout(() => setResult(null), 2500);
    return () => window.clearTimeout(timeout);
  }, [result]);

  return (
    <SupportRow
      icon={<Share2Icon />}
      title={t('supportLangBot.share')}
      description={
        <>
          <span className="select-text break-words">{message}</span>
          {result === 'failed' && (
            <span role="alert" className="mt-1 block text-destructive">
              {t('supportLangBot.copyFailed')}
            </span>
          )}
        </>
      }
    >
      <Button
        type="button"
        variant="outline"
        size="sm"
        onClick={async () =>
          setResult((await copyToClipboard(message)) ? 'copied' : 'failed')
        }
      >
        {result === 'copied' ? <CheckIcon /> : <CopyIcon />}
        <span aria-live="polite">
          {result === 'copied'
            ? t('supportLangBot.copied')
            : t('supportLangBot.copy')}
        </span>
      </Button>
    </SupportRow>
  );
}

export default function SupportLangBotPanel({
  onShowUpdate,
}: {
  onShowUpdate?: () => void;
}) {
  const { t, i18n } = useTranslation();
  const [stars, setStars] = useState<number | null>(null);
  useEffect(() => {
    let active = true;
    getCloudServiceClientSync()
      .getGitHubRepoInfo()
      .then((info) => {
        if (active && info?.repo?.stargazers_count)
          setStars(info.repo.stargazers_count);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, []);
  const chinese = i18n.language.startsWith('zh');
  const billingUrl = spaceLink(
    `${systemInfo.cloud_service_url || 'https://space.langbot.app'}/profile?tab=billing`,
    'support_langbot',
  );
  const github = (
    <ExternalAction
      href="https://github.com/sponsors/langbot-app"
      primary={!chinese}
    >
      <GitHubLogoIcon /> GitHub Sponsors
    </ExternalAction>
  );
  const afdian = (
    <ExternalAction href="https://ifdian.net/a/langbot" primary={chinese}>
      <HeartFilledIcon /> {t('supportLangBot.afdian')}
    </ExternalAction>
  );

  return (
    <PanelBody className="space-y-4 sm:py-4">
      <div className="flex flex-wrap items-center gap-3 md:pr-6">
        <img src={langbotIcon} alt="" className="size-10 rounded-lg" />
        <div className="min-w-24 flex-1">
          <p className="text-base font-semibold">LangBot</p>
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground">
            <span>
              {systemInfo.edition === 'cloud'
                ? t('sidebar.editionCloud')
                : t('sidebar.editionCommunity')}
            </span>
            {systemInfo.version && (
              <span className="font-mono [overflow-wrap:anywhere]">
                {systemInfo.version}
              </span>
            )}
          </div>
        </div>
        {onShowUpdate ? (
          <Button
            variant="secondary"
            size="sm"
            className="h-auto min-h-8 max-w-full whitespace-normal max-sm:text-xs"
            onClick={onShowUpdate}
          >
            <LightningBoltIcon /> {t('version.newVersionAvailable')}
          </Button>
        ) : (
          <Button
            asChild
            variant="ghost"
            size="sm"
            className="text-muted-foreground max-sm:text-xs"
          >
            <a
              href={changelogPageUrl(changelogLocaleFor(i18n.language))}
              target="_blank"
              rel="noopener noreferrer"
            >
              {t('supportLangBot.changelog')} <ArrowTopRightIcon />
            </a>
          </Button>
        )}
      </div>
      <Card className="gap-3 py-4">
        <CardHeader className="px-4">
          <CardTitle className="text-base">
            {t('supportLangBot.sponsor')}
          </CardTitle>
          <CardDescription className="text-sm">
            {t('supportLangBot.sponsorHint')}
          </CardDescription>
        </CardHeader>
        <CardFooter className="flex-wrap gap-2 px-4">
          {chinese ? afdian : github}
          {chinese ? github : afdian}
        </CardFooter>
      </Card>
      <ItemGroup className="divide-y rounded-xl border">
        <SupportRow
          icon={<ChatBubbleIcon />}
          title={t('supportLangBot.follow')}
        >
          <SocialActions chinese={chinese} />
        </SupportRow>
        <SupportRow icon={<StarIcon />} title={t('supportLangBot.star')}>
          <ExternalAction href="https://github.com/langbot-app/LangBot">
            <GitHubLogoIcon /> GitHub
            {stars !== null && (
              <Badge variant="secondary" className="tabular-nums">
                {stars.toLocaleString(i18n.language, { notation: 'compact' })}
              </Badge>
            )}
          </ExternalAction>
        </SupportRow>
        <SupportRow
          icon={<LightningBoltIcon />}
          title="LangBot Space"
          description={t('supportLangBot.creditsHint')}
        >
          <ExternalAction href={billingUrl}>
            {t('supportLangBot.buy')}
          </ExternalAction>
        </SupportRow>
        <ShareRow />
      </ItemGroup>
    </PanelBody>
  );
}
