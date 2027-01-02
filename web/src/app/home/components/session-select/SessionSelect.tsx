import { useMemo, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Asterisk,
  Check,
  ChevronsUpDown,
  CornerDownLeft,
  Loader2,
  Plus,
  User,
  Users,
  X,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  Command,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
  CommandSeparator,
} from '@/components/ui/command';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';
import { cn } from '@/lib/utils';
import {
  allowedTypes,
  groupCandidatesByBot,
  isWildcardSession,
  splitSession,
  validateSession,
  type SessionCandidate,
  type SessionType,
} from './session-value';
import { useSessionCandidates } from './useSessionCandidates';

export interface SessionSelectRules {
  /** Only list chats of these bots; empty lists every bot, grouped. */
  botUuids?: readonly string[];
  /** Allowed chat types; defaults to both. */
  types?: readonly string[];
  /** Accept wildcard entries (``group_*``, ``person_*``, ``*_<id>``). */
  allowWildcard?: boolean;
  /** When supplied, allow only returned candidates accepted by this predicate. */
  candidateFilter?: (item: SessionCandidate) => boolean;
  /** Optional next step when no candidates are available. */
  emptyHint?: string;
}

function useRelativeTime() {
  const { i18n } = useTranslation();
  return useMemo(() => {
    let format: Intl.RelativeTimeFormat;
    try {
      format = new Intl.RelativeTimeFormat(i18n.language, { numeric: 'auto' });
    } catch {
      format = new Intl.RelativeTimeFormat('en', { numeric: 'auto' });
    }
    return (value: string | null) => {
      if (!value) return '';
      const zoned = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(value)
        ? value
        : `${value}Z`;
      const time = new Date(zoned).valueOf();
      if (Number.isNaN(time)) return '';
      const seconds = Math.round((time - Date.now()) / 1000);
      const steps: [Intl.RelativeTimeFormatUnit, number][] = [
        ['second', 60],
        ['minute', 60],
        ['hour', 24],
        ['day', 30],
        ['month', 12],
        ['year', Infinity],
      ];
      let amount = seconds;
      for (const [unit, size] of steps) {
        if (Math.abs(amount) < size) return format.format(amount, unit);
        amount = Math.round(amount / size);
      }
      return '';
    };
  }, [i18n.language]);
}

function TypeIcon({ value, className }: { value: string; className?: string }) {
  const type = splitSession(value)?.type;
  const Icon = isWildcardSession(value)
    ? Asterisk
    : type === 'group'
      ? Users
      : User;
  return (
    <Icon
      className={cn('size-4 shrink-0 text-muted-foreground', className)}
      aria-hidden
    />
  );
}

/** Human name for wildcard entries; null for plain sessions. */
function useWildcardTitle() {
  const { t } = useTranslation();
  return (value: string) => {
    if (value === 'person_*') return t('sessionSelector.allPersons');
    if (value === 'group_*') return t('sessionSelector.allGroups');
    const parts = splitSession(value);
    if (parts?.type === '*')
      return t('sessionSelector.userEverywhere', { id: parts.id });
    return isWildcardSession(value) ? value : null;
  };
}

/**
 * One selected chat: type icon, name, ID and the bot it belongs to. Values
 * without a matching recent chat (typed by hand, or older than the loaded
 * page) show their ID only.
 */
export function SessionLabel({
  value,
  candidate,
  showBot = true,
  className,
}: {
  value: string;
  candidate?: SessionCandidate;
  showBot?: boolean;
  className?: string;
}) {
  const { t } = useTranslation();
  const wildcardTitle = useWildcardTitle()(value);
  const parts = splitSession(value);
  const name =
    wildcardTitle ??
    candidate?.display_name ??
    (parts?.type === 'group'
      ? t('sessionSelector.groupTitle', { id: parts.id })
      : parts?.type === 'person'
        ? t('sessionSelector.personTitle', { id: parts.id })
        : value);
  const detail =
    candidate?.type === 'group' && candidate.last_sender_name
      ? t('sessionSelector.lastSender', { name: candidate.last_sender_name })
      : null;
  return (
    <span className={cn('flex min-w-0 items-center gap-2', className)}>
      <TypeIcon value={value} />
      <span className="truncate text-sm">{name}</span>
      <span className="truncate font-mono text-xs text-muted-foreground">
        {value}
      </span>
      {detail && (
        <span className="hidden truncate text-xs text-muted-foreground sm:inline">
          · {detail}
        </span>
      )}
      {showBot && candidate?.bot_name && (
        <span className="ml-auto max-w-32 shrink-0 truncate rounded bg-muted px-1.5 py-0.5 text-[11px] text-muted-foreground">
          {candidate.bot_name}
        </span>
      )}
    </span>
  );
}

