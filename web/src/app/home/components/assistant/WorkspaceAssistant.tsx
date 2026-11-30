import { useEffect, useId, useRef, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import {
  ChevronDown,
  CircleAlert,
  LoaderCircle,
  Plus,
  Send,
  Square,
} from 'lucide-react';
import QrCodeLoginDialog, {
  QrLoginPlatform,
} from '../qrcode-login/QrCodeLoginDialog';
import {
  RiSparkling2Line,
  RiArrowUpSLine,
  RiCompass3Line,
  RiMagicLine,
  RiArrowRightUpLine,
} from '@remixicon/react';
import styles from './workspace-assistant.module.css';
import { useTranslation } from 'react-i18next';
import '@/styles/github-markdown.css';
import {
  backendClient,
  systemInfo,
  useCurrentWorkspace,
  userInfo,
} from '@/app/infra/http';
import { toast } from 'sonner';
import { httpClient } from '@/app/infra/http/HttpClient';
import { MODEL_CONFIGURATION_CHANGED } from '@/app/infra/http/modelConfigEvents';
import SettingsDialog, {
  SettingsSection,
} from '../settings-dialog/SettingsDialog';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Card,
  CardContent,
  CardFooter,
  CardHeader,
  CardTitle,
} from '@/components/ui/card';
import { Textarea } from '@/components/ui/textarea';
import { useLocation, useNavigate } from 'react-router-dom';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import DynamicFormItemComponent from '../dynamic-form/DynamicFormItemComponent';
import { DynamicFormItemType } from '@/app/infra/entities/form/dynamic';
import { extractI18nObject } from '@/i18n/I18nProvider';
import type { I18nObject } from '@/app/infra/entities/common';
import {
  CallArguments,
  WorkflowPreview,
  type WorkflowPreviewData,
} from './AssistantApproval';
import AssistantPlan from './AssistantPlan';
import { type AssistantTool, useToolLabel } from './AssistantToolResult';
import AssistantTurn from './AssistantTurn';
import { onAskAssistant } from './assistant-bridge';
import PageChip, { useMessagePage } from './PageChip';
import type { Conversation } from './types';
import { useAssistantChanges } from './useAssistantChanges';
import { VIEWER_ID, useAssistantView } from './useAssistantView';
import { applyDraft, clearDraft, type DraftChanges } from './workflow-draft';
import { LANGBOT_MODELS_PROVIDER_REQUESTER } from '../models-dialog/types';

type ModelRef = { uuid: string; name?: string };

export default function WorkspaceAssistant() {
  const workspace = useCurrentWorkspace();
  if (
    !workspace?.permissions.includes('runtime.operate') ||
    !userInfo?.account_uuid
  )
    return null;
  const identity = `${workspace.workspace.uuid}:${userInfo.account_uuid}`;
  return (
    <AssistantEntry
      key={identity}
      storageKey={`langbot-assistant:${identity}`}
    />
  );
}

function AssistantEntry({ storageKey }: { storageKey: string }) {
  const { t } = useTranslation();
  const [available, setAvailable] = useState<boolean | null>(null);
  const [models, setModels] = useState<ModelRef[]>([]);
  const [localModel, setLocalModel] = useState<ModelRef | undefined>();
  const [failed, setFailed] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [section, setSection] = useState<SettingsSection>('models');
  const [loginBusy, setLoginBusy] = useState(false);
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    let active = true;
    let latestCheck = 0;
    async function check() {
      const currentCheck = ++latestCheck;
      try {
        const { models } = await backendClient.getProviderLLMModels();
        if (active && currentCheck === latestCheck) {
          const usableModels = models.filter(
            (model) =>
              !!model.uuid?.trim() &&
              model.abilities?.includes('func_call') &&
              (model.provider?.requester !==
                LANGBOT_MODELS_PROVIDER_REQUESTER ||
                (userInfo?.account_type === 'space' &&
                  !systemInfo.disable_models_service)),
          );
          setAvailable(usableModels.length > 0);
          setModels(usableModels.map(({ uuid, name }) => ({ uuid, name })));
          const firstLocalModel =
            userInfo?.account_type !== 'space' ? usableModels[0] : undefined;
          setLocalModel(
            firstLocalModel
              ? { uuid: firstLocalModel.uuid, name: firstLocalModel.name }
              : undefined,
          );
          setFailed(false);
        }
      } catch {
        if (active && currentCheck === latestCheck) setFailed(true);
      }
    }
    if (!settingsOpen) void check();
    window.addEventListener('focus', check);
    window.addEventListener(MODEL_CONFIGURATION_CHANGED, check);
    return () => {
      active = false;
      window.removeEventListener('focus', check);
      window.removeEventListener(MODEL_CONFIGURATION_CHANGED, check);
    };
  }, [settingsOpen, retry]);

  async function login() {
    setLoginBusy(true);
    try {
      const response = await httpClient.getSpaceBindAuthorizeUrl(
        `${window.location.origin}/auth/space/callback?mode=bind`,
      );
      window.location.href = response.authorize_url;
    } catch {
      toast.error(t('common.spaceLoginFailed'));
      setLoginBusy(false);
    }
  }

  return (
    <>
      <AssistantSessions
        storageKey={storageKey}
        canUseModels={available === true && !failed}
        models={models}
        initialModel={localModel}
        setup={
          <div className="mx-3 mb-[max(0.75rem,env(safe-area-inset-bottom))] shrink-0 border-t pt-3">
            <p
              className="text-[13px] leading-relaxed text-muted-foreground"
              role={failed ? 'alert' : undefined}
            >
              {t(
                failed
                  ? 'assistant.providerCheckFailed'
                  : available === null
                    ? 'assistant.preparing'
                    : 'assistant.setupRequired',
              )}
            </p>
            <div className="mt-2 flex flex-wrap gap-2">
              {failed ? (
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => setRetry((value) => value + 1)}
                >
                  {t('assistant.retrySetup')}
                </Button>
              ) : available === false ? (
                <>
                  <Button
                    size="sm"
                    disabled={loginBusy}
                    onClick={() => void login()}
                  >
                    {t('assistant.loginAccount')}
                  </Button>
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={() => {
                      setSection('models');
                      setSettingsOpen(true);
                    }}
                  >
                    {t('assistant.configureModels')}
                  </Button>
                </>
              ) : null}
            </div>
          </div>
        }
      />
      <SettingsDialog
        open={settingsOpen}
        onOpenChange={setSettingsOpen}
        section={section}
        onSectionChange={setSection}
      />
    </>
  );
}

