import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import {
  AtSign,
  BookOpen,
  Box,
  Globe,
  Info,
  LockKeyhole,
  MessageCircle,
  Puzzle,
  Settings2,
  ShieldAlert,
  Users,
  UserRound,
  type LucideIcon,
} from 'lucide-react';

import { extractI18nObject } from '@/i18n/I18nProvider';
import type {
  OnboardingScenario,
  OnboardingScenarioPreview,
} from '@/app/infra/entities/onboarding';
import { cn } from '@/lib/utils';

import { SCENARIO_TEXT, ScenarioArt } from './scenario-art';

const RUNNER = 'plugin:langbot-team/LocalAgent/default';

type ProfilePreview = Partial<
  Pick<
    OnboardingScenarioPreview,
    | 'summary'
    | 'warnings'
    | 'pipeline_config'
    | 'extensions_preferences'
    | 'message_policy'
  >
>;

/** What a preview means, in the three questions a user actually asks. */
export function readProfile(
  scenario: OnboardingScenario,
  preview: ProfilePreview,
  groups: string[],
  knowledgeCount: number,
) {
  const access = preview.message_policy?.trigger?.['access-control'];
  const respond = preview.message_policy?.trigger?.['group-respond-rules'];
  const ext = preview.extensions_preferences ?? {};
  const ops = ext.workspace_operations ?? [];
  const runner = (
    (preview.pipeline_config?.ai as Record<string, unknown> | undefined)
      ?.runner_config as Record<string, Record<string, unknown>> | undefined
  )?.[RUNNER];
  const onboarding = preview.pipeline_config?.onboarding as
    { knowledge_only?: boolean } | undefined;
  const dangerous = preview.summary?.find((item) => item.kind === 'dangerous');
  const who = scenario.requires.owner_binding
    ? ('owner' as const)
    : groups.length > 0 ||
        (access?.mode === 'whitelist' && (access.whitelist?.length ?? 0) > 0)
      ? ('groups' as const)
      : ('everyone' as const);
  return {
    who,
    groupCount: groups.length || access?.whitelist?.length || 0,
    // A group allowlist admits those groups only, so private chats go quiet.
    person: scenario.chat_types.includes('person') && who !== 'groups',
    group: scenario.chat_types.includes('group'),
    prefix: respond?.prefix?.filter(Boolean) ?? [],
    knowledge: knowledgeCount > 0,
    knowledgeOnly: onboarding?.knowledge_only === true,
    tools: ext.enable_all_plugins === true,
    config: ops.length > 0,
    sandbox: runner?.['box-enabled'] === true,
    web: ops.includes('web.search'),
    dangerous: dangerous ? extractI18nObject(dangerous.detail) : null,
  };
}

function Row({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="space-y-2">
      <p className="text-xs font-medium tracking-wide text-muted-foreground uppercase">
        {title}
      </p>
      {children}
    </div>
  );
}

function Tile({
  icon: Icon,
  label,
  note,
  on,
  tone,
}: {
  icon: LucideIcon;
  label: string;
  note?: string;
  on: boolean;
  tone?: 'danger';
}) {
  return (
    <div
      data-state={on ? 'on' : 'off'}
      className={cn(
        'flex min-w-0 items-center gap-2 rounded-md border px-2.5 py-2',
        on
          ? tone === 'danger'
            ? 'border-amber-200 bg-amber-50 text-amber-900 dark:border-amber-800 dark:bg-amber-950/30 dark:text-amber-100'
            : 'bg-background'
          : 'border-transparent bg-muted/50 text-muted-foreground line-through',
      )}
    >
      <Icon
        className={cn(
          'size-4 shrink-0',
          on
            ? tone === 'danger'
              ? 'text-amber-600'
              : 'text-[#2288ee]'
            : 'text-muted-foreground/50',
        )}
      />
      <span className="min-w-0">
        <span className="block text-xs [overflow-wrap:anywhere]">{label}</span>
        {note && (
          <span className="mt-0.5 block text-xs [overflow-wrap:anywhere]">
            {note}
          </span>
        )}
      </span>
    </div>
  );
}

