import { useState } from 'react';
import { Puzzle } from 'lucide-react';
import { useAuthenticatedPluginIcon } from '@/hooks/useAuthenticatedPluginResource';
import { cn } from '@/lib/utils';

export function AuthenticatedPluginIcon({
  author,
  name,
  alt = '',
  className,
}: {
  author: string;
  name: string;
  alt?: string;
  className?: string;
}) {
  const icon = useAuthenticatedPluginIcon(
    author,
    name,
    Boolean(author && name),
  );

  const [failedUrl, setFailedUrl] = useState<string>();
  if (!icon.url || icon.error || icon.url === failedUrl) {
    return (
      <span
        aria-hidden={alt ? undefined : true}
        aria-label={alt || undefined}
        role={alt ? 'img' : undefined}
        className={cn(
          'inline-flex items-center justify-center bg-muted text-muted-foreground',
          className,
        )}
      >
        <Puzzle className="h-3/5 w-3/5" aria-hidden="true" />
      </span>
    );
  }

  return (
    <img
      src={icon.url}
      alt={alt}
      className={className}
      onError={() => setFailedUrl(icon.url ?? undefined)}
    />
  );
}
