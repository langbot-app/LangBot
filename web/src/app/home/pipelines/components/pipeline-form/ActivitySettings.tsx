import type { IDynamicFormItemSchema } from '@/app/infra/entities/form/dynamic';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { Switch } from '@/components/ui/switch';
import { activitySettings, toggleActivity } from './activity-settings';

export function ActivitySettings({
  items,
  values,
  onChange,
  testId = 'chat-activity-settings',
}: {
  items: IDynamicFormItemSchema[];
  testId?: string;
  values: Record<string, unknown>;
  onChange: (values: Record<string, unknown>) => void;
}) {
  if (!items.some((item) => item.name === 'activity-enabled')) return null;
  const activity = activitySettings(values);
  const row = (name: keyof typeof activity) => {
    const item = items.find((item) => item.name === name);
    if (!item) return null;
    const label = extractI18nObject(item.label);
    return (
      <label
        key={name}
        className="flex cursor-pointer items-center justify-between gap-4 py-3"
      >
        <div className="min-w-0 space-y-1.5">
          <span className="text-sm font-medium">{label}</span>
          {item.description && (
            <p className="text-xs text-muted-foreground">
              {extractI18nObject(item.description)}
            </p>
          )}
        </div>
        <Switch
          aria-label={label}
          checked={activity[name]}
          onCheckedChange={(checked) =>
            onChange(toggleActivity(values, name, checked))
          }
        />
      </label>
    );
  };
  return (
    <div className="rounded-lg border px-4" data-testid={testId}>
      {row('activity-enabled')}
      {activity['activity-enabled'] && (
        <div className="mb-3 ml-3 border-l pl-4">
          {row('activity-knowledge')}
          {row('activity-tool')}
          {row('activity-show-source')}
        </div>
      )}
    </div>
  );
}
