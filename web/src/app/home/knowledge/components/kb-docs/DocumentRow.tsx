import { useState, type FormEvent } from 'react';
import {
  AlertCircle,
  LoaderCircle,
  Check,
  Ellipsis,
  FileText,
  FileType,
  Pencil,
  Trash2,
  X,
} from 'lucide-react';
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
  hasDraft,
  canManage,
  canDelete,
  onSelect,
  onRename,
  onDelete,
}: {
  file: KnowledgeBaseFile;
  selected: boolean;
  hasDraft: boolean;
  canManage: boolean;
  canDelete: boolean;
  onSelect: (id: string) => void;
  onRename: (id: string, name: string) => Promise<void>;
  onDelete: (file: KnowledgeBaseFile) => void;
}) {
  const { t } = useTranslation();
  const name = file.display_name ?? file.file_name;
  const issue = file.status === 'failed' || file.status === 'interrupted';
  const busy = file.status === 'pending' || file.status === 'processing';
  const FileIcon = issue
    ? AlertCircle
    : busy
      ? LoaderCircle
      : /\.pdf$/i.test(file.file_name)
        ? FileType
        : FileText;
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
        'group flex min-w-0 shrink-0 items-center rounded-(--lb-radius-button) transition-colors',
        selected
          ? 'bg-(--lb-selection) text-(--lb-link)'
          : 'text-foreground/80 hover:bg-accent focus-within:bg-accent',
      )}
    >
      <button
        type="button"
        aria-current={selected ? 'true' : undefined}
        className="flex h-9 min-w-0 flex-1 items-center gap-2.5 rounded-(--lb-radius-button) ps-2.5 pe-1 text-start text-sm focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none pointer-coarse:h-10"
        onClick={() => onSelect(file.uuid)}
      >
        <FileIcon
          className={cn(
            'size-4 shrink-0',
            !selected && 'text-muted-foreground',
            issue && 'text-amber-700 dark:text-amber-300',
            busy && 'animate-spin text-(--lb-link)',
          )}
          aria-hidden="true"
        />
        <span className="min-w-0 truncate" title={name}>
          {name}
        </span>
      </button>
      {(issue || busy) && (
        <span className="sr-only">
          {t(
            issue
              ? 'knowledge.documentsTab.failed'
              : 'knowledge.documentsTab.processing',
          )}
        </span>
      )}
      {hasDraft && canManage && (
        <span className="text-xs text-muted-foreground">
          {t('knowledge.editor.draft')}
        </span>
      )}
      {canManage && (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              type="button"
              size="icon"
              variant="ghost"
              className="me-1 size-7 text-muted-foreground transition-opacity hover:text-foreground pointer-coarse:size-8 pointer-fine:opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 data-[state=open]:opacity-100"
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
              disabled={!canDelete}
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
