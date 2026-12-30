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
  type LucideIcon,
} from 'lucide-react';

import { extractI18nObject } from '@/i18n/I18nProvider';
import type {
  OnboardingScenario,
  OnboardingScenarioPreview,
} from '@/app/infra/entities/onboarding';
import { cn } from '@/lib/utils';

import { ScenarioArt } from './scenario-art';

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
      <dt className="text-xs font-medium text-muted-foreground">{title}</dt>
      <dd className="flex flex-wrap gap-x-5 gap-y-2">{children}</dd>
    </div>
  );
}

function Fact({
  icon: Icon,
  label,
  note,
  danger,
}: {
  icon: LucideIcon;
  label: string;
  note?: string;
  danger?: boolean;
}) {
  return (
    <div
      className={cn(
        'flex min-w-0 items-start gap-2 text-sm',
        danger &&
          'w-full rounded-xl bg-amber-500/10 p-3 text-amber-900 dark:text-amber-100',
      )}
    >
      <Icon
        className={cn(
          'mt-0.5 size-4 shrink-0',
          danger ? 'text-amber-600' : 'text-(--lb-link)',
        )}
      />
      <span className="min-w-0 [overflow-wrap:anywhere]">
        {label}
        {note && <span className="block text-xs leading-5">{note}</span>}
      </span>
    </div>
  );
}

/** Explain the selected preset while Core waits for required answers. */
export function ProfileCardPlaceholder({
  scenario,
  pulse,
}: {
  scenario: OnboardingScenario;
  pulse?: boolean;
}) {
  return (
    <div
      data-testid="wizard-bot-profile-placeholder"
      aria-busy={pulse}
      className="space-y-4 rounded-2xl border bg-card p-5 text-sm"
    >
      <ScenarioArt id={scenario.id} className="h-20" />
      <p className="text-pretty">{extractI18nObject(scenario.description)}</p>
      <ul className="space-y-2 text-muted-foreground">
        {scenario.highlights.map((highlight, index) => (
          <li className="flex items-start gap-2" key={index}>
            <Info className="mt-0.5 size-4 shrink-0 text-(--lb-link)" />
            {extractI18nObject(highlight)}
          </li>
        ))}
      </ul>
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
      className={cn(
        'overflow-hidden rounded-2xl border bg-card pt-4',
        className,
      )}
    >
      <div className="space-y-5 px-5 pb-5">
        <div className="text-center">
          <ScenarioArt id={scenario.id} className={artClassName} />
          {botName && (
            <p className="mt-2 text-xs font-medium text-(--lb-link)">{label}</p>
          )}
          <p className="mt-1 truncate text-base font-semibold">
            {botName || label}
          </p>
        </div>

        <dl className="space-y-5">
          <Row title={k('who')}>
            <Fact
              icon={p.who === 'everyone' ? Users : LockKeyhole}
              label={
                p.who === 'owner'
                  ? k('onlyYou')
                  : p.who === 'groups'
                    ? t('wizard.scenario.profile.groupsOnly', {
                        count: p.groupCount,
                      })
                    : k('everyone')
              }
            />
          </Row>
          <Row title={k('where')}>
            {p.person && <Fact icon={MessageCircle} label={k('private')} />}
            {p.group && (
              <Fact
                icon={AtSign}
                label={k('group')}
                note={
                  p.prefix.length
                    ? t('wizard.scenario.profile.atOrPrefix', {
                        prefix: p.prefix[0],
                      })
                    : k('atOnly')
                }
              />
            )}
          </Row>
          <Row title={k('abilities')}>
            {!p.config && !p.knowledge && !p.tools && !p.sandbox && (
              <Fact icon={MessageCircle} label={t('wizardUx.canAnswer')} />
            )}
            <Fact
              icon={
                p.dangerous ? ShieldAlert : p.config ? Settings2 : LockKeyhole
              }
              label={
                p.config ? k('config') : t('wizard.scenario.factNoOperations')
              }
              note={p.dangerous ?? undefined}
              danger={!!p.dangerous}
            />
            {p.knowledge && (
              <Fact
                icon={BookOpen}
                label={k('knowledge')}
                note={p.knowledgeOnly ? k('knowledgeOnly') : undefined}
              />
            )}
            {p.tools && <Fact icon={Puzzle} label={k('tools')} />}
            {p.sandbox && <Fact icon={Box} label={k('sandbox')} />}
            {p.web && <Fact icon={Globe} label={k('web')} />}
          </Row>
        </dl>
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
