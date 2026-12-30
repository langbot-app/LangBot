import { spaceLink } from '@/lib/space-link';
import {
  useCallback,
  useContext,
  useEffect,
  useId,
  useRef,
  useState,
  type CSSProperties,
  type ReactNode,
} from 'react';
import { createPortal } from 'react-dom';
import {
  CircleAlert,
  FileArchive,
  FileAudio,
  FileCode,
  FileImage,
  FileSpreadsheet,
  FileText,
  FileVideo,
  LoaderCircle,
  Paperclip,
  Plus,
  Send,
  Square,
  X,
} from 'lucide-react';
import QrCodeLoginDialog, {
  QrLoginPlatform,
} from '../qrcode-login/QrCodeLoginDialog';
import {
  RiCompass3Line,
  RiRobot2Line,
  RiMagicLine,
  RiArrowRightLine,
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
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card';
import { Textarea } from '@/components/ui/textarea';
import { Checkbox } from '@/components/ui/checkbox';
import { Label } from '@/components/ui/label';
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
import AssistantApprovalMode, {
  DEFAULT_APPROVAL_MODE,
  isApprovalMode,
} from './AssistantApprovalMode';
import AssistantPlan from './AssistantPlan';
import AssistantQuotaNotice from './AssistantQuotaNotice';
import { type AssistantTool, useToolLabel } from './AssistantToolResult';
import { useReportAssistantReady } from './assistant-availability';
import { ShellBarContext } from '../app-shell/shell-bar';
import ExternalAgentDialog from './ExternalAgentDialog';
import AssistantSandbox from './AssistantSandbox';
import AssistantTurn from './AssistantTurn';
import {
  onAskAssistant,
  onStopAssistant,
  takeQueuedAssistantRequest,
} from './assistant-bridge';
import { usableAssistantModels } from './assistant-models';
import PageChip, { useMessagePage } from './PageChip';
import type { ApprovalMode, Conversation, Rating, TurnFeedback } from './types';
import { useAssistantChanges } from './useAssistantChanges';
import { VIEWER_ID, useAssistantView } from './useAssistantView';
import {
  applyDraft,
  clearDraft,
  setDraftWorking,
  type DraftChanges,
} from './workflow-draft';
import { LANGBOT_MODELS_PROVIDER_REQUESTER } from '../models-dialog/types';

type ModelRef = { uuid: string; name?: string; langbot?: boolean };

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
  const reportReady = useReportAssistantReady();
  const [available, setAvailable] = useState<boolean | null>(null);
  const [models, setModels] = useState<ModelRef[]>([]);
  const [localModel, setLocalModel] = useState<ModelRef | undefined>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    reportReady(available === true && !failed);
    return () => reportReady(false);
  }, [available, failed, reportReady]);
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
          const usableModels = usableAssistantModels(models);
          setAvailable(usableModels.length > 0);
          setModels(
            usableModels.map(({ uuid, name, provider }) => ({
              uuid,
              name,
              langbot:
                provider?.requester === LANGBOT_MODELS_PROVIDER_REQUESTER,
            })),
          );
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
      window.location.href = spaceLink(response.authorize_url, 'assistant');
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
        onSettings={(section) => {
          setSection(section);
          setSettingsOpen(true);
        }}
        setup={
          <div className="mx-4 mb-2 shrink-0 pt-3">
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
  onSettings: (section: SettingsSection) => void;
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
  // Switching sessions remounts the panel from inside it, so it stays open.
  return (
    <AssistantPanel
      key={version}
      {...props}
      reopen={version > 0}
      onSelect={select}
    />
  );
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

/** Whether a write already ran since the member last spoke in this conversation. */
function wroteSomethingSinceUserSpoke(messages: Conversation['messages']) {
  for (let i = messages.length - 1; i >= 0; i--) {
    const message = messages[i];
    if (message.role === 'user') return false;
    if (message.tool?.write) return true;
  }
  return false;
}

const ASSISTANT_WIDTH_STORAGE_KEY = 'langbot-assistant-width';
const ASSISTANT_OPEN_STORAGE_KEY = 'langbot-assistant-open';
const POLL_INTERVAL = 1500;
const POLL_MAX_INTERVAL = 30000;
const WIDTH_MIN = 320;
const WIDTH_DEFAULT = 400;
const WIDTH_MAX = 720;
// Beside the application; on smaller screens it lies over it instead.
const BESIDE = '(min-width: 1024px)';
const FINE_POINTER = '(pointer: fine)';

const QR_PLATFORMS = new Set<string>([
  'qqofficial',
  'zalo',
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

const starterClass =
  'h-auto justify-start gap-2.5 rounded-lg px-2 py-2 text-left text-[13px] font-normal whitespace-normal';

function AssistantPanel({
  storageKey,
  canUseModels,
  models,
  initialModel,
  onSettings,
  setup,
  reopen,
  onSelect,
}: AssistantPanelProps & {
  reopen: boolean;
  onSelect: (id: string | null) => void;
}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { pathname, search } = useLocation();
  const toolLabel = useToolLabel();
  const workspace = useCurrentWorkspace();
  const isWorkspaceOwner = workspace?.membership.role === 'owner';
  const initialModelUuid = initialModel?.uuid;
  const modelStorageKey = `${storageKey}:model`;
  const approvalModeStorageKey = `${storageKey}:approval-mode`;
  const bar = useContext(ShellBarContext);
  const [open, setOpen] = useState(
    () =>
      reopen ||
      (window.matchMedia(BESIDE).matches &&
        readStorage(ASSISTANT_OPEN_STORAGE_KEY) === 'true'),
  );
  useEffect(() => {
    // Over the page it is opened for a moment; that is no preference.
    if (window.matchMedia(BESIDE).matches)
      writeStorage(ASSISTANT_OPEN_STORAGE_KEY, String(open));
  }, [open]);
  const [opening, setOpening] = useState(false);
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
        navigate(`/home/bots?id=${botId}&tab=config`);
      }
    } catch {
      navigate(`/home/bots?id=${botId}&tab=config`);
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
  const [panelWidth, setPanelWidth] = useState(() => {
    const saved = Number(readStorage(ASSISTANT_WIDTH_STORAGE_KEY));
    return saved > 0
      ? Math.min(WIDTH_MAX, Math.max(WIDTH_MIN, saved))
      : WIDTH_DEFAULT;
  });
  useEffect(() => {
    writeStorage(ASSISTANT_WIDTH_STORAGE_KEY, String(panelWidth));
  }, [panelWidth]);
  const panelRef = useRef<HTMLElement>(null);
  const resizeStart = useRef<{ x: number; width: number } | null>(null);
  const [resizing, setResizing] = useState(false);
  const resizeWidth = (width: number) =>
    setPanelWidth(Math.round(Math.min(WIDTH_MAX, Math.max(WIDTH_MIN, width))));
  const closeTimer = useRef<number | null>(null);
  const [conversation, setSnapshot] = useState<Conversation | null>(null);
  // A poll can lag behind a completed stream. Equal revisions still carry
  // progress for a running turn, so reject only strictly older snapshots.
  const latestConversation = useRef<Conversation | null>(null);
  const setConversation = useCallback((next: Conversation) => {
    const current = latestConversation.current;
    if (!next?.uuid || !Array.isArray(next.messages)) return false;
    if (current?.uuid === next.uuid && next.revision < current.revision)
      return false;
    latestConversation.current = next;
    setSnapshot(next);
    return true;
  }, []);
  /** Ratings given here, ahead of the next read; null is a rating taken back. */
  const [localFeedback, setLocalFeedback] = useState<
    Record<string, TurnFeedback | null>
  >({});
  const conversationId = conversation?.uuid;
  useEffect(() => setLocalFeedback({}), [conversationId]);
  const [text, setText] = useState('');
  const [attachments, setAttachments] = useState<
    {
      name: string;
      mime_type: string;
      data: string;
      size: number;
      preview?: string;
    }[]
  >([]);
  const [draggingFiles, setDraggingFiles] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);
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
  // New conversations start in the mode picked last; each keeps its own.
  const [preferredMode, setPreferredMode] = useState<ApprovalMode>(() => {
    const saved = readStorage(approvalModeStorageKey);
    return isApprovalMode(saved) ? saved : DEFAULT_APPROVAL_MODE;
  });
  const [savingMode, setSavingMode] = useState(false);
  // Servers without approval modes leave the field out; nothing to switch there.
  const modeSupported =
    !conversation || conversation.approval_mode !== undefined;
  const approvalMode = conversation?.approval_mode ?? preferredMode;
  // Checkpoint mode pauses with the plan to approve; it is answered like an approval.
  const awaitingApproval =
    conversation?.status === 'approval' ||
    conversation?.status === 'checkpoint';
  // The server names the pause when it can. Older servers only say `checkpoint`,
  // where writes that already ran since the user last spoke are the one signal
  // that a plan was approved earlier and this pause is for steps outside it.
  const checkpointReason = conversation?.checkpoint_reason;
  const pausedOutsidePlan =
    conversation?.status === 'checkpoint' &&
    (checkpointReason
      ? checkpointReason !== 'initial_plan'
      : wroteSomethingSinceUserSpoke(conversation.messages));
  const [dangerConfirmed, setDangerConfirmed] = useState(false);
  const needsDangerConfirm =
    awaitingApproval &&
    !!conversation &&
    conversation.approval_mode !== undefined &&
    conversation.pending.some((call) => call.operation?.risk === 'dangerous');
  useEffect(() => {
    setDangerConfirmed(false);
  }, [conversation?.uuid, conversation?.revision]);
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
    closeTimer.current = window.setTimeout(finish, 200);
  }

  function expand() {
    if (closeTimer.current !== null) {
      window.clearTimeout(closeTimer.current);
      closeTimer.current = null;
      setClosing(false);
    }
    setOpening(true);
    setOpen(true);
    // On touch screens focus raises the keyboard over the history, and mobile
    // browsers then stop scrolling the messages until the input loses focus.
    if (window.matchMedia(FINE_POINTER).matches)
      window.requestAnimationFrame(() => input.current?.focus());
  }

  useEffect(() => {
    function fill(request: string) {
      // Keep a question the user already started when adding a suggestion.
      setText((draft) =>
        !draft.trim() || draft === request
          ? request
          : draft.endsWith('\n' + request) ||
              draft.length + request.length + 1 > 8000
            ? draft
            : draft + '\n' + request,
      );
      expand();
      window.requestAnimationFrame(() => {
        input.current?.focus();
        input.current?.setSelectionRange(
          input.current.value.length,
          input.current.value.length,
        );
      });
    }
    const stop = onAskAssistant(fill);
    // Handed over by the quick start before the workbench existed.
    const queued = takeQueuedAssistantRequest();
    if (queued) fill(queued);
    return stop;
  }, []);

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
      conversation.status === 'approval' || conversation.status === 'checkpoint'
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
  useEffect(() => {
    setDraftWorking(working);
    return () => setDraftWorking(false);
  }, [working]);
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
  }, [storageKey, canUseModels, initialModelUuid, setConversation]);

  const panelShown = open && !closing;
  const conversationRunning = conversation?.status === 'running';
  useEffect(() => {
    // A collapsed panel only needs the running conversation for its button.
    const watchConversation = !sending && !!conversation?.uuid;
    if (!panelShown && !(watchConversation && conversationRunning)) return;
    let active = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let delay = POLL_INTERVAL;
    function schedule(wait: number) {
      clearTimeout(timer);
      timer = setTimeout(refresh, wait);
    }
    function onVisibilityChange() {
      if (document.visibilityState === 'visible') {
        delay = POLL_INTERVAL;
        schedule(0);
      }
    }
    async function refresh() {
      timer = undefined;
      // Hidden tabs resume on visibilitychange instead of polling.
      if (!active || document.visibilityState !== 'visible') return;
      try {
        if (panelShown) {
          const result = await backendClient.request<{
            conversations: typeof sessions;
          }>({
            method: 'GET',
            url: '/api/v1/assistant/conversations',
            signal: controller.current.signal,
          });
          if (active) setSessions(result.conversations ?? []);
        }
        if (watchConversation) {
          const latest = await backendClient.request<Conversation>({
            method: 'GET',
            url: `/api/v1/assistant/conversations/${conversation.uuid}`,
            signal: controller.current.signal,
          });
          if (
            active &&
            latest?.uuid === conversation.uuid &&
            setConversation(latest)
          ) {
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
        delay = POLL_INTERVAL;
      } catch {
        // Polling is read-only. A failed refresh never retries a turn; it
        // backs off so an expired session or an outage is not hammered.
        delay = Math.min(delay * 2, POLL_MAX_INTERVAL);
      } finally {
        if (active && document.visibilityState === 'visible') schedule(delay);
      }
    }
    document.addEventListener('visibilitychange', onVisibilityChange);
    void refresh();
    return () => {
      active = false;
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [
    conversation?.uuid,
    sending,
    panelShown,
    conversationRunning,
    setConversation,
  ]);

  // Switching only changes the policy; a waiting batch still needs its own answer.
  async function changeApprovalMode(mode: ApprovalMode) {
    setPreferredMode(mode);
    writeStorage(approvalModeStorageKey, mode);
    if (!conversation) return;
    setSavingMode(true);
    try {
      const updated = await backendClient.request<Conversation>({
        method: 'PATCH',
        url: `/api/v1/assistant/conversations/${encodeURIComponent(conversation.uuid)}/approval-mode`,
        data: { revision: conversation.revision, approval_mode: mode },
        signal: controller.current.signal,
      });
      setConversation(updated);
    } catch {
      if (controller.current.signal.aborted) return;
      toast.error(t('assistant.approvalMode.saveFailed'));
    } finally {
      setSavingMode(false);
    }
  }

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

  const stopRef = useRef(stop);
  stopRef.current = stop;
  useEffect(() => onStopAssistant(() => void stopRef.current()), []);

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
  }, [open, conversation, busy, pendingText, liveText, liveTool, panelWidth]);

  async function addFiles(files: FileList | File[]) {
    const accepted: {
      name: string;
      mime_type: string;
      data: string;
      size: number;
      preview?: string;
    }[] = [];
    for (const file of Array.from(files)) {
      const lower = file.name.toLowerCase();
      const extensionMime: Record<string, string> = {
        '.json': 'application/json',
        '.yaml': 'application/yaml',
        '.yml': 'application/yaml',
        '.txt': 'text/plain',
        '.csv': 'text/csv',
        '.webp': 'image/webp',
        '.docx':
          'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        '.xlsx':
          'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        '.pdf': 'application/pdf',
      };
      const extension = Object.keys(extensionMime).find((value) =>
        lower.endsWith(value),
      );
      const isText =
        !!extension && !['.docx', '.xlsx', '.pdf'].includes(extension);
      const mime = extension ? extensionMime[extension] : file.type;
      const isImage = [
        'image/png',
        'image/jpeg',
        'image/gif',
        'image/webp',
      ].includes(mime);
      if (
        (!extension && !isImage) ||
        (extension && !extensionMime[extension])
      ) {
        toast.error(t('assistant.attachmentUnsupported'));
        continue;
      }
      if (
        file.size > (isText ? 1024 * 1024 : 5 * 1024 * 1024) ||
        attachments.reduce((n, item) => n + item.size, 0) +
          accepted.reduce((n, item) => n + item.size, 0) +
          file.size >
          10 * 1024 * 1024
      ) {
        toast.error(t('assistant.attachmentTooLarge'));
        continue;
      }
      if (attachments.length + accepted.length >= 5) break;
      const dataUrl = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () =>
          typeof reader.result === 'string' ? resolve(reader.result) : reject();
        reader.onerror = reject;
        reader.readAsDataURL(file);
      });
      const normalizedDataUrl = `data:${mime};base64,${dataUrl.split(',')[1] ?? ''}`;
      accepted.push({
        name: file.name,
        mime_type: mime,
        data: dataUrl.split(',')[1] ?? '',
        size: file.size,
        ...(isImage ? { preview: normalizedDataUrl } : {}),
      });
    }
    if (accepted.length) {
      setAttachments((current) => [...current, ...accepted].slice(0, 5));
      setText((current) =>
        current.trim() ? current : t('assistant.inspectAttachments'),
      );
    }
  }

  function attachmentIcon(name: string) {
    const ext = name.split('.').pop()?.toLowerCase();
    if (['png', 'jpg', 'jpeg', 'gif', 'webp'].includes(ext || ''))
      return FileImage;
    if (['mp3', 'wav', 'ogg', 'm4a', 'flac'].includes(ext || ''))
      return FileAudio;
    if (['mp4', 'mov', 'webm', 'mkv'].includes(ext || '')) return FileVideo;
    if (['zip', '7z', 'tar', 'gz', 'rar'].includes(ext || ''))
      return FileArchive;
    if (['csv', 'xls', 'xlsx'].includes(ext || '')) return FileSpreadsheet;
    if (['json', 'yaml', 'yml', 'xml'].includes(ext || '')) return FileCode;
    return FileText;
  }

  function userMessageContent(content: string) {
    const names: string[] = [];
    const textMarker =
      /Extracted text from attachment\s+("(?:\\.|[^"\\])*"|[^:\n]+):/g;
    for (const match of content.matchAll(textMarker)) {
      try {
        names.push(
          match[1].startsWith('"') ? JSON.parse(match[1]) : match[1].trim(),
        );
      } catch {
        names.push(match[1].trim());
      }
    }
    for (const match of content.matchAll(/\[Attached image: ([^\]]+)\]/g))
      names.push(match[1]);
    const markerAt = [
      content.indexOf('Extracted text from attachment'),
      content.indexOf('[Attached image:'),
    ]
      .filter((index) => index >= 0)
      .reduce((start, index) => Math.min(start, index), content.length);
    const cleanText = content.slice(0, markerAt).trim();
    return (
      <>
        {cleanText && (
          <p className="whitespace-pre-wrap break-words [overflow-wrap:anywhere] leading-relaxed">
            {cleanText}
          </p>
        )}
        {[...new Set(names)].map((name) => {
          const Icon = attachmentIcon(name);
          return (
            <div
              key={name}
              className="flex min-w-0 items-center gap-1.5 text-xs text-muted-foreground"
            >
              <Icon className="size-3.5 shrink-0" aria-hidden="true" />
              <span className="truncate" title={name}>
                {name}
              </span>
            </div>
          );
        })}
      </>
    );
  }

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
      (sendingText &&
        ((!message.trim() && attachments.length === 0) || !modelUuid))
    )
      return;
    if (working) {
      if (sendingText && conversation) await steer(message.trim());
      return;
    }
    const sentText = sendingText ? message.trim() : null;
    const sentAttachments = sendingText ? attachments : [];
    const sentRevision = conversation?.revision ?? 0;
    if (sentText || sentAttachments.length) {
      setPendingText(sentText || t('assistant.inspectAttachments'));
      if (message === text) setText('');
      setAttachments([]);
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
          data: { approval_mode: preferredMode },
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
            ? {
                text: sentText || t('assistant.inspectAttachments'),
                attachments: sentAttachments.map(
                  ({ name, mime_type, data }) => ({ name, mime_type, data }),
                ),
                page: page() ?? undefined,
              }
            : continueRun
              ? { continue_run: true }
              : choices !== undefined
                ? { choices }
                : {
                    approved,
                    ...(approved && needsDangerConfirm && dangerConfirmed
                      ? { confirm_dangerous: true }
                      : {}),
                  }),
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

  const waiting = awaitingApproval || conversation?.status === 'choice';
  const ratingOf = (turn: string) =>
    turn in localFeedback
      ? localFeedback[turn]
      : (conversation?.feedback?.[turn] ?? null);

  async function rateTurn(turn: string, rating: Rating | null, note?: string) {
    if (!conversation) return;
    const before = ratingOf(turn);
    setLocalFeedback((current) => ({
      ...current,
      [turn]: rating ? { rating, note: note ?? null } : null,
    }));
    try {
      await backendClient.request({
        method: 'POST',
        url: `/api/v1/assistant/conversations/${encodeURIComponent(conversation.uuid)}/feedback`,
        data: { turn, rating, note: note || null },
      });
    } catch {
      setLocalFeedback((current) => ({ ...current, [turn]: before }));
      toast.error(t('assistant.feedback.failed'));
    }
  }

  return (
    <>
      {bar &&
        createPortal(
          <Button
            ref={expandButton}
            variant={open && !closing ? 'secondary' : 'ghost'}
            size="sm"
            className="h-8 gap-2 px-3 text-[13px] font-medium text-(--lb-link)"
            aria-expanded={open && !closing}
            aria-controls={panelId}
            onClick={open && !closing ? collapse : expand}
          >
            {working ? (
              <img src="/brand/breath-chat.svg" width="18" height="18" alt="" />
            ) : (
              <RiMagicLine
                aria-hidden="true"
                className="size-3.5 text-(--lb-link)"
              />
            )}
            {t('assistant.ask')}
            {waiting && (
              <Badge className="h-4 px-1.5 text-[10px] font-normal">
                {t('assistant.needsYou')}
              </Badge>
            )}
          </Button>,
          bar,
        )}
      {open && (
        <section
          ref={panelRef}
          style={{ '--assistant-width': `${panelWidth}px` } as CSSProperties}
          id={panelId}
          data-assistant-panel
          inert={closing}
          role="dialog"
          aria-modal={false}
          aria-labelledby={`${panelId}-title`}
          className={`absolute inset-y-0 right-0 z-30 flex w-full overflow-hidden bg-sidebar md:w-[min(var(--assistant-width),100%)] md:border-l lg:relative lg:z-auto lg:w-(--assistant-width) lg:max-w-[calc(100vw-32rem)] lg:shrink-0 lg:border-l-0 ${opening ? styles.opening : ''} ${closing ? styles.closing : ''} ${resizing ? 'select-none' : ''}`}
          onAnimationEnd={(event) => {
            if (event.target === event.currentTarget) setOpening(false);
          }}
          onKeyDown={(event) => {
            // Menus and dialogs opened from here close by themselves.
            if (!event.currentTarget.contains(event.target as Node)) return;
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
            aria-label={t('assistant.resizeWidth')}
            aria-orientation="vertical"
            aria-controls={panelId}
            aria-valuemin={WIDTH_MIN}
            aria-valuemax={WIDTH_MAX}
            aria-valuenow={panelWidth}
            className="group absolute inset-y-0 left-0 z-10 hidden w-2 cursor-col-resize touch-none select-none items-center justify-center focus-visible:outline-none lg:flex"
            onPointerDown={(event) => {
              if (event.button !== 0 || !event.isPrimary) return;
              event.preventDefault();
              resizeStart.current = {
                x: event.clientX,
                width: panelRef.current!.getBoundingClientRect().width,
              };
              setResizing(true);
              event.currentTarget.setPointerCapture(event.pointerId);
            }}
            onPointerMove={(event) => {
              if (resizeStart.current)
                resizeWidth(
                  resizeStart.current.width +
                    resizeStart.current.x -
                    event.clientX,
                );
            }}
            onLostPointerCapture={() => {
              resizeStart.current = null;
              setResizing(false);
            }}
            onKeyDown={(event) => {
              if (
                !['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)
              )
                return;
              event.preventDefault();
              resizeWidth(
                event.key === 'Home'
                  ? WIDTH_MIN
                  : event.key === 'End'
                    ? WIDTH_MAX
                    : panelWidth + (event.key === 'ArrowLeft' ? 24 : -24),
              );
            }}
          >
            <span
              aria-hidden="true"
              className="h-10 w-1 rounded-full bg-transparent transition-colors group-hover:bg-muted-foreground/40 group-focus-visible:bg-muted-foreground/60"
            />
          </div>
          <div className={styles.content}>
            <header className="@container/assistantbar flex shrink-0 items-center gap-1.5 px-4 pb-2 pt-3">
              <h2
                id={`${panelId}-title`}
                className="min-w-0 flex-1 truncate text-sm font-medium @max-md/assistantbar:sr-only"
              >
                {t('assistant.title')}
              </h2>
              <Select
                value={conversation?.uuid ?? 'new'}
                onValueChange={(value) =>
                  onSelect(value === 'new' ? null : value)
                }
              >
                <SelectTrigger
                  aria-label={t('assistant.sessions')}
                  className="w-44 min-w-0 bg-background px-2 text-xs data-[size=default]:h-8 @max-md/assistantbar:flex-1"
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
                          : session.status === 'approval' ||
                              session.status === 'checkpoint'
                            ? '… '
                            : ''}
                        {session.title || t('assistant.newChat')}
                      </span>
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <AssistantSandbox />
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
              >
                <X />
              </Button>
            </header>
            <div
              ref={messageList}
              className="min-h-0 flex-1 space-y-3 overflow-y-auto overscroll-contain px-4 py-2"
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
                  <img src="/brand/chat.svg" width="36" height="36" alt="" />
                  <h3 className="text-base font-semibold tracking-tight">
                    {t('assistant.subtitle')}
                  </h3>
                  <p className="max-w-lg text-[13px] leading-relaxed text-muted-foreground">
                    {t('assistant.welcome')}
                  </p>
                  <div className="-mx-2 grid gap-1 pt-2">
                    {!text &&
                      (['discover', 'build', 'buildWorkflow'] as const).map(
                        (key) => (
                          <Button
                            key={key}
                            type="button"
                            variant="ghost"
                            disabled={busy || !canUseModels}
                            className={starterClass}
                            onClick={() => {
                              setText(t(`assistant.${key}`));
                              input.current?.focus();
                            }}
                          >
                            {key === 'discover' ? (
                              <RiCompass3Line
                                aria-hidden="true"
                                className="text-(--lb-link)"
                              />
                            ) : (
                              <RiMagicLine
                                aria-hidden="true"
                                className="text-(--lb-link)"
                              />
                            )}
                            <span className="flex-1">
                              {t(`assistant.${key}`)}
                            </span>
                            <RiArrowRightLine
                              className="opacity-60"
                              aria-hidden="true"
                            />
                          </Button>
                        ),
                      )}
                    <ExternalAgentDialog
                      onApiIntegration={
                        workspace?.permissions.includes('api_key.manage')
                          ? () => onSettings('apiIntegration')
                          : undefined
                      }
                    >
                      <Button
                        type="button"
                        variant="ghost"
                        className={starterClass}
                      >
                        <RiRobot2Line
                          aria-hidden="true"
                          className="text-(--lb-link)"
                        />
                        <span className="flex-1">
                          {t('assistant.externalAgent.title')}
                        </span>
                        <RiArrowRightLine
                          className="opacity-60"
                          aria-hidden="true"
                        />
                      </Button>
                    </ExternalAgentDialog>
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
                        <div key={index} className="space-y-1">
                          {userMessageContent(message.content)}
                        </div>
                      ))
                    ) : (
                      <AssistantTurn
                        messages={group.messages}
                        feedback={
                          group.messages.at(-1)?.role === 'assistant' &&
                          group.messages.at(-1)?.turn &&
                          !(
                            group === messageGroups.at(-1) &&
                            (working || waiting)
                          )
                            ? ratingOf(group.messages.at(-1)!.turn!)
                            : undefined
                        }
                        onFeedback={(turn, rating, note) =>
                          void rateTurn(turn, rating, note)
                        }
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
              {conversation && awaitingApproval && (
                <Card className="gap-3 py-3">
                  <CardHeader className="px-3">
                    <CardTitle className="text-sm leading-snug">
                      {conversation.status !== 'checkpoint'
                        ? t('assistant.review')
                        : pausedOutsidePlan
                          ? t('assistant.approvalMode.outsidePlanTitle')
                          : t('assistant.approvalMode.planTitle')}
                    </CardTitle>
                    {conversation.status === 'checkpoint' && (
                      <CardDescription className="text-xs">
                        {pausedOutsidePlan
                          ? t('assistant.approvalMode.outsidePlanHint')
                          : t('assistant.approvalMode.planHint')}
                      </CardDescription>
                    )}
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
                          data-testid="assistant-approval-item"
                          className={`space-y-2 rounded-xl p-3 ${
                            isDangerous
                              ? 'border border-destructive/40 bg-destructive/5'
                              : 'bg-muted/70'
                          }`}
                        >
                          <div className="flex items-start justify-between gap-2">
                            <div className="flex min-w-0 items-start gap-1.5">
                              {conversation.status === 'checkpoint' && (
                                <span className="shrink-0 text-xs tabular-nums text-muted-foreground">
                                  {index + 1}.
                                </span>
                              )}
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
                  {needsDangerConfirm && (
                    <div className="flex items-start gap-2 px-3">
                      <Checkbox
                        id="assistant-confirm-dangerous"
                        checked={dangerConfirmed}
                        disabled={busy}
                        onCheckedChange={(checked) =>
                          setDangerConfirmed(checked === true)
                        }
                      />
                      <Label
                        htmlFor="assistant-confirm-dangerous"
                        className="text-xs leading-snug font-normal"
                      >
                        {t('assistant.approvalMode.confirmDangerous')}
                      </Label>
                    </div>
                  )}
                  <CardFooter className="gap-2 px-3">
                    <Button
                      size="sm"
                      variant={needsDangerConfirm ? 'destructive' : 'default'}
                      disabled={
                        busy || (needsDangerConfirm && !dangerConfirmed)
                      }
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
              {resumable && conversation.error === 'model_quota_exceeded' && (
                <AssistantQuotaNotice
                  langbotModels={
                    !!models.find(
                      (model) =>
                        model.uuid === (conversation.model_uuid || modelUuid),
                    )?.langbot
                  }
                  topUpUrl={
                    isWorkspaceOwner && systemInfo.cloud_service_url
                      ? spaceLink(
                          `${systemInfo.cloud_service_url}/profile?tab=billing`,
                          'assistant_billing',
                        )
                      : undefined
                  }
                  busy={busy}
                  onModelSettings={() => onSettings('models')}
                  onRetry={() => void submit(undefined, undefined, true)}
                />
              )}
              {resumable && conversation.error !== 'model_quota_exceeded' && (
                <div className="space-y-2">
                  <p className="text-sm text-muted-foreground">
                    {t(
                      conversation.error === 'time_budget'
                        ? 'assistant.timeBudget'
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
                className={`mx-3 mb-1 flex shrink-0 flex-col gap-1 rounded-(--lb-radius-card) p-1.5 md:mx-4 ${styles.composer}`}
                onSubmit={(event) => {
                  event.preventDefault();
                  void submit();
                }}
                onDragOver={(event) => {
                  event.preventDefault();
                  setDraggingFiles(true);
                }}
                onDragLeave={(event) => {
                  if (
                    !event.currentTarget.contains(event.relatedTarget as Node)
                  )
                    setDraggingFiles(false);
                }}
                onDrop={(event) => {
                  event.preventDefault();
                  setDraggingFiles(false);
                  void addFiles(event.dataTransfer.files);
                }}
              >
                {place && (
                  <div className="flex min-w-0 px-1">
                    <PageChip place={place} onLeaveOut={leaveOut} />
                  </div>
                )}
                {draggingFiles && (
                  <div className="rounded-xl bg-muted p-3 text-center text-xs text-muted-foreground">
                    {t('assistant.dropFiles')}
                  </div>
                )}
                {!!attachments.length && (
                  <div
                    data-testid="assistant-attachment-list"
                    className="max-h-28 overflow-y-auto overscroll-contain flex flex-wrap gap-2 px-1 pt-1"
                  >
                    {attachments.map((file, index) => {
                      const Icon = attachmentIcon(file.name);
                      return (
                        <div
                          key={`${file.name}-${index}`}
                          data-testid="assistant-attachment-card"
                          className="flex h-6 w-36 flex-none min-w-0 items-center gap-1 overflow-hidden rounded-lg border bg-muted px-1 py-1 text-xs"
                        >
                          {file.preview ? (
                            <img
                              src={file.preview}
                              alt=""
                              className="size-4 shrink-0 rounded object-cover"
                            />
                          ) : (
                            <Icon className="size-4 shrink-0 text-muted-foreground" />
                          )}
                          <span
                            className="min-w-0 flex-1 truncate"
                            title={file.name}
                          >
                            {file.name}
                          </span>
                          <button
                            type="button"
                            aria-label={t('assistant.removeAttachment')}
                            className="shrink-0"
                            onClick={() =>
                              setAttachments((current) =>
                                current.filter((_, i) => i !== index),
                              )
                            }
                          >
                            <X className="size-3" />
                          </button>
                        </div>
                      );
                    })}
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
                  className="[field-sizing:content] max-h-40 min-h-12 resize-none border-0 bg-transparent px-2 py-1.5 text-sm shadow-none focus-visible:ring-0 dark:bg-transparent"
                />
                <div className="@container flex w-full items-center gap-1.5">
                  <input
                    ref={fileInput}
                    type="file"
                    multiple
                    accept=".json,.yaml,.yml,.txt,.csv,.docx,.xlsx,.pdf,image/png,image/jpeg,image/gif,image/webp"
                    className="hidden"
                    onChange={(event) => {
                      if (event.target.files) void addFiles(event.target.files);
                      event.target.value = '';
                    }}
                  />
                  {/* Tools that shape the message sit on the left; what runs
                      it, the model and the send button, sits on the right. */}
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    className="size-7 rounded-lg"
                    aria-label={t('assistant.addAttachment')}
                    title={t('assistant.addAttachment')}
                    onClick={() => fileInput.current?.click()}
                  >
                    <Paperclip className="size-4" />
                  </Button>
                  {open && (
                    <span
                      className="shrink-0"
                      title={
                        modeSupported
                          ? undefined
                          : t('assistant.approvalMode.unsupported')
                      }
                    >
                      <AssistantApprovalMode
                        value={approvalMode}
                        disabled={
                          !modeSupported || working || loading || savingMode
                        }
                        saving={savingMode}
                        onChange={(mode) => void changeApprovalMode(mode)}
                        iconOnly
                      />
                    </span>
                  )}
                  <div className="ml-auto flex min-w-0 items-center gap-1">
                    {open && (
                      <div
                        className="max-w-56 min-w-0"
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
                      className="size-8"
                      aria-label={t('assistant.send')}
                      disabled={
                        loading ||
                        stopping ||
                        deferredText !== null ||
                        (!text.trim() && attachments.length === 0) ||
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
          </div>
        </section>
      )}
      <QrCodeLoginDialog
        open={qrDialogOpen}
        onOpenChange={setQrDialogOpen}
        platform={qrDialogPlatform}
        onSuccess={handleQrLoginSuccess}
      />
    </>
  );
}
