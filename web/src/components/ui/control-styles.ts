// Keep keyboard focus visible independently of hover and selection.
export const controlFocus =
  'outline-hidden focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background aria-invalid:border-destructive aria-invalid:ring-destructive';

export const fieldStyles =
  'min-w-0 rounded-(--lb-radius-button) border border-input bg-(--lb-field) px-3 font-normal outline-hidden transition-[background-color,border-color,box-shadow] focus-visible:border-ring focus-visible:ring-[3px] focus-visible:ring-ring/20 aria-invalid:border-destructive aria-invalid:ring-destructive/25 disabled:cursor-not-allowed disabled:opacity-50';

export const popupStyles =
  'rounded-(--lb-radius-card) border border-(--lb-popup-border) bg-popover text-popover-foreground shadow-(--lb-shadow-popup)';

export const menuItemStyles =
  'relative flex min-h-9 cursor-pointer select-none items-center gap-2 rounded-lg py-1.5 text-sm outline-hidden focus:bg-accent focus:text-accent-foreground data-[disabled]:pointer-events-none data-[disabled]:opacity-50 pointer-coarse:min-h-10';

export const checkedItemStyles =
  'data-[state=checked]:bg-(--lb-selection) data-[state=checked]:text-(--lb-link) data-[state=checked]:font-medium data-[state=checked]:focus-visible:outline-2 data-[state=checked]:focus-visible:-outline-offset-2 data-[state=checked]:focus-visible:outline-ring';
