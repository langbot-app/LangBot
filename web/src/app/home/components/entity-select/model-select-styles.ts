// Radix renders the selected option inside the trigger too. Name the trigger
// container so a narrow field can omit details that stay visible in its menu.
export const MODEL_SELECT_TRIGGER_CLASS =
  '@container/model h-auto min-h-10 w-full min-w-0 text-left *:data-[slot=select-value]:flex-1 *:data-[slot=select-value]:line-clamp-none *:data-[slot=select-value]:whitespace-normal *:data-[slot=select-value]:wrap-anywhere';
export const MODEL_SELECT_ITEM_CLASS =
  '*:[span]:last:min-w-0 *:[span]:last:flex-1';
export const MODEL_SELECT_MENU_CLASS =
  'w-[max(var(--radix-select-trigger-width),22rem)] max-w-[calc(100vw-1rem)] [&_[data-slot=select-label]]:wrap-anywhere';
