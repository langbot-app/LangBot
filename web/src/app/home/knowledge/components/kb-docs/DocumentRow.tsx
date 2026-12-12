import { useState, type FormEvent } from 'react';
import { Check, Ellipsis, FileText, Pencil, Trash2, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import type { KnowledgeBaseFile } from '@/app/infra/entities/api';
import type { CustomApiError } from '@/app/infra/entities/common';
import { Button } from '@/components/ui/button';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { Input } from '@/components/ui/input';
import { cn } from '@/lib/utils';

export default function DocumentRow({
  file,
  selected,
  canManage,
  onSelect,
  onRename,
  onDelete,
}: {
  file: KnowledgeBaseFile;
  selected: boolean;
  canManage: boolean;
  onSelect: (id: string) => void;
  onRename: (id: string, name: string) => Promise<void>;
  onDelete: (file: KnowledgeBaseFile) => void;
}) {
  const { t } = useTranslation();
  const name = file.display_name ?? file.file_name;
  const [draft, setDraft] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  async function save(event: FormEvent) {
    event.preventDefault();
    const nextName = draft?.trim();
    if (!nextName || saving) return;
    if (nextName === name) {
      setDraft(null);
      return;
    }
    setSaving(true);
    try {
      await onRename(file.uuid, nextName);
      setDraft(null);
    } catch (error) {
      toast.error((error as CustomApiError).msg || t('common.error'));
    } finally {
      setSaving(false);
    }
  }

  if (canManage && draft !== null) {
    return (
      <form onSubmit={save} className="flex min-w-0 items-center gap-1 py-1">
        <Input
          aria-label={t('knowledge.fileName')}
          value={draft}
          autoFocus
          disabled={saving}
          maxLength={255}
          className="h-8 flex-1 px-2"
          onFocus={(event) => {
            const dot = name.lastIndexOf('.');
            event.currentTarget.setSelectionRange(
              0,
              dot > 0 ? dot : name.length,
            );
          }}
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Escape' && !event.nativeEvent.isComposing)
              setDraft(null);
          }}
        />
        <Button
          type="submit"
          size="icon"
          variant="ghost"
          className="size-7"
          disabled={saving || !draft.trim()}
          aria-label={t('common.save')}
        >
          <Check aria-hidden="true" />
        </Button>
        <Button
          type="button"
          size="icon"
          variant="ghost"
          className="size-7"
          disabled={saving}
          onClick={() => setDraft(null)}
          aria-label={t('common.cancel')}
        >
          <X aria-hidden="true" />
        </Button>
      </form>
    );
  }

  return (
    <div
      className={cn(
        'group flex min-w-0 items-center rounded-md hover:bg-accent focus-within:bg-accent',
        selected && 'bg-accent',
      )}
    >
      <button
        type="button"
        aria-current={selected ? 'true' : undefined}
        className="flex min-w-0 flex-1 items-center gap-2 rounded-md px-2 py-2 text-start text-sm aria-[current=true]:font-medium"
        onClick={() => onSelect(file.uuid)}
      >
        <FileText className="size-4 shrink-0 text-muted-foreground" />
        <span className="min-w-0 truncate" title={name}>
          {name}
        </span>
      </button>
      {canManage && (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              type="button"
              size="icon"
              variant="ghost"
              className={cn(
                'me-1 size-7 text-muted-foreground hover:text-foreground pointer-coarse:size-8',
                !selected &&
                  'pointer-fine:opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 data-[state=open]:opacity-100',
              )}
              aria-label={t('knowledge.documentsTab.fileActions', { name })}
            >
              <Ellipsis aria-hidden="true" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end">
            <DropdownMenuItem onSelect={() => setDraft(name)}>
              <Pencil />
              {t('knowledge.documentsTab.rename')}
            </DropdownMenuItem>
            <DropdownMenuItem
              variant="destructive"
              onSelect={() => onDelete(file)}
            >
              <Trash2 />
              {t('common.delete')}
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      )}
    </div>
  );
}
