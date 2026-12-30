import { spaceLink } from '@/lib/space-link';
import { hasModelReasoningAbility } from '@/app/home/components/reasoning/model-reasoning';
import PromptLibraryToolbar from '@/app/home/components/space-share/PromptLibraryToolbar';
import {
  DynamicFormItemType,
  IDynamicFormItemSchema,
  IFileConfig,
} from '@/app/infra/entities/form/dynamic';
import { parseDynamicFormItemType } from './DynamicFormItemConfig';
import StructuredFieldEditor from './StructuredFieldEditor';
import InstructionEditor from './InstructionEditor';
import PresetSelect from './PresetSelect';
import { isSimplePrompt } from './StructuredFieldValue';
import { Input } from '@/components/ui/input';
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { Switch } from '@/components/ui/switch';
import { ControllerRenderProps } from 'react-hook-form';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { useEffect, useState } from 'react';
import { backendClient, systemInfo, userInfo } from '@/app/infra/http';
import { MODEL_CONFIGURATION_CHANGED } from '@/app/infra/http/modelConfigEvents';
import { useInstalledPluginIcon } from '@/app/infra/hooks/useInstalledPluginIcon';
import {
  LLMModel,
  Bot,
  KnowledgeBase,
  EmbeddingModel,
  RerankModel,
  ASRModel,
  TTSModel,
  PluginTool,
  ReasoningLevel,
} from '@/app/infra/entities/api';
import { toast } from 'sonner';
import { useTranslation } from 'react-i18next';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { Textarea } from '@/components/ui/textarea';
import { Card, CardContent } from '@/components/ui/card';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
} from '@/components/ui/dialog';
import { Checkbox } from '@/components/ui/checkbox';
import {
  Plus,
  X,
  Eye,
  EyeOff,
  Wrench,
  Trash2,
  Sparkles,
  Info,
  Settings,
  ChevronDown,
} from 'lucide-react';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import SettingsDialog, {
  SettingsSection,
} from '@/app/home/components/settings-dialog/SettingsDialog';
import {
  SessionMultiSelector,
  SessionSelector,
} from '@/app/home/components/session-select/SessionSelect';
import ToolResourceSelectors from '@/app/home/components/dynamic-form/ToolResourceSelectors';
import ToolGroupChecklist from '@/app/home/components/tool-groups/ToolGroupChecklist';
import { LANGBOT_MODELS_PROVIDER_REQUESTER } from '@/app/home/components/models-dialog/types';
import ReasoningLevelPicker, {
  REASONING_LEVELS,
} from '@/app/home/components/reasoning/ReasoningLevelPicker';
import {
  BotOption,
  KnowledgeBaseOption,
  ModelOption,
  type ModelOptionData,
} from '@/app/home/components/entity-select/EntityOptions';
import { sortModelsByCatalog } from '@/app/home/components/model-availability/sort-models';
import { useLangBotModelAvailability } from '@/app/home/components/model-availability/useLangBotModelAvailability';
import {
  MODEL_SELECT_TRIGGER_CLASS,
  MODEL_SELECT_ITEM_CLASS,
  MODEL_SELECT_MENU_CLASS,
} from '@/app/home/components/entity-select/model-select-styles';

function hasUsableUuid<T extends { uuid?: string | null }>(
  item: T,
): item is T & { uuid: string } {
  return typeof item.uuid === 'string' && item.uuid.trim().length > 0;
}

function hasUsableOptionName(option: { name?: string | null }): boolean {
  return typeof option.name === 'string' && option.name.trim().length > 0;
}

function SelectOptionContent({
  label,
  value,
}: {
  label: string;
  value: string;
}) {
  const match = value?.startsWith('plugin:')
    ? value.match(/^plugin:([^/]+)\/([^/]+)(?:\/|$)/)
    : null;
  const iconURL = useInstalledPluginIcon(match?.[1], match?.[2]);

  return (
    <div className="flex min-w-0 items-center gap-2">
      {iconURL && (
        <img
          src={iconURL}
          alt=""
          className="size-5 shrink-0 rounded object-cover"
        />
      )}
      <div className="min-w-0 flex flex-col">
        <span className="truncate">{label}</span>
      </div>
    </div>
  );
}

