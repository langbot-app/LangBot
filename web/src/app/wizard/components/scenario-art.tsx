import { MessageSquareText } from 'lucide-react';

import { cn } from '@/lib/utils';

// The approved sheet is three columns by two rows. New presets can be used
// immediately, without borrowing the illustration of an unrelated scenario.
const positions = new Map([
  ['personal-agent', '0 0'],
  ['companion', '50% 0'],
  ['team-assistant', '100% 0'],
  ['customer-service', '0 100%'],
  ['external', '50% 100%'],
  ['explore', '100% 100%'],
]);

export function ScenarioArt({
  id,
  className,
}: {
  id: string;
  className?: string;
}) {
  const backgroundPosition = positions.get(id);
  return (
    <span
      aria-hidden
      className={cn(
        'mx-auto grid aspect-3/2 shrink-0 place-items-center rounded-xl bg-white bg-no-repeat',
        className,
      )}
      style={
        backgroundPosition
          ? {
              backgroundImage: 'url(/brand/wizard.png)',
              backgroundSize: '300% 200%',
              backgroundPosition,
            }
          : undefined
      }
    >
      {!backgroundPosition && (
        <MessageSquareText
          className="size-1/2 text-primary"
          strokeWidth={1.5}
        />
      )}
    </span>
  );
}
