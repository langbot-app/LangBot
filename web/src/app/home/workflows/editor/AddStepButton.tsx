import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Plus } from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';
import { cn } from '@/lib/utils';
import { upstreamStarts, type Slot } from '../lib/flow';
import { useCanvas } from './CanvasContext';
import { useEditor } from './EditorContext';
import StepPicker from './StepPicker';

/** "+" that adds a step on a slot. */
export default function AddStepButton({
  slot,
  occupied = false,
  className,
}: {
  slot: Slot;
  occupied?: boolean;
  className?: string;
}) {
  const { t } = useTranslation();
  const { graph, resources, readOnly } = useEditor();
  const { addAt } = useCanvas();
  const [open, setOpen] = useState(false);
  if (readOnly) return null;
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="outline"
          size="icon"
          aria-label={t('workflows.canvas.addStep')}
          data-testid="add-step"
          className={cn(
            'nodrag nopan size-6 rounded-full bg-background pointer-coarse:size-8 text-muted-foreground shadow-sm hover:border-primary hover:text-primary dark:bg-background',
            open && 'border-primary text-primary opacity-100!',
            className,
          )}
          onClick={(event) => event.stopPropagation()}
        >
          <Plus className="size-3.5" />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        onClick={(event) => event.stopPropagation()}
        className="w-auto p-0"
        side="right"
        align="start"
      >
        <StepPicker
          available={resources.availableTypes}
          allowTerminal={!occupied}
          starts={upstreamStarts(graph, slot.from)}
          onPick={(type, preset) => {
            setOpen(false);
            addAt(slot, type, preset);
          }}
        />
      </PopoverContent>
    </Popover>
  );
}
