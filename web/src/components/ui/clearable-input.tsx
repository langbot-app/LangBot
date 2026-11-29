import * as React from 'react';
import { X } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Textarea } from '@/components/ui/textarea';
import { cn } from '@/lib/utils';

/** Empty the field as if the user had, so `onChange` runs as usual. */
function clear(field: HTMLInputElement | HTMLTextAreaElement | null) {
  if (!field) return;
  const prototype = Object.getPrototypeOf(field);
  Object.getOwnPropertyDescriptor(prototype, 'value')?.set?.call(field, '');
  field.dispatchEvent(new Event('input', { bubbles: true }));
  field.focus();
}

export function ClearButton({
  className,
  ...props
}: React.ComponentProps<typeof Button>) {
  const { t } = useTranslation();
  return (
    <Button
      type="button"
      variant="ghost"
      size="icon"
      className={cn(
        'size-6 text-muted-foreground/70 hover:text-foreground pointer-coarse:size-8',
        className,
      )}
      aria-label={t('common.clear')}
      title={t('common.clear')}
      // Keep the focus, and the keyboard on phones, in the field.
      onMouseDown={(event) => event.preventDefault()}
      {...props}
    >
      <X className="size-3.5" />
    </Button>
  );
}

const canClear = (props: {
  value?: unknown;
  disabled?: boolean;
  readOnly?: boolean;
}) =>
  props.value !== undefined &&
  props.value !== '' &&
  !props.disabled &&
  !props.readOnly;

/** `Input` with a button that empties it. `className` sizes the whole field. */
export function ClearableInput({
  className,
  inputClassName,
  ...props
}: React.ComponentProps<typeof Input> & { inputClassName?: string }) {
  const ref = React.useRef<HTMLInputElement>(null);
  const shown = canClear(props);
  return (
    <div className={cn('relative w-full min-w-0', className)}>
      <Input
        ref={ref}
        {...props}
        className={cn(
          '[font-family:inherit]',
          shown && 'pr-8 pointer-coarse:pr-10',
          inputClassName,
        )}
      />
      {shown && (
        <ClearButton
          className="absolute top-1/2 right-1 -translate-y-1/2"
          onClick={() => clear(ref.current)}
        />
      )}
    </div>
  );
}

/** `Textarea` with a button that empties it. */
export function ClearableTextarea({
  className,
  ...props
}: React.ComponentProps<typeof Textarea>) {
  const ref = React.useRef<HTMLTextAreaElement>(null);
  const shown = canClear(props);
  return (
    <div className="relative">
      <Textarea
        ref={ref}
        {...props}
        className={cn(className, shown && 'pr-9 pointer-coarse:pr-11')}
      />
      {shown && (
        <ClearButton
          className="absolute top-1 right-1.5"
          onClick={() => clear(ref.current)}
        />
      )}
    </div>
  );
}
