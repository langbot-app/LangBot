import { useCurrentWorkspace } from '@/app/infra/http';
import ChatReminders from '@/app/home/schedules/ChatReminders';
import SessionPushWebhooks from './SessionPushWebhooks';
import { Input } from '@/components/ui/input';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
  DialogFooter,
} from '@/components/ui/dialog';
import LoadErrorState from '@/components/LoadErrorState';
import React, {
  useState,
  useEffect,
  useRef,
  useCallback,
  useMemo,
  forwardRef,
  useImperativeHandle,
} from 'react';
import { useTranslation } from 'react-i18next';
import { httpClient } from '@/app/infra/http/HttpClient';
import { ScrollArea } from '@/components/ui/scroll-area';
import { cn } from '@/lib/utils';
import {
  RotateCcw,
  Ban,
  Bot,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Workflow,
  ThumbsUp,
  ThumbsDown,
  ShieldCheck,
  ShieldOff,
  Wrench,
  User,
  Users,
  X,
  ArrowUpRight,
} from 'lucide-react';
import { Link } from 'react-router-dom';
import CopyableId from '@/components/CopyableId';
import { toast } from 'sonner';
import BotAdminsDialog, {
  useBotAdmins,
} from '@/app/home/bots/components/bot-admins/BotAdminsDialog';
import type { BotAdmin } from '@/app/home/bots/components/bot-admins/BotAdminsDialog';
import {
  MessageChainComponent,
  Plain,
  At,
  Image,
  Quote,
  Voice,
} from '@/app/infra/entities/message';
import { PIPELINE_DISCARD } from '@/app/home/bots/components/bot-form/EventBindingsEditor';
import {
  parseGroupMemberSessionId,
  parseSessionType,
  sessionGroupId,
} from './session-scope';

interface SessionInfo {
  session_id: string;
  bot_id: string;
  bot_name: string;
  pipeline_id: string;
  pipeline_name: string;
  message_count: number;
  start_time: string;
  last_activity: string;
  is_active: boolean;
  platform?: string | null;
  user_id?: string | null;
  user_name?: string | null;
}

interface SessionMessage {
  id: string;
  timestamp: string;
  bot_id: string;
  bot_name: string;
  pipeline_id: string;
  pipeline_name: string;
  message_content: string;
  session_id: string;
  status: string;
  level: string;
  platform?: string | null;
  user_id?: string | null;
  runner_name?: string | null;
  variables?: string | null;
  role?: string | null;
}

interface SessionFeedback {
  feedback_type: number; // 1=like, 2=dislike
  feedback_content?: string | null;
  stream_id?: string | null;
}

interface SessionToolCall {
  id: string;
  timestamp: string;
  tool_name: string;
  tool_source: string;
  duration: number;
  status: string;
  message_id?: string | null;
  arguments?: string | null;
  result?: string | null;
  error_message?: string | null;
}

type SessionTimelineItem =
  | {
      id: string;
      type: 'message';
      timestamp: number;
      order: number;
      message: SessionMessage;
    }
  | {
      id: string;
      type: 'tool';
      timestamp: number;
      order: number;
      toolCall: SessionToolCall;
    };

export interface BotSessionMonitorHandle {
  refreshSessions: () => Promise<void>;
}

interface BotSessionMonitorProps {
  botId: string;
}

const SESSION_PAGE_SIZE = 20;
const MESSAGE_PAGE_SIZE = 50;

const localDateBoundaryToISOString = (
  dateValue: string,
  endOfDay: boolean,
): string => {
  const [year, month, day] = dateValue.split('-').map(Number);
  return new Date(
    year,
    month - 1,
    day,
    endOfDay ? 23 : 0,
    endOfDay ? 59 : 0,
    endOfDay ? 59 : 0,
    endOfDay ? 999 : 0,
  ).toISOString();
};

const BotSessionMonitor = forwardRef<
  BotSessionMonitorHandle,
  BotSessionMonitorProps