/** The profile card's outline, shown until there is a preview to fill it. */
export function ProfileCardPlaceholder({
  scenarioId,
  pulse,
  artClassName = 'h-20',
}: {
  scenarioId: string;
  pulse?: boolean;
  artClassName?: string;
}) {
  const bar = cn('rounded bg-muted', pulse && 'animate-pulse');
  const tile = cn(
    'h-9 rounded-md border border-dashed',
    pulse && 'animate-pulse bg-muted/40',
  );
  return (
    <div
      data-testid="wizard-bot-profile-placeholder"
      aria-busy={pulse}
      className="overflow-hidden rounded-xl border bg-card"
    >
      <ScenarioArt
        id={scenarioId}
        className={cn(artClassName, 'opacity-50 grayscale')}
      />
      <div className="space-y-4 p-4">
        <div className={cn(bar, 'h-5 w-1/3')} />
        {[1, 2, 5].map((tiles) => (
          <div key={tiles} className="space-y-2">
            <div className={cn(bar, 'h-3 w-20')} />
            <div className="grid grid-cols-2 gap-2">
              {Array.from({ length: tiles }, (_, i) => (
                <div
                  key={i}
                  className={cn(
                    tile,
                    tiles % 2 === 1 && i === 0 && 'col-span-2',
                  )}
                />
              ))}
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}

/**
 * The bot at a glance: who can reach it, where it answers and what it can
 * do. Built from the same preview Core applies, so it never claims more.
 */
export function BotProfileCard({
  scenario,
  preview,
  groups,
  knowledgeCount,
  botName,
  artClassName = 'h-20',
  className,
}: {
  scenario: OnboardingScenario;
  preview: ProfilePreview;
  groups: string[];
  knowledgeCount: number;
  botName?: string;
  artClassName?: string;
  className?: string;
}) {
  const { t } = useTranslation();
  const p = readProfile(scenario, preview, groups, knowledgeCount);
  const label = extractI18nObject(scenario.label);
  const k = (key: string) => t(`wizard.scenario.profile.${key}`);

  return (
    <div
      data-testid="wizard-bot-profile"
      className={cn('overflow-hidden rounded-xl border bg-card', className)}
    >
      <ScenarioArt id={scenario.id} className={artClassName} />
      <div className="space-y-4 p-4">
        <div>
          {botName && (
            <p
              className={cn('text-xs font-medium', SCENARIO_TEXT[scenario.id])}
            >
              {label}
            </p>
          )}
          <p className="truncate text-base font-semibold">{botName || label}</p>
        </div>

        <Row title={k('who')}>
          <div className="flex items-center gap-3">
            <span className="flex -space-x-2">
              {(p.who === 'owner' ? [0] : [0, 1, 2]).map((i) => (
                <span
                  key={i}
                  className="grid size-8 place-items-center rounded-full border-2 border-card bg-muted"
                >
                  <UserRound className="size-4 text-muted-foreground" />
                </span>
              ))}
            </span>
            <span className="flex items-center gap-1.5 text-sm">
              {p.who !== 'everyone' && (
                <LockKeyhole className="size-3.5 text-[#2288ee]" />
              )}
              {p.who === 'owner'
                ? k('onlyYou')
                : p.who === 'groups'
                  ? t('wizard.scenario.profile.groupsOnly', {
                      count: p.groupCount,
                    })
                  : k('everyone')}
            </span>
          </div>
        </Row>

        <Row title={k('where')}>
          <div className="grid grid-cols-2 gap-2">
            <Tile icon={MessageCircle} label={k('private')} on={p.person} />
            <Tile
              icon={p.group ? AtSign : Users}
              label={k('group')}
              note={
                p.group
                  ? p.prefix.length
                    ? t('wizard.scenario.profile.atOrPrefix', {
                        prefix: p.prefix[0],
                      })
                    : k('atOnly')
                  : undefined
              }
              on={p.group}
            />
          </div>
        </Row>

        <Row title={k('abilities')}>
          <div className="grid grid-cols-2 gap-2">
            <div className="col-span-2">
              <Tile
                icon={p.dangerous ? ShieldAlert : Settings2}
                label={k('config')}
                note={p.dangerous ?? undefined}
                on={p.config}
                tone={p.dangerous ? 'danger' : undefined}
              />
            </div>
            <Tile
              icon={BookOpen}
              label={k('knowledge')}
              note={p.knowledgeOnly ? k('knowledgeOnly') : undefined}
              on={p.knowledge}
            />
            <Tile icon={Puzzle} label={k('tools')} on={p.tools} />
            <Tile icon={Box} label={k('sandbox')} on={p.sandbox} />
            <Tile icon={Globe} label={k('web')} on={p.web} />
          </div>
        </Row>

        {(preview.warnings?.length ?? 0) > 0 && (
          <ul className="space-y-1">
            {preview.warnings!.map((warning, index) => (
              <li
                key={index}
                className="flex items-start gap-1.5 text-xs text-muted-foreground"
              >
                <Info className="mt-px size-3 shrink-0" />
                {extractI18nObject(warning)}
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}