type AssistantPanelProps = {
  storageKey: string;
  canUseModels: boolean;
  models: ModelRef[];
  initialModel?: ModelRef;
  setup: ReactNode;
};

function AssistantSessions(props: AssistantPanelProps) {
  const { storageKey } = props;
  const [version, setVersion] = useState(0);
  function select(id: string | null) {
    if (id) localStorage.setItem(storageKey, id);
    else localStorage.removeItem(storageKey);
    setVersion((value) => value + 1);
  }
  return <AssistantPanel key={version} {...props} onSelect={select} />;
}

function readStorage(key: string) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function writeStorage(key: string, value: string) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // The choice then lasts as long as the page.
  }
}

const ASSISTANT_HEIGHT_STORAGE_KEY = 'langbot-assistant-panel-height';
const ASSISTANT_POSITION_STORAGE_KEY = 'langbot-assistant-panel-position';
const ASSISTANT_OPEN_STORAGE_KEY = 'langbot-assistant-panel-open';

const QR_PLATFORMS = new Set<string>([
  'qqofficial',
  'feishu',
  'dingtalk',
  'weixin',
  'wecombot',
] satisfies QrLoginPlatform[]);

/** The way to scan in that an adapter itself declares; others are set up on their page. */
async function qrPlatformOf(
  adapter?: string,
): Promise<QrLoginPlatform | undefined> {
  if (!adapter) return undefined;
  const response = await backendClient.getAdapter(adapter);
  const platform = response.adapter.spec.config.find(
    (item) => item.type === DynamicFormItemType.QR_CODE_LOGIN,
  )?.login_platform;
  return platform && QR_PLATFORMS.has(platform)
    ? (platform as QrLoginPlatform)
    : undefined;
}

