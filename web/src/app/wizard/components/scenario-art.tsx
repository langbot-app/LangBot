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
        'mx-auto grid aspect-3/2 shrink-0 place-items-center rounded-xl bg-no-repeat',
        // Let the paper blend into its parent while keeping blue and orange inks.
        backgroundPosition &&
          'bg-white mix-blend-multiply dark:mix-blend-screen dark:[filter:invert(1)_hue-rotate(180deg)_saturate(1.15)]',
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
