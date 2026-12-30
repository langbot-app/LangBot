import { cn } from '@/lib/utils';

/** Outlined wordmark and symbol from langbot-brand. Reserve the same area in both themes. */
export function BrandMark({
  symbol = false,
  className,
}: {
  symbol?: boolean;
  className?: string;
}) {
  const asset = symbol ? 'symbol' : 'langbot';
  return (
    <span
      className={cn(
        'inline-grid shrink-0',
        symbol ? 'size-8' : 'w-32',
        className,
      )}
    >
      <img
        className="size-full object-contain dark:hidden"
        src={`/brand/${asset}-light.svg`}
        alt="LangBot"
      />
      <img
        className="hidden size-full object-contain dark:block"
        src={`/brand/${asset}-dark.svg`}
        alt="LangBot"
      />
    </span>
  );
}

type IconName =
  'bots' | 'chat' | 'knowledge' | 'schedule' | 'models' | 'extensions';

export function NavIcon({ name }: { name: IconName }) {
  return (
    <span className="brand-nav-icon" aria-hidden="true">
      <span style={{ maskImage: `url(/brand/outline/${name}.svg)` }} />
      <img src={`/brand/${name}.svg`} alt="" />
    </span>
  );
}