function AssistantPanel({
  storageKey,
  canUseModels,
  models,
  initialModel,
  setup,
  onSelect,
}: AssistantPanelProps & {
  onSelect: (id: string | null) => void;
}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { pathname, search } = useLocation();
  const toolLabel = useToolLabel();
  const initialModelUuid = initialModel?.uuid;
  const modelStorageKey = `${storageKey}:model`;
  const [open, setOpen] = useState(() => {
    try {
      return localStorage.getItem(ASSISTANT_OPEN_STORAGE_KEY) !== 'false';
    } catch {
      return true;
    }
  });
  useEffect(() => {
    try {
      localStorage.setItem(ASSISTANT_OPEN_STORAGE_KEY, String(open));
    } catch {
      // The panel remains usable when browser storage is unavailable.
    }
  }, [open]);
  const [closing, setClosing] = useState(false);

  const [qrDialogOpen, setQrDialogOpen] = useState(false);
  const [qrDialogPlatform, setQrDialogPlatform] =
    useState<QrLoginPlatform>('qqofficial');
  const [qrTargetBotId, setQrTargetBotId] = useState<string | null>(null);
  const [qrLoadingBotId, setQrLoadingBotId] = useState<string | null>(null);

  const handleStartQrLogin = async (botId: string) => {
    try {
      setQrLoadingBotId(botId);
      const res = await backendClient.getBot(botId);
      const adapter = res?.bot?.adapter;
      const platform = await qrPlatformOf(adapter);
      if (platform) {
        setQrDialogPlatform(platform);
        setQrTargetBotId(botId);
        setQrDialogOpen(true);
      } else {
        toast.info(t('assistant.openBotConfig'));
        navigate(`/home/bots?id=${botId}`);
      }
    } catch {
      navigate(`/home/bots?id=${botId}`);
    } finally {
      setQrLoadingBotId(null);
    }
  };

  const handleQrLoginSuccess = async (credentials: Record<string, string>) => {
    if (!qrTargetBotId) return;
    try {
      const res = await backendClient.getBot(qrTargetBotId);
      const existing =
        (res?.bot?.adapter_config as Record<string, unknown>) || {};
      await backendClient.updateBot(qrTargetBotId, {
        adapter_config: { ...existing, ...credentials },
        enable: true,
      });
      toast.success(t('assistant.botBindSuccess'));
    } catch (err) {
      console.error('Failed to update bot config after QR login', err);
      toast.error(t('assistant.botBindFailed'));
    }
  };
  const [horizontalPosition, setHorizontalPosition] = useState(() => {
    try {
      const saved = Number(
        localStorage.getItem(ASSISTANT_POSITION_STORAGE_KEY),
      );
      return Number.isFinite(saved) ? Math.max(-1, Math.min(1, saved)) : 0;
    } catch {
      return 0;
    }
  });
  const [viewportWidth, setViewportWidth] = useState(window.innerWidth);
  useEffect(() => {
    const updateWidth = () => setViewportWidth(window.innerWidth);
    window.addEventListener('resize', updateWidth);
    return () => window.removeEventListener('resize', updateWidth);
  }, []);
  useEffect(() => {
    try {
      localStorage.setItem(
        ASSISTANT_POSITION_STORAGE_KEY,
        String(horizontalPosition),
      );
    } catch {
      // Positioning remains available when storage is blocked.
    }
  }, [horizontalPosition]);
  // Store a relative position so it follows screen changes while keeping a
  // 12px margin. The collapsed dock remains aligned with the expanded panel.
  const horizontalRange = Math.max(0, (viewportWidth - 480 - 24) / 2);
  const moveStart = useRef<{ x: number; offset: number } | null>(null);
  const dockWasDragged = useRef(false);
  const [panelHeight, setPanelHeight] = useState<number | undefined>(() => {
    try {
      const saved = Number(localStorage.getItem(ASSISTANT_HEIGHT_STORAGE_KEY));
      return Number.isFinite(saved) && saved > 0
        ? Math.max(280, saved)
        : undefined;
    } catch {
      return undefined;
    }
  });
  useEffect(() => {
    if (panelHeight === undefined) return;
    try {
      localStorage.setItem(ASSISTANT_HEIGHT_STORAGE_KEY, String(panelHeight));
    } catch {
      // Resizing still works when browser storage is unavailable.
    }
  }, [panelHeight]);
  const panelRef = useRef<HTMLElement>(null);
  const resizeStart = useRef<{ y: number; height: number } | null>(null);
  const resizeHeight = (height: number) => {
    const maximum = Math.max(160, window.innerHeight - 48);
    setPanelHeight(Math.min(maximum, Math.max(Math.min(280, maximum), height)));
  };
  const closeTimer = useRef<number | null>(null);
  const [conversation, setConversation] = useState<Conversation | null>(null);
  const [text, setText] = useState('');
  const [sending, setBusy] = useState(false);
  const [loading, setLoading] = useState(false);
  const working = sending || conversation?.status === 'running';
  const busy = working || loading;
  const resumable =
    (conversation?.error === 'round_limit' ||
      conversation?.error === 'no_progress' ||
      conversation?.error === 'time_budget' ||
      conversation?.error === 'model_quota_exceeded' ||
      conversation?.error === 'model_auth_failed' ||
      conversation?.error === 'model_permission_denied' ||
      conversation?.error === 'model_request_failed' ||
      conversation?.error === 'model_unavailable' ||
      conversation?.error === 'turn_failed' ||
      conversation?.error === 'tool_failed') &&
    (conversation.status === 'paused' || conversation.status === 'failed');
  const [stopping, setStopping] = useState(false);
  const [sessions, setSessions] = useState<
    { uuid: string; title: string; status: Conversation['status'] }[]
  >([]);
  const [error, setError] = useState(false);
  // What was picked once is used from then on, for as long as it exists.
  const [chosenModel, setChosenModel] = useState(() =>
    readStorage(modelStorageKey),
  );
  const [recommended, setRecommended] = useState<ModelRef | undefined>();
  const exists = (uuid?: string | null): uuid is string =>
    !!uuid && models.some((model) => model.uuid === uuid);
  const modelUuid = exists(chosenModel)
    ? chosenModel
    : exists(conversation?.model_uuid)
      ? conversation.model_uuid
      : (initialModelUuid ?? recommended?.uuid ?? '');
  const modelName =
    models.find((model) => model.uuid === modelUuid)?.name ??
    (recommended?.uuid === modelUuid ? recommended.name : undefined);
  const [modelError, setModelError] = useState(false);
  const [liveText, setLiveText] = useState('');
  const [liveTool, setLiveTool] = useState<AssistantTool | null>(null);
  const [phase, setPhase] = useState<'thinking' | 'tool' | null>(null);
  const [pendingText, setPendingText] = useState<string | null>(null);
  // Sent while a run was ending: it goes out as the next message.
  const [deferredText, setDeferredText] = useState<string | null>(null);
  const controller = useRef(new AbortController());
  const messageList = useRef<HTMLDivElement>(null);
  const followLatest = useRef(true);
  const scrollPosition = useRef(0);

  const panelId = useId();
  const expandButton = useRef<HTMLButtonElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);

  useEffect(
    () => () => {
      if (closeTimer.current !== null) window.clearTimeout(closeTimer.current);
    },
    [],
  );

  function collapse() {
    if (closeTimer.current !== null) return;
    const finish = () => {
      closeTimer.current = null;
      setOpen(false);
      setClosing(false);
      window.requestAnimationFrame(() => expandButton.current?.focus());
    };
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      finish();
      return;
    }
    setClosing(true);
    closeTimer.current = window.setTimeout(finish, 180);
  }

  function expand() {
    setOpen(true);
    window.requestAnimationFrame(() => input.current?.focus());
  }

  useEffect(
    () =>
      onAskAssistant((request) => {
        setText(request);
        setOpen(true);
        window.requestAnimationFrame(() => {
          input.current?.focus();
          input.current?.setSelectionRange(request.length, request.length);
        });
      }),
    [],
  );

  useAssistantChanges(conversation);
  const { place, page, leaveOut } = useMessagePage();
  const openWorkflow =
    pathname === '/home/workflows'
      ? new URLSearchParams(search).get('id')
      : null;

  // The editor shows a draft while it is written and until it is decided on.
  useEffect(() => {
    if (!conversation || conversation.status === 'running') return;
    const save =
      conversation.status === 'approval'
        ? conversation.pending.find((call) => call.name === 'save_workflow')
        : undefined;
    if (save?.arguments.workflow_uuid)
      applyDraft({
        ...(save.arguments as unknown as DraftChanges),
        id: `pending:${conversation.uuid}:${conversation.revision}`,
        version: 1,
        done: true,
        nodes: (save.arguments.nodes ?? []) as DraftChanges['nodes'],
      });
    else if (!sending) clearDraft();
  }, [conversation, sending]);
  useEffect(() => clearDraft, []);
  const nudge = useAssistantView(
    open && !closing ? (conversation?.uuid ?? null) : null,
  );

  useEffect(() => {
    const abort = new AbortController();
    controller.current = abort;
    setLoading(true);
    async function initialize() {
      try {
        const id = localStorage.getItem(storageKey);
        if (id) {
          const saved = await backendClient.request<Conversation>({
            method: 'GET',
            url: `/api/v1/assistant/conversations/${encodeURIComponent(id)}`,
            signal: abort.signal,
          });
          if (abort.signal.aborted) return;
          setConversation(saved);
        }
        if (!canUseModels || initialModelUuid) return;
        const model = await backendClient.request<ModelRef>({
          method: 'GET',
          url: '/api/v1/assistant/recommended-model',
          signal: abort.signal,
        });
        if (!abort.signal.aborted) setRecommended(model);
      } catch {
        if (!abort.signal.aborted) setModelError(true);
      } finally {
        if (!abort.signal.aborted) setLoading(false);
      }
    }
    void initialize();
    return () => abort.abort();
  }, [storageKey, canUseModels, initialModelUuid]);

  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      try {
        const result = await backendClient.request<{
          conversations: typeof sessions;
        }>({
          method: 'GET',
          url: '/api/v1/assistant/conversations',
          signal: controller.current.signal,
        });
        if (active) setSessions(result.conversations ?? []);
        if (!sending && conversation?.uuid) {
          const latest = await backendClient.request<Conversation>({
            method: 'GET',
            url: `/api/v1/assistant/conversations/${conversation.uuid}`,
            signal: controller.current.signal,
          });
          if (active) {
            setConversation(latest);
            if (latest.draft) applyDraft(latest.draft);
            setLiveText(latest.progress?.text ?? '');
            setPhase(latest.progress?.phase ?? null);
            setLiveTool(
              latest.progress?.tool
                ? { ...latest.progress.tool, result: { status: 'running' } }
                : null,
            );
          }
        }
      } catch {
        // Polling is read-only. A failed refresh never retries a turn.
      } finally {
        if (active) timer = setTimeout(refresh, 1500);
      }
    }
    void refresh();
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [conversation?.uuid, sending]);

  async function stop() {
    if (!conversation || stopping) return;
    const url = `/api/v1/assistant/conversations/${conversation.uuid}`;
    const { signal } = controller.current;
    setStopping(true);
    setDeferredText(null);
    try {
      let { revision } = conversation;
      for (let attempt = 0; ; attempt += 1) {
        try {
          const latest = await backendClient.request<Conversation>({
            method: 'POST',
            url: `${url}/stop`,
            data: { revision },
            signal,
          });
          setConversation(latest);
          break;
        } catch (failure) {
          if (signal.aborted) return;
          // The run may have started or ended since this was shown.
          const latest = await backendClient.request<Conversation>({
            method: 'GET',
            url,
            signal,
          });
          setConversation(latest);
          if (latest.status !== 'running') break;
          if (attempt >= 1 || latest.revision === revision) throw failure;
          revision = latest.revision;
        }
      }
      setError(false);
      setLiveText('');
      setLiveTool(null);
      setPhase(null);
    } catch {
      if (!signal.aborted) setError(true);
    } finally {
      setStopping(false);
    }
  }

  /** Tell a run in progress something; it reads it before its next step. */
  async function steer(message: string) {
    if (!conversation) return;
    const { signal } = controller.current;
    setText('');
    setError(false);
    followLatest.current = true;
    try {
      const latest = await backendClient.request<Conversation>({
        method: 'POST',
        url: `/api/v1/assistant/conversations/${conversation.uuid}/steer`,
        data: { text: message, page: page() ?? undefined },
        signal,
      });
      setConversation(latest);
    } catch (failure) {
      if (signal.aborted) return;
      if ((failure as { code?: unknown }).code === 'stale_turn') {
        setDeferredText(message);
        return;
      }
      setText((current) => current || message);
      toast.error(t('assistant.sendFailed'));
    }
  }

  useEffect(() => {
    if (deferredText === null || busy) return;
    setDeferredText(null);
    void submit(undefined, undefined, false, deferredText);
    // Runs once, when the previous run has ended.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [deferredText, busy]);

  // Restore the reading position when reopening; new conversations start at the bottom.
  useEffect(() => {
    if (open && messageList.current && !followLatest.current) {
      messageList.current.scrollTop = scrollPosition.current;
    }
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const frame = window.requestAnimationFrame(() => {
      const list = messageList.current;
      if (list && followLatest.current) {
        list.scrollTop = list.scrollHeight;
        scrollPosition.current = list.scrollTop;
      }
    });
    return () => window.cancelAnimationFrame(frame);
  }, [open, conversation, busy, pendingText, liveText, liveTool, panelHeight]);

  async function submit(
    approved?: boolean,
    choices?: Record<string, string>,
    continueRun = false,
    message = text,
  ) {
    const sendingText =
      approved === undefined && choices === undefined && !continueRun;
    if (
      !canUseModels ||
      loading ||
      (continueRun && !resumable) ||
      (sendingText && (!message.trim() || !modelUuid))
    )
      return;
    if (working) {
      if (sendingText && conversation) await steer(message.trim());
      return;
    }
    const sentText = sendingText ? message.trim() : null;
    const sentRevision = conversation?.revision ?? 0;
    if (sentText) {
      setPendingText(sentText);
      if (message === text) setText('');
      followLatest.current = true;
    }
    setBusy(true);
    setError(false);
    setPhase('thinking');
    try {
      let current = conversation;
      if (!current) {
        current = await backendClient.request<Conversation>({
          method: 'POST',
          url: '/api/v1/assistant/conversations',
          signal: controller.current.signal,
        });
        localStorage.setItem(storageKey, current.uuid);
        setConversation(current);
      }
      const updated = await backendClient.streamAssistant<Conversation>(
        current.uuid,
        {
          revision: current.revision,
          viewer: VIEWER_ID,
          ...(sendingText
            ? { text: sentText!, page: page() ?? undefined }
            : continueRun
              ? { continue_run: true }
              : choices !== undefined
                ? { choices }
                : { approved }),
          ...(modelUuid && (sendingText || modelUuid !== current.model_uuid)
            ? { model_uuid: modelUuid }
            : {}),
        },
        (event) => {
          if (event.kind === 'snapshot') {
            setConversation(event.data as Conversation);
            setPendingText(null);
            setLiveText('');
            setLiveTool(null);
          } else if (event.kind === 'draft') {
            applyDraft(event.data as DraftChanges);
          } else if (event.kind === 'command') {
            nudge((event.data as { viewer: string }).viewer);
          } else if (event.kind === 'text') {
            setLiveText((event.data as { text: string }).text);
          } else if (event.kind === 'phase') {
            const state = event.data as {
              phase: 'thinking' | 'tool';
              round?: number;
              tool?: Omit<AssistantTool, 'result'>;
            };
            setPhase(state.phase);
            setLiveTool(
              state.tool
                ? { ...state.tool, result: { status: 'running' } }
                : null,
            );
          }
        },
        controller.current.signal,
      );
      setConversation(updated);
      if (sentText) setPendingText(null);
    } catch {
      if (controller.current.signal.aborted) return;
      setError(true);
      // A lost response may already have executed a write. Refresh, never replay.
      const id = localStorage.getItem(storageKey);
      if (id && !controller.current.signal.aborted) {
        try {
          const latest = await backendClient.request<Conversation>({
            method: 'GET',
            url: `/api/v1/assistant/conversations/${encodeURIComponent(id)}`,
            signal: controller.current.signal,
          });
          setConversation(latest);
          if (
            sentText &&
            latest.revision > sentRevision &&
            latest.messages.some(
              (message) =>
                message.role === 'user' && message.content === sentText,
            )
          )
            setPendingText(null);
        } catch {
          /* Keep the error visible; do not retry a turn. */
        }
      }
    } finally {
      setBusy(false);
      setLiveText('');
      setLiveTool(null);
      setPhase(null);
    }
  }

  function reset() {
    onSelect(null);
  }

  // A user message starts a turn; its tool steps and replies share one bubble.
  const messageGroups: {
    key: number;
    role: 'user' | 'assistant';
    messages: Conversation['messages'];
  }[] = [];
  const visibleMessages: Conversation['messages'] = [
    ...(conversation?.messages ?? []),
  ];
  if (liveText) visibleMessages.push({ role: 'assistant', content: liveText });
  for (const [index, message] of visibleMessages.entries()) {
    const role = message.role === 'user' ? 'user' : 'assistant';
    const previous = messageGroups.at(-1);
    if (role === 'assistant' && previous?.role === 'assistant') {
      previous.messages.push(message);
    } else {
      messageGroups.push({ key: index, role, messages: [message] });
    }
  }

  return createPortal(
    <div className="pointer-events-none fixed inset-x-0 bottom-0 z-40 flex justify-center px-3">
      <div
        className="flex w-full max-w-[480px] justify-center"
        style={{
          transform: `translateX(${horizontalPosition * horizontalRange}px)`,
        }}
      >
        {!open && (
          <Button
            ref={expandButton}
            className={`pointer-events-auto touch-none select-none active:cursor-grabbing h-[calc(21px+env(safe-area-inset-bottom))] min-h-0 w-24 gap-2 rounded-b-none rounded-t-md border-0 bg-[#2288ee] px-3 py-0 pb-[env(safe-area-inset-bottom)] text-white shadow-lg hover:bg-[#2277e0] ${styles.dock}`}
            title={t('assistant.expand')}
            aria-label={t('assistant.expand')}
            aria-expanded={false}
            aria-controls={panelId}
            onPointerDown={(event) => {
              if (event.button !== 0 || !event.isPrimary) return;
              dockWasDragged.current = false;
              moveStart.current = {
                x: event.clientX,
                offset: horizontalPosition * horizontalRange,
              };
              event.currentTarget.setPointerCapture(event.pointerId);
            }}
            onPointerMove={(event) => {
              if (!moveStart.current) return;
              const delta = event.clientX - moveStart.current.x;
              if (Math.abs(delta) >= 5) dockWasDragged.current = true;
              if (!dockWasDragged.current || horizontalRange === 0) return;
              setHorizontalPosition(
                Math.max(
                  -1,
                  Math.min(
                    1,
                    (moveStart.current.offset + delta) / horizontalRange,
                  ),
                ),
              );
            }}
            onPointerUp={(event) => {
              moveStart.current = null;
              if (event.currentTarget.hasPointerCapture(event.pointerId))
                event.currentTarget.releasePointerCapture(event.pointerId);
            }}
            onPointerCancel={() => {
              moveStart.current = null;
              dockWasDragged.current = true;
            }}
            onLostPointerCapture={() => {
              moveStart.current = null;
            }}
            onClick={(event) => {
              if (dockWasDragged.current && event.detail !== 0) {
                event.preventDefault();
                dockWasDragged.current = false;
                return;
              }
              expand();
            }}
          >
            <RiMagicLine
              aria-hidden="true"
              className={`size-3.5 ${styles.magic}`}
            />
            <RiSparkling2Line
              aria-hidden="true"
              className={`size-3 ${styles.sparkle}`}
            />
            <RiArrowUpSLine aria-hidden="true" className="size-3" />
          </Button>
        )}
        {open && (
          <section
            ref={panelRef}
            // CSS max-height adapts to the current viewport without overwriting
            // the saved preference, so a larger screen restores the chosen size.
            style={
              panelHeight === undefined ? undefined : { height: panelHeight }
            }
            id={panelId}
            data-assistant-panel
            inert={closing}
            role="dialog"
            aria-modal={false}
            aria-labelledby={`${panelId}-title`}
            className={`pointer-events-auto flex max-h-[calc(100dvh-48px)] w-full max-w-[480px] flex-col overflow-hidden rounded-t-2xl border border-b-0 bg-background ${styles.panel} ${closing ? styles.closing : ''} ${conversation?.messages.length || pendingText ? styles.conversationPanel : ''}`}
            onKeyDown={(event) => {
              if (event.key === 'Escape' && !event.defaultPrevented) {
                event.preventDefault();
                event.stopPropagation();
                collapse();
              }
            }}
          >
            <div
              role="separator"
              tabIndex={0}
              aria-label={t('assistant.resizeHeight')}
              aria-orientation="horizontal"
              aria-controls={panelId}
              className="group flex h-5 shrink-0 touch-none select-none items-center justify-center cursor-ns-resize focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
              onPointerDown={(event) => {
                if (event.button !== 0 || !event.isPrimary) return;
                event.preventDefault();
                resizeStart.current = {
                  y: event.clientY,
                  height: panelRef.current!.getBoundingClientRect().height,
                };
                event.currentTarget.setPointerCapture(event.pointerId);
              }}
              onPointerMove={(event) => {
                if (resizeStart.current)
                  resizeHeight(
                    resizeStart.current.height +
                      resizeStart.current.y -
                      event.clientY,
                  );
              }}
              onPointerUp={(event) => {
                resizeStart.current = null;
                if (event.currentTarget.hasPointerCapture(event.pointerId))
                  event.currentTarget.releasePointerCapture(event.pointerId);
              }}
              onLostPointerCapture={() => {
                resizeStart.current = null;
              }}
              onPointerCancel={() => {
                resizeStart.current = null;
              }}
              onKeyDown={(event) => {
                if (
                  !['ArrowUp', 'ArrowDown', 'Home', 'End'].includes(event.key)
                )
                  return;
                event.preventDefault();
                const height = panelRef.current!.getBoundingClientRect().height;
                resizeHeight(
                  event.key === 'Home'
                    ? 280
                    : event.key === 'End'
                      ? window.innerHeight - 48
                      : height + (event.key === 'ArrowUp' ? 24 : -24),
                );
              }}
            >
              <span
                aria-hidden="true"
                className="h-1 w-9 rounded-full bg-muted-foreground/30 transition-colors group-hover:bg-muted-foreground/60 group-focus-visible:bg-muted-foreground/60"
              />
            </div>
            <header
              className={`flex shrink-0 items-center gap-2 px-3 pb-1 pt-2 ${styles.header}`}
            >
              <span className={styles.avatar} aria-hidden="true">
                <RiMagicLine className={`size-4 ${styles.magic}`} />
              </span>
              <div
                className="min-w-0 flex-1 cursor-grab touch-none select-none active:cursor-grabbing focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded"
                role="slider"
                tabIndex={0}
                aria-label={t('assistant.movePosition')}
                aria-orientation="horizontal"
                aria-valuemin={-100}
                aria-valuemax={100}
                aria-valuenow={Math.round(horizontalPosition * 100)}
                onPointerDown={(event) => {
                  if (event.button !== 0 || !event.isPrimary) return;
                  event.preventDefault();
                  moveStart.current = {
                    x: event.clientX,
                    offset: horizontalPosition * horizontalRange,
                  };
                  event.currentTarget.setPointerCapture(event.pointerId);
                }}
                onPointerMove={(event) => {
                  if (!moveStart.current || horizontalRange === 0) return;
                  setHorizontalPosition(
                    Math.max(
                      -1,
                      Math.min(
                        1,
                        (moveStart.current.offset +
                          event.clientX -
                          moveStart.current.x) /
                          horizontalRange,
                      ),
                    ),
                  );
                }}
                onPointerUp={(event) => {
                  moveStart.current = null;
                  if (event.currentTarget.hasPointerCapture(event.pointerId))
                    event.currentTarget.releasePointerCapture(event.pointerId);
                }}
                onPointerCancel={() => {
                  moveStart.current = null;
                }}
                onLostPointerCapture={() => {
                  moveStart.current = null;
                }}
                onKeyDown={(event) => {
                  if (
                    !['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(
                      event.key,
                    )
                  )
                    return;
                  event.preventDefault();
                  setHorizontalPosition(
                    event.key === 'Home'
                      ? -1
                      : event.key === 'End'
                        ? 1
                        : Math.max(
                            -1,
                            Math.min(
                              1,
                              horizontalPosition +
                                (event.key === 'ArrowLeft' ? -0.1 : 0.1),
                            ),
                          ),
                  );
                }}
              >
                <h2
                  id={`${panelId}-title`}
                  className="truncate text-sm font-medium"
                >
                  {t('assistant.title')}
                </h2>
              </div>
              <Select
                value={conversation?.uuid ?? 'new'}
                onValueChange={(value) =>
                  onSelect(value === 'new' ? null : value)
                }
              >
                <SelectTrigger
                  aria-label={t('assistant.sessions')}
                  className="w-32 min-w-0 bg-background px-2 text-xs data-[size=default]:h-7"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent className="max-w-[min(20rem,calc(100vw-24px))]">
                  <SelectItem value="new" className="text-xs">
                    {t('assistant.newChat')}
                  </SelectItem>
                  {conversation &&
                    !sessions.some(
                      (session) => session.uuid === conversation.uuid,
                    ) && (
                      <SelectItem value={conversation.uuid} className="text-xs">
                        {t('assistant.currentChat')}
                      </SelectItem>
                    )}
                  {sessions.map((session) => (
                    <SelectItem
                      key={session.uuid}
                      value={session.uuid}
                      className="text-xs [&_[data-slot=select-item-text]]:min-w-0"
                    >
                      <span className="block truncate">
                        {session.status === 'running'
                          ? '◌ '
                          : session.status === 'approval'
                            ? '… '
                            : ''}
                        {session.title || t('assistant.newChat')}
                      </span>
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <Button
                variant="ghost"
                size="icon"
                className="size-7 shrink-0"
                onClick={reset}
                aria-label={t('assistant.newChat')}
              >
                <Plus />
              </Button>
              <Button
                variant="ghost"
                size="icon"
                className="size-7 shrink-0"
                onClick={collapse}
                aria-label={t('assistant.collapse')}
                aria-expanded={true}
                aria-controls={panelId}
              >
                <ChevronDown />
              </Button>
            </header>
            <div
              ref={messageList}
              className="min-h-0 flex-1 space-y-3 overflow-y-auto overscroll-contain px-3 py-2"
              onWheel={(event) => {
                if (event.deltaY < 0) followLatest.current = false;
              }}
              onScroll={(event) => {
                const list = event.currentTarget;
                const delta = list.scrollTop - scrollPosition.current;
                if (delta < -1) followLatest.current = false;
                else if (delta > 1) {
                  followLatest.current =
                    list.scrollHeight - list.clientHeight - list.scrollTop < 32;
                }
                // Delayed events from our own scroll have zero delta. Content may
                // have grown since then, so they must not disable following.
                scrollPosition.current = list.scrollTop;
              }}
              aria-live="polite"
            >
              {!conversation?.messages.length && !pendingText && (
                <div className={styles.welcome}>
                  <h3 className="text-base font-medium tracking-tight">
                    {t('assistant.subtitle')}
                  </h3>
                  <p className="max-w-lg text-[13px] leading-relaxed text-muted-foreground">
                    {t('assistant.welcome')}
                  </p>
                  <div className="flex flex-wrap gap-2 pt-2">
                    {(['discover', 'build', 'buildWorkflow'] as const).map(
                      (key) => (
                        <Button
                          key={key}
                          type="button"
                          variant="secondary"
                          disabled={busy || !canUseModels}
                          className="h-auto justify-start gap-2 rounded-lg px-2 py-1.5 text-left text-xs font-normal whitespace-normal"
                          onClick={() => {
                            setText(t(`assistant.${key}`));
                            input.current?.focus();
                          }}
                        >
                          {key === 'discover' ? (
                            <RiCompass3Line
                              aria-hidden="true"
                              className="text-[#2288ee]"
                            />
                          ) : (
                            <RiMagicLine
                              aria-hidden="true"
                              className="text-[#2288ee]"
                            />
                          )}
                          <span className="flex-1">
                            {t(`assistant.${key}`)}
                          </span>
                          <RiArrowRightUpLine
                            className="opacity-60"
                            aria-hidden="true"
                          />
                        </Button>
                      ),
                    )}
                  </div>
                </div>
              )}
              {messageGroups.map((group) => (
                <div
                  key={group.key}
                  className={`flex min-w-0 ${group.role === 'user' ? 'justify-end' : 'justify-start'}`}
                >
                  <div
                    className={`min-w-0 max-w-[94%] space-y-2 rounded-2xl px-3 py-2 text-sm ${group.role === 'user' ? styles.userMessage : styles.assistantMessage}`}
                  >
                    {group.role === 'user' ? (
                      group.messages.map((message, index) => (
                        <p
                          key={index}
                          className="whitespace-pre-wrap break-words [overflow-wrap:anywhere] leading-relaxed"
                        >
                          {message.content}
                        </p>
                      ))
                    ) : (
                      <AssistantTurn
                        messages={group.messages}
                        onOpen={navigate}
                        onScan={(botId) => void handleStartQrLogin(botId)}
                        scanLoading={qrLoadingBotId}
                      />
                    )}
                  </div>
                </div>
              ))}
              {pendingText && (
                <div
                  className={`ml-auto w-fit max-w-[94%] rounded-2xl px-3 py-2 text-sm leading-relaxed whitespace-pre-wrap break-words [overflow-wrap:anywhere] ${styles.userMessage}`}
                >
                  {pendingText}
                  {error && (
                    <p className="mt-1 text-xs text-destructive">
                      {t('assistant.sendUnconfirmed')}
                    </p>
                  )}
                </div>
              )}
              {[
                ...(working ? (conversation?.queued ?? []) : []),
                ...(deferredText ? [deferredText] : []),
              ].map((message, index) => (
                <div
                  key={`queued-${index}`}
                  className="flex flex-col items-end gap-1"
                >
                  <p
                    className={`max-w-[94%] rounded-2xl px-3 py-2 text-sm leading-relaxed whitespace-pre-wrap break-words opacity-70 [overflow-wrap:anywhere] ${styles.userMessage}`}
                  >
                    {message}
                  </p>
                  <span className="text-xs text-muted-foreground">
                    {t('assistant.queued')}
                  </span>
                </div>
              ))}
              {conversation?.status === 'approval' && (
                <Card className="gap-3 rounded-xl py-3 shadow-none">
                  <CardHeader className="px-3">
                    <CardTitle className="text-sm leading-snug">
                      {t('assistant.review')}
                    </CardTitle>
                  </CardHeader>
                  <CardContent className="space-y-3 px-3">
                    {conversation.pending.map((call, index) => {
                      const isWorkspaceCall = call.name === 'workspace_call';
                      const operation = call.operation;
                      const opId = isWorkspaceCall
                        ? operation?.id ||
                          (call.arguments?.operation_id as string)
                        : null;
                      const opArgs = isWorkspaceCall
                        ? (call.arguments?.arguments ?? call.arguments)
                        : call.arguments;
                      const opLabel = operation?.label
                        ? extractI18nObject(
                            operation.label as unknown as I18nObject,
                          )
                        : opId;
                      const risk = operation?.risk;
                      const isDangerous = risk === 'dangerous';

                      return (
                        <div
                          key={index}
                          className={`space-y-2 rounded-lg border p-3 ${
                            isDangerous
                              ? 'border-destructive/40 bg-destructive/5'
                              : 'bg-muted/30'
                          }`}
                        >
                          <div className="flex items-center justify-between gap-2">
                            <div className="min-w-0">
                              {isWorkspaceCall && opLabel ? (
                                <div className="flex items-center gap-1.5 flex-wrap">
                                  <span className="text-sm font-semibold">
                                    {opLabel}
                                  </span>
                                  {opLabel === opId && (
                                    <span className="text-xs text-muted-foreground font-mono">
                                      ({opId})
                                    </span>
                                  )}
                                </div>
                              ) : (
                                <p className="text-sm font-medium">
                                  {t(`assistant.operations.${call.name}`, {
                                    defaultValue: call.name,
                                  })}
                                </p>
                              )}
                            </div>
                            {risk && (
                              <Badge
                                variant={
                                  isDangerous ? 'destructive' : 'outline'
                                }
                              >
                                {t(`agents.apiToolRisk.${risk}`)}
                              </Badge>
                            )}
                          </div>
                          {isDangerous && (
                            <Alert variant="destructive" className="px-3 py-2">
                              <CircleAlert />
                              <AlertDescription className="text-xs">
                                {t('assistant.dangerousWarning')}
                              </AlertDescription>
                            </Alert>
                          )}
                          {call.name === 'save_workflow' &&
                          call.arguments.preview ? (
                            <WorkflowPreview
                              onCanvas={
                                openWorkflow === call.arguments.workflow_uuid
                              }
                              data={
                                call.arguments
                                  .preview as unknown as WorkflowPreviewData
                              }
                            />
                          ) : (
                            <CallArguments args={opArgs} />
                          )}
                        </div>
                      );
                    })}
                  </CardContent>
                  <CardFooter className="gap-2 px-3">
                    <Button
                      size="sm"
                      disabled={busy}
                      onClick={() => submit(true)}
                    >
                      {t('assistant.confirm')}
                    </Button>
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={busy}
                      onClick={() => submit(false)}
                    >
                      {t('assistant.decline')}
                    </Button>
                  </CardFooter>
                </Card>
              )}
              {conversation?.status === 'choice' &&
                conversation.choice_plan && (
                  <AssistantPlan
                    key={`${conversation.uuid}:${conversation.revision}`}
                    plan={conversation.choice_plan}
                    busy={busy}
                    onContinue={(choices) => void submit(undefined, choices)}
                    onRevise={() => input.current?.focus()}
                  />
                )}
              {resumable && (
                <div className="space-y-2">
                  <p className="text-sm text-muted-foreground">
                    {t(
                      conversation.error === 'time_budget'
                        ? 'assistant.timeBudget'
                        : conversation.error === 'model_quota_exceeded'
                          ? 'assistant.modelQuotaExceeded'
                          : conversation.error === 'model_auth_failed'
                            ? 'assistant.modelAuthFailed'
                            : conversation.error === 'model_permission_denied'
                              ? 'assistant.modelPermissionDenied'
                              : conversation.error === 'model_request_failed'
                                ? 'assistant.modelRequestFailed'
                                : conversation.error === 'model_unavailable'
                                  ? 'assistant.modelUnavailable'
                                  : 'assistant.roundLimit',
                    )}
                  </p>
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={busy}
                    onClick={() => void submit(undefined, undefined, true)}
                  >
                    {t(
                      [
                        'model_quota_exceeded',
                        'model_auth_failed',
                        'model_permission_denied',
                        'model_request_failed',
                        'model_unavailable',
                      ].includes(conversation.error ?? '')
                        ? 'assistant.retryRun'
                        : 'assistant.continueRun',
                    )}
                  </Button>
                </div>
              )}
              {busy && (
                <p className="flex items-center gap-2 text-sm text-muted-foreground">
                  <LoaderCircle className="size-4 shrink-0 animate-spin" />
                  <span className="min-w-0 truncate">
                    {loading
                      ? t('assistant.preparing')
                      : stopping
                        ? t('assistant.stopping')
                        : liveTool
                          ? toolLabel(liveTool)
                          : t(
                              phase === 'tool'
                                ? 'assistant.executing'
                                : 'assistant.thinking',
                            )}
                  </span>
                </p>
              )}
              {canUseModels && modelError && !modelUuid && (
                <p role="alert" className="text-xs text-destructive">
                  {t('assistant.recommendationFailed')}
                </p>
              )}
              {(error || (conversation?.status === 'failed' && !resumable)) && (
                <p
                  role="alert"
                  className={
                    ['stopped', 'interrupted'].includes(
                      conversation?.error ?? '',
                    )
                      ? 'text-sm text-muted-foreground'
                      : 'text-sm text-destructive'
                  }
                >
                  {conversation?.error === 'stopped'
                    ? t('assistant.stopped')
                    : conversation?.error === 'interrupted'
                      ? t('assistant.interrupted')
                      : conversation?.error === 'model_quota_exceeded'
                        ? t('assistant.modelQuotaExceeded')
                        : conversation?.error === 'model_auth_failed'
                          ? t('assistant.modelAuthFailed')
                          : conversation?.error === 'model_permission_denied'
                            ? t('assistant.modelPermissionDenied')
                            : conversation?.error === 'model_request_failed'
                              ? t('assistant.modelRequestFailed')
                              : conversation?.error === 'model_unavailable'
                                ? t('assistant.modelUnavailable')
                                : t('assistant.error')}
                </p>
              )}
            </div>
            {canUseModels ? (
              <form
                className={`mx-2 mb-[max(0.5rem,env(safe-area-inset-bottom))] flex shrink-0 flex-col gap-1 rounded-xl p-1.5 ${styles.composer}`}
                onSubmit={(event) => {
                  event.preventDefault();
                  void submit();
                }}
              >
                {place && (
                  <div className="flex min-w-0 px-1">
                    <PageChip place={place} onLeaveOut={leaveOut} />
                  </div>
                )}
                <Textarea
                  ref={input}
                  value={text}
                  onChange={(event) => setText(event.target.value)}
                  maxLength={8000}
                  rows={2}
                  aria-label={t('assistant.placeholder')}
                  placeholder={t(
                    working
                      ? 'assistant.draftPlaceholder'
                      : 'assistant.placeholder',
                  )}
                  onKeyDown={(event) => {
                    if (
                      event.key === 'Enter' &&
                      !event.shiftKey &&
                      !event.nativeEvent.isComposing
                    ) {
                      event.preventDefault();
                      void submit();
                    }
                  }}
                  className="max-h-40 min-h-12 resize-none border-0 bg-transparent px-2 py-1.5 text-sm shadow-none focus-visible:ring-0 dark:bg-transparent"
                />
                <div className="flex w-full items-center justify-between gap-3">
                  {open && (
                    <div
                      className="max-w-72 min-w-0 flex-1"
                      title={t('assistant.modelHint')}
                    >
                      <DynamicFormItemComponent
                        config={{
                          id: 'assistant-model',
                          name: 'assistant-model',
                          type: DynamicFormItemType.LLM_MODEL_SELECTOR,
                          default: '',
                          required: false,
                          label: {
                            en_US: 'Assistant model',
                            zh_Hans: '助手模型',
                          },
                        }}
                        field={{
                          name: 'assistant-model',
                          value: modelUuid,
                          onChange: (value: string) => {
                            // Radix's native form bridge can emit an empty value while
                            // async options mount. It is not a user model selection.
                            if (!value) return;
                            setChosenModel(value);
                            writeStorage(modelStorageKey, value);
                            setModelError(false);
                          },
                          onBlur: () => {},
                          ref: () => {},
                          disabled: false,
                        }}
                        requiredModelAbility="func_call"
                        compactModelSelector
                        selectedModelLabel={modelName}
                      />
                    </div>
                  )}
                  <div className="ml-auto flex shrink-0 items-center gap-1.5">
                    {conversation?.status === 'running' && (
                      <Button
                        type="button"
                        size="icon"
                        variant="outline"
                        className="size-7 rounded-lg"
                        aria-label={t('assistant.stop')}
                        title={t('assistant.stop')}
                        disabled={stopping}
                        onClick={() => void stop()}
                      >
                        {stopping ? (
                          <LoaderCircle className="size-3.5 animate-spin" />
                        ) : (
                          <Square className="size-3 fill-current" />
                        )}
                      </Button>
                    )}
                    <Button
                      type="submit"
                      size="icon"
                      className={`size-7 rounded-lg ${styles.send}`}
                      aria-label={t('assistant.send')}
                      disabled={
                        loading ||
                        stopping ||
                        deferredText !== null ||
                        !text.trim() ||
                        !modelUuid ||
                        (working && !conversation)
                      }
                    >
                      <Send className="size-4" />
                    </Button>
                  </div>
                </div>
              </form>
            ) : (
              setup
            )}
          </section>
        )}
      </div>
      <QrCodeLoginDialog
        open={qrDialogOpen}
        onOpenChange={setQrDialogOpen}
        platform={qrDialogPlatform}
        onSuccess={handleQrLoginSuccess}
      />
    </div>,
    document.body,
  );
}