>(function BotSessionMonitor({ botId }, ref) {
  const { t } = useTranslation();
  const workspace = useCurrentWorkspace();
  const canReset = workspace?.permissions.includes('resource.manage') ?? false;
  const [resetTarget, setResetTarget] = useState<string | null>(null);
  const [resetting, setResetting] = useState(false);
  // How far a reset reaches for the selected group session: one member, or the
  // whole group when its Chat shares context (or the session predates per-member
  // records). null = not a group session, or the Chat could not be read.
  const [resetScope, setResetScope] = useState<'member' | 'group' | null>(null);
  const resetContext = async () => {
    if (!resetTarget || resetting) return;
    setResetting(true);
    try {
      await httpClient.resetSessionContext(botId, resetTarget);
      toast.success(t('bots.sessionMonitor.resetSuccess'));
      setResetTarget(null);
    } catch {
      toast.error(t('bots.sessionMonitor.resetError'));
    } finally {
      setResetting(false);
    }
  };
  const [sessions, setSessions] = useState<SessionInfo[]>([]);
  const [sessionTotal, setSessionTotal] = useState(0);
  const [sessionPage, setSessionPage] = useState(0);
  const [startDate, setStartDate] = useState('');
  const [endDate, setEndDate] = useState('');
  const [userQuery, setUserQuery] = useState('');
  const [appliedUserQuery, setAppliedUserQuery] = useState('');
  const [groupFilter, setGroupFilter] = useState<string | null>(null);
  const [selectedSessionId, setSelectedSessionId] = useState<string | null>(
    null,
  );
  const [messages, setMessages] = useState<SessionMessage[]>([]);
  const [messageTotal, setMessageTotal] = useState(0);
  const [messagePage, setMessagePage] = useState(0);
  const [loadingSessions, setLoadingSessions] = useState(false);
  const [loadingMessages, setLoadingMessages] = useState(false);
  const [sessionError, setSessionError] = useState(false);
  const [messageError, setMessageError] = useState(false);
  const [analysisError, setAnalysisError] = useState(false);
  const [feedbackMap, setFeedbackMap] = useState<
    Record<string, SessionFeedback>
  >({});
  const [toolCalls, setToolCalls] = useState<SessionToolCall[]>([]);
  const [expandedToolCallIds, setExpandedToolCallIds] = useState<
    Record<string, boolean>
  >({});
  const messagesContainerRef = useRef<HTMLDivElement>(null);
  const sessionRequestIdRef = useRef(0);
  const messageRequestIdRef = useRef(0);
  const retriedImageMessagesRef = useRef(new Set<string>());
  const imageRefreshRef = useRef<Promise<void> | null>(null);
  const { admins, reload: reloadAdmins } = useBotAdmins(botId);
  const [adminsDialogOpen, setAdminsDialogOpen] = useState(false);
  const [togglingAdmin, setTogglingAdmin] = useState<string | null>(null);

  // Bot admins are people, not group chats. Group sessions never map to an
  // admin target, so the UI cannot grant a whole group admin privileges.
  const adminLauncherType = (sessionId: string): 'person' | null =>
    parseSessionType(sessionId) === 'person' ? 'person' : null;

  const isSessionAdmin = (session: SessionInfo): boolean => {
    const type = adminLauncherType(session.session_id);
    const lid =
      session.user_id ??
      session.session_id.replace(
        /^.*?[._](?:PERSON|GROUP|person|group)[._]/i,
        '',
      );
    return admins.some(
      (a: BotAdmin) => a.launcher_type === type && a.launcher_id === lid,
    );
  };

  const toggleAdmin = async (session: SessionInfo) => {
    const type = adminLauncherType(session.session_id);
    if (!type) return;
    const lid =
      session.user_id ??
      session.session_id.replace(
        /^.*?[._](?:PERSON|GROUP|person|group)[._]/i,
        '',
      );
    const key = session.session_id;
    setTogglingAdmin(key);
    try {
      const existing = admins.find(
        (a: BotAdmin) => a.launcher_type === type && a.launcher_id === lid,
      );
      if (existing) {
        await httpClient.deleteBotAdmin(botId, existing.id);
        toast.success(t('bots.admins.deleteSuccess'));
      } else {
        await httpClient.addBotAdmin(botId, type, lid);
        toast.success(t('bots.admins.addSuccess'));
      }
      await reloadAdmins();
    } catch {
      toast.error(t('bots.admins.addError'));
    } finally {
      setTogglingAdmin(null);
    }
  };

  const abbreviateId = (id: string): string => {
    if (id.length <= 10) return id;
    return `${id.slice(0, 4)}..${id.slice(-4)}`;
  };

  const loadSessions = useCallback(async () => {
    const requestId = ++sessionRequestIdRef.current;
    setLoadingSessions(true);
    setSessionError(false);
    setSessions([]);
    try {
      const response = await httpClient.getBotSessions(botId, {
        limit: SESSION_PAGE_SIZE,
        offset: sessionPage * SESSION_PAGE_SIZE,
        startTime: startDate
          ? localDateBoundaryToISOString(startDate, false)
          : undefined,
        endTime: endDate
          ? localDateBoundaryToISOString(endDate, true)
          : undefined,
        userQuery: appliedUserQuery || undefined,
        launcherId: groupFilter ?? undefined,
      });
      if (requestId !== sessionRequestIdRef.current) return;
      setSessions(response.sessions ?? []);
      setSessionTotal(response.total ?? 0);
    } catch (error) {
      if (requestId === sessionRequestIdRef.current) {
        console.error('Failed to load sessions:', error);
        setSessionError(true);
      }
    } finally {
      if (requestId === sessionRequestIdRef.current) {
        setLoadingSessions(false);
      }
    }
  }, [appliedUserQuery, botId, endDate, groupFilter, sessionPage, startDate]);

  useImperativeHandle(
    ref,
    () => ({
      refreshSessions: loadSessions,
    }),
    [loadSessions],
  );

  const loadMessages = useCallback(
    async (sessionId: string, page: number) => {
      const requestId = ++messageRequestIdRef.current;
      setLoadingMessages(true);
      setMessageError(false);
      setAnalysisError(false);
      setMessages([]);
      setToolCalls([]);
      setFeedbackMap({});
      setExpandedToolCallIds({});
      try {
        const messagesRes = await httpClient.getSessionMessages(
          sessionId,
          MESSAGE_PAGE_SIZE,
          page * MESSAGE_PAGE_SIZE,
          botId,
        );
        if (requestId !== messageRequestIdRef.current) return;
        const sorted = (messagesRes.messages ?? []).sort(
          (a, b) =>
            new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime(),
        );
        setMessages(sorted);
        setMessageTotal(messagesRes.total ?? 0);

        try {
          const analysisRes = await httpClient.getSessionAnalysis<{
            tool_calls?: SessionToolCall[];
          }>(sessionId, botId, {
            startTime: sorted[0]?.timestamp,
            endTime: sorted[sorted.length - 1]?.timestamp,
          });
          if (requestId !== messageRequestIdRef.current) return;
          setToolCalls(analysisRes?.tool_calls ?? []);
        } catch (analysisError) {
          if (requestId !== messageRequestIdRef.current) return;
          console.error('Failed to load session tool calls:', analysisError);
          setToolCalls([]);
          setAnalysisError(true);
        }

        // Collect user message IDs for feedback matching
        const userMsgIds = new Set(
          sorted.filter(isUserMessage).map((m) => m.id),
        );

        if (userMsgIds.size > 0) {
          // Fetch feedback for this bot, then match by stream_id locally
          const feedbackRes = await httpClient.get<{
            feedback: SessionFeedback[];
          }>(
            `/api/v1/monitoring/feedback?botId=${encodeURIComponent(botId)}&limit=200`,
          );
          if (requestId !== messageRequestIdRef.current) return;

          const map: Record<string, SessionFeedback> = {};
          if (feedbackRes?.feedback) {
            for (const fb of feedbackRes.feedback) {
              if (fb.stream_id && userMsgIds.has(fb.stream_id)) {
                map[fb.stream_id] = fb;
              }
            }
          }
          setFeedbackMap(map);
        } else {
          setFeedbackMap({});
        }
      } catch (error) {
        if (requestId === messageRequestIdRef.current) {
          console.error('Failed to load session messages:', error);
          setMessageError(true);
        }
      } finally {
        if (requestId === messageRequestIdRef.current) {
          setLoadingMessages(false);
        }
      }
    },
    [botId],
  );

  useEffect(() => {
    loadSessions();
    return () => {
      sessionRequestIdRef.current += 1;
    };
  }, [loadSessions]);

  useEffect(() => {
    setSelectedSessionId(null);
    setMessagePage(0);
  }, [appliedUserQuery, botId, endDate, groupFilter, sessionPage, startDate]);

  useEffect(() => {
    retriedImageMessagesRef.current.clear();
    imageRefreshRef.current = null;
    if (selectedSessionId) {
      loadMessages(selectedSessionId, messagePage);
    } else {
      messageRequestIdRef.current += 1;
      setLoadingMessages(false);
      setMessageError(false);
      setAnalysisError(false);
      setMessages([]);
      setMessageTotal(0);
      setToolCalls([]);
      setExpandedToolCallIds({});
      setFeedbackMap({});
    }
    return () => {
      messageRequestIdRef.current += 1;
    };
  }, [selectedSessionId, messagePage, loadMessages]);

  useEffect(() => {
    if (loadingMessages || messageError) return;
    if (messages.length === 0 && toolCalls.length === 0) return;
    // The timeline is hidden until all message data has finished loading.
    const frame = requestAnimationFrame(() => {
      const container = messagesContainerRef.current;
      if (container) {
        const viewport = container.querySelector(
          '[data-radix-scroll-area-viewport]',
        );
        const scrollTarget = viewport || container;
        scrollTarget.scrollTop = scrollTarget.scrollHeight;
      }
    });
    return () => cancelAnimationFrame(frame);
  }, [loadingMessages, messageError, messages, toolCalls]);

  const parseMessageChain = (content: string): MessageChainComponent[] => {
    try {
      const parsed = JSON.parse(content);
      if (Array.isArray(parsed)) {
        return parsed as MessageChainComponent[];
      }
      if (parsed && typeof parsed === 'object') {
        const chain = parsed.message_chain ?? parsed.event?.message_chain;
        if (Array.isArray(chain)) return chain as MessageChainComponent[];
        if (Array.isArray(chain?.root))
          return chain.root as MessageChainComponent[];
        if (Array.isArray(parsed.contents)) {
          const components: MessageChainComponent[] = [];
          for (const part of parsed.contents) {
            if (part.type === 'text' && typeof part.text === 'string') {
              components.push({ type: 'Plain', text: part.text } as Plain);
            } else if (part.type === 'image' && part.image_url) {
              components.push({
                type: 'Image',
                url: part.image_url,
              } as MessageChainComponent);
            }
          }
          if (components.length) return components;
        }
        if (typeof parsed.text === 'string') {
          return [{ type: 'Plain', text: parsed.text } as Plain];
        }
      }
    } catch {
      // Not JSON, return as plain text
    }
    return [{ type: 'Plain', text: content } as Plain];
  };

  function isUserMessage(msg: SessionMessage): boolean {
    // Older processing-error records inherited the default user role.
    if (msg.status === 'error' && msg.message_content.startsWith('Error: ')) {
      return false;
    }
    if (msg.role === 'assistant') return false;
    if (msg.role === 'user') return true;
    return !msg.runner_name;
  }

  const refreshFailedImage = (messageId: string) => {
    if (!selectedSessionId || retriedImageMessagesRef.current.has(messageId))
      return;
    retriedImageMessagesRef.current.add(messageId);
    if (imageRefreshRef.current) return;
    const requestId = messageRequestIdRef.current;
    const request = httpClient
      .getSessionMessages(
        selectedSessionId,
        MESSAGE_PAGE_SIZE,
        messagePage * MESSAGE_PAGE_SIZE,
        botId,
      )
      .then((response) => {
        if (requestId !== messageRequestIdRef.current) return;
        setMessages(
          (response.messages ?? []).sort(
            (a, b) =>
              new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime(),
          ),
        );
      })
      .catch(() => {
        /* Keep the failed image visible until the next manual refresh. */
      })
      .finally(() => {
        if (imageRefreshRef.current === request) imageRefreshRef.current = null;
      });
    imageRefreshRef.current = request;
  };

  const renderMessageComponent = (
    component: MessageChainComponent,
    index: number,
    messageId: string,
  ) => {
    switch (component.type) {
      case 'Plain':
        return <span key={index}>{(component as Plain).text}</span>;

      case 'At': {
        const atComponent = component as At;
        const displayName =
          atComponent.display || atComponent.target?.toString() || '';
        return (
          <span
            key={index}
            className="inline-flex align-middle mx-0.5 px-1.5 py-0.5 bg-(--lb-selection) text-(--lb-link) rounded-md text-xs font-medium"
          >
            @{displayName}
          </span>
        );
      }

      case 'AtAll':
        return (
          <span
            key={index}
            className="inline-flex align-middle mx-0.5 px-1.5 py-0.5 bg-(--lb-selection) text-(--lb-link) rounded-md text-xs font-medium"
          >
            @All
          </span>
        );

      case 'Image': {
        const img = component as Image;
        const imageUrl = img.url || (img.base64 ? img.base64 : '');
        if (!imageUrl) {
          return (
            <span
              key={index}
              className="inline-flex items-center gap-1 text-muted-foreground text-xs"
            >
              [Image]
            </span>
          );
        }
        return (
          <div key={index} className="my-1.5">
            <img
              src={imageUrl}
              alt="Image"
              referrerPolicy="no-referrer"
              onError={() => refreshFailedImage(messageId)}
              className="max-w-full max-h-52 rounded-lg"
            />
          </div>
        );
      }

      case 'Voice': {
        const voice = component as Voice;
        const voiceUrl = voice.base64 || voice.url || '';
        if (!voiceUrl) {
          return (
            <span
              key={index}
              className="inline-flex items-center gap-1 text-muted-foreground text-xs"
            >
              🎙 [Voice]
            </span>
          );
        }
        return (
          <div key={index} className="my-1">
            <audio controls src={voiceUrl} className="h-8 max-w-[220px]" />
          </div>
        );
      }

      case 'Quote': {
        const quote = component as Quote;
        return (
          <div
            key={index}
            className="mb-2 pl-2.5 border-l-2 border-muted-foreground/50 opacity-80"
          >
            <div className="text-sm">
              {quote.origin?.map((comp, idx) =>
                renderMessageComponent(
                  comp as MessageChainComponent,
                  idx,
                  messageId,
                ),
              )}
            </div>
          </div>
        );
      }

      case 'Source':
        return null;

      case 'File': {
        const file = component as MessageChainComponent & { name?: string };
        return (
          <span key={index} className="text-muted-foreground text-xs">
            📎 {file.name || 'File'}
          </span>
        );
      }

      default:
        return (
          <span key={index} className="text-muted-foreground text-xs">
            [{component.type}]
          </span>
        );
    }
  };

  const renderMessageContent = (msg: SessionMessage) => {
    const chain = parseMessageChain(msg.message_content);
    return (
      <div className="whitespace-pre-wrap break-words">
        {chain.map((component, index) =>
          renderMessageComponent(component, index, msg.id),
        )}
      </div>
    );
  };

  // Backend timestamps may lack timezone indicator; treat as UTC
  const parseTimestamp = (timestamp: string): Date => {
    if (!timestamp) return new Date(0);
    const hasTimezone =
      timestamp.endsWith('Z') || /[+-]\d{2}:?\d{2}$/.test(timestamp);
    return new Date(hasTimezone ? timestamp : timestamp + 'Z');
  };

  const formatTime = (timestamp: string): string => {
    if (!timestamp) return '';
    const date = parseTimestamp(timestamp);
    const hours = date.getHours().toString().padStart(2, '0');
    const minutes = date.getMinutes().toString().padStart(2, '0');
    return `${hours}:${minutes}`;
  };

  const formatRelativeTime = (timestamp: string): string => {
    if (!timestamp) return '';
    const date = parseTimestamp(timestamp);
    const now = new Date();
    const diffMs = now.getTime() - date.getTime();
    const diffMins = Math.floor(diffMs / 60000);
    const diffHours = Math.floor(diffMs / 3600000);
    const diffDays = Math.floor(diffMs / 86400000);

    if (diffMins < 1) return '<1m';
    if (diffMins < 60) return `${diffMins}m`;
    if (diffHours < 24) return `${diffHours}h`;
    return `${diffDays}d`;
  };

  const formatDuration = (durationMs: number): string => {
    if (!durationMs) return '0ms';
    if (durationMs < 1000) return `${durationMs}ms`;
    return `${(durationMs / 1000).toFixed(2)}s`;
  };

  const truncateToolDetail = (value?: string | null): string => {
    if (!value) return '';
    return value.length > 600 ? `${value.slice(0, 600)}...` : value;
  };

  const toggleToolCallDetails = (toolCallId: string) => {
    setExpandedToolCallIds((previous) => ({
      ...previous,
      [toolCallId]: !previous[toolCallId],
    }));
  };

  const feedbackByMessageId = useMemo(() => {
    const map: Record<string, SessionFeedback> = {};

    for (let index = 0; index < messages.length; index++) {
      const msg = messages[index];
      if (isUserMessage(msg)) continue;

      for (let previousIndex = index - 1; previousIndex >= 0; previousIndex--) {
        const previousMessage = messages[previousIndex];
        if (isUserMessage(previousMessage)) {
          const feedback = feedbackMap[previousMessage.id];
          if (feedback) {
            map[msg.id] = feedback;
          }
          break;
        }
      }
    }

    return map;
  }, [feedbackMap, messages]);

  const timelineItems = useMemo<SessionTimelineItem[]>(() => {
    const messageItems: SessionTimelineItem[] = messages.map(
      (message, index) => ({
        id: `message-${message.id}`,
        type: 'message',
        timestamp: parseTimestamp(message.timestamp).getTime(),
        order: index * 2,
        message,
      }),
    );
    const toolItems: SessionTimelineItem[] = toolCalls.map(
      (toolCall, index) => ({
        id: `tool-${toolCall.id}`,
        type: 'tool',
        timestamp: parseTimestamp(toolCall.timestamp).getTime(),
        order: index * 2 + 1,
        toolCall,
      }),
    );

    return [...messageItems, ...toolItems].sort(
      (a, b) => a.timestamp - b.timestamp || a.order - b.order,
    );
  }, [messages, toolCalls]);

  const selectedSession = sessions.find(
    (s) => s.session_id === selectedSessionId,
  );
  const selectedGroupId = selectedSessionId
    ? sessionGroupId(selectedSessionId)
    : null;

  // Whether the selected group's Chat shares one context across members, so
  // the header can explain why a group session still names a sender.
  const [contextScope, setContextScope] = useState<'member' | 'group' | null>(
    null,
  );
  const selectedPipelineId = selectedSession?.pipeline_id;
  useEffect(() => {
    setContextScope(null);
    if (!selectedGroupId || !selectedPipelineId) return;
    let cancelled = false;
    httpClient
      .getPipeline(selectedPipelineId)
      .then((resp) => {
        if (cancelled) return;
        const runner = (
          resp.pipeline.config?.ai as
            { runner?: Record<string, unknown> } | undefined
        )?.runner;
        setContextScope(
          runner?.['group-context'] === 'group' ? 'group' : 'member',
        );
      })
      .catch(() => {
        /* The scope badge is optional. */
      });
    return () => {
      cancelled = true;
    };
  }, [selectedGroupId, selectedPipelineId]);

  const resetScopeRequestRef = useRef(0);
  const openReset = (session: SessionInfo) => {
    const requestId = ++resetScopeRequestRef.current;
    setResetTarget(session.session_id);
    setResetScope(null);
    if (!parseGroupMemberSessionId(session.session_id)) {
      // Whole-group IDs always reset the shared group conversation.
      if (sessionGroupId(session.session_id)) setResetScope('group');
      return;
    }
    if (!session.pipeline_id) {
      setResetScope('member');
      return;
    }
    httpClient
      .getPipeline(session.pipeline_id)
      .then((resp) => {
        if (requestId !== resetScopeRequestRef.current) return;
        const runner = (
          resp.pipeline.config?.ai as
            { runner?: Record<string, unknown> } | undefined
        )?.runner;
        setResetScope(
          runner?.['group-context'] === 'group' ? 'group' : 'member',
        );
      })
      .catch(() => {
        // Keep the generic description when the Chat cannot be read.
      });
  };

  const applyGroupFilter = (groupId: string | null) => {
    setSessionPage(0);
    setGroupFilter(groupId);
  };
  const sessionPageCount = Math.max(
    1,
    Math.ceil(sessionTotal / SESSION_PAGE_SIZE),
  );
  const messagePageCount = Math.max(
    1,
    Math.ceil(messageTotal / MESSAGE_PAGE_SIZE),
  );

  const applyUserSearch = () => {
    setSessionPage(0);
    setAppliedUserQuery(userQuery.trim());
  };

  return (
    <>
      <div
        className="@container/sessions flex h-full min-h-0 min-w-0 overflow-hidden rounded-(--lb-radius-card) border"
        data-testid="bot-session-browser"
      >
        {/* Left Panel: Session List */}
        <div
          className={cn(
            'flex min-h-0 w-full shrink-0 flex-col bg-muted/75 @3xl/sessions:w-[19.5rem] @3xl/sessions:border-r',
            selectedSessionId && '@max-3xl/sessions:hidden',
          )}
        >
          {/* Admin header */}
          <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 px-4 pt-4 pb-1">
            <button
              type="button"
              className="inline-flex cursor-pointer items-center gap-1.5 rounded-md text-sm font-medium text-(--lb-link) transition-colors hover:underline"
              onClick={() => setAdminsDialogOpen(true)}
            >
              <ShieldCheck className="size-4" />
              <span>
                {t('bots.admins.configureAdmins')}
                {admins.length > 0 && (
                  <span className="ml-1 tabular-nums text-xs text-muted-foreground">
                    ({admins.length})
                  </span>
                )}
              </span>
            </button>
            <span className="text-[11px] text-muted-foreground tabular-nums">
              {t('bots.sessionMonitor.totalSessions', {
                count: sessionTotal,
              })}
            </span>
          </div>
          <div className="shrink-0 space-y-2 px-3 py-3">
            <div className="flex gap-2">
              <Input
                value={userQuery}
                onChange={(event) => setUserQuery(event.target.value)}
                onKeyDown={(event) =>
                  event.key === 'Enter' && applyUserSearch()
                }
                aria-label={t('bots.sessionMonitor.userSearch')}
                placeholder={t('bots.sessionMonitor.userSearch')}
                className="h-9 min-w-0 flex-1 bg-background"
              />
              <Button
                type="button"
                onClick={applyUserSearch}
                variant="outline"
                size="sm"
                className="h-9"
              >
                {t('common.search')}
              </Button>
            </div>
            <div className="grid grid-cols-2 gap-2">
              <input
                type="date"
                value={startDate}
                max={endDate || undefined}
                onChange={(event) => {
                  setSessionPage(0);
                  setStartDate(event.target.value);
                }}
                aria-label={t('bots.sessionMonitor.startDate')}
                className="h-9 w-full min-w-0 rounded-xl border border-input bg-background px-2 text-xs focus-visible:outline-ring"
              />
              <input
                type="date"
                value={endDate}
                min={startDate || undefined}
                onChange={(event) => {
                  setSessionPage(0);
                  setEndDate(event.target.value);
                }}
                aria-label={t('bots.sessionMonitor.endDate')}
                className="h-9 w-full min-w-0 rounded-xl border border-input bg-background px-2 text-xs focus-visible:outline-ring"
              />
            </div>
            {groupFilter && (
              <div className="flex items-center gap-1 rounded-lg bg-background px-2 py-1 text-[11px]">
                <Users className="size-3 shrink-0" />
                <span className="min-w-0 flex-1 truncate" title={groupFilter}>
                  {t('bots.sessionMonitor.groupFilterActive', {
                    group: abbreviateId(groupFilter),
                  })}
                </span>
                <button
                  type="button"
                  onClick={() => applyGroupFilter(null)}
                  className="shrink-0 text-muted-foreground hover:text-foreground"
                  aria-label={t('bots.sessionMonitor.clearGroupFilter')}
                  title={t('bots.sessionMonitor.clearGroupFilter')}
                >
                  <X className="size-3" />
                </button>
              </div>
            )}
          </div>
          {/* Session List */}
          <ScrollArea className="flex-1 min-h-0">
            {loadingSessions && sessions.length === 0 ? (
              <div className="flex items-center justify-center py-12 text-sm text-muted-foreground">
                {t('bots.sessionMonitor.loading')}
              </div>
            ) : sessionError ? (
              <LoadErrorState
                compact
                title={t('monitoring.loadError')}
                onRetry={loadSessions}
              />
            ) : sessions.length === 0 ? (
              <div
                className={cn(
                  'text-center text-muted-foreground py-12 text-sm',
                  !selectedSessionId && '@3xl/sessions:hidden',
                )}
              >
                {t('bots.sessionMonitor.noSessions')}
              </div>
            ) : (
              <div className="p-1.5">
                {sessions.map((session) => {
                  const isSelected = selectedSessionId === session.session_id;
                  const sessionType = parseSessionType(session.session_id);
                  const memberGroup = parseGroupMemberSessionId(
                    session.session_id,
                  )?.groupId;
                  return (
                    <button
                      type="button"
                      key={session.session_id}
                      aria-pressed={isSelected}
                      className={cn(
                        'w-full text-left px-3 py-3 rounded-[14px] transition-colors cursor-pointer focus-visible:outline-ring',
                        isSelected
                          ? 'bg-(--lb-selection) text-(--lb-link)'
                          : 'hover:bg-background',
                      )}
                      onClick={() => {
                        setSelectedSessionId(session.session_id);
                        setMessagePage(0);
                      }}
                    >
                      {(() => {
                        // Group sessions lead with the group: that is the
                        // chat routing rules and context scope refer to.
                        const groupId = sessionGroupId(session.session_id);
                        const person =
                          session.user_name || session.user_id || '';
                        return (
                          <>
                            <div className="mb-0.5 flex items-center justify-between gap-2">
                              <span className="flex min-w-0 items-center gap-1.5 text-sm font-medium">
                                {groupId ? (
                                  <Users className="size-3.5 shrink-0 text-muted-foreground" />
                                ) : sessionType === 'person' ? (
                                  <User className="size-3.5 shrink-0 text-muted-foreground" />
                                ) : null}
                                <span className="truncate">
                                  {groupId
                                    ? t('bots.sessionMonitor.groupTitle', {
                                        group: abbreviateId(groupId),
                                      })
                                    : person || session.session_id.slice(0, 12)}
                                </span>
                              </span>
                              <span className="flex shrink-0 items-center gap-1 text-[11px] tabular-nums text-muted-foreground">
                                {session.is_active && (
                                  <span
                                    className="inline-block size-1.5 rounded-full bg-green-500"
                                    title={t('bots.sessionMonitor.active')}
                                  />
                                )}
                                {formatRelativeTime(session.last_activity)}
                              </span>
                            </div>
                            <div className="truncate pl-5 text-xs text-muted-foreground">
                              {groupId
                                ? person &&
                                  t(
                                    memberGroup
                                      ? 'bots.sessionMonitor.memberLine'
                                      : 'bots.sessionMonitor.lastSenderLine',
                                    { name: person },
                                  )
                                : session.user_id && session.user_name
                                  ? abbreviateId(session.user_id)
                                  : t('bots.sessionMonitor.privateChat')}
                            </div>
                          </>
                        );
                      })()}
                    </button>
                  );
                })}
              </div>
            )}
          </ScrollArea>
          {(sessionPage > 0 || sessionPageCount > 1) && (
            <div className="flex h-12 shrink-0 items-center justify-between px-3 text-xs">
              <button
                type="button"
                aria-label={t('common.previous')}
                disabled={sessionPage === 0 || loadingSessions}
                onClick={() => setSessionPage((page) => Math.max(0, page - 1))}
                className="cursor-pointer rounded-xl p-2 hover:bg-background disabled:opacity-40"
              >
                <ChevronLeft className="size-3.5" />
              </button>
              <span className="tabular-nums text-muted-foreground">
                {sessionPage + 1} / {sessionPageCount}
              </span>
              <button
                type="button"
                aria-label={t('common.next')}
                disabled={
                  sessionPage + 1 >= sessionPageCount || loadingSessions
                }
                onClick={() => setSessionPage((page) => page + 1)}
                className="cursor-pointer rounded-xl p-2 hover:bg-background disabled:opacity-40"
              >
                <ChevronRight className="size-3.5" />
              </button>
            </div>
          )}
        </div>

        {/* Right Panel: Messages */}
        <div
          className={cn(
            'flex flex-1 flex-col min-h-0 min-w-0',
            !selectedSessionId && '@max-3xl/sessions:hidden',
          )}
        >
          {!selectedSessionId ? (
            <div className="text-center text-muted-foreground text-sm flex-1 flex items-center justify-center">
              {!sessionError && !loadingSessions && (
                <div className="flex flex-col items-center gap-3">
                  <img src="/brand/chat.svg" alt="" className="size-12" />
                  {t(
                    sessions.length
                      ? 'bots.sessionMonitor.selectSession'
                      : 'bots.sessionMonitor.noSessions',
                  )}
                </div>
              )}
            </div>
          ) : (
            <>
              {/* On phones and beside the assistant, only one pane needs the width. */}
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="m-1 self-start @3xl/sessions:hidden"
                onClick={() => setSelectedSessionId(null)}
              >
                <ChevronLeft />
                {t('indexUx.backToSessions')}
              </Button>
              <div className="flex max-h-[45%] shrink-0 flex-wrap items-start gap-2 overflow-y-auto px-3 py-3">
                <div className="min-w-0 flex-1 basis-56 space-y-2 wrap-anywhere">
                  <div className="flex flex-wrap items-center gap-2">
                    {selectedGroupId ? (
                      <Users className="size-4 text-muted-foreground" />
                    ) : (
                      <User className="size-4 text-muted-foreground" />
                    )}
                    <span className="text-sm font-medium">
                      {selectedGroupId
                        ? t('bots.sessionMonitor.groupChat')
                        : selectedSession?.user_name ||
                          selectedSession?.user_id ||
                          t('bots.sessionMonitor.privateChat')}
                    </span>
                    {selectedSession?.is_active && (
                      <span className="inline-flex items-center gap-1 text-xs text-green-600 dark:text-green-400">
                        <span className="inline-block size-1.5 rounded-full bg-green-500" />
                        {t('bots.sessionMonitor.active')}
                      </span>
                    )}
                    {selectedGroupId && contextScope && (
                      <span
                        className="rounded-full bg-muted px-2 py-0.5 text-[11px] text-muted-foreground"
                        title={t(
                          contextScope === 'group'
                            ? 'bots.sessionMonitor.resetScopeGroup'
                            : 'bots.sessionMonitor.resetScopeMember',
                        )}
                      >
                        {t(
                          contextScope === 'group'
                            ? 'bots.sessionMonitor.contextShared'
                            : 'bots.sessionMonitor.contextPerMember',
                        )}
                      </span>
                    )}
                  </div>
                  <dl className="grid grid-cols-[fit-content(38%)_minmax(0,1fr)] items-start gap-x-3 gap-y-1.5 text-xs">
                    {selectedGroupId && (
                      <>
                        <dt className="pt-0.5 text-muted-foreground">
                          {t('bots.sessionMonitor.groupId')}
                        </dt>
                        <dd className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1">
                          <CopyableId
                            value={selectedGroupId}
                            label={t('bots.sessionMonitor.groupId')}
                          />
                          <Link
                            to={`/home/bots?id=${encodeURIComponent(botId)}&tab=config&routeChat=${encodeURIComponent(`group:${selectedGroupId}`)}${selectedSession?.pipeline_id ? `&routeTarget=${encodeURIComponent(selectedSession.pipeline_id)}` : ''}`}
                            className="inline-flex items-center gap-0.5 text-primary hover:underline"
                            title={t('bots.sessionMonitor.routeGroupHint')}
                          >
                            {t('bots.sessionMonitor.routeGroup')}
                            <ArrowUpRight className="size-3" />
                          </Link>
                          {groupFilter !== selectedGroupId && (
                            <button
                              type="button"
                              className="inline-flex items-center gap-1 text-muted-foreground hover:text-foreground"
                              onClick={() => applyGroupFilter(selectedGroupId)}
                            >
                              {t('bots.sessionMonitor.filterByGroup')}
                            </button>
                          )}
                        </dd>
                      </>
                    )}
                    {selectedSession?.user_id && (
                      <>
                        <dt className="pt-0.5 text-muted-foreground">
                          {selectedGroupId
                            ? t(
                                parseGroupMemberSessionId(selectedSessionId)
                                  ? 'bots.sessionMonitor.member'
                                  : 'bots.sessionMonitor.lastSender',
                              )
                            : t('bots.sessionMonitor.userId')}
                        </dt>
                        <dd className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
                          {selectedGroupId && selectedSession.user_name && (
                            <span>{selectedSession.user_name}</span>
                          )}
                          <CopyableId
                            value={selectedSession.user_id}
                            label={t('bots.sessionMonitor.userId')}
                          />
                          {adminLauncherType(selectedSessionId) && (
                            <button
                              type="button"
                              className={cn(
                                'inline-flex items-center gap-1 transition-colors',
                                isSessionAdmin(selectedSession)
                                  ? 'text-blue-500'
                                  : 'text-muted-foreground hover:text-blue-500',
                              )}
                              disabled={togglingAdmin === selectedSessionId}
                              title={
                                isSessionAdmin(selectedSession)
                                  ? t('bots.admins.removeAdminTitle')
                                  : t('bots.admins.setAdminTitle')
                              }
                              onClick={() => toggleAdmin(selectedSession)}
                            >
                              {isSessionAdmin(selectedSession) ? (
                                <ShieldCheck className="size-3.5" />
                              ) : (
                                <ShieldOff className="size-3.5" />
                              )}
                              <span>{t('bots.admins.adminBadge')}</span>
                            </button>
                          )}
                        </dd>
                      </>
                    )}
                    {selectedSession?.pipeline_name && (
                      <>
                        <dt className="pt-0.5 text-muted-foreground">
                          {t('monitoring.filters.processor')}
                        </dt>
                        <dd className="min-w-0 truncate pt-0.5">
                          {selectedSession.pipeline_name}
                        </dd>
                      </>
                    )}
                  </dl>
                </div>
                {selectedSession && (
                  <SessionPushWebhooks
                    key={`push-${selectedSession.session_id}`}
                    botId={botId}
                    sessionId={selectedSession.session_id}
                    canManage={canReset}
                  />
                )}
                {selectedSession && (
                  <ChatReminders
                    key={selectedSession.session_id}
                    botId={botId}
                    sessionId={selectedSession.session_id}
                    canManage={canReset}
                  />
                )}
                {canReset && (
                  <Button
                    variant="outline"
                    size="sm"
                    className="h-7 shrink-0 gap-1.5"
                    disabled={resetting}
                    onClick={() =>
                      selectedSession && openReset(selectedSession)
                    }
                  >
                    <RotateCcw className="size-3.5" />
                    {t('bots.sessionMonitor.resetContext')}
                  </Button>
                )}
              </div>

              {/* Messages Area */}
              <ScrollArea
                ref={messagesContainerRef}
                className="flex-1 px-4 py-4 overflow-y-auto min-h-0"
              >
                <div className="space-y-4">
                  {analysisError && !loadingMessages && (
                    <LoadErrorState
                      compact
                      title={`${t('monitoring.toolCalls.title')}: ${t('monitoring.loadError')}`}
                      onRetry={() =>
                        loadMessages(selectedSessionId, messagePage)
                      }
                    />
                  )}
                  {loadingMessages ? (
                    <div className="text-center text-muted-foreground py-12 text-sm">
                      {t('bots.sessionMonitor.loading')}
                    </div>
                  ) : messageError ? (
                    <LoadErrorState
                      title={t('monitoring.loadError')}
                      onRetry={() =>
                        loadMessages(selectedSessionId, messagePage)
                      }
                    />
                  ) : timelineItems.length === 0 ? (
                    <div className="text-center text-muted-foreground py-12 text-sm">
                      {t('bots.sessionMonitor.noMessages')}
                    </div>
                  ) : (
                    timelineItems.map((item) => {
                      if (item.type === 'tool') {
                        const call = item.toolCall;
                        const hasToolDetails = Boolean(
                          call.arguments || call.result || call.error_message,
                        );
                        const expandedToolCall = Boolean(
                          expandedToolCallIds[call.id],
                        );
                        const detailsId = `tool-call-details-${call.id}`;
                        return (
                          <div key={item.id} className="flex justify-start">
                            <div className="max-w-2xl rounded-xl rounded-bl-sm bg-muted/65 px-2.5 py-1.5 text-xs text-muted-foreground">
                              <button
                                type="button"
                                className={cn(
                                  'flex w-full items-center justify-between gap-3 rounded-md text-left outline-none transition-colors',
                                  hasToolDetails &&
                                    'cursor-pointer hover:bg-muted/40 focus-visible:ring-2 focus-visible:ring-ring',
                                )}
                                aria-expanded={
                                  hasToolDetails ? expandedToolCall : undefined
                                }
                                aria-controls={
                                  hasToolDetails ? detailsId : undefined
                                }
                                aria-disabled={!hasToolDetails}
                                onClick={() =>
                                  hasToolDetails &&
                                  toggleToolCallDetails(call.id)
                                }
                              >
                                <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                                  {hasToolDetails &&
                                    (expandedToolCall ? (
                                      <ChevronDown className="h-3.5 w-3.5 shrink-0 text-muted-foreground/70" />
                                    ) : (
                                      <ChevronRight className="h-3.5 w-3.5 shrink-0 text-muted-foreground/70" />
                                    ))}
                                  <Wrench className="h-3.5 w-3.5 shrink-0 text-muted-foreground/70" />
                                  <span className="min-w-0 max-w-[18rem] truncate text-[13px] font-medium text-foreground/75">
                                    {call.tool_name}
                                  </span>
                                  <span className="rounded bg-background/80 px-1.5 py-0.5 text-[10px] leading-none text-muted-foreground">
                                    {call.tool_source}
                                  </span>
                                  <span
                                    className={cn(
                                      'rounded px-1.5 py-0.5 text-[10px] font-medium leading-none',
                                      call.status === 'success'
                                        ? 'bg-green-100/70 text-green-700 dark:bg-green-950/60 dark:text-green-300'
                                        : 'bg-red-100/70 text-red-700 dark:bg-red-950/60 dark:text-red-300',
                                    )}
                                  >
                                    {call.status}
                                  </span>
                                </div>
                                <span className="shrink-0 text-[11px] tabular-nums text-muted-foreground/80">
                                  {formatDuration(call.duration)}
                                </span>
                              </button>

                              {hasToolDetails && expandedToolCall && (
                                <div
                                  id={detailsId}
                                  className="mt-2 space-y-1.5"
                                >
                                  {(call.arguments || call.result) && (
                                    <div className="space-y-1.5">
                                      {call.arguments && (
                                        <div>
                                          <div className="mb-1 text-[11px] font-medium text-muted-foreground">
                                            {t(
                                              'monitoring.toolCalls.arguments',
                                            )}
                                          </div>
                                          <pre className="whitespace-pre-wrap break-words rounded bg-background/80 p-2 font-mono text-[11px] leading-4 text-muted-foreground">
                                            {truncateToolDetail(call.arguments)}
                                          </pre>
                                        </div>
                                      )}
                                      {call.result && (
                                        <div>
                                          <div className="mb-1 text-[11px] font-medium text-muted-foreground">
                                            {t('monitoring.toolCalls.result')}
                                          </div>
                                          <pre className="whitespace-pre-wrap break-words rounded bg-background/80 p-2 font-mono text-[11px] leading-4 text-muted-foreground">
                                            {truncateToolDetail(call.result)}
                                          </pre>
                                        </div>
                                      )}
                                    </div>
                                  )}

                                  {call.error_message && (
                                    <div className="whitespace-pre-wrap break-words rounded bg-red-50 p-2 text-[11px] text-red-600 dark:bg-red-950/40 dark:text-red-400">
                                      {call.error_message}
                                    </div>
                                  )}
                                </div>
                              )}

                              <div className="mt-1.5 flex items-center gap-1.5 text-[11px] text-muted-foreground">
                                <span>{t('monitoring.toolCalls.title')}</span>
                                <span className="tabular-nums">
                                  {formatTime(call.timestamp)}
                                </span>
                                {hasToolDetails && (
                                  <>
                                    <span>·</span>
                                    <span>
                                      {expandedToolCall
                                        ? t('monitoring.toolCalls.hideDetails')
                                        : t('monitoring.toolCalls.showDetails')}
                                    </span>
                                  </>
                                )}
                              </div>
                            </div>
                          </div>
                        );
                      }

                      const msg = item.message;
                      const isUser = isUserMessage(msg);
                      const isDiscarded =
                        msg.status === 'discarded' ||
                        msg.pipeline_id === PIPELINE_DISCARD;
                      const msgFeedback = feedbackByMessageId[msg.id];
                      return (
                        <div
                          key={item.id}
                          className={cn(
                            'flex',
                            isUser ? 'justify-end' : 'justify-start',
                          )}
                        >
                          <div
                            className={cn(
                              'max-w-3xl px-4 py-2.5 rounded-2xl text-sm',
                              isUser
                                ? 'bg-(--lb-selection) rounded-br-sm'
                                : 'bg-muted rounded-bl-sm',
                              msg.status === 'error' &&
                                'ring-1 ring-red-400/50',
                              isDiscarded && 'opacity-60',
                            )}
                          >
                            {renderMessageContent(msg)}
                            {/* Role label + pipeline + timestamp */}
                            <div
                              className={cn(
                                'text-[11px] mt-1.5 flex items-center gap-1.5 text-muted-foreground',
                              )}
                            >
                              <span>
                                {isUser
                                  ? t('bots.sessionMonitor.userMessage')
                                  : t('bots.sessionMonitor.botMessage')}
                              </span>
                              <span className="tabular-nums">
                                {formatTime(msg.timestamp)}
                              </span>
                              {isDiscarded ? (
                                <span className="inline-flex items-center gap-0.5 text-destructive">
                                  <Ban className="w-3 h-3" />
                                  {t('bots.sessionMonitor.discarded')}
                                </span>
                              ) : msg.pipeline_name ? (
                                <span className="inline-flex items-center gap-0.5 opacity-70">
                                  <Workflow className="w-3 h-3" />
                                  {msg.pipeline_name}
                                </span>
                              ) : null}
                              {msg.status === 'error' && (
                                <span className="text-red-500">error</span>
                              )}
                              {msg.runner_name && (
                                <span className="inline-flex items-center gap-0.5 opacity-70">
                                  <Bot className="w-3 h-3" />
                                  {msg.runner_name}
                                </span>
                              )}
                              {/* Feedback indicator — same line, pushed right */}
                              {!isUser &&
                                msgFeedback &&
                                (msgFeedback.feedback_type === 1 ? (
                                  <span className="inline-flex items-center gap-1 ml-auto text-green-600 dark:text-green-400 cursor-default relative group">
                                    <ThumbsUp className="w-3 h-3 flex-shrink-0" />
                                    {t('monitoring.feedback.like')}
                                    {msgFeedback.feedback_content && (
                                      <span className="hidden group-hover:block absolute bottom-full right-0 mb-1 px-3 py-1.5 rounded-lg bg-popover border text-popover-foreground text-xs whitespace-nowrap shadow-md z-10">
                                        {msgFeedback.feedback_content}
                                      </span>
                                    )}
                                  </span>
                                ) : (
                                  <span className="inline-flex items-center gap-1 ml-auto text-red-500 dark:text-red-400 cursor-default relative group">
                                    <ThumbsDown className="w-3 h-3 flex-shrink-0" />
                                    {t('monitoring.feedback.dislike')}
                                    {msgFeedback.feedback_content && (
                                      <span className="hidden group-hover:block absolute bottom-full right-0 mb-1 px-3 py-1.5 rounded-lg bg-popover border text-popover-foreground text-xs whitespace-nowrap shadow-md z-10">
                                        {msgFeedback.feedback_content}
                                      </span>
                                    )}
                                  </span>
                                ))}
                            </div>
                          </div>
                        </div>
                      );
                    })
                  )}
                </div>
              </ScrollArea>
              {messagePageCount > 1 && (
                <div className="h-9 px-3 flex items-center justify-center gap-3 shrink-0 text-xs">
                  <button
                    type="button"
                    disabled={messagePage === 0 || loadingMessages}
                    onClick={() =>
                      setMessagePage((page) => Math.max(0, page - 1))
                    }
                    className="inline-flex items-center gap-1 rounded px-2 py-1 hover:bg-accent disabled:opacity-40"
                  >
                    <ChevronLeft className="size-3.5" />
                    {t('operationTrace.previousPage')}
                  </button>
                  <span className="tabular-nums text-muted-foreground">
                    {messagePage + 1} / {messagePageCount} · {messageTotal}
                  </span>
                  <button
                    type="button"
                    disabled={
                      messagePage + 1 >= messagePageCount || loadingMessages
                    }
                    onClick={() => setMessagePage((page) => page + 1)}
                    className="inline-flex items-center gap-1 rounded px-2 py-1 hover:bg-accent disabled:opacity-40"
                  >
                    {t('operationTrace.nextPage')}
                    <ChevronRight className="size-3.5" />
                  </button>
                </div>
              )}
            </>
          )}
        </div>
      </div>

      <Dialog
        open={resetTarget !== null}
        onOpenChange={(open) => {
          if (!open && !resetting) setResetTarget(null);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('bots.sessionMonitor.resetContext')}</DialogTitle>
            <DialogDescription>
              {t('bots.sessionMonitor.resetDescription')}
            </DialogDescription>
            {resetScope && (
              <p className="text-sm text-muted-foreground">
                {resetScope === 'member'
                  ? t('bots.sessionMonitor.resetScopeMember')
                  : t('bots.sessionMonitor.resetScopeGroup')}
              </p>
            )}
          </DialogHeader>
          <DialogFooter>
            <Button
              variant="outline"
              disabled={resetting}
              onClick={() => setResetTarget(null)}
            >
              {t('common.cancel')}
            </Button>
            <Button disabled={resetting} onClick={resetContext}>
              <RotateCcw
                className={cn(
                  'size-4',
                  resetting && 'animate-spin motion-reduce:animate-none',
                )}
              />
              {t('bots.sessionMonitor.resetContext')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      <BotAdminsDialog
        botId={botId}
        open={adminsDialogOpen}
        onOpenChange={setAdminsDialogOpen}
        admins={admins}
        onAdminsChange={reloadAdmins}
      />
    </>
  );
});

export default BotSessionMonitor;
