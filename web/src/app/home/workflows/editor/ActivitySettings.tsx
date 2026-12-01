import { useTranslation } from 'react-i18next';
import { Switch } from '@/components/ui/switch';
import {
  activitySettings,
  toggleActivity,
} from '../../pipelines/components/pipeline-form/activity-settings';
import { useEditor } from './EditorContext';

export default function ActivitySettings({
  values,
  onChange,
}: {
  values: Record<string, unknown>;
  onChange: (values: Record<string, unknown>) => void;
}) {
  const { t } = useTranslation();
  const { readOnly } = useEditor();
  const settings = activitySettings(values);
  const keys = [
    'activity-enabled',
    'activity-knowledge',
    'activity-tool',
    'activity-show-source',
  ] as const;
  return (
    <fieldset
      className="space-y-2 rounded-lg border p-3"
      disabled={readOnly}
      data-testid="agent-activity-settings"
    >
      <legend className="px-1 text-sm font-medium">
        {t('workflows.activity.title')}
      </legend>
      <p className="text-xs text-muted-foreground">
        {t('workflows.activity.description')}
      </p>
      {keys
        .filter(
          (key) => key === 'activity-enabled' || settings['activity-enabled'],
        )
        .map((key) => (
          <label
            key={key}
            className="flex items-center justify-between gap-4 py-1 text-sm"
          >
            {t(`workflows.activity.${key}`)}
            <Switch
              aria-label={t(`workflows.activity.${key}`)}
              checked={settings[key]}
              disabled={readOnly}
              onCheckedChange={(checked) =>
                onChange(toggleActivity(values, key, checked))
              }
            />
          </label>
        ))}
    </fieldset>
  );
}
