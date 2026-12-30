import * as React from 'react';

import { cn } from '@/lib/utils';
import { fieldStyles } from './control-styles';

function Textarea({ className, ...props }: React.ComponentProps<'textarea'>) {
  return (
    <textarea
      data-slot="textarea"
      className={cn(
        fieldStyles,
        'placeholder:text-muted-foreground selection:bg-primary selection:text-primary-foreground flex min-h-16 w-full max-w-full resize-y overflow-x-hidden py-2 text-base break-words md:text-sm',
        className,
      )}
      {...props}
    />
  );
}

export { Textarea };
