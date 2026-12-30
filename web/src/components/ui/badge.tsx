import * as React from 'react';
import { Slot } from '@radix-ui/react-slot';
import { cva, type VariantProps } from 'class-variance-authority';

import { cn } from '@/lib/utils';
import { controlFocus } from './control-styles';

const badgeVariants = cva(
  [
    controlFocus,
    'inline-flex w-fit shrink-0 items-center justify-center gap-1 overflow-hidden rounded-full border px-2 py-0.5 text-xs font-medium whitespace-nowrap transition-colors [&>svg]:size-3 [&>svg]:pointer-events-none',
  ],
  {
    variants: {
      variant: {
        default:
          'border-transparent bg-(--lb-selection) text-(--lb-link) [a&]:hover:border-ring',
        secondary:
          'border-transparent bg-secondary text-secondary-foreground [a&]:hover:bg-accent',
        destructive:
          'border-transparent bg-destructive/10 text-destructive [a&]:hover:bg-destructive/15 focus-visible:ring-destructive',
        outline:
          'text-foreground [a&]:hover:bg-accent [a&]:hover:text-accent-foreground',
      },
    },
    defaultVariants: {
      variant: 'default',
    },
  },
);

function Badge({
  className,
  variant,
  status,
  asChild = false,
  ...props
}: React.ComponentProps<'span'> &
  VariantProps<typeof badgeVariants> & { asChild?: boolean; status?: string }) {
  const Comp = asChild ? Slot : 'span';

  return (
    <Comp
      data-slot="badge"
      className={cn(
        badgeVariants({ variant: status ? 'outline' : variant }),
        status && statusBadgeClass(status),
        className,
      )}
      {...props}
    />
  );
}

function statusBadgeClass(status: string): string {
  if (
    [
      'completed',
      'success',
      'succeeded',
      'delivered',
      'ready',
      'enabled',
      'connected',
    ].includes(status)
  )
    return 'border-emerald-500/25 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300';
  if (['failed', 'error', 'timeout', 'disconnected'].includes(status))
    return 'border-red-500/25 bg-red-500/10 text-red-700 dark:text-red-300';
  if (['running', 'active', 'connecting'].includes(status))
    return 'border-transparent bg-(--lb-selection) text-(--lb-link)';
  if (
    ['queued', 'pending', 'created', 'claimed', 'waiting', 'warning'].includes(
      status,
    )
  )
    return 'border-amber-500/25 bg-amber-500/10 text-amber-800 dark:text-amber-300';
  if (['mock', 'simulated', 'debug'].includes(status))
    return 'border-violet-500/25 bg-violet-500/10 text-violet-700 dark:text-violet-300';
  return 'border-border bg-muted text-muted-foreground';
}

export { Badge, badgeVariants };
