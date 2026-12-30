import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useFormContext } from 'react-hook-form';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import { ArrowRight, ChevronDown, ChevronRight, Search } from 'lucide-react';
import { CreateFlow } from '@/app/home/components/create-flow';
import { WorkspaceQuotaTooltip } from '@/app/home/components/workspace-quota/WorkspaceQuotaTooltip';
import type { WorkspaceQuotaItem } from '@/app/home/components/workspace-quota/useWorkspaceQuotaStatus';
import {
  groupByCategory,
  getCategoryLabel,
} from '@/app/infra/entities/adapter-categories';
import { canStartWizard } from '@/app/wizard/access';
import { systemInfo, useCurrentWorkspace } from '@/app/infra/http';
import {
  FormControl,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from '@/components/ui/form';
import { Input } from '@/components/ui/input';
import { Button } from '@/components/ui/button';
import type { IChooseAdapterEntity } from './ChooseEntity';
import type { BotFormValues } from './BotForm';
import { BotSetupHelp } from './BotSetupHelp';
import PlatformChoice from './PlatformChoice';
import AdapterIcon from './AdapterIcon';
import LegacyAdapterHelp from './LegacyAdapterHelp';

export default function ManualBotFlow({
  adapters,
  adapterDescriptionList,
  onSelect,
  review,
  docs,
  quota,
}: {
  adapters: IChooseAdapterEntity[];
  adapterDescriptionList: Record<string, string>;
  onSelect: (value: string) => void;
  review: boolean;
  docs?: string | null;
  quota: WorkspaceQuotaItem;
}) {
  const { t } = useTranslation();
  const form = useFormContext<BotFormValues>();
  const navigate = useNavigate();
  const location = useLocation();
  const workspace = useCurrentWorkspace();
  const currentAdapter = form.watch('adapter');
  const adapterLabel =
    adapters.find(({ value }) => value === currentAdapter)?.label ?? '';
  const [adapterSearch, setAdapterSearch] = useState('');
  const [showLegacyAdapters, setShowLegacyAdapters] = useState<boolean>();
  const adapterQuery = adapterSearch.trim().toLocaleLowerCase();
  const matchesAdapterSearch = (adapter: IChooseAdapterEntity) =>
    `${adapter.label} ${adapter.value} ${adapterDescriptionList[adapter.value] ?? ''}`
      .toLocaleLowerCase()
      .includes(adapterQuery);
  const galleryGroups = groupByCategory(
    adapters.filter((item) => !item.legacy && matchesAdapterSearch(item)),
  );
  const galleryLegacyAdapters = adapters.filter(
    (item) => item.legacy && matchesAdapterSearch(item),
  );

  const expanded = showLegacyAdapters ?? !!adapterQuery;
  const canUseWizard =
    canStartWizard(workspace) &&
    (!quota.disabled || !!systemInfo.wizard_progress?.created_bot_uuid);
  function choosePlatform(name: string) {
    onSelect(name);
    // Keep the current choice and edited fields in the form. Only the step
    // goes into history so browser Back and Forward also work without a save.
    navigate({ search: location.search }, { state: { manualReview: true } });
  }

  return (
    <CreateFlow
      steps={[t('wizard.step.platform'), t('botUx.identity')]}
      step={review ? 1 : 0}
      title={t(review ? 'botUx.review' : 'botUx.platform')}
      description={review ? t('botUx.draft') : undefined}
      className={review ? 'max-w-2xl' : 'max-w-5xl'}
      onBack={review ? () => navigate(-1) : undefined}
      onCancel={() => navigate('/home/bots')}
      aside={
        review ? <BotSetupHelp platform={adapterLabel} docs={docs} /> : null
      }
      actions={
        review ? (
          <WorkspaceQuotaTooltip quota={quota} resource={t('bots.title')}>
            <Button
              type="submit"
              disabled={quota.disabled}
              data-guide="bot-submit"
            >
              {t('botUx.createDraft')} <ArrowRight aria-hidden />
            </Button>
          </WorkspaceQuotaTooltip>
        ) : null
      }
    >
      {review ? (
        <div className="min-w-0 space-y-5" data-guide="bot-basic">
          <div className="flex items-center gap-3">
            <AdapterIcon
              name={currentAdapter}
              className="size-9 shrink-0 rounded-lg object-contain"
            />
            <span className="min-w-0 text-base font-medium wrap-anywhere">
              {adapterLabel}
            </span>
          </div>
          <FormField
            control={form.control}
            name="name"
            render={({ field }) => (
              <FormItem>
                <FormLabel>
                  {t('bots.botName')}
                  <span className="text-destructive">*</span>
                </FormLabel>
                <FormControl>
                  <Input {...field} />
                </FormControl>
                <FormMessage />
              </FormItem>
            )}
          />
          <FormField
            control={form.control}
            name="description"
            render={({ field }) => (
              <FormItem>
                <FormLabel>
                  {t('bots.botDescription')}{' '}
                  <span className="font-normal text-muted-foreground">
                    ({t('common.optional')})
                  </span>
                </FormLabel>
                <FormControl>
                  <Input {...field} />
                </FormControl>
                <FormMessage />
              </FormItem>
            )}
          />
        </div>
      ) : (
        <section
          data-guide="bot-adapter"
          data-testid="adapter-gallery"
          className="min-w-0 space-y-6"
        >
          <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
            <div className="relative w-full sm:w-72">
              <Search
                className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-muted-foreground"
                aria-hidden
              />
              <Input
                type="search"
                value={adapterSearch}
                onChange={(event) => {
                  setAdapterSearch(event.target.value);
                  setShowLegacyAdapters(undefined);
                }}
                onKeyDown={(event) => {
                  if (event.key === 'Enter') event.preventDefault();
                }}
                placeholder={t('botUx.search')}
                aria-label={t('botUx.search')}
                className="pl-9"
              />
            </div>
            {canUseWizard && (
              <Link
                to="/home/bots?id=new"
                className="inline-flex min-h-9 items-center gap-1.5 text-sm font-medium text-(--lb-link) hover:underline"
              >
                {t('botUx.scenario')}{' '}
                <ArrowRight className="size-4" aria-hidden />
              </Link>
            )}
          </div>
          <div className="space-y-6">
            {galleryGroups.length === 0 &&
              galleryLegacyAdapters.length === 0 && (
                <p
                  className="py-8 text-center text-sm text-muted-foreground"
                  role="status"
                >
                  {t('bots.noMatchingAdapters')}
                </p>
              )}
            {galleryGroups.map((group) => (
              <section
                key={group.categoryId ?? 'uncategorized'}
                data-adapter-category={group.categoryId ?? 'uncategorized'}
                className="space-y-3"
              >
                <div className="flex items-center gap-3">
                  <h3 className="text-sm font-semibold">
                    {group.categoryId
                      ? getCategoryLabel(t, group.categoryId)
                      : t('bots.selectAdapter')}
                  </h3>
                </div>
                <div className="grid grid-cols-[repeat(auto-fill,minmax(min(100%,10rem),1fr))] gap-2">
                  {group.items.map((item) => (
                    <PlatformChoice
                      key={item.value}
                      adapter={item}
                      description={adapterDescriptionList[item.value]}
                      onSelect={choosePlatform}
                      selected={currentAdapter === item.value}
                    />
                  ))}
                </div>
              </section>
            ))}

            {galleryLegacyAdapters.length > 0 && (
              <section className="border-t pt-5" data-adapter-category="legacy">
                <div className="flex items-center gap-1">
                  <button
                    type="button"
                    onClick={() => setShowLegacyAdapters(!expanded)}
                    className="flex items-center gap-2 py-2 text-left text-sm font-medium text-muted-foreground hover:text-foreground"
                    aria-expanded={expanded}
                  >
                    {expanded ? (
                      <ChevronDown className="size-4" />
                    ) : (
                      <ChevronRight className="size-4" />
                    )}
                    {t('bots.legacyAdapters')}
                    <span className="rounded bg-muted px-1.5 py-0.5 text-[10px]">
                      {galleryLegacyAdapters.length}
                    </span>
                  </button>
                  <LegacyAdapterHelp />
                </div>
                {expanded && (
                  <div className="mt-3 grid grid-cols-[repeat(auto-fill,minmax(min(100%,10rem),1fr))] gap-2">
                    {galleryLegacyAdapters.map((item) => (
                      <PlatformChoice
                        key={item.value}
                        adapter={item}
                        description={adapterDescriptionList[item.value]}
                        onSelect={choosePlatform}
                        selected={currentAdapter === item.value}
                      />
                    ))}
                  </div>
                )}
              </section>
            )}
          </div>
        </section>
      )}
    </CreateFlow>
  );
}
