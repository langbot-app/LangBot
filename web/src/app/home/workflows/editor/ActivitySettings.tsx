import { useTranslation } from 'react-i18next';
import { Activity } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Switch } from '@/components/ui/switch';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from '@/components/ui/dialog';
import {
  activitySettings,
  toggleActivity,
} from '../../pipelines/components/pipeline-form/activity-settings';
import { useEditor } from './EditorContext';

export default function ActivitySettings() {
  const { t } = useTranslation();
  const { graph, setGraph, readOnly } = useEditor();
  const values = graph.activity ?? {};
  const settings = activitySettings(values);
  const keys = [
    'activity-enabled',
    'activity-knowledge',
    'activity-tool',
    'activity-show-source',
  ] as const;
  return (
    <Dialog>
      <DialogTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="ml-auto shrink-0 gap-1.5 text-xs"
        >
          <Activity className="size-3.5" />
          {t('workflows.activity.title')}
        </Button>
      </DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{t('workflows.activity.title')}</DialogTitle>
          <DialogDescription>
            {t('workflows.activity.description')}
          </DialogDescription>
        </DialogHeader>
        {keys
          .filter(
            (key) => key === 'activity-enabled' || settings['activity-enabled'],
          )
          .map((key) => (
            <label
              key={key}
              className="flex items-center justify-between gap-4 py-2 text-sm"
            >
              {t(`workflows.activity.${key}`)}
              <Switch
                aria-label={t(`workflows.activity.${key}`)}
                checked={settings[key]}
                disabled={readOnly}
                onCheckedChange={(checked) =>
                  setGraph((current) => ({
                    ...current,
                    activity: toggleActivity(
                      current.activity ?? {},
                      key,
                      checked,
                    ),
                  }))
                }
              />
            </label>
          ))}
      </DialogContent>
    </Dialog>
  );
}