/**
 * Searchable list of recent chats, grouped by bot. Typing a value that
 * matches nothing and pressing Enter adds it by hand after a format check.
 */
export function SessionPicker({
  botUuids = [],
  types,
  allowWildcard,
  candidateFilter,
  emptyHint,
  selected = [],
  onPick,
  children,
  disabled,
  align = 'start',
  closeOnPick = true,
}: SessionSelectRules & {
  /** Values already chosen; shown with a check mark. */
  selected?: readonly string[];
  onPick: (value: string, candidate?: SessionCandidate) => void;
  /** The trigger element. */
  children: ReactNode;
  disabled?: boolean;
  align?: 'start' | 'center' | 'end';
  closeOnPick?: boolean;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const kinds = allowedTypes(types) as SessionType[];
  const { candidates, known, loading, error } = useSessionCandidates({
    botUuids,
    types: kinds,
    query,
    enabled: open,
  });
  const relative = useRelativeTime();
  const groups = groupCandidatesByBot(
    candidateFilter ? candidates.filter(candidateFilter) : candidates,
  );
  const singleBot = botUuids.length === 1;
  const manual = validateSession(query, { types: kinds, allowWildcard });
  const exact =
    manual.ok && candidates.some((item) => item.session === manual.value);
  const wildcards =
    allowWildcard && !candidateFilter
      ? kinds
          .map((kind) => ({
            value: `${kind}_*`,
            label:
              kind === 'person'
                ? t('sessionSelector.allPersons')
                : t('sessionSelector.allGroups'),
          }))
          .filter(
            (item) =>
              !query.trim() ||
              `${item.value} ${item.label}`
                .toLowerCase()
                .includes(query.trim().toLowerCase()),
          )
      : [];
  const typeOnly = kinds.length === 1 ? kinds[0] : null;
  const errorText =
    !manual.ok && manual.reason !== 'empty'
      ? manual.reason === 'wildcard'
        ? t('sessionSelector.errors.wildcard')
        : manual.reason === 'type'
          ? t(
              typeOnly === 'person'
                ? 'sessionSelector.errors.personOnly'
                : 'sessionSelector.errors.groupOnly',
            )
          : t(
              typeOnly
                ? 'sessionSelector.errors.bareId'
                : 'sessionSelector.errors.format',
            )
      : null;

  function pick(value: string, candidate?: SessionCandidate) {
    onPick(value, candidate);
    setQuery('');
    if (closeOnPick) setOpen(false);
  }

  const nothing = !loading && !groups.length && !wildcards.length;

  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (!next) setQuery('');
      }}
    >
      <PopoverTrigger asChild disabled={disabled}>
        {children}
      </PopoverTrigger>
      <PopoverContent
        className="w-[min(26rem,calc(100vw-2rem))] p-0"
        align={align}
        data-testid="session-picker"
        onCloseAutoFocus={(event) => {
          // A second picker can take focus during this one's exit animation.
          const content = event.target as HTMLElement;
          const { activeElement, body } = content.ownerDocument;
          if (
            activeElement &&
            activeElement !== body &&
            !content.contains(activeElement)
          )
            event.preventDefault();
        }}
      >
        <Command shouldFilter={false} loop>
          <CommandInput
            value={query}
            onValueChange={setQuery}
            placeholder={t(
              typeOnly === 'person'
                ? 'sessionSelector.searchPerson'
                : 'sessionSelector.search',
            )}
          />
          <CommandList className="max-h-80">
            {loading && !candidates.length && (
              <div className="flex justify-center p-4">
                <Loader2 className="size-4 animate-spin text-muted-foreground" />
              </div>
            )}
            {wildcards.length > 0 && (
              <CommandGroup heading={t('sessionSelector.wildcards')}>
                {wildcards.map((item) => (
                  <CommandItem
                    key={item.value}
                    value={item.value}
                    onSelect={() => pick(item.value)}
                    className="items-start gap-2"
                  >
                    <Asterisk className="mt-0.5 size-4 shrink-0 text-muted-foreground" />
                    <span className="flex min-w-0 flex-1 flex-col">
                      <span className="truncate">{item.label}</span>
                      <span className="truncate font-mono text-xs text-muted-foreground">
                        {item.value}
                      </span>
                    </span>
                    {selected.includes(item.value) && (
                      <Check className="mt-0.5 size-4 shrink-0" />
                    )}
                  </CommandItem>
                ))}
              </CommandGroup>
            )}
            {wildcards.length > 0 && groups.length > 0 && <CommandSeparator />}
            {groups.map((group) => (
              <CommandGroup
                key={group.botUuid}
                heading={singleBot ? undefined : group.botName}
              >
                {group.items.map((item) => (
                  <CommandItem
                    key={`${item.bot_uuid}:${item.session}`}
                    value={`${item.bot_uuid}:${item.session}`}
                    onSelect={() => pick(item.session, item)}
                    className="items-start gap-2"
                  >
                    <TypeIcon value={item.session} className="mt-0.5" />
                    <span className="flex min-w-0 flex-1 flex-col">
                      <span className="truncate">
                        {item.type === 'person'
                          ? item.display_name || item.id
                          : (candidateFilter && item.display_name) ||
                            t('sessionSelector.groupTitle', { id: item.id })}
                      </span>
                      <span className="truncate text-xs text-muted-foreground">
                        <span className="font-mono">{item.session}</span>
                        {item.type === 'group' && item.last_sender_name && (
                          <>
                            {' · '}
                            {t('sessionSelector.lastSender', {
                              name: item.last_sender_name,
                            })}
                          </>
                        )}
                        {item.last_active && ` · ${relative(item.last_active)}`}
                      </span>
                    </span>
                    {selected.includes(item.session) && (
                      <Check className="mt-0.5 size-4 shrink-0" />
                    )}
                  </CommandItem>
                ))}
              </CommandGroup>
            ))}
            {!candidateFilter && manual.ok && !exact && (
              <CommandGroup heading={t('sessionSelector.manual')}>
                <CommandItem
                  value={`manual:${manual.value}`}
                  onSelect={() => pick(manual.value)}
                  className="gap-2"
                >
                  <CornerDownLeft className="size-4 text-muted-foreground" />
                  <span className="truncate">
                    {t('sessionSelector.useManual', { value: manual.value })}
                  </span>
                </CommandItem>
              </CommandGroup>
            )}
            {nothing && (candidateFilter || !manual.ok) && (
              <div className="space-y-1 px-3 py-4 text-center text-sm">
                <p className="text-muted-foreground">
                  {error
                    ? t('sessionSelector.loadError')
                    : query.trim()
                      ? t('sessionSelector.noMatches')
                      : known.length
                        ? t('sessionSelector.noMatches')
                        : t('sessionSelector.noSessions')}
                </p>
                {candidateFilter ? (
                  emptyHint && (
                    <p className="text-xs text-muted-foreground">{emptyHint}</p>
                  )
                ) : errorText ? (
                  <p className="text-destructive" role="alert">
                    {errorText}
                  </p>
                ) : (
                  <p className="text-xs text-muted-foreground">
                    {t(
                      typeOnly
                        ? 'sessionSelector.manualHintBare'
                        : allowWildcard
                          ? 'sessionSelector.manualHintWildcard'
                          : 'sessionSelector.manualHint',
                    )}
                  </p>
                )}
              </div>
            )}
            {!candidateFilter && !nothing && errorText && !groups.length && (
              <p className="px-3 py-2 text-xs text-destructive" role="alert">
                {errorText}
              </p>
            )}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}

