import { useTranslation } from 'react-i18next';
import {
  ClearableInput,
  ClearableTextarea,
} from '@/components/ui/clearable-input';
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from '@/components/ui/sheet';
import { Switch } from '@/components/ui/switch';
import type {
  WorkflowSetting,
  WorkflowSettingType,
} from '@/app/infra/entities/api';
import { cleanName } from '../lib/template';
import { fieldOptions } from '../lib/types';
import { useEditor } from './EditorContext';
import { OptionSelect } from './fields';
import { ChoiceSelect, RowList } from './forms';

const TYPES: WorkflowSettingType[] = [
  'text',
  'number',
  'boolean',
  'choice',
  'list',
  'secret',
];
/** Stands for a stored secret; sending it back keeps what is stored. */
const MASK = '***';

function Value({
  setting,
  onChange,
}: {
  setting: WorkflowSetting;
  onChange: (value: string) => void;
}) {
  const { t } = useTranslation();
  const label = setting.label || setting.key;
  switch (setting.type) {
    case 'boolean':
      return (
        <Switch
          aria-label={label}
          checked={setting.value === 'true'}
          onCheckedChange={(checked) => onChange(String(checked))}
        />
      );
    case 'choice':
      return (
        <ChoiceSelect
          choices={fieldOptions(setting.options).map((value) => ({ value }))}
          value={setting.value}
          onChange={onChange}
        />
      );
    case 'number':
      return (
        <ClearableInput
          type="number"
          aria-label={label}
          value={setting.value}
          onChange={(event) => onChange(event.target.value)}
        />
      );
    case 'secret':
      return (
        <ClearableInput
          type="password"
          autoComplete="new-password"
          aria-label={label}
          value={setting.value}
          placeholder={t('workflows.settings.secretPlaceholder')}
          onFocus={(event) => setting.value === MASK && event.target.select()}
          onChange={(event) => onChange(event.target.value)}
        />
      );
    default:
      return (
        <ClearableTextarea
          rows={setting.type === 'list' ? 3 : 1}
          className="field-sizing-content min-h-9 resize-none py-1.5"
          aria-label={label}
          value={setting.value}
          placeholder={
            setting.type === 'list'
              ? t('workflows.settings.listPlaceholder')
              : t('workflows.settings.valuePlaceholder')
          }
          onChange={(event) => onChange(event.target.value)}
        />
      );
  }
}

/** Values of the whole workflow, changed in one place. */
export default function WorkflowSettings({
  open,
  onOpenChange,
  canRun,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  canRun: boolean;
}) {
  const { t } = useTranslation();
  const { graph, setGraph, readOnly } = useEditor();
  const settings = graph?.settings ?? [];
  const change = (next: WorkflowSetting[], typing?: string) =>
    setGraph((current) => ({ ...current, settings: next }), typing);
  const update = (index: number, patch: Partial<WorkflowSetting>) =>
    change(
      settings.map((item, i) => (i === index ? { ...item, ...patch } : item)),
      `settings:${index}:${Object.keys(patch).join()}`,
    );
  const fresh = (base: string) => {
    let key = base;
    for (let i = 2; settings.some((item) => item.key === key); i += 1)
      key = `${base}${i}`;
    return key;
  };
  return (
    <>
      <Sheet open={open} onOpenChange={onOpenChange}>
        <SheetContent className="w-full gap-1 overflow-hidden sm:max-w-lg">
          <SheetHeader>
            <SheetTitle>{t('workflows.settings.title')}</SheetTitle>
            <SheetDescription>
              {t('workflows.settings.description')}
            </SheetDescription>
          </SheetHeader>
          <fieldset
            disabled={readOnly}
            className="min-h-0 min-w-0 flex-1 overflow-y-auto overscroll-contain px-4 pb-6"
            data-testid="workflow-settings"
          >
            <label className="mb-5 flex items-start justify-between gap-4 rounded-(--lb-radius-button) bg-muted/70 p-3">
              <span className="grid gap-1">
                <span className="text-sm font-medium">
                  {t('workflows.settings.shareSandbox')}
                </span>
                <span className="text-xs text-muted-foreground">
                  {t('workflows.settings.shareSandboxHint')}
                </span>
              </span>
              <Switch
                aria-label={t('workflows.settings.shareSandbox')}
                checked={graph.share_sandbox === true}
                disabled={readOnly || !canRun}
                onCheckedChange={(checked) =>
                  setGraph((current) => {
                    if (checked) return { ...current, share_sandbox: true };
                    const { share_sandbox: _removed, ...rest } = current;
                    return rest;
                  })
                }
              />
            </label>
            <RowList
              rows={settings as unknown as Record<string, unknown>[]}
              minRows={0}
              addLabel={t('workflows.settings.add')}
              onAdd={() =>
                change([
                  ...settings,
                  {
                    key: fresh(t('workflows.settings.defaultKey')),
                    label: '',
                    type: 'text',
                    value: '',
                  },
                ])
              }
              onRemove={(index) =>
                change(settings.filter((_, i) => i !== index))
              }
              render={(_, index) => {
                const setting = settings[index];
                return (
                  <>
                    <div className="grid grid-cols-[minmax(0,1fr)_minmax(0,0.7fr)] gap-2">
                      <ClearableInput
                        value={setting.key}
                        placeholder={t('workflows.set.namePlaceholder')}
                        aria-label={t('workflows.set.namePlaceholder')}
                        onChange={(event) =>
                          update(index, { key: cleanName(event.target.value) })
                        }
                      />
                      <OptionSelect
                        value={setting.type}
                        ariaLabel={t('workflows.types.label')}
                        onChange={(type) =>
                          update(index, {
                            type: type as WorkflowSettingType,
                            value: type === 'boolean' ? 'false' : '',
                          })
                        }
                        options={TYPES.map((value) => ({
                          value,
                          label: t(
                            `workflows.types.${value === 'choice' ? 'choiceOf' : value}`,
                          ),
                        }))}
                      />
                    </div>
                    {setting.type === 'choice' && (
                      <ClearableTextarea
                        rows={1}
                        className="field-sizing-content min-h-9 resize-none py-1.5"
                        value={setting.options ?? ''}
                        placeholder={t('workflows.extract.optionsPlaceholder')}
                        onChange={(event) =>
                          update(index, { options: event.target.value })
                        }
                      />
                    )}
                    <Value
                      setting={setting}
                      onChange={(value) => update(index, { value })}
                    />
                  </>
                );
              }}
            />
          </fieldset>
        </SheetContent>
      </Sheet>
    </>
  );
}
