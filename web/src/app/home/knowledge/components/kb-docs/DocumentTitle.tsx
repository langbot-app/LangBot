import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import type { CustomApiError } from '@/app/infra/entities/common';

export default function DocumentTitle({
  name,
  compact = false,
  onRename,
}: {
  name: string;
  compact?: boolean;
  onRename?: (name: string) => Promise<void>;
}) {
  const { t } = useTranslation();
  const [draft, setDraft] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const dot = name.lastIndexOf('.');
  const suffix = dot > 0 ? name.slice(dot) : '';
  const stem = suffix ? name.slice(0, dot) : name;
  const label = compact ? name : name.replace(/\.(md|markdown|txt)$/i, '');
  if (!onRename) return label;

  async function commit() {
    if (saving || !onRename) return;
    const value = draft?.trim();
    if (!value || value === stem) {
      setDraft(null);
      return;
    }
    const next = value.toLowerCase().endsWith(suffix.toLowerCase())
      ? value
      : value + suffix;
    setSaving(true);
    try {
      if (next !== name) await onRename(next);
      setDraft(null);
    } catch (error) {
      toast.error((error as CustomApiError).msg || t('common.error'));
    } finally {
      setSaving(false);
    }
  }

  if (draft === null)
    return (
      <button
        type="button"
        aria-label={t('knowledge.documentsTab.rename') + ' · ' + label}
        title={name}
        className="block w-full cursor-text rounded-sm text-start hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
        onClick={() => setDraft(stem)}
      >
        <span className={compact ? 'block truncate' : undefined}>{label}</span>
      </button>
    );

  return (
    <input
      autoFocus
      aria-label={t('knowledge.editor.title')}
      className="w-full min-w-0 rounded-sm bg-muted outline-none focus:ring-2 focus:ring-ring/50"
      value={draft}
      maxLength={255 - suffix.length}
      readOnly={saving}
      onFocus={(event) => event.currentTarget.select()}
      onChange={(event) => setDraft(event.target.value)}
      onBlur={() => void commit()}
      onKeyDown={(event) => {
        if (event.nativeEvent.isComposing || saving) return;
        if (event.key === 'Escape') {
          event.preventDefault();
          setDraft(null);
        } else if (
          event.key === 'Enter' ||
          ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's')
        ) {
          event.preventDefault();
          event.stopPropagation();
          event.currentTarget.blur();
        }
      }}
    />
  );
}
