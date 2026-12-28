import type { ComponentProps } from 'react';
import { useTranslation } from 'react-i18next';
import { Link, useLocation } from 'react-router-dom';
import { ChevronRight, Heart } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import { cn } from '@/lib/utils';
import { SETTINGS_ACTION_BY_SECTION } from './settings-dialog/SettingsDialog';

export function PromptCard({
  className,
  ...props
}: ComponentProps<typeof Card>) {
  return (
    <Card
      role="dialog"
      className={cn(
        'absolute bottom-4 right-4 z-50 w-[392px] max-w-[calc(100vw-2rem)] max-h-[calc(100dvh-2rem)] gap-3 [overflow-y:auto] py-4 shadow-lg motion-safe:animate-in motion-safe:fade-in-0 motion-safe:slide-in-from-bottom-4',
        className,
      )}
      {...props}
    />
  );
}

export function MoreSupportButton({
  onClick,
  variant = 'default',
}: {
  onClick: () => void;
  variant?: 'default' | 'ghost';
}) {
  const { t } = useTranslation();
  const { pathname, search, hash } = useLocation();
  const params = new URLSearchParams(search);
  params.set('action', SETTINGS_ACTION_BY_SECTION.supportLangBot);

  return (
    <Button
      asChild
      variant={variant}
      size="sm"
      className={cn(
        'h-auto min-h-8 flex-auto whitespace-normal',
        variant === 'ghost' && 'text-[13px] has-[>svg]:px-2',
      )}
    >
      <Link
        to={{ pathname, search: params.toString(), hash }}
        preventScrollReset
        onClick={onClick}
      >
        {variant === 'default' && <Heart />}
        {t('supportLangBot.moreSupport')}
        {variant === 'ghost' && (
          <ChevronRight className="size-3.5 text-muted-foreground" />
        )}
      </Link>
    </Button>
  );
}
