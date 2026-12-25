import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { GitHubLogoIcon } from '@radix-ui/react-icons';
import { Star, X } from 'lucide-react';

import {
  backendClient,
  getCloudServiceClientSync,
  isSupportAdminSession,
} from '@/app/infra/http';
import { Button } from '@/components/ui/button';
import {
  CardAction,
  CardDescription,
  CardFooter,
  CardHeader,
  CardTitle,
} from '@/components/ui/card';
import { PromptCard, MoreSupportButton } from '../SupportPrompt';
import {
  claimStarMilestone,
  formatStarCount,
  hasPendingMilestones,
} from './star-prompt-state';

const REPO_URL = 'https://github.com/langbot-app/LangBot';
const FIRST_CHECK_DELAY_MS = 8_000;
const RECHECK_INTERVAL_MS = 15 * 60_000;

// Only real, routed executions in the current Workspace count.
async function countHandledExecutions(): Promise<number> {
  const [agent, pipeline] = await Promise.all([
    backendClient.getExecutionTotal({ source: 'agent', mode: 'real' }),
    backendClient.getExecutionTotal({ source: 'pipeline', mode: 'real' }),
  ]);
  return agent + pipeline;
}

function canShowPrompt() {
  return (
    !document.hidden &&
    !document.querySelector(
      '[data-survey-widget], [role="dialog"][data-state="open"]',
    )
  );
}

export default function GitHubStarPrompt() {
  const { t, i18n } = useTranslation();
  const [count, setCount] = useState<number | null>(null);
  const [starCount, setStarCount] = useState<number | null>(null);

  useEffect(() => {
    if (count !== null || isSupportAdminSession() || !hasPendingMilestones())
      return;
    let cancelled = false;
    let timer: number;

    const check = async () => {
      if (!hasPendingMilestones()) return;
      if (canShowPrompt()) {
        try {
          const total = await countHandledExecutions();
          if (cancelled) return;
          if (canShowPrompt() && claimStarMilestone(total)) {
            setCount(total);
            return;
          }
        } catch {
          // Monitoring may be unavailable or restricted for this member.
        }
      }
      if (!cancelled) timer = window.setTimeout(check, RECHECK_INTERVAL_MS);
    };

    timer = window.setTimeout(check, FIRST_CHECK_DELAY_MS);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [count]);

  useEffect(() => {
    if (count === null) return;
    let active = true;
    getCloudServiceClientSync()
      .getGitHubRepoInfo()
      .then((info) => {
        if (active) setStarCount(info?.repo?.stargazers_count || null);
      })
      .catch(() => {
        // A missing GitHub count should never delay the prompt.
      });
    return () => {
      active = false;
    };
  }, [count]);

  if (count === null) return null;
  const close = () => setCount(null);

  return (
    <PromptCard
      data-star-prompt
      aria-labelledby="github-star-prompt-title"
      aria-describedby="github-star-prompt-description"
    >
      <CardHeader className="gap-2 px-4">
        <CardTitle
          id="github-star-prompt-title"
          className="flex items-center gap-2 text-base leading-snug text-balance"
        >
          <span className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-amber-100 text-amber-500 dark:bg-amber-400/15 dark:text-amber-400">
            <Star className="size-5 fill-current" />
          </span>
          {t('githubStarPrompt.title', {
            total: count.toLocaleString(i18n.language),
          })}
        </CardTitle>
        <CardAction className="-mr-1.5 row-span-1">
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="size-8 text-muted-foreground"
            aria-label={t('githubStarPrompt.close')}
            onClick={close}
          >
            <X />
          </Button>
        </CardAction>
        <CardDescription
          id="github-star-prompt-description"
          className="col-span-full text-pretty leading-relaxed"
        >
          {t('githubStarPrompt.description')}
        </CardDescription>
      </CardHeader>
      <CardFooter className="flex-wrap gap-2 px-4">
        <Button
          asChild
          size="sm"
          className="flex-auto bg-foreground text-background hover:bg-foreground/90"
        >
          <a
            href={REPO_URL}
            target="_blank"
            rel="noopener noreferrer"
            onClick={close}
          >
            <GitHubLogoIcon />
            {t('githubStarPrompt.star')}
            {starCount !== null && (
              <span className="ml-1 border-l border-background/25 pl-2 tabular-nums">
                {formatStarCount(starCount)}
              </span>
            )}
          </a>
        </Button>
        <MoreSupportButton onClick={close} variant="ghost" />
      </CardFooter>
    </PromptCard>
  );
}
