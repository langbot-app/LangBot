import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { backendClient } from '@/app/infra/http';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';

export type RenderTemplates = { card: string; html: string };

/** The built-in templates are fetched once and shared by every editor on the page. */
let request: Promise<RenderTemplates> | null = null;

export function useRenderTemplates() {
  const [templates, setTemplates] = useState<RenderTemplates | null>(null);
  useEffect(() => {
    let current = true;
    request ??= backendClient.getRenderTemplates().catch((error) => {
      request = null;
      throw error;
    });
    request
      .then((value) => current && setTemplates(value))
      .catch(() => undefined);
    return () => {
      current = false;
    };
  }, []);
  return templates;
}

/**
 * Edits a render template. Empty means the built-in one, which is shown so it
 * can be adapted; editing it back to the built-in text saves empty again, so
 * later improvements to the built-in template still apply.
 */
export default function RenderTemplateEditor({
  kind,
  value,
  disabled,
  onChange,
}: {
  kind: keyof RenderTemplates;
  value: string;
  disabled?: boolean;
  onChange: (template: string) => void;
}) {
  const { t } = useTranslation();
  const builtIn = useRenderTemplates()?.[kind] ?? null;
  const custom = value.trim() !== '';
  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between gap-2">
        <Label className="text-sm font-normal">
          {t('renderTemplate.label')}
          <Badge variant="secondary" className="ml-2 text-[11px] font-normal">
            {t(custom ? 'renderTemplate.custom' : 'renderTemplate.builtIn')}
          </Badge>
        </Label>
        {custom && (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-7 px-2 text-xs"
            disabled={disabled}
            onClick={() => onChange('')}
          >
            {t('renderTemplate.reset')}
          </Button>
        )}
      </div>
      <Textarea
        value={custom ? value : (builtIn ?? '')}
        disabled={disabled || (!custom && builtIn === null)}
        spellCheck={false}
        className="min-h-48 font-mono text-xs leading-relaxed"
        aria-label={t('renderTemplate.label')}
        onChange={(event) =>
          onChange(event.target.value === builtIn ? '' : event.target.value)
        }
      />
      <p className="text-xs text-muted-foreground">
        {t('renderTemplate.help', {
          variables:
            '{{ content_html }} · {{ content }} · {{ bot_name }} · {{ sender_name }} · {{ time }} · {{ data.* }}',
        })}
      </p>
    </div>
  );
}
