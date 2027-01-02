import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Plus, X } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { Textarea } from '@/components/ui/textarea';
import { chatRows, validList, type ListName } from './delegation-fields';

type Props = {
  name: ListName;
  value: string;
  onChange: (value: string) => void;
  error?: string;
  invalid?: boolean;
};

export default function DelegationList({
  name,
  value,
  onChange,
  error,
  invalid,
}: Props) {
  const { t } = useTranslation();
  const [bulk, setBulk] = useState(false);
  const [touched, setTouched] = useState(false);
  const tid = 'workflow-' + name;
  const isChat = name === 'allowed_chats';
  const rows = chatRows(isChat ? value : '');
  const malformed = rows.some((row) => !['group', 'person'].includes(row.kind));
  const batch = bulk || malformed;
  const label = t('workflows.delegation.' + name);
  const bad = Boolean(error || invalid || (touched && !validList(name, value)));
  const apply = (updated: typeof rows) =>
    onChange(updated.map((row) => row.kind + ':' + row.id).join('\n'));
  const hint = isChat
    ? t('workflows.delegation.chatHint')
    : name === 'allowed_senders'
      ? t('workflows.delegation.senderHint')
      : t('workflows.delegation.filesHint');
  return (
    <div
      className="min-w-0 space-y-1.5"
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget))
          setTouched(true);
      }}
    >
      <div className="flex items-center justify-between gap-2">
        <Label className="text-sm font-medium">{label}</Label>
        {isChat && (
          <Button
            type="button"
            size="sm"
            variant="ghost"
            className="h-6 px-1 text-xs"
            disabled={malformed}
            data-testid={tid + '-batch'}
            onClick={() => setBulk(!batch)}
          >
            {t('workflows.delegation.' + (batch ? 'rows' : 'batch'))}
          </Button>
        )}
      </div>
      {isChat && !batch ? (
        <>
          {rows.map(({ kind, id }, i) => {
            const placeholder = t(
              'workflows.platform.params.' +
                (kind === 'group' ? 'group_id' : 'user_id'),
            );
            function patch(key: 'kind' | 'id', text: string) {
              apply(
                rows.map((row, index) =>
                  index === i ? { ...row, [key]: text } : row,
                ),
              );
            }
            return (
              <div key={i} className="flex items-center gap-1.5">
                <Select
                  value={kind}
                  onValueChange={(next) => {
                    if (next) patch('kind', next);
                  }}
                >
                  <SelectTrigger
                    aria-label={t('workflows.outputs.chat_type')}
                    className="shrink-0"
                    data-testid={tid + '-kind-' + i}
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="group">
                      {t('workflows.test.group')}
                    </SelectItem>
                    <SelectItem value="person">
                      {t('workflows.test.person')}
                    </SelectItem>
                  </SelectContent>
                </Select>
                <Input
                  aria-label={placeholder}
                  className="min-w-0 flex-1"
                  placeholder={placeholder}
                  value={id}
                  onChange={(e) => patch('id', e.target.value)}
                  spellCheck={false}
                  data-testid={tid + '-id-' + i}
                  aria-invalid={bad}
                />
                <Button
                  type="button"
                  size="icon"
                  variant="ghost"
                  aria-label={t('sessionSelector.remove', {
                    value: id || placeholder,
                  })}
                  data-testid={tid + '-remove-' + i}
                  onClick={() => apply(rows.filter((_, index) => index !== i))}
                >
                  <X className="size-4" />
                </Button>
              </div>
            );
          })}
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-6 px-1"
            data-testid={tid + '-add'}
            disabled={rows.length >= 256 || !rows.at(-1)?.id}
            onClick={() => apply([...rows, { kind: 'group', id: '' }])}
          >
            <Plus className="size-3.5" />
            {t('sessionSelector.add')}
          </Button>
        </>
      ) : (
        <Textarea
          rows={2}
          data-testid={tid}
          aria-label={label}
          value={value}
          spellCheck={false}
          aria-invalid={bad}
          onChange={(e) => onChange(e.target.value)}
          placeholder={isChat ? 'group:ID\nperson:ID' : undefined}
        />
      )}
      <p className="text-xs text-muted-foreground">{hint}</p>
      {bad && (
        <p className="text-xs text-destructive">
          {error || t('workflows.issues.invalid_delegation')}
        </p>
      )}
    </div>
  );
}