/** Labels for stored values, looked up in the bots' recent chats. */
export function useSessionLookup(
  botUuids: readonly string[],
  types?: readonly string[],
  enabled = true,
  candidateFilter?: (item: SessionCandidate) => boolean,
) {
  const { known } = useSessionCandidates({
    botUuids,
    types: allowedTypes(types),
    enabled,
  });
  return useMemo(() => {
    const map = new Map<string, SessionCandidate>();
    for (const item of known) {
      if ((!candidateFilter || candidateFilter(item)) && !map.has(item.session))
        map.set(item.session, item);
    }
    return map;
  }, [known, candidateFilter]);
}

/** Single chat: a select-like button that opens the picker. */
export function SessionSelector({
  value,
  onChange,
  placeholder,
  disabled,
  className,
  ariaLabel,
  ...rules
}: SessionSelectRules & {
  value: string;
  onChange: (value: string, candidate?: SessionCandidate) => void;
  placeholder?: string;
  disabled?: boolean;
  className?: string;
  ariaLabel?: string;
}) {
  const { t } = useTranslation();
  const lookup = useSessionLookup(
    rules.botUuids ?? [],
    rules.types,
    !!value,
    rules.candidateFilter,
  );
  return (
    <div className={cn('flex min-w-0 gap-1', className)}>
      <SessionPicker
        {...rules}
        selected={value ? [value] : []}
        onPick={onChange}
        disabled={disabled}
      >
        <Button
          type="button"
          variant="outline"
          role="combobox"
          aria-label={ariaLabel ?? t('sessionSelector.placeholder')}
          disabled={disabled}
          className="h-9 min-w-0 flex-1 justify-between bg-background px-3 font-normal"
        >
          {value ? (
            <SessionLabel
              value={value}
              candidate={lookup.get(value)}
              showBot={(rules.botUuids?.length ?? 0) !== 1}
            />
          ) : (
            <span className="truncate text-muted-foreground">
              {placeholder ?? t('sessionSelector.placeholder')}
            </span>
          )}
          <ChevronsUpDown className="ml-2 size-4 shrink-0 opacity-50" />
        </Button>
      </SessionPicker>
      {value && !disabled && (
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="size-9 shrink-0 text-muted-foreground"
          aria-label={t('sessionSelector.clear')}
          onClick={() => onChange('')}
        >
          <X className="size-4" />
        </Button>
      )}
    </div>
  );
}

