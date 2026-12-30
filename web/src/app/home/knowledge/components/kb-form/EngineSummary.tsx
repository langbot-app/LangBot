import { BookOpen } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useState } from 'react';
import { useInstalledPluginIcon } from '@/app/infra/hooks/useInstalledPluginIcon';
import { Badge } from '@/components/ui/badge';
import {
  Item,
  ItemContent,
  ItemDescription,
  ItemMedia,
  ItemTitle,
} from '@/components/ui/item';
import type { I18nObject } from '@/app/infra/entities/common';
import { extractI18nObject } from '@/i18n/I18nProvider';

// Capabilities the WebUI can explain. Engines may declare others; those are
// ignored here instead of showing raw protocol values to users.
const KNOWN_CAPABILITIES = [
  'doc_ingestion',
  'doc_parsing',
  'parsed_markdown',
] as const;

export function EngineIcon({
  pluginId,
  marketplaceURL,
  className = 'size-5',
}: {
  pluginId?: string | null;
  marketplaceURL?: string;
  className?: string;
}) {
  const [author, name] = (pluginId ?? '').split('/');
  const url = useInstalledPluginIcon(author, name, marketplaceURL);
  const [failed, setFailed] = useState<string>();
  if (url && url !== failed)
    return (
      <img
        src={url}
        alt=""
        onError={() => setFailed(url)}
        className={`${className} shrink-0 rounded object-cover`}
      />
    );
  return (
    <BookOpen
      className={`${className} shrink-0 text-muted-foreground`}
      aria-hidden="true"
    />
  );
}

export function EngineCapabilityBadges({
  capabilities = [],
}: {
  capabilities?: string[];
}) {
  const { t } = useTranslation();
  const known = KNOWN_CAPABILITIES.filter((item) =>
    capabilities.includes(item),
  );
  return (
    <div className="flex flex-wrap gap-1.5">
      {known.map((item) => (
        <Badge key={item} variant="secondary" className="font-normal">
          {t(`knowledge.page.capabilities.${item}`)}
        </Badge>
      ))}
      {!capabilities.includes('doc_ingestion') && (
        <Badge variant="secondary" className="font-normal">
          {t('knowledge.page.capabilities.retrieve_only')}
        </Badge>
      )}
    </div>
  );
}

/** Read-only description of a knowledge engine and what it supports. */
export default function EngineSummary({
  pluginId,
  name,
  description,
  capabilities,
  hideIdentity = false,
}: {
  pluginId?: string | null;
  name?: I18nObject;
  description?: I18nObject;
  capabilities?: string[];
  hideIdentity?: boolean;
}) {
  const { t } = useTranslation();
  const label = name
    ? extractI18nObject(name)
    : pluginId || t('knowledge.unknownEngine');
  const text = description ? extractI18nObject(description) : '';

  if (hideIdentity)
    return (
      <div className="space-y-2">
        {text && (
          <p className="text-sm leading-relaxed text-muted-foreground">
            {text}
          </p>
        )}
        <EngineCapabilityBadges capabilities={capabilities} />
      </div>
    );

  return (
    <Item variant="muted" className="items-start">
      <ItemMedia>
        <EngineIcon pluginId={pluginId} className="size-8" />
      </ItemMedia>
      <ItemContent className="gap-2">
        <ItemTitle data-guide="knowledge-engine-name">{label}</ItemTitle>
        {text && (
          <ItemDescription className="line-clamp-3">{text}</ItemDescription>
        )}
        <EngineCapabilityBadges capabilities={capabilities} />
      </ItemContent>
    </Item>
  );
}