export default function DynamicFormItemComponent({
  config,
  field,
  formValues,
  onFileUploaded,
  setFormValue,
  systemContext,
  requiredModelAbility,
  compactModelSelector = false,
  selectedModelLabel,
}: {
  config: IDynamicFormItemSchema;
  field: ControllerRenderProps<any, any>;
  formValues?: Record<string, unknown>;
  onFileUploaded?: (fileKey: string) => void;
  setFormValue?: (name: string, value: unknown) => void;
  systemContext?: Record<string, unknown>;
  requiredModelAbility?: string;
  compactModelSelector?: boolean;
  selectedModelLabel?: string;
}) {
  // Manifest aliases such as `int` / `bool` must render as number/switch
  // controls. Otherwise this component falls through to a text input and the
  // saved value is a string.
  config = { ...config, type: parseDynamicFormItemType(config.type) };
  const [llmModels, setLlmModels] = useState<LLMModel[]>([]);
  const [embeddingModels, setEmbeddingModels] = useState<EmbeddingModel[]>([]);
  const [rerankModels, setRerankModels] = useState<RerankModel[]>([]);
  const [asrModels, setAsrModels] = useState<ASRModel[]>([]);
  const [ttsModels, setTtsModels] = useState<TTSModel[]>([]);
  const [knowledgeBases, setKnowledgeBases] = useState<KnowledgeBase[]>([]);
  const [knowledgeState, setKnowledgeState] = useState<
    'loading' | 'error' | 'ready'
  >('loading');
  const [bots, setBots] = useState<Bot[]>([]);
  const [tools, setTools] = useState<PluginTool[]>([]);
  const [uploading, setUploading] = useState<boolean>(false);
  const [secretVisible, setSecretVisible] = useState(false);
  const [kbDialogOpen, setKbDialogOpen] = useState(false);
  const [tempSelectedKBIds, setTempSelectedKBIds] = useState<string[]>([]);
  const [toolsDialogOpen, setToolsDialogOpen] = useState(false);
  const [tempSelectedToolNames, setTempSelectedToolNames] = useState<string[]>(
    [],
  );
  const { t } = useTranslation();
  const [modelsDialogOpen, setModelsDialogOpen] = useState(false);
  const [settingsSection, setSettingsSection] =
    useState<SettingsSection>('models');
  const isModelSelector = [
    DynamicFormItemType.LLM_MODEL_SELECTOR,
    DynamicFormItemType.EMBEDDING_MODEL_SELECTOR,
    DynamicFormItemType.RERANK_MODEL_SELECTOR,
    DynamicFormItemType.ASR_MODEL_SELECTOR,
    DynamicFormItemType.TTS_MODEL_SELECTOR,
    DynamicFormItemType.MODEL_FALLBACK_SELECTOR,
  ].includes(config.type);
  const {
    metadata: langbotModelMetadata,
    loaded: langbotModelAvailabilityLoaded,
  } = useLangBotModelAvailability(
    isModelSelector && !systemInfo.disable_models_service,
  );

  const renderModelOption = (model: ModelOptionData) => (
    <ModelOption
      model={model}
      metadata={langbotModelMetadata}
      loaded={langbotModelAvailabilityLoaded}
    />
  );

  const fetchLlmModels = () => {
    backendClient
      .getProviderLLMModels()
      .then((resp) => {
        setLlmModels(resp.models.filter(hasUsableUuid));
      })
      .catch((err) => {
        toast.error(t('models.getModelListError') + err.msg);
      });
  };

  const fetchEmbeddingModels = () => {
    backendClient
      .getProviderEmbeddingModels()
      .then((resp) => {
        setEmbeddingModels(resp.models.filter(hasUsableUuid));
      })
      .catch((err) => {
        toast.error(t('embedding.getModelListError') + err.msg);
      });
  };

  const fetchRerankModels = () => {
    backendClient
      .getProviderRerankModels()
      .then((resp) => {
        setRerankModels(resp.models.filter(hasUsableUuid));
      })
      .catch((err) => {
        toast.error('Failed to load rerank models: ' + err.msg);
      });
  };

  const fetchAsrModels = () => {
    backendClient
      .getProviderASRModels()
      .then((resp) => {
        setAsrModels(resp.models.filter(hasUsableUuid));
      })
      .catch((err) => {
        toast.error('Failed to load ASR models: ' + err.msg);
      });
  };

  const fetchTtsModels = () => {
    backendClient
      .getProviderTTSModels()
      .then((resp) => {
        setTtsModels(resp.models.filter(hasUsableUuid));
      })
      .catch((err) => {
        toast.error('Failed to load TTS models: ' + err.msg);
      });
  };

  const handleModelsDialogChange = (open: boolean) => {
    setModelsDialogOpen(open);
    if (!open) {
      fetchLlmModels();
      fetchEmbeddingModels();
      fetchRerankModels();
      fetchAsrModels();
      fetchTtsModels();
    }
  };

  const handleFileUpload = async (file: File): Promise<IFileConfig | null> => {
    const MAX_FILE_SIZE = 10 * 1024 * 1024; // 10MB

    if (file.size > MAX_FILE_SIZE) {
      toast.error(t('plugins.fileUpload.tooLarge'));
      return null;
    }

    try {
      setUploading(true);
      const response = await backendClient.uploadPluginConfigFile(file);
      toast.success(t('plugins.fileUpload.success'));

      // 通知父组件文件已上传
      onFileUploaded?.(response.file_key);

      return {
        file_key: response.file_key,
        mimetype: file.type,
      };
    } catch (error) {
      toast.error(
        t('plugins.fileUpload.failed') + ': ' + (error as Error).message,
      );
      return null;
    } finally {
      setUploading(false);
    }
  };

  // Whether to show Space login CTA in model selectors
  const showSpaceLoginCTA =
    !systemInfo.disable_models_service && userInfo?.account_type !== 'space';

  const handleSpaceLogin = () => {
    try {
      const currentOrigin = window.location.origin;
      const redirectUri = `${currentOrigin}/auth/space/callback?mode=bind`;
      backendClient
        .getSpaceBindAuthorizeUrl(redirectUri)
        .then((response) => {
          window.location.href = spaceLink(
            response.authorize_url,
            'dynamic_form',
          );
        })
        .catch(() => {
          toast.error(t('common.spaceLoginFailed'));
        });
    } catch {
      toast.error(t('common.spaceLoginFailed'));
    }
  };

  useEffect(() => {
    if (config.type === DynamicFormItemType.LLM_MODEL_SELECTOR) {
      fetchLlmModels();
      window.addEventListener(MODEL_CONFIGURATION_CHANGED, fetchLlmModels);
      return () => {
        window.removeEventListener(MODEL_CONFIGURATION_CHANGED, fetchLlmModels);
      };
    }
  }, [config.type]);

  useEffect(() => {
    if (config.type === DynamicFormItemType.EMBEDDING_MODEL_SELECTOR) {
      fetchEmbeddingModels();
    }
  }, [config.type]);

  useEffect(() => {
    if (config.type === DynamicFormItemType.RERANK_MODEL_SELECTOR) {
      fetchRerankModels();
    }
  }, [config.type]);

  useEffect(() => {
    if (config.type === DynamicFormItemType.ASR_MODEL_SELECTOR) {
      fetchAsrModels();
    }
  }, [config.type]);

  useEffect(() => {
    if (config.type === DynamicFormItemType.TTS_MODEL_SELECTOR) {
      fetchTtsModels();
    }
  }, [config.type]);

  useEffect(() => {
    if (config.type === DynamicFormItemType.MODEL_FALLBACK_SELECTOR) {
      fetchLlmModels();
    }
  }, [config.type]);

  useEffect(() => {
    if (
      config.type === DynamicFormItemType.KNOWLEDGE_BASE_SELECTOR ||
      config.type === DynamicFormItemType.KNOWLEDGE_BASE_MULTI_SELECTOR
    ) {
      setKnowledgeState('loading');
      backendClient
        .getKnowledgeBases()
        .then((resp) => {
          setKnowledgeBases(resp.bases.filter(hasUsableUuid));
          setKnowledgeState('ready');
        })
        .catch((err) => {
          setKnowledgeState('error');
          toast.error(t('knowledge.getKnowledgeBaseListError') + err.msg);
        });
    }
  }, [config.type, t]);

  useEffect(() => {
    if (config.type === DynamicFormItemType.BOT_SELECTOR) {
      backendClient
        .getBots()
        .then((resp) => {
          setBots(resp.bots.filter(hasUsableUuid));
        })
        .catch((err) => {
          toast.error(t('bots.getBotListError') + err.msg);
        });
    }
  }, [config.type]);

  useEffect(() => {
    if (config.type === DynamicFormItemType.TOOLS_SELECTOR) {
      backendClient
        .getTools()
        .then((resp) => {
          setTools(resp.tools);
        })
        .catch((err) => {
          toast.error(t('common.loadFailed') + ' ' + err.msg);
        });
    }
  }, [config.type]);

  const handleCompositePatch = (patch: Record<string, unknown>) => {
    for (const [name, value] of Object.entries(patch)) {
      if (setFormValue) {
        setFormValue(name, value);
      } else if (name === field.name) {
        field.onChange(value);
      }
    }
  };

  switch (config.type) {
    case DynamicFormItemType.INT:
    case DynamicFormItemType.FLOAT:
    case DynamicFormItemType.NUMBER:
      return (
        <Input
          type="number"
          className="w-full rounded-lg shadow-none"
          {...field}
          value={field.value ?? ''}
          onChange={(e) => field.onChange(Number(e.target.value))}
        />
      );

    case DynamicFormItemType.STRING:
      if (config.options && config.options.length > 0) {
        return (
          <div className="flex w-full min-w-0 items-center gap-1.5">
            <Input
              className="min-w-0 flex-1"
              {...field}
              value={field.value ?? ''}
            />
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button
                  variant="outline"
                  size="icon"
                  type="button"
                  className="shrink-0 text-muted-foreground"
                  aria-label={t('common.selectPreset')}
                >
                  <ChevronDown className="size-4" />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end" collisionPadding={8}>
                {config.options.map((option) => (
                  <DropdownMenuItem
                    key={option.name}
                    onClick={() => field.onChange(option.name)}
                  >
                    <div className="flex min-w-0 flex-col gap-0.5 wrap-anywhere">
                      <span>{extractI18nObject(option.label)}</span>
                      <span className="text-xs text-muted-foreground">
                        {option.name}
                      </span>
                    </div>
                  </DropdownMenuItem>
                ))}
              </DropdownMenuContent>
            </DropdownMenu>
          </div>
        );
      }
      return (
        <Input
          className="w-full rounded-lg shadow-none"
          {...field}
          value={field.value ?? ''}
        />
      );

    case DynamicFormItemType.SECRET:
      return (
        <div className="relative w-full">
          <Input
            type={secretVisible ? 'text' : 'password'}
            autoComplete="new-password"
            className="rounded-lg pr-10 shadow-none"
            {...field}
            value={field.value ?? ''}
          />
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                className="absolute right-1 top-1/2 size-8 -translate-y-1/2 text-muted-foreground"
                aria-label={
                  secretVisible
                    ? t('common.hideSecret')
                    : t('common.showSecret')
                }
                onClick={() => setSecretVisible((visible) => !visible)}
              >
                {secretVisible ? (
                  <EyeOff className="size-4" />
                ) : (
                  <Eye className="size-4" />
                )}
              </Button>
            </TooltipTrigger>
            <TooltipContent>
              {secretVisible ? t('common.hideSecret') : t('common.showSecret')}
            </TooltipContent>
          </Tooltip>
        </div>
      );

    case DynamicFormItemType.TEXT:
      if (
        systemContext?.edit_instructions &&
        config.name === 'session-prompt'
      ) {
        return (
          <InstructionEditor
            value={field.value ?? ''}
            onChange={field.onChange}
            onBlur={field.onBlur}
          />
        );
      }
      return (
        <Textarea
          {...field}
          value={field.value ?? ''}
          className="min-h-[120px] w-full max-w-full resize-y overflow-x-hidden break-all"
        />
      );

    case DynamicFormItemType.JSON:
      return <StructuredFieldEditor field={field} />;

    case DynamicFormItemType.BOOLEAN:
      return (
        <Switch checked={!!field.value} onCheckedChange={field.onChange} />
      );

    case DynamicFormItemType.STRING_ARRAY:
      return (
        <div className="w-full min-w-0 space-y-2">
          {field.value.map((item: string, index: number) => (
            <div key={index} className="flex min-w-0 items-center gap-1.5">
              <Input
                className="min-w-0 flex-1"
                value={item}
                onChange={(e) => {
                  const newValue = [...field.value];
                  newValue[index] = e.target.value;
                  field.onChange(newValue);
                }}
              />
              <Button
                type="button"
                variant="ghost"
                size="icon"
                className="shrink-0 text-muted-foreground hover:text-destructive"
                onClick={() => {
                  const newValue = field.value.filter(
                    (_: string, i: number) => i !== index,
                  );
                  field.onChange(newValue);
                }}
              >
                <Trash2 className="size-4" />
              </Button>
            </div>
          ))}
          <Button
            type="button"
            variant="outline"
            className="w-full border-dashed text-muted-foreground hover:text-foreground"
            onClick={() => {
              field.onChange([...field.value, '']);
            }}
          >
            <Plus className="size-4 mr-1.5" />
            {t('common.add')}
          </Button>
        </div>
      );

    case DynamicFormItemType.SELECT:
      if (config.allow_custom) {
        return <PresetSelect config={config} field={field} />;
      }
      const selectedOption = config.options?.find(
        (option) => option.name === field.value,
      );
      return (
        <Select value={field.value ?? ''} onValueChange={field.onChange}>
          <SelectTrigger className="w-full min-w-0">
            {selectedOption ? (
              <SelectOptionContent
                label={extractI18nObject(selectedOption.label)}
                value={selectedOption.name}
              />
            ) : (
              <SelectValue placeholder={t('common.select')} />
            )}
          </SelectTrigger>
          <SelectContent>
            <SelectGroup>
              {config.options?.filter(hasUsableOptionName).map((option) => (
                <SelectItem
                  key={option.name}
                  value={option.name}
                  description={option.name}
                  className="[&_.truncate]:whitespace-normal [&_.truncate]:wrap-anywhere"
                >
                  <SelectOptionContent
                    label={extractI18nObject(option.label)}
                    value={option.name}
                  />
                </SelectItem>
              ))}
            </SelectGroup>
          </SelectContent>
        </Select>
      );

    case DynamicFormItemType.LLM_MODEL_SELECTOR:
      const selectableModels = llmModels.filter(
        (model) =>
          !requiredModelAbility ||
          model.abilities?.includes(requiredModelAbility),
      );
      // Separate space models from regular models
      const spaceModels = sortModelsByCatalog(
        selectableModels.filter(
          (m) => m.provider?.requester === LANGBOT_MODELS_PROVIDER_REQUESTER,
        ),
        langbotModelMetadata,
      );
      const regularModels = selectableModels.filter(
        (m) => m.provider?.requester !== LANGBOT_MODELS_PROVIDER_REQUESTER,
      );

      // Group regular models by provider
      const groupedModels = regularModels.reduce(
        (acc, model) => {
          const providerName =
            model.provider?.name || model.provider?.requester || 'Unknown';
          if (!acc[providerName]) acc[providerName] = [];
          acc[providerName].push(model);
          return acc;
        },
        {} as Record<string, LLMModel[]>,
      );

      // Group space models by provider (for logged-in users)
      const groupedSpaceModels = spaceModels.reduce(
        (acc, model) => {
          const providerName =
            model.provider?.name || model.provider?.requester || 'Unknown';
          if (!acc[providerName]) acc[providerName] = [];
          acc[providerName].push(model);
          return acc;
        },
        {} as Record<string, LLMModel[]>,
      );

      // Hardcoded preview model names for CTA when no space models are synced
      const previewModelNames = [
        'gpt-4o',
        'claude-sonnet-4-20250514',
        'deepseek-chat',
        'gemini-2.5-flash',
        'qwen-plus',
      ];

      return (
        <div className="flex w-full min-w-0 items-center gap-1.5">
          <div className="min-w-0 flex-1">
            <Select
              value={field.value}
              onValueChange={field.onChange}
              disabled={field.disabled}
            >
              <SelectTrigger
                aria-label={t('models.selectModel')}
                className={
                  compactModelSelector
                    ? 'w-full min-w-0 gap-1 rounded-lg border-transparent bg-transparent px-2 text-xs font-medium text-muted-foreground shadow-none hover:bg-accent hover:text-foreground dark:bg-transparent dark:hover:bg-accent data-[state=open]:bg-accent data-[state=open]:text-foreground focus-visible:ring-1 focus-visible:ring-muted-foreground/30 h-auto min-h-7 text-left *:data-[slot=select-value]:line-clamp-none'
                    : MODEL_SELECT_TRIGGER_CLASS
                }
              >
                <SelectValue placeholder={t('models.selectModel')}>
                  {/* Keep compact labels explicitly rendered even when a stream
                      omits the model name. Switching to Radix's ItemText portal
                      would give two renderers ownership of the same DOM node. */}
                  {compactModelSelector ? (
                    <span
                      data-model-name=""
                      className="min-w-0 whitespace-normal wrap-anywhere"
                    >
                      {selectedModelLabel ||
                        selectableModels.find(
                          (model) => model.uuid === field.value,
                        )?.name ||
                        field.value ||
                        t('models.selectModel')}
                    </span>
                  ) : undefined}
                </SelectValue>
              </SelectTrigger>
              <SelectContent className={MODEL_SELECT_MENU_CLASS}>
                {Object.entries(groupedModels).map(([providerName, models]) => (
                  <SelectGroup key={providerName}>
                    <SelectLabel>{providerName}</SelectLabel>
                    {models.map((model) => (
                      <SelectItem
                        key={model.uuid}
                        value={model.uuid}
                        className={MODEL_SELECT_ITEM_CLASS}
                      >
                        {renderModelOption(model)}
                      </SelectItem>
                    ))}
                  </SelectGroup>
                ))}
                {/* Space models section */}
                {showSpaceLoginCTA ? (
                  <SelectGroup>
                    <SelectLabel>
                      <span className="inline-flex items-center gap-1.5">
                        <Sparkles className="h-3.5 w-3.5 text-purple-500" />
                        {t('models.langbotModels')}
                        <Tooltip>
                          <TooltipTrigger
                            asChild
                            onMouseDown={(e) => e.preventDefault()}
                          >
                            <Info className="h-3 w-3 text-muted-foreground cursor-help" />
                          </TooltipTrigger>
                          <TooltipContent side="top" className="max-w-[240px]">
                            {t('models.spaceTrialTooltip')}
                          </TooltipContent>
                        </Tooltip>
                      </span>
                    </SelectLabel>
                    <div
                      className="relative"
                      onMouseDown={(e) => e.preventDefault()}
                    >
                      {/* Preview models (first 3 visible, rest blurred) */}
                      {(spaceModels.length > 0
                        ? spaceModels.map((m) => m.name)
                        : previewModelNames
                      )
                        .slice(0, 3)
                        .map((name) => (
                          <div
                            key={name}
                            className="relative flex w-full cursor-default select-none items-center rounded-sm py-1.5 pl-8 pr-2 text-sm text-muted-foreground/60"
                          >
                            {name}
                          </div>
                        ))}
                      {/* Blurred remaining models with login overlay */}
                      <div className="relative min-h-10">
                        <div
                          className="select-none overflow-hidden"
                          style={{ maxHeight: '3rem' }}
                        >
                          {(spaceModels.length > 0
                            ? spaceModels.map((m) => m.name)
                            : previewModelNames
                          )
                            .slice(3)
                            .map((name) => (
                              <div
                                key={name}
                                className="flex w-full items-center py-1.5 pl-8 pr-2 text-sm text-muted-foreground/40 blur-[2px]"
                              >
                                {name}
                              </div>
                            ))}
                        </div>
                        {/* Login overlay */}
                        <div className="absolute inset-0 flex items-center justify-center bg-gradient-to-b from-transparent to-background/80">
                          <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            className="h-7 text-xs px-3 gap-1.5 shadow-sm"
                            onMouseDown={(e) => {
                              e.preventDefault();
                              e.stopPropagation();
                              handleSpaceLogin();
                            }}
                          >
                            <Sparkles className="h-3 w-3" />
                            {t('models.unlockModels')}
                          </Button>
                        </div>
                      </div>
                    </div>
                  </SelectGroup>
                ) : !systemInfo.disable_models_service ? (
                  // User is logged into Space — show space models normally
                  Object.entries(groupedSpaceModels).map(
                    ([providerName, models]) => (
                      <SelectGroup key={providerName}>
                        <SelectLabel>
                          <span className="inline-flex items-center gap-1.5">
                            <Sparkles className="h-3.5 w-3.5 text-purple-500" />
                            {providerName}
                          </span>
                        </SelectLabel>
                        {models.map((model) => (
                          <SelectItem
                            key={model.uuid}
                            value={model.uuid}
                            className={MODEL_SELECT_ITEM_CLASS}
                          >
                            {renderModelOption(model)}
                          </SelectItem>
                        ))}
                      </SelectGroup>
                    ),
                  )
                ) : null}
              </SelectContent>
            </Select>
          </div>
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                aria-label={t('models.title')}
                className={compactModelSelector ? 'hidden' : 'h-9 w-9 shrink-0'}
                onClick={() => {
                  setSettingsSection('models');
                  setModelsDialogOpen(true);
                }}
              >
                <Settings className="h-4 w-4 text-muted-foreground" />
              </Button>
            </TooltipTrigger>
            <TooltipContent side="right">{t('models.title')}</TooltipContent>
          </Tooltip>
          <SettingsDialog
            open={modelsDialogOpen}
            onOpenChange={handleModelsDialogChange}
            section={settingsSection}
            onSectionChange={setSettingsSection}
          />
        </div>
      );

    case DynamicFormItemType.EMBEDDING_MODEL_SELECTOR: {
      const allowNone = config.required === false;
      const spaceEmbeddingModels = sortModelsByCatalog(
        embeddingModels.filter(
          (m) => m.provider?.requester === LANGBOT_MODELS_PROVIDER_REQUESTER,
        ),
        langbotModelMetadata,
      );
      const regularEmbeddingModels = embeddingModels.filter(
        (m) => m.provider?.requester !== LANGBOT_MODELS_PROVIDER_REQUESTER,
      );

      const groupedEmbeddingModels = regularEmbeddingModels.reduce(
        (acc, model) => {
          const providerName = model.provider?.name || 'Unknown';
          if (!acc[providerName]) acc[providerName] = [];
          acc[providerName].push(model);
          return acc;
        },
        {} as Record<string, EmbeddingModel[]>,
      );

      const groupedSpaceEmbeddingModels = spaceEmbeddingModels.reduce(
        (acc, model) => {
          const providerName =
            model.provider?.name || model.provider?.requester || 'Unknown';
          if (!acc[providerName]) acc[providerName] = [];
          acc[providerName].push(model);
          return acc;
        },
        {} as Record<string, EmbeddingModel[]>,
      );

      const previewEmbeddingModelNames = [
        'text-embedding-3-large',
        'text-embedding-3-small',
        'bge-m3',
        'jina-embeddings-v3',
        'qwen3-embedding-8b',
      ];

      return (
        <div className="flex w-full min-w-0 items-center gap-1.5">
          <div className="min-w-0 flex-1">
            <Select
              value={allowNone && !field.value ? '__none__' : field.value}
              onValueChange={(v) => field.onChange(v === '__none__' ? '' : v)}
            >
              <SelectTrigger className={MODEL_SELECT_TRIGGER_CLASS}>
                <SelectValue
                  placeholder={t('knowledge.selectEmbeddingModel')}
                />
              </SelectTrigger>
              <SelectContent className={MODEL_SELECT_MENU_CLASS}>
                {allowNone && (
                  <SelectItem value="__none__">{t('common.none')}</SelectItem>
                )}
                {Object.entries(groupedEmbeddingModels).map(
                  ([providerName, models]) => (
                    <SelectGroup key={providerName}>
                      <SelectLabel>{providerName}</SelectLabel>
                      {models.map((model) => (
                        <SelectItem
                          key={model.uuid}
                          value={model.uuid}
                          className={MODEL_SELECT_ITEM_CLASS}
                        >
                          {renderModelOption(model)}
                        </SelectItem>
                      ))}
                    </SelectGroup>
                  ),
                )}
                {showSpaceLoginCTA ? (
                  <SelectGroup>
                    <SelectLabel>
                      <span className="inline-flex items-center gap-1.5">
                        <Sparkles className="h-3.5 w-3.5 text-purple-500" />
                        {t('models.langbotModels')}
                        <Tooltip>
                          <TooltipTrigger
                            asChild
                            onMouseDown={(e) => e.preventDefault()}
                          >
                            <Info className="h-3 w-3 text-muted-foreground cursor-help" />
                          </TooltipTrigger>
                          <TooltipContent side="top" className="max-w-[240px]">
                            {t('models.spaceTrialTooltip')}
                          </TooltipContent>
                        </Tooltip>
                      </span>
                    </SelectLabel>
                    <div
                      className="relative"
                      onMouseDown={(e) => e.preventDefault()}
                    >
                      {(spaceEmbeddingModels.length > 0
                        ? spaceEmbeddingModels.map((m) => m.name)
                        : previewEmbeddingModelNames
                      )
                        .slice(0, 3)
                        .map((name) => (
                          <div
                            key={name}
                            className="relative flex w-full cursor-default select-none items-center rounded-sm py-1.5 pl-8 pr-2 text-sm text-muted-foreground/60"
                          >
                            {name}
                          </div>
                        ))}
                      <div className="relative min-h-10">
                        <div
                          className="select-none overflow-hidden"
                          style={{ maxHeight: '3rem' }}
                        >
                          {(spaceEmbeddingModels.length > 0
                            ? spaceEmbeddingModels.map((m) => m.name)
                            : previewEmbeddingModelNames
                          )
                            .slice(3)
                            .map((name) => (
                              <div
                                key={name}
                                className="flex w-full items-center py-1.5 pl-8 pr-2 text-sm text-muted-foreground/40 blur-[2px]"
                              >
                                {name}
                              </div>
                            ))}
                        </div>
                        <div className="absolute inset-0 flex items-center justify-center bg-gradient-to-b from-transparent to-background/80">
                          <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            className="h-7 text-xs px-3 gap-1.5 shadow-sm"
                            onMouseDown={(e) => {
                              e.preventDefault();
                              e.stopPropagation();
                              handleSpaceLogin();
                            }}
                          >
                            <Sparkles className="h-3 w-3" />
                            {t('models.unlockModels')}
                          </Button>
                        </div>
                      </div>
                    </div>
                  </SelectGroup>
                ) : !systemInfo.disable_models_service ? (
                  Object.entries(groupedSpaceEmbeddingModels).map(
                    ([providerName, models]) => (
                      <SelectGroup key={providerName}>
                        <SelectLabel>
                          <span className="inline-flex items-center gap-1.5">
                            <Sparkles className="h-3.5 w-3.5 text-purple-500" />
                            {providerName}
                          </span>
                        </SelectLabel>
                        {models.map((model) => (
                          <SelectItem
                            key={model.uuid}
                            value={model.uuid}
                            className={MODEL_SELECT_ITEM_CLASS}
                          >
                            {renderModelOption(model)}
                          </SelectItem>
                        ))}
                      </SelectGroup>
                    ),
                  )
                ) : null}
              </SelectContent>
            </Select>
          </div>
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                aria-label={t('models.title')}
                className="h-9 w-9 shrink-0"
                onClick={() => {
                  setSettingsSection('models');
                  setModelsDialogOpen(true);
                }}
              >
                <Settings className="h-4 w-4 text-muted-foreground" />
              </Button>
            </TooltipTrigger>
            <TooltipContent side="right">{t('models.title')}</TooltipContent>
          </Tooltip>
          <SettingsDialog
            open={modelsDialogOpen}
            onOpenChange={handleModelsDialogChange}
            section={settingsSection}
            onSectionChange={setSettingsSection}
          />
        </div>
      );
    }

    case DynamicFormItemType.RERANK_MODEL_SELECTOR:
      const groupedRerankModels = rerankModels.reduce(
        (acc, model) => {
          const providerName = model.provider?.name || 'Unknown';
          if (!acc[providerName]) acc[providerName] = [];
          acc[providerName].push(model);
          return acc;
        },
        {} as Record<string, RerankModel[]>,
      );
      for (const [providerName, models] of Object.entries(
        groupedRerankModels,
      )) {
        if (
          models[0]?.provider?.requester === LANGBOT_MODELS_PROVIDER_REQUESTER
        ) {
          groupedRerankModels[providerName] = sortModelsByCatalog(
            models,
            langbotModelMetadata,
          );
        }
      }

      return (
        <div className="w-full min-w-0">
          <Select
            value={field.value || '__none__'}
            onValueChange={(v) => field.onChange(v === '__none__' ? '' : v)}
          >
            <SelectTrigger className={MODEL_SELECT_TRIGGER_CLASS}>
              <SelectValue placeholder={t('models.rerank')} />
            </SelectTrigger>
            <SelectContent className={MODEL_SELECT_MENU_CLASS}>
              <SelectItem value="__none__">{t('common.none')}</SelectItem>
              {Object.entries(groupedRerankModels).map(
                ([providerName, models]) => (
                  <SelectGroup key={providerName}>
                    <SelectLabel>{providerName}</SelectLabel>
                    {models.map((model) => (
                      <SelectItem
                        key={model.uuid}
                        value={model.uuid}
                        className={MODEL_SELECT_ITEM_CLASS}
                      >
                        {renderModelOption(model)}
                      </SelectItem>
                    ))}
                  </SelectGroup>
                ),
              )}
            </SelectContent>
          </Select>
        </div>
      );

    case DynamicFormItemType.ASR_MODEL_SELECTOR:
      const groupedAsrModels = asrModels.reduce(
        (acc, model) => {
          const providerName = model.provider?.name || 'Unknown';
          if (!acc[providerName]) acc[providerName] = [];
          acc[providerName].push(model);
          return acc;
        },
        {} as Record<string, ASRModel[]>,
      );
      for (const [providerName, models] of Object.entries(groupedAsrModels)) {
        if (
          models[0]?.provider?.requester === LANGBOT_MODELS_PROVIDER_REQUESTER
        ) {
          groupedAsrModels[providerName] = sortModelsByCatalog(
            models,
            langbotModelMetadata,
          );
        }
      }

      return (
        <div className="w-full min-w-0">
          <Select
            value={field.value || '__none__'}
            onValueChange={(v) => field.onChange(v === '__none__' ? '' : v)}
          >
            <SelectTrigger className={MODEL_SELECT_TRIGGER_CLASS}>
              <SelectValue placeholder={t('models.asr')} />
            </SelectTrigger>
            <SelectContent className={MODEL_SELECT_MENU_CLASS}>
              <SelectItem value="__none__">{t('common.none')}</SelectItem>
              {Object.entries(groupedAsrModels).map(
                ([providerName, models]) => (
                  <SelectGroup key={providerName}>
                    <SelectLabel>{providerName}</SelectLabel>
                    {models.map((model) => (
                      <SelectItem
                        key={model.uuid}
                        value={model.uuid}
                        className={MODEL_SELECT_ITEM_CLASS}
                      >
                        {renderModelOption(model)}
                      </SelectItem>
                    ))}
                  </SelectGroup>
                ),
              )}
            </SelectContent>
          </Select>
        </div>
      );

    case DynamicFormItemType.TTS_MODEL_SELECTOR:
      const groupedTtsModels = ttsModels.reduce(
        (acc, model) => {
          const providerName = model.provider?.name || 'Unknown';
          if (!acc[providerName]) acc[providerName] = [];
          acc[providerName].push(model);
          return acc;
        },
        {} as Record<string, TTSModel[]>,
      );
      for (const [providerName, models] of Object.entries(groupedTtsModels)) {
        if (
          models[0]?.provider?.requester === LANGBOT_MODELS_PROVIDER_REQUESTER
        ) {
          groupedTtsModels[providerName] = sortModelsByCatalog(
            models,
            langbotModelMetadata,
          );
        }
      }

      return (
        <div className="w-full min-w-0">
          <Select
            value={field.value || '__none__'}
            onValueChange={(v) => field.onChange(v === '__none__' ? '' : v)}
          >
            <SelectTrigger className={MODEL_SELECT_TRIGGER_CLASS}>
              <SelectValue placeholder={t('models.tts')} />
            </SelectTrigger>
            <SelectContent className={MODEL_SELECT_MENU_CLASS}>
              <SelectItem value="__none__">{t('common.none')}</SelectItem>
              {Object.entries(groupedTtsModels).map(
                ([providerName, models]) => (
                  <SelectGroup key={providerName}>
                    <SelectLabel>{providerName}</SelectLabel>
                    {models.map((model) => (
                      <SelectItem
                        key={model.uuid}
                        value={model.uuid}
                        className={MODEL_SELECT_ITEM_CLASS}
                      >
                        {renderModelOption(model)}
                      </SelectItem>
                    ))}
                  </SelectGroup>
                ),
              )}
            </SelectContent>
          </Select>
        </div>
      );

    case DynamicFormItemType.MODEL_FALLBACK_SELECTOR: {
      // Separate space models from regular models
      const fbSpaceModels = sortModelsByCatalog(
        llmModels.filter(
          (m) => m.provider?.requester === LANGBOT_MODELS_PROVIDER_REQUESTER,
        ),
        langbotModelMetadata,
      );
      const fbRegularModels = llmModels.filter(
        (m) => m.provider?.requester !== LANGBOT_MODELS_PROVIDER_REQUESTER,
      );

      // Group regular models by provider
      const groupedModelsForFallback = fbRegularModels.reduce(
        (acc, model) => {
          const providerName =
            model.provider?.name || model.provider?.requester || 'Unknown';
          if (!acc[providerName]) acc[providerName] = [];
          acc[providerName].push(model);
          return acc;
        },
        {} as Record<string, LLMModel[]>,
      );

      // Group space models by provider (for logged-in users)
      const fbGroupedSpaceModels = fbSpaceModels.reduce(
        (acc, model) => {
          const providerName =
            model.provider?.name || model.provider?.requester || 'Unknown';
          if (!acc[providerName]) acc[providerName] = [];
          acc[providerName].push(model);
          return acc;
        },
        {} as Record<string, LLMModel[]>,
      );

      // Hardcoded preview model names for CTA
      const fbPreviewModelNames = [
        'gpt-4o',
        'claude-sonnet-4-20250514',
        'deepseek-chat',
        'gemini-2.5-flash',
        'qwen-plus',
      ];

      const rawModelValue = field.value;
      const modelValue: {
        primary: string;
        fallbacks: string[];
        reasoning: Record<string, ReasoningLevel>;
      } =
        rawModelValue != null &&
        typeof rawModelValue === 'object' &&
        !Array.isArray(rawModelValue)
          ? {
              primary:
                typeof (rawModelValue as Record<string, unknown>).primary ===
                'string'
                  ? ((rawModelValue as Record<string, unknown>)
                      .primary as string)
                  : '',
              fallbacks: Array.isArray(
                (rawModelValue as Record<string, unknown>).fallbacks,
              )
                ? (
                    (rawModelValue as Record<string, unknown>)
                      .fallbacks as unknown[]
                  ).filter((v): v is string => typeof v === 'string')
                : [],
              reasoning:
                (rawModelValue as Record<string, unknown>).reasoning != null &&
                typeof (rawModelValue as Record<string, unknown>).reasoning ===
                  'object' &&
                !Array.isArray(
                  (rawModelValue as Record<string, unknown>).reasoning,
                )
                  ? (Object.fromEntries(
                      Object.entries(
                        (rawModelValue as Record<string, unknown>)
                          .reasoning as Record<string, unknown>,
                      ).filter(
                        (entry): entry is [string, ReasoningLevel] =>
                          typeof entry[1] === 'string' &&
                          REASONING_LEVELS.includes(entry[1] as ReasoningLevel),
                      ),
                    ) as Record<string, ReasoningLevel>)
                  : {},
            }
          : {
              primary: typeof rawModelValue === 'string' ? rawModelValue : '',
              fallbacks: [],
              reasoning: {},
            };

      const renderModelSelect = (
        value: string,
        onChange: (val: string) => void,
        placeholder: string,
      ) => (
        <Select value={value} onValueChange={onChange}>
          <SelectTrigger className={MODEL_SELECT_TRIGGER_CLASS}>
            <SelectValue placeholder={placeholder} />
          </SelectTrigger>
          <SelectContent className={MODEL_SELECT_MENU_CLASS}>
            {Object.entries(groupedModelsForFallback).map(
              ([providerName, models]) => (
                <SelectGroup key={providerName}>
                  <SelectLabel>{providerName}</SelectLabel>
                  {models.map((model) => (
                    <SelectItem
                      key={model.uuid}
                      value={model.uuid}
                      className={MODEL_SELECT_ITEM_CLASS}
                    >
                      {renderModelOption(model)}
                    </SelectItem>
                  ))}
                </SelectGroup>
              ),
            )}
            {/* Space models section */}
            {showSpaceLoginCTA ? (
              <SelectGroup>
                <SelectLabel>
                  <span className="inline-flex items-center gap-1.5">
                    <Sparkles className="h-3.5 w-3.5 text-purple-500" />
                    {t('models.langbotModels')}
                    <Tooltip>
                      <TooltipTrigger
                        asChild
                        onMouseDown={(e) => e.preventDefault()}
                      >
                        <Info className="h-3 w-3 text-muted-foreground cursor-help" />
                      </TooltipTrigger>
                      <TooltipContent side="top" className="max-w-[240px]">
                        {t('models.spaceTrialTooltip')}
                      </TooltipContent>
                    </Tooltip>
                  </span>
                </SelectLabel>
                <div
                  className="relative"
                  onMouseDown={(e) => e.preventDefault()}
                >
                  {/* Preview models (first 3 visible, rest blurred) */}
                  {(fbSpaceModels.length > 0
                    ? fbSpaceModels.map((m) => m.name)
                    : fbPreviewModelNames
                  )
                    .slice(0, 3)
                    .map((name) => (
                      <div
                        key={name}
                        className="relative flex w-full cursor-default select-none items-center rounded-sm py-1.5 pl-8 pr-2 text-sm text-muted-foreground/60"
                      >
                        {name}
                      </div>
                    ))}
                  {/* Blurred remaining models with login overlay */}
                  <div className="relative min-h-10">
                    <div
                      className="select-none overflow-hidden"
                      style={{ maxHeight: '3rem' }}
                    >
                      {(fbSpaceModels.length > 0
                        ? fbSpaceModels.map((m) => m.name)
                        : fbPreviewModelNames
                      )
                        .slice(3)
                        .map((name) => (
                          <div
                            key={name}
                            className="flex w-full items-center py-1.5 pl-8 pr-2 text-sm text-muted-foreground/40 blur-[2px]"
                          >
                            {name}
                          </div>
                        ))}
                    </div>
                    {/* Login overlay */}
                    <div className="absolute inset-0 flex items-center justify-center bg-gradient-to-b from-transparent to-background/80">
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        className="h-7 text-xs px-3 gap-1.5 shadow-sm"
                        onMouseDown={(e) => {
                          e.preventDefault();
                          e.stopPropagation();
                          handleSpaceLogin();
                        }}
                      >
                        <Sparkles className="h-3 w-3" />
                        {t('models.unlockModels')}
                      </Button>
                    </div>
                  </div>
                </div>
              </SelectGroup>
            ) : !systemInfo.disable_models_service ? (
              // User is logged into Space — show space models normally
              Object.entries(fbGroupedSpaceModels).map(
                ([providerName, models]) => (
                  <SelectGroup key={providerName}>
                    <SelectLabel>
                      <span className="inline-flex items-center gap-1.5">
                        <Sparkles className="h-3.5 w-3.5 text-purple-500" />
                        {providerName}
                      </span>
                    </SelectLabel>
                    {models.map((model) => (
                      <SelectItem
                        key={model.uuid}
                        value={model.uuid}
                        className={MODEL_SELECT_ITEM_CLASS}
                      >
                        {renderModelOption(model)}
                      </SelectItem>
                    ))}
                  </SelectGroup>
                ),
              )
            ) : null}
          </SelectContent>
        </Select>
      );

      const updateValue = (patch: Partial<typeof modelValue>) => {
        field.onChange({ ...modelValue, ...patch });
      };

      const updateModelReasoning = (
        modelUuid: string,
        level: ReasoningLevel,
      ) => {
        if (!modelUuid) return;
        const updated = { ...modelValue.reasoning };
        updated[modelUuid] = level;
        updateValue({ reasoning: updated });
      };

      const replaceModel = (
        currentUuid: string,
        nextUuid: string,
        patch: Partial<typeof modelValue>,
      ) => {
        const nextValue = { ...modelValue, ...patch };
        const updatedReasoning = { ...modelValue.reasoning };
        const currentModelStillSelected =
          nextValue.primary === currentUuid ||
          nextValue.fallbacks.includes(currentUuid);
        if (
          currentUuid &&
          currentUuid !== nextUuid &&
          !currentModelStillSelected
        ) {
          delete updatedReasoning[currentUuid];
        }
        updateValue({ ...nextValue, reasoning: updatedReasoning });
      };

      const renderReasoningPicker = (modelUuid: string) => {
        if (!modelUuid) return null;
        const model = llmModels.find(
          (candidate) => candidate.uuid === modelUuid,
        );
        if (!hasModelReasoningAbility(model)) return null;
        const currentLevel =
          modelValue.reasoning[modelUuid] || 'provider_default';
        const availableLevels = model?.reasoning_capabilities?.levels || [
          'provider_default',
        ];
        const levels = REASONING_LEVELS.filter(
          (level) => availableLevels.includes(level) || level === currentLevel,
        );

        return (
          <ReasoningLevelPicker
            value={currentLevel}
            levels={levels}
            onChange={(level) => updateModelReasoning(modelUuid, level)}
          />
        );
      };

      const addFallbackModel = () => {
        updateValue({ fallbacks: [...modelValue.fallbacks, ''] });
      };

      const updateFallbackModel = (index: number, value: string) => {
        const updated = [...modelValue.fallbacks];
        const currentUuid = updated[index];
        updated[index] = value;
        replaceModel(currentUuid, value, { fallbacks: updated });
      };

      const removeFallbackModel = (index: number) => {
        const updated = [...modelValue.fallbacks];
        const removedUuid = updated[index];
        updated.splice(index, 1);
        replaceModel(removedUuid, '', { fallbacks: updated });
      };

      const moveFallbackModel = (index: number, direction: 'up' | 'down') => {
        const updated = [...modelValue.fallbacks];
        const newIndex = direction === 'up' ? index - 1 : index + 1;
        if (newIndex < 0 || newIndex >= updated.length) return;
        [updated[index], updated[newIndex]] = [
          updated[newIndex],
          updated[index],
        ];
        updateValue({ fallbacks: updated });
      };

      return (
        <div
          data-model-group=""
          className="@container/choices w-full min-w-0 space-y-3"
        >
          {/* Primary model selector */}
          <div>
            <p className="text-xs text-muted-foreground mb-1">
              {t('models.fallback.primary')}
            </p>
            <div
              data-model-row="primary"
              className="flex min-w-0 items-start gap-1.5"
            >
              <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
                <div className="min-w-0 flex-[1_1_20rem] @max-xl/choices:basis-full">
                  {renderModelSelect(
                    modelValue.primary,
                    (val) =>
                      replaceModel(modelValue.primary, val, { primary: val }),
                    t('models.selectModel'),
                  )}
                </div>
                {renderReasoningPicker(modelValue.primary)}
              </div>
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    aria-label={t('models.title')}
                    className="size-10 shrink-0"
                    onClick={() => setModelsDialogOpen(true)}
                  >
                    <Settings className="h-4 w-4 text-muted-foreground" />
                  </Button>
                </TooltipTrigger>
                <TooltipContent side="right">
                  {t('models.title')}
                </TooltipContent>
              </Tooltip>
              <SettingsDialog
                open={modelsDialogOpen}
                onOpenChange={handleModelsDialogChange}
                section={settingsSection}
                onSectionChange={setSettingsSection}
              />
            </div>
          </div>

          {/* Fallback models */}
          {modelValue.fallbacks.length > 0 && (
            <div className="min-w-0 space-y-2">
              <p className="text-xs text-muted-foreground">
                {t('models.fallback.fallbackList')}
              </p>
              {modelValue.fallbacks.map((fbUuid: string, index: number) => (
                <div
                  key={index}
                  data-model-row="fallback"
                  className="flex min-w-0 flex-wrap items-start gap-1.5"
                >
                  <span className="flex min-h-10 w-4 shrink-0 items-center text-xs text-muted-foreground">
                    {index + 1}.
                  </span>
                  <div className="min-w-0 flex-[1_1_20rem] @max-xl/choices:basis-[calc(100%-1.375rem)]">
                    {renderModelSelect(
                      fbUuid,
                      (val) => updateFallbackModel(index, val),
                      t('models.selectModel'),
                    )}
                  </div>
                  {renderReasoningPicker(fbUuid)}
                  <div className="ml-auto flex gap-1 shrink-0">
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      className="h-8 w-8 p-0"
                      onClick={() => moveFallbackModel(index, 'up')}
                      disabled={index === 0}
                    >
                      ↑
                    </Button>
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      className="h-8 w-8 p-0"
                      onClick={() => moveFallbackModel(index, 'down')}
                      disabled={index === modelValue.fallbacks.length - 1}
                    >
                      ↓
                    </Button>
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon"
                      aria-label={t('common.delete')}
                      className="h-8 w-8 text-muted-foreground hover:text-destructive"
                      onClick={() => removeFallbackModel(index)}
                    >
                      <Trash2 className="size-4" />
                    </Button>
                  </div>
                </div>
              ))}
            </div>
          )}

          {/* Add fallback button */}
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="w-full border-dashed text-muted-foreground hover:text-foreground"
            onClick={addFallbackModel}
          >
            <Plus className="size-4 mr-1.5" />
            {t('models.fallback.addFallback')}
          </Button>
        </div>
      );
    }

    case DynamicFormItemType.KNOWLEDGE_BASE_SELECTOR:
      // Group KBs by Knowledge Engine name
      const validKnowledgeBases = knowledgeBases.filter(hasUsableUuid);
      const kbsByEngine = validKnowledgeBases.reduce(
        (acc, kb) => {
          const engineName = kb.knowledge_engine?.name
            ? extractI18nObject(kb.knowledge_engine.name)
            : t('knowledge.unknownEngine');
          if (!acc[engineName]) {
            acc[engineName] = [];
          }
          acc[engineName].push(kb);
          return acc;
        },
        {} as Record<string, typeof validKnowledgeBases>,
      );

      return (
        <Select value={field.value} onValueChange={field.onChange}>
          <SelectTrigger className={MODEL_SELECT_TRIGGER_CLASS}>
            {field.value && field.value !== '__none__' ? (
              (() => {
                const selectedKb = validKnowledgeBases.find(
                  (kb) => kb.uuid === field.value,
                );
                return (
                  <KnowledgeBaseOption
                    base={selectedKb ?? { name: field.value }}
                  />
                );
              })()
            ) : (
              <SelectValue placeholder={t('knowledge.selectKnowledgeBase')} />
            )}
          </SelectTrigger>
          <SelectContent>
            <SelectGroup>
              <SelectItem value="__none__">{t('knowledge.empty')}</SelectItem>
            </SelectGroup>

            {Object.entries(kbsByEngine).map(([engineName, kbs]) => (
              <SelectGroup key={engineName}>
                <SelectLabel className="wrap-anywhere">
                  {engineName}
                </SelectLabel>
                {kbs.map((base) => (
                  <SelectItem
                    key={base.uuid}
                    value={base.uuid}
                    className="[&_.truncate]:whitespace-normal [&_.truncate]:wrap-anywhere"
                  >
                    <KnowledgeBaseOption base={base} />
                  </SelectItem>
                ))}
              </SelectGroup>
            ))}
          </SelectContent>
        </Select>
      );

    case DynamicFormItemType.KNOWLEDGE_BASE_MULTI_SELECTOR:
      // Group KBs by Knowledge Engine name for multi-selector
      const validMultiKnowledgeBases = knowledgeBases.filter(hasUsableUuid);
      const multiKbsByEngine = validMultiKnowledgeBases.reduce(
        (acc, kb) => {
          const engineName = kb.knowledge_engine?.name
            ? extractI18nObject(kb.knowledge_engine.name)
            : t('knowledge.unknownEngine');
          if (!acc[engineName]) {
            acc[engineName] = [];
          }
          acc[engineName].push(kb);
          return acc;
        },
        {} as Record<string, typeof validMultiKnowledgeBases>,
      );

      return (
        <>
          <div className="min-w-0 space-y-2">
            {field.value && field.value.length > 0 ? (
              <div className="min-w-0 space-y-2">
                {field.value.map((kbId: string) => {
                  const currentKb = validMultiKnowledgeBases.find(
                    (base) => base.uuid === kbId,
                  );
                  if (!currentKb) return null;

                  return (
                    <div
                      key={kbId}
                      className="flex min-w-0 items-center justify-between rounded-xl border border-transparent bg-muted/60 p-3 hover:border-input hover:bg-accent"
                    >
                      <div className="flex min-w-0 flex-1 items-center gap-2">
                        <div className="flex-1 min-w-0">
                          <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-sm font-medium">
                            {currentKb.emoji && (
                              <span className="text-sm shrink-0">
                                {currentKb.emoji}
                              </span>
                            )}
                            <span className="min-w-0 wrap-anywhere">
                              {currentKb.name}
                            </span>
                            {currentKb.knowledge_engine?.name && (
                              <Badge
                                variant="outline"
                                className="max-w-full whitespace-normal wrap-anywhere"
                              >
                                {extractI18nObject(
                                  currentKb.knowledge_engine.name,
                                )}
                              </Badge>
                            )}
                          </div>
                          {currentKb.description && (
                            <div className="mt-1 text-sm wrap-anywhere text-muted-foreground">
                              {currentKb.description}
                            </div>
                          )}
                        </div>
                      </div>
                      <Button
                        type="button"
                        variant="ghost"
                        aria-label={t('sessionSelector.remove', {
                          value: currentKb.name,
                        })}
                        size="icon"
                        onClick={() => {
                          const newValue = field.value.filter(
                            (id: string) => id !== kbId,
                          );
                          field.onChange(newValue);
                        }}
                      >
                        <X className="h-4 w-4" />
                      </Button>
                    </div>
                  );
                })}
              </div>
            ) : (
              <div className="flex h-32 items-center justify-center rounded-xl bg-muted/50">
                <p className="text-sm text-muted-foreground">
                  {t('knowledge.noKnowledgeBaseSelected')}
                </p>
              </div>
            )}
          </div>

          <Button
            type="button"
            onClick={() => {
              setTempSelectedKBIds(field.value || []);
              setKbDialogOpen(true);
            }}
            variant="outline"
            className="mt-2 w-full"
          >
            <Plus className="mr-2 h-4 w-4" />
            {t('knowledge.addKnowledgeBase')}
          </Button>

          {/* Knowledge Base Selection Dialog */}
          <Dialog open={kbDialogOpen} onOpenChange={setKbDialogOpen}>
            <DialogContent className="flex max-h-[80dvh] w-[calc(100%-2rem)] flex-col overflow-hidden p-4 sm:max-w-2xl sm:p-6">
              <DialogHeader>
                <DialogTitle>{t('knowledge.selectKnowledgeBases')}</DialogTitle>
              </DialogHeader>
              <div className="flex-1 overflow-y-auto space-y-4 pr-2">
                {validMultiKnowledgeBases.length === 0 && (
                  <p
                    role="status"
                    className="rounded-(--lb-radius-button) bg-muted/60 px-4 py-5 text-sm leading-relaxed text-muted-foreground"
                  >
                    {knowledgeState === 'loading'
                      ? t('common.loading')
                      : knowledgeState === 'error'
                        ? t('common.loadFailedHint')
                        : t('workflows.knowledge.none')}
                  </p>
                )}
                {Object.entries(multiKbsByEngine).map(([engineName, kbs]) => (
                  <div key={engineName} className="space-y-2">
                    <div className="px-2 text-sm font-semibold wrap-anywhere text-muted-foreground">
                      {engineName}
                    </div>
                    {kbs.map((base) => {
                      const isSelected = tempSelectedKBIds.includes(base.uuid);
                      return (
                        <div
                          key={base.uuid}
                          className="flex items-center gap-3 rounded-xl border border-transparent bg-muted/60 p-3 hover:border-input hover:bg-accent cursor-pointer"
                          onClick={() => {
                            const kbId = base.uuid;
                            setTempSelectedKBIds((prev) =>
                              prev.includes(kbId)
                                ? prev.filter((id) => id !== kbId)
                                : [...prev, kbId],
                            );
                          }}
                        >
                          <Checkbox
                            checked={isSelected}
                            aria-label={base.name}
                          />
                          <div className="min-w-0 flex-1 wrap-anywhere">
                            <div className="flex items-center gap-2 text-sm font-medium">
                              {base.emoji && (
                                <span className="text-sm shrink-0">
                                  {base.emoji}
                                </span>
                              )}
                              {base.name}
                            </div>
                            {base.description && (
                              <div className="text-sm text-muted-foreground">
                                {base.description}
                              </div>
                            )}
                          </div>
                        </div>
                      );
                    })}
                  </div>
                ))}
              </div>
              <DialogFooter>
                <Button
                  variant="outline"
                  onClick={() => setKbDialogOpen(false)}
                >
                  {t('common.cancel')}
                </Button>
                <Button
                  disabled={validMultiKnowledgeBases.length === 0}
                  onClick={() => {
                    field.onChange(tempSelectedKBIds);
                    setKbDialogOpen(false);
                  }}
                >
                  {t('common.confirm')}
                </Button>
              </DialogFooter>
            </DialogContent>
          </Dialog>
        </>
      );

    case DynamicFormItemType.BOT_SELECTOR:
      return (
        <Select value={field.value} onValueChange={field.onChange}>
          <SelectTrigger className={MODEL_SELECT_TRIGGER_CLASS}>
            <SelectValue placeholder={t('bots.selectBot')} />
          </SelectTrigger>
          <SelectContent>
            <SelectGroup>
              {bots.filter(hasUsableUuid).map((bot) => (
                <SelectItem
                  key={bot.uuid}
                  value={bot.uuid}
                  className="[&_.truncate]:whitespace-normal [&_.truncate]:wrap-anywhere"
                >
                  <BotOption bot={bot} />
                </SelectItem>
              ))}
            </SelectGroup>
          </SelectContent>
        </Select>
      );

    case DynamicFormItemType.SESSION_SELECTOR:
    case DynamicFormItemType.SESSION_MULTI_SELECTOR: {
      // ``bot_field`` names a bot-selector in this form; until a bot is
      // chosen there, chats of every bot are offered, grouped by bot.
      const boundBot = config.bot_field
        ? formValues?.[config.bot_field]
        : undefined;
      const rules = {
        botUuids: typeof boundBot === 'string' && boundBot ? [boundBot] : [],
        types: config.session_types,
        allowWildcard: config.allow_wildcard === true,
      };
      return config.type === DynamicFormItemType.SESSION_SELECTOR ? (
        <SessionSelector
          {...rules}
          value={typeof field.value === 'string' ? field.value : ''}
          onChange={(value) => field.onChange(value)}
          ariaLabel={extractI18nObject(config.label)}
        />
      ) : (
        <SessionMultiSelector
          {...rules}
          value={
            Array.isArray(field.value)
              ? field.value.filter(
                  (item: unknown): item is string => typeof item === 'string',
                )
              : []
          }
          onChange={(value) => field.onChange(value)}
        />
      );
    }

    case DynamicFormItemType.TOOLS_SELECTOR:
      return (
        <>
          <div className="min-w-0 space-y-2">
            {field.value && field.value.length > 0 ? (
              <div className="min-w-0 space-y-2">
                {field.value.map((toolName: string) => {
                  const currentTool = tools.find(
                    (tool) => tool.name === toolName,
                  );

                  return (
                    <div
                      key={toolName}
                      className="flex min-w-0 items-center justify-between rounded-xl border border-transparent bg-muted/60 p-3 hover:border-input hover:bg-accent"
                    >
                      <div className="flex min-w-0 flex-1 items-center gap-2">
                        <Wrench className="h-4 w-4 shrink-0 text-muted-foreground" />
                        <div className="flex-1 min-w-0">
                          <div className="text-sm font-medium wrap-anywhere">
                            {toolName}
                          </div>
                          {currentTool?.human_desc && (
                            <div className="text-sm text-muted-foreground truncate">
                              {currentTool.human_desc}
                            </div>
                          )}
                        </div>
                      </div>
                      <Button
                        type="button"
                        variant="ghost"
                        aria-label={t('sessionSelector.remove', {
                          value: toolName,
                        })}
                        size="icon"
                        onClick={() => {
                          const newValue = field.value.filter(
                            (name: string) => name !== toolName,
                          );
                          field.onChange(newValue);
                        }}
                      >
                        <X className="h-4 w-4" />
                      </Button>
                    </div>
                  );
                })}
              </div>
            ) : (
              <div className="flex h-32 items-center justify-center rounded-xl bg-muted/50">
                <p className="text-sm text-muted-foreground">
                  {t('pipelines.runner.noToolsSelected')}
                </p>
              </div>
            )}
          </div>

          <Button
            type="button"
            onClick={() => {
              setTempSelectedToolNames(field.value || []);
              setToolsDialogOpen(true);
            }}
            variant="outline"
            className="mt-2 w-full"
          >
            <Plus className="mr-2 h-4 w-4" />
            {t('pipelines.runner.editTools')}
          </Button>

          <Dialog open={toolsDialogOpen} onOpenChange={setToolsDialogOpen}>
            <DialogContent className="flex max-h-[80dvh] w-[calc(100%-2rem)] flex-col overflow-hidden p-4 sm:max-w-2xl sm:p-6">
              <DialogHeader>
                <DialogTitle>{t('pipelines.runner.selectTools')}</DialogTitle>
              </DialogHeader>
              <div className="flex-1 overflow-y-auto pr-2">
                <ToolGroupChecklist
                  tools={tools}
                  value={tempSelectedToolNames}
                  onChange={setTempSelectedToolNames}
                  emptyText={t('mcp.noToolsFound')}
                />
              </div>
              <DialogFooter>
                <Button
                  variant="outline"
                  onClick={() => setToolsDialogOpen(false)}
                >
                  {t('common.cancel')}
                </Button>
                <Button
                  onClick={() => {
                    field.onChange(tempSelectedToolNames);
                    setToolsDialogOpen(false);
                  }}
                >
                  {t('common.confirm')}
                </Button>
              </DialogFooter>
            </DialogContent>
          </Dialog>
        </>
      );

    case DynamicFormItemType.RICH_TOOLS_SELECTOR:
      return (
        <ToolResourceSelectors
          mode="tools"
          pipelineId={systemContext?.pipeline_id as string | undefined}
          value={{
            ...(formValues || {}),
            [field.name]: field.value,
          }}
          onChange={handleCompositePatch}
        />
      );

    case DynamicFormItemType.RESOURCES_SELECTOR:
      return (
        <ToolResourceSelectors
          mode="resources"
          pipelineId={systemContext?.pipeline_id as string | undefined}
          value={{
            ...(formValues || {}),
            [field.name]: field.value,
          }}
          onChange={handleCompositePatch}
        />
      );

    case DynamicFormItemType.PROMPT_EDITOR: {
      if (!isSimplePrompt(field.value)) {
        return <StructuredFieldEditor field={field} prompt />;
      }
      // Guard: field.value may be undefined when the form resets or
      // initialValues haven't propagated yet. Fall back to a default
      // single system-prompt entry to prevent the .map() crash.
      const promptItems: { role: string; content: string }[] = Array.isArray(
        field.value,
      )
        ? field.value
        : [{ role: 'system', content: '' }];
      const promptLibraryKind = systemContext?.prompt_library_kind;
      return (
        <div className="min-w-0 space-y-2">
          {(promptLibraryKind === 'messaging' ||
            promptLibraryKind === 'agent') && (
            <PromptLibraryToolbar
              kind={promptLibraryKind}
              value={promptItems}
              onChange={(messages) => field.onChange(messages)}
            />
          )}
          {promptItems.map((item, index) => {
            if (index === 0 && systemContext?.edit_instructions) {
              return (
                <InstructionEditor
                  key={index}
                  value={item.content}
                  onChange={(content) =>
                    field.onChange([
                      { ...item, content },
                      ...promptItems.slice(1),
                    ])
                  }
                  onBlur={field.onBlur}
                />
              );
            }
            return (
              <div
                key={index}
                className="grid min-w-0 grid-cols-[minmax(0,1fr)_auto] items-center gap-2 sm:flex"
              >
                {/* 角色选择 */}
                {index === 0 ? (
                  <div className="col-span-2 w-full shrink-0 rounded-(--lb-radius-button) bg-muted px-3 py-2 text-muted-foreground sm:w-[120px]">
                    system
                  </div>
                ) : (
                  <Select
                    value={item.role}
                    onValueChange={(value) => {
                      const newValue = [...(field.value ?? promptItems)];
                      newValue[index] = { ...newValue[index], role: value };
                      field.onChange(newValue);
                    }}
                  >
                    <SelectTrigger className="w-[120px] bg-background">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectGroup>
                        <SelectItem value="user">user</SelectItem>
                        <SelectItem value="assistant">assistant</SelectItem>
                      </SelectGroup>
                    </SelectContent>
                  </Select>
                )}
                {/* 内容输入 */}
                <Textarea
                  className="col-span-2 min-h-20 w-full min-w-0 flex-1 resize-y overflow-x-hidden break-all sm:w-[300px]"
                  value={item.content ?? ''}
                  onChange={(e) => {
                    const newValue = [...(field.value ?? promptItems)];
                    newValue[index] = {
                      ...newValue[index],
                      content: e.target.value,
                    };
                    field.onChange(newValue);
                  }}
                />
                {/* 删除按钮，第一轮不显示 */}
                {index !== 0 && (
                  <button
                    type="button"
                    aria-label={t('common.delete')}
                    className="col-start-2 row-start-1 rounded-lg p-2 text-muted-foreground hover:bg-destructive/10 hover:text-destructive"
                    onClick={() => {
                      const newValue = (field.value ?? promptItems).filter(
                        (_: any, i: number) => i !== index,
                      );
                      field.onChange(newValue);
                    }}
                  >
                    <Trash2 className="size-4" />
                  </button>
                )}
              </div>
            );
          })}
          <Button
            type="button"
            variant="outline"
            onClick={() => {
              field.onChange([
                ...(field.value ?? promptItems),
                { role: 'user', content: '' },
              ]);
            }}
          >
            {t('common.addRound')}
          </Button>
        </div>
      );
    }

    case DynamicFormItemType.FILE:
      return (
        <div className="space-y-2">
          {field.value && (field.value as IFileConfig).file_key ? (
            <Card className="min-w-0 max-w-full overflow-hidden rounded-lg bg-muted/40 py-2.5">
              <CardContent className="flex items-center gap-3 p-0 px-4 min-w-0">
                <div className="flex-1 min-w-0 overflow-hidden">
                  <div
                    className="text-sm font-medium truncate"
                    title={(field.value as IFileConfig).file_key}
                  >
                    {(field.value as IFileConfig).file_key}
                  </div>
                  <div className="text-xs text-muted-foreground truncate">
                    {(field.value as IFileConfig).mimetype}
                  </div>
                </div>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="flex-shrink-0 h-8 w-8 p-0"
                  onClick={(e) => {
                    e.preventDefault();
                    e.stopPropagation();
                    field.onChange(null);
                  }}
                  title={t('common.delete')}
                >
                  <Trash2 className="w-4 h-4 text-destructive" />
                </Button>
              </CardContent>
            </Card>
          ) : (
            <div className="relative">
              <input
                type="file"
                accept={config.accept}
                disabled={uploading}
                onChange={async (e) => {
                  const file = e.target.files?.[0];
                  if (file) {
                    const fileConfig = await handleFileUpload(file);
                    if (fileConfig) {
                      field.onChange(fileConfig);
                    }
                  }
                  e.target.value = '';
                }}
                className="hidden"
                id={`file-input-${config.name}`}
              />
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={uploading}
                onClick={() =>
                  document.getElementById(`file-input-${config.name}`)?.click()
                }
              >
                <Plus className="w-4 h-4 mr-2" />
                {uploading
                  ? t('plugins.fileUpload.uploading')
                  : t('plugins.fileUpload.chooseFile')}
              </Button>
            </div>
          )}
        </div>
      );

    case DynamicFormItemType.FILE_ARRAY:
      return (
        <div className="space-y-2">
          {(field.value as IFileConfig[])?.map(
            (fileConfig: IFileConfig, index: number) => (
              <Card
                key={index}
                className="min-w-0 max-w-full overflow-hidden rounded-lg bg-muted/40 py-2.5"
              >
                <CardContent className="flex items-center gap-3 p-0 px-4 min-w-0">
                  <div className="flex-1 min-w-0 overflow-hidden">
                    <div
                      className="text-sm font-medium truncate"
                      title={fileConfig.file_key}
                    >
                      {fileConfig.file_key}
                    </div>
                    <div className="text-xs text-muted-foreground truncate">
                      {fileConfig.mimetype}
                    </div>
                  </div>
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    className="flex-shrink-0 h-8 w-8 p-0"
                    onClick={(e) => {
                      e.preventDefault();
                      e.stopPropagation();
                      const newValue = (field.value as IFileConfig[]).filter(
                        (_: IFileConfig, i: number) => i !== index,
                      );
                      field.onChange(newValue);
                    }}
                    title={t('common.delete')}
                  >
                    <Trash2 className="w-4 h-4 text-destructive" />
                  </Button>
                </CardContent>
              </Card>
            ),
          )}
          <div className="relative">
            <input
              type="file"
              accept={config.accept}
              disabled={uploading}
              onChange={async (e) => {
                const file = e.target.files?.[0];
                if (file) {
                  const fileConfig = await handleFileUpload(file);
                  if (fileConfig) {
                    field.onChange([...(field.value || []), fileConfig]);
                  }
                }
                e.target.value = '';
              }}
              className="hidden"
              id={`file-array-input-${config.name}`}
            />
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={uploading}
              onClick={() =>
                document
                  .getElementById(`file-array-input-${config.name}`)
                  ?.click()
              }
            >
              <Plus className="w-4 h-4 mr-2" />
              {uploading
                ? t('plugins.fileUpload.uploading')
                : t('plugins.fileUpload.addFile')}
            </Button>
          </div>
        </div>
      );

    default:
      return <Input {...field} />;
  }
}