/**
 * Several chats: a list of chosen chats, each removable, plus an add button.
 * ``renderExtra`` adds per-row controls (e.g. an access-list note).
 */
export function SessionMultiSelector({
  value,
  onChange,
  disabled,
  addLabel,
  addTestId,
  renderExtra,
  className,
  ...rules
}: SessionSelectRules & {
  value: readonly string[];
  onChange: (value: string[]) => void;
  disabled?: boolean;
  addLabel?: string;
  addTestId?: string;
  renderExtra?: (entry: string) => ReactNode;
  className?: string;
}) {
  const { t } = useTranslation();
  const lookup = useSessionLookup(
    rules.botUuids ?? [],
    rules.types,
    value.length > 0,
    rules.candidateFilter,
  );
  const showBot = (rules.botUuids?.length ?? 0) !== 1;
  return (
    <div className={cn('space-y-1.5', className)}>
      {value.length > 0 && (
        <div className="divide-y rounded-md border" data-testid="session-list">
          {value.map((entry) => (
            <div
              key={entry}
              className="flex min-w-0 items-center gap-2 py-1 pl-3 pr-1"
            >
              <SessionLabel
                value={entry}
                candidate={lookup.get(entry)}
                showBot={showBot}
                className={cn('min-w-0', renderExtra ? 'w-1/2' : 'flex-1')}
              />
              {renderExtra?.(entry)}
              <Button
                type="button"
                variant="ghost"
                size="icon"
                disabled={disabled}
                aria-label={t('sessionSelector.remove', { value: entry })}
                className="size-7 shrink-0"
                onClick={() => onChange(value.filter((item) => item !== entry))}
              >
                <X className="size-3.5" />
              </Button>
            </div>
          ))}
        </div>
      )}
      <SessionPicker
        {...rules}
        selected={value}
        disabled={disabled}
        onPick={(picked) =>
          onChange(
            value.includes(picked)
              ? value.filter((item) => item !== picked)
              : [...value, picked],
          )
        }
      >
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={disabled}
          className="h-8"
          data-testid={addTestId}
        >
          <Plus className="size-3.5" />
          {addLabel ?? t('sessionSelector.add')}
        </Button>
      </SessionPicker>
    </div>
  );
}
