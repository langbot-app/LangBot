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
import { emptyJson, parseJsonExtraArg } from '../extra-args';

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
    if (field === 'type' && (value === 'object' || value === 'array')) {
      const previous = args[index].type;
      const raw = args[index].value.trim();
      if (
        !raw ||
        ((previous === 'object' || previous === 'array') &&
          raw === emptyJson[previous])
      ) {
        newArgs[index].value = emptyJson[value];
      }
    }
    onChange(newArgs);
  };

  return (
    <div className="space-y-2">
      <div className="flex items-center justify-between">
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
          const { type } = arg;
          const isJson = type === 'object' || type === 'array';
          const jsonError =
            isJson && parseJsonExtraArg(type, arg.value) === undefined;
          return (
            <div key={index} className="space-y-1">
              <div className="flex gap-2 items-start">
                <Input
                  placeholder={t('models.keyName')}
                  value={arg.key}
                  className={isJson ? 'flex-[2]' : 'flex-1'}
                  disabled={disabled}
                  onChange={(e) => handleUpdate(index, 'key', e.target.value)}
                />
                <Select
                  value={arg.type}
                  disabled={disabled}
                  onValueChange={(value) => handleUpdate(index, 'type', value)}
                >
                  <SelectTrigger className="w-24">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="string">{t('models.string')}</SelectItem>
                    <SelectItem value="number">{t('models.number')}</SelectItem>
                    <SelectItem value="boolean">
                      {t('models.boolean')}
                    </SelectItem>
                    <SelectItem value="object">{t('models.object')}</SelectItem>
                    <SelectItem value="array">{t('models.array')}</SelectItem>
                  </SelectContent>
                </Select>
                {!isJson && (
                  <Input
                    placeholder={t('models.value')}
                    value={arg.value}
                    className="flex-1"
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
                    onClick={() => handleRemove(index)}
                  >
                    <X className="h-4 w-4" />
                  </Button>
                )}
              </div>
              {isJson && (
                <Textarea
                  placeholder={
                    type === 'array'
                      ? t('models.arrayJsonPlaceholder')
                      : t('models.objectJsonPlaceholder')
                  }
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
                  {type === 'array'
                    ? t('models.invalidJsonArray')
                    : t('models.invalidJsonObject')}
                </p>
              )}
            </div>
          );
        })
      )}
    </div>
  );
}
