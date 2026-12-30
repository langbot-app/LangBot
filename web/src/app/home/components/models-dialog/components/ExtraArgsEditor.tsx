import { Plus, X, HelpCircle } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Textarea } from '@/components/ui/textarea';
import { Label } from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import { useTranslation } from 'react-i18next';
import { ExtraArg, ModelType } from '../types';

interface ExtraArgsEditorProps {
  args: ExtraArg[];
  onChange: (args: ExtraArg[]) => void;
  disabled?: boolean;
  modelType?: ModelType;
}

export default function ExtraArgsEditor({
  args,
  onChange,
  disabled = false,
  modelType,
}: ExtraArgsEditorProps) {
  const { t } = useTranslation();

  const handleAdd = () => {
    onChange([...args, { key: '', type: 'string', value: '' }]);
  };

  const handleRemove = (index: number) => {
    onChange(args.filter((_, i) => i !== index));
  };

  const handleUpdate = (
    index: number,
    field: keyof ExtraArg,
    value: string,
  ) => {
    const newArgs = [...args];
    newArgs[index] = { ...newArgs[index], [field]: value };
    // When switching to object type, seed an empty JSON object so the textarea
    // doesn't start with an unparseable empty string.
    if (
      field === 'type' &&
      value === 'object' &&
      !newArgs[index].value.trim()
    ) {
      newArgs[index].value = '{}';
    }
    onChange(newArgs);
  };

  const isInvalidJson = (raw: string) => {
    if (!raw.trim()) return false;
    try {
      const parsed = JSON.parse(raw);
      return (
        parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)
      );
    } catch {
      return true;
    }
  };

  return (
    <div className="@container/args space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-1">
        <div className="flex items-center gap-1">
          <Label>{t('models.extraParameters')}</Label>
          {modelType === 'rerank' && (
            <Tooltip>
              <TooltipTrigger asChild>
                <HelpCircle className="h-4 w-4 text-muted-foreground cursor-help" />
              </TooltipTrigger>
              <TooltipContent className="max-w-xs">
                <div className="space-y-1 text-sm">
                  <p>
                    <strong>rerank_url</strong>: {t('models.rerankUrlTooltip')}
                  </p>
                  <p>
                    <strong>rerank_path</strong>:{' '}
                    {t('models.rerankPathTooltip')}
                  </p>
                </div>
              </TooltipContent>
            </Tooltip>
          )}
        </div>
        {!disabled && (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-6 text-xs"
            onClick={handleAdd}
          >
            <Plus className="h-3 w-3 mr-1" />
            {t('models.addParameter')}
          </Button>
        )}
      </div>
      {args.length === 0 ? (
        <p className="text-sm text-muted-foreground">{t('common.none')}</p>
      ) : (
        args.map((arg, index) => {
          const isObject = arg.type === 'object';
          const jsonError = isObject && isInvalidJson(arg.value);
          return (
            <div key={index} className="space-y-2">
              <div className="flex flex-wrap items-center gap-2">
                <Input
                  placeholder={t('models.keyName')}
                  value={arg.key}
                  aria-label={t('models.keyName')}
                  title={arg.key}
                  className="flex-1 @max-[18rem]/args:px-2 @max-[18rem]/args:text-sm"
                  disabled={disabled}
                  onChange={(e) => handleUpdate(index, 'key', e.target.value)}
                />
                <Select
                  value={arg.type}
                  disabled={disabled}
                  onValueChange={(value) => handleUpdate(index, 'type', value)}
                >
                  <SelectTrigger
                    className="w-26 @max-[18rem]/args:w-23 @max-[18rem]/args:gap-1 @max-[18rem]/args:px-2"
                    aria-label={t('models.type')}
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="string">{t('models.string')}</SelectItem>
                    <SelectItem value="number">{t('models.number')}</SelectItem>
                    <SelectItem value="boolean">
                      {t('models.boolean')}
                    </SelectItem>
                    <SelectItem value="object">{t('models.object')}</SelectItem>
                  </SelectContent>
                </Select>
                {!isObject && (
                  <Input
                    placeholder={t('models.value')}
                    value={arg.value}
                    aria-label={t('models.value')}
                    className="order-last basis-full @sm/args:order-none @sm/args:flex-1"
                    disabled={disabled}
                    onChange={(e) =>
                      handleUpdate(index, 'value', e.target.value)
                    }
                  />
                )}
                {!disabled && (
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    className="h-8 w-8 flex-shrink-0"
                    aria-label={`${t('common.delete')} ${arg.key || t('models.keyName')}`}
                    onClick={() => handleRemove(index)}
                  >
                    <X className="h-4 w-4" />
                  </Button>
                )}
              </div>
              {isObject && (
                <Textarea
                  placeholder={t('models.objectJsonPlaceholder')}
                  aria-label={t('models.value')}
                  aria-invalid={jsonError}
                  value={arg.value}
                  className={`w-full font-mono text-xs min-h-[96px] resize-y ${
                    jsonError ? 'border-destructive' : ''
                  }`}
                  disabled={disabled}
                  spellCheck={false}
                  onChange={(e) => handleUpdate(index, 'value', e.target.value)}
                />
              )}
              {jsonError && (
                <p className="text-xs text-destructive pl-1">
                  {t('models.invalidJsonObject')}
                </p>
              )}
            </div>
          );
        })
      )}
    </div>
  );
}
