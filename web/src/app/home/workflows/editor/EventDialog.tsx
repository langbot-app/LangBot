import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Label } from '@/components/ui/label';
import { eventPatternDescription } from '@/app/home/components/event-patterns/event-pattern-groups';
import { useEventChoices } from './events';

/** Choose the events to add; each becomes a start of its own. */
export default function EventDialog({
  used,
  onClose,
  onAdd,
}: {
  used: string[];
  onClose: () => void;
  onAdd: (events: string[]) => void;
}) {
  const { t } = useTranslation();
  const groups = useEventChoices();
  const [picked, setPicked] = useState<string[]>([]);
  const unsupported = groups.some((group) =>
    group.events.some((event) => event.unsupported),
  );
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="flex max-h-[92dvh] flex-col overflow-hidden p-4 sm:max-w-2xl sm:p-6">
        <DialogHeader className="text-left">
          <DialogTitle>{t('workflows.starts.eventTitle')}</DialogTitle>
          <DialogDescription>
            {t('workflows.starts.eventHint')}
          </DialogDescription>
        </DialogHeader>
        <div className="-mx-1 min-h-0 flex-1 columns-1 gap-5 overflow-y-auto overscroll-contain px-1 pt-1 sm:columns-2">
          {groups.map((group) => (
            <div
              key={group.key}
              className="mb-4 break-inside-avoid space-y-0.5"
            >
              <p className="px-2 pb-1 text-xs font-medium text-muted-foreground">
                {group.label}
              </p>
              {group.events.map((event) => (
                <Label
                  key={event.value}
                  className="flex cursor-pointer items-start gap-2.5 rounded-lg px-2 py-1.5 text-sm leading-normal font-normal hover:bg-muted has-[button[data-state=checked]]:bg-(--lb-selection)"
                  title={eventPatternDescription(event.value, t)}
                >
                  <Checkbox
                    className="mt-0.5"
                    checked={
                      used.includes(event.value) || picked.includes(event.value)
                    }
                    disabled={used.includes(event.value)}
                    onCheckedChange={(checked) =>
                      setPicked((current) =>
                        checked === true
                          ? [...current, event.value]
                          : current.filter((item) => item !== event.value),
                      )
                    }
                  />
                  <span
                    className={
                      event.unsupported
                        ? 'min-w-0 text-muted-foreground'
                        : 'min-w-0'
                    }
                  >
                    {event.label}
                    {event.note && (
                      <span className="block break-words text-xs text-muted-foreground">
                        {event.note}
                      </span>
                    )}
                  </span>
                </Label>
              ))}
            </div>
          ))}
        </div>
        {unsupported && (
          <p className="text-xs text-muted-foreground">
            {t('workflows.triggers.event.unsupported')}
          </p>
        )}
        <DialogFooter className="flex-row flex-wrap justify-end">
          <Button type="button" variant="outline" onClick={onClose}>
            {t('common.cancel')}
          </Button>
          <Button
            type="button"
            disabled={!picked.length}
            onClick={() => onAdd(picked)}
          >
            {t('workflows.starts.addCount', { count: picked.length })}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
