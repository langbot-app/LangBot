import { CreateChoice, CreateFlow } from '@/app/home/components/create-flow';
import EntityLoadState from '@/components/EntityLoadState';
import React, {
  type ReactNode,
  useCallback,
  useState,
  useEffect,
  useRef,
  forwardRef,
  useImperativeHandle,
} from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import {
  Globe,
  Terminal,
  Braces,
  Loader2,
  ShieldAlert,
  PowerOff,
  Trash2,
  Wrench,
  XCircle,
} from 'lucide-react';
import { Resolver, useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { z } from 'zod';
import { toast } from 'sonner';
import {
  Form,
  FormControl,
  FormDescription,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from '@/components/ui/form';
import {
  Select,
  SelectTrigger,
  SelectValue,
  SelectContent,
  SelectItem,
} from '@/components/ui/select';
import { Input } from '@/components/ui/input';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
} from '@/components/ui/card';
import { httpClient } from '@/app/infra/http/HttpClient';
import { ExtensionTabs } from '@/app/home/plugins/components/extension-detail';
import { Tabs, TabsContent } from '@/components/ui/tabs';
import MCPLogs from '@/app/home/mcp/components/mcp-form/MCPLogs';
import MCPReadme from '@/app/home/mcp/components/mcp-form/MCPReadme';
import {
  MCPServerRuntimeInfo,
  MCPTool,
  MCPResource,
  MCPResourceContent,
  MCPServer,
  MCPSessionStatus,
  MCPServerExtraArgsRemote,
  MCPServerExtraArgsStdio,
} from '@/app/infra/entities/api';
import { CustomApiError } from '@/app/infra/entities/common';
import { BoxUnavailableNotice } from '@/app/home/components/BoxUnavailableNotice';
import { useBoxStatus } from '@/app/infra/hooks/useBoxStatus';
import { useMCPStdioPolicy } from '@/app/infra/hooks/useMCPStdioPolicy';

function StatusDisplay({
  testing,
  runtimeInfo,
  t,
}: {
  testing: boolean;
  runtimeInfo: MCPServerRuntimeInfo;
  t: TFunction;
}) {
  if (testing) {
    return (
      <div className="flex items-center gap-2 text-(--lb-link)">
        <Loader2 className="size-5 animate-spin" />
        <span className="font-medium">{t('mcp.testing')}</span>
      </div>
    );
  }

  // CONNECTING, or any not-yet-resolved status (initial/null while the box is
  // still bringing the session up) — show "connecting" rather than failing.
  if (
    runtimeInfo.status === MCPSessionStatus.CONNECTING ||
    (runtimeInfo.status !== MCPSessionStatus.ERROR &&
      runtimeInfo.error_phase !== 'box_unavailable')
  ) {
    return (
      <div className="flex items-center gap-2 text-(--lb-link)">
        <Loader2 className="size-5 animate-spin" />
        <span className="font-medium">{t('mcp.connecting')}</span>
      </div>
    );
  }

  // Stdio MCP refused because Box is disabled / unreachable. The backend
  // marks the phase so we can show a localized, actionable message instead
  // of the raw "box_disabled_in_config" / "box_unavailable" marker.
  if (runtimeInfo.error_phase === 'box_unavailable') {
    const isDisabledByConfig =
      runtimeInfo.error_message === 'box_disabled_in_config';
    return (
      <div className="space-y-1">
        <div className="flex items-center gap-2 text-destructive">
          <XCircle className="size-5" />
          <span className="font-medium">{t('mcp.connectionFailedStatus')}</span>
        </div>
        <div className="pl-7 text-sm text-destructive space-y-0.5">
          <div>
            {isDisabledByConfig
              ? t('mcp.boxDisabledStdioRefused')
              : t('mcp.boxUnavailableStdioRefused')}
          </div>
          <div className="text-muted-foreground">
            {t('mcp.boxStdioRefusedSuggestion')}
          </div>
        </div>
      </div>
    );
  }

  if (runtimeInfo.error_phase === 'oauth_required') {
    return (
      <div className="space-y-1">
        <div className="flex items-center gap-2 text-amber-700 dark:text-amber-400">
          <ShieldAlert className="size-5" />
          <span className="font-medium">
            {t('mcp.oauthAuthorizationRequired')}
          </span>
        </div>
        <div className="pl-7 text-sm text-muted-foreground">
          {t('mcp.oauthAuthorizationRequiredSuggestion')}
        </div>
      </div>
    );
  }

  const httpStatus = runtimeInfo.error_code?.match(/^http_(\d{3})$/)?.[1];
  const errorDetail =
    runtimeInfo.error_code === 'connection_unreachable'
      ? t('mcp.connectionUnreachable')
      : runtimeInfo.error_code === 'connection_timeout'
        ? t('mcp.connectionTimeout')
        : runtimeInfo.error_code === 'header_missing_token'
          ? t('mcp.headerMissingToken')
          : runtimeInfo.error_code === 'header_invalid_char'
            ? t('mcp.headerInvalidChar')
            : runtimeInfo.error_code === 'header_non_ascii'
              ? t('mcp.headerNonAscii')
              : httpStatus
                ? t('mcp.connectionHttpError', { status: httpStatus })
                : runtimeInfo.error_message || t('mcp.unknownError');

  return (
    <div className="space-y-1">
      <div className="flex items-center gap-2 text-destructive">
        <XCircle className="size-5" />
        <span className="font-medium">{t('mcp.connectionFailedStatus')}</span>
      </div>
      {errorDetail && (
        <div className="pl-7 whitespace-pre-wrap break-words text-sm text-muted-foreground">
          {errorDetail}
        </div>
      )}
    </div>
  );
}

type ToolParameter = {
  name: string;
  type?: string;
  description?: string;
  required?: boolean;
};

function getToolParameters(parameters?: object): ToolParameter[] {
  if (!parameters || typeof parameters !== 'object') return [];

  const schema = parameters as {
    properties?: Record<
      string,
      { type?: string; description?: string; title?: string }
    >;
    required?: string[];
  };

  if (schema.properties && typeof schema.properties === 'object') {
    const required = new Set(schema.required ?? []);
    return Object.entries(schema.properties).map(([name, parameter]) => ({
      name,
      type: parameter?.type,
      description: parameter?.description || parameter?.title,
      required: required.has(name),
    }));
  }

  return Object.keys(parameters).map((name) => ({ name }));
}

function ToolsList({ tools, t }: { tools: MCPTool[]; t: TFunction }) {
  return (
    <div className="grid min-w-0 gap-4 pb-6 @2xl:grid-cols-2">
      {tools.map((tool, index) => {
        const parameters = getToolParameters(tool.parameters);
        const visibleParameters = parameters.slice(0, 4);
        const hiddenParameterCount =
          parameters.length - visibleParameters.length;

        return (
          <div
            key={`${tool.name}-${index}`}
            className="rounded-(--lb-radius-card) bg-muted p-5"
          >
            <div className="flex items-start gap-3">
              <div className="mt-0.5 flex size-9 shrink-0 items-center justify-center rounded-lg bg-(--lb-selection) text-(--lb-link)">
                <Wrench className="size-4" />
              </div>
              <div className="min-w-0 flex-1 space-y-3">
                <div className="min-w-0 space-y-1">
                  <div className="flex min-w-0 items-center gap-2">
                    <span className="font-mono text-sm font-semibold wrap-anywhere">
                      {tool.name}
                    </span>
                    <Badge variant="secondary" className="h-5 shrink-0 px-1.5">
                      #{index + 1}
                    </Badge>
                  </div>
                  <p className="text-sm leading-relaxed text-muted-foreground wrap-anywhere">
                    {tool.description || t('market.noDescription')}
                  </p>
                </div>

                <div className="space-y-2">
                  <div className="flex items-center gap-2 text-xs font-medium text-muted-foreground">
                    <Braces className="size-3.5" />
                    <span>
                      {t('mcp.parameterCount', {
                        count: parameters.length,
                      })}
                    </span>
                  </div>

                  {visibleParameters.length > 0 ? (
                    <div className="flex flex-wrap gap-1.5">
                      {visibleParameters.map((parameter) => (
                        <span
                          key={parameter.name}
                          title={parameter.description || parameter.name}
                          className="inline-flex max-w-full items-center gap-1 rounded-md bg-background px-2 py-1 text-xs"
                        >
                          <span className="truncate font-mono">
                            {parameter.name}
                          </span>
                          {parameter.type && (
                            <span className="shrink-0 text-muted-foreground">
                              {parameter.type}
                            </span>
                          )}
                          {parameter.required && (
                            <span className="shrink-0 text-destructive">*</span>
                          )}
                        </span>
                      ))}
                      {hiddenParameterCount > 0 && (
                        <span className="inline-flex items-center rounded-md bg-background px-2 py-1 text-xs text-muted-foreground">
                          +{hiddenParameterCount}
                        </span>
                      )}
                    </div>
                  ) : (
                    <div className="text-xs text-muted-foreground">
                      {t('mcp.noParameters')}
                    </div>
                  )}
                </div>
              </div>
            </div>
          </div>
        );
      })}
    </div>
  );
}

function ResourcesList({
  resources,
  serverName,
  t,
}: {
  resources: MCPResource[];
  serverName: string;
  t: (key: string) => string;
}) {
  const [expandedUri, setExpandedUri] = React.useState<string | null>(null);
  const [resourceContent, setResourceContent] =
    React.useState<MCPResourceContent | null>(null);
  const [loadingContent, setLoadingContent] = React.useState(false);
  const resourceRequest = useRef(0);

  const handleToggleResource = async (uri: string) => {
    const request = ++resourceRequest.current;
    if (expandedUri === uri) {
      setExpandedUri(null);
      setResourceContent(null);
      return;
    }

    setExpandedUri(uri);
    setResourceContent(null);
    setLoadingContent(true);

    try {
      const resp = await httpClient.readMCPServerResource(
        serverName,
        uri,
        65536,
      );
      if (request === resourceRequest.current && resp.contents?.length) {
        setResourceContent(resp.contents[0]);
      }
    } catch {
      if (request === resourceRequest.current) setResourceContent(null);
    } finally {
      if (request === resourceRequest.current) setLoadingContent(false);
    }
  };

  return (
    <div className="space-y-2 pb-6">
      {resources.map((resource, index) => (
        <Card key={index} className="bg-transparent py-0">
          <CardHeader className="relative rounded-xl p-4 transition-colors hover:bg-muted focus-within:bg-muted">
            <div className="flex flex-wrap items-center justify-between gap-1">
              {serverName ? (
                <button
                  type="button"
                  aria-expanded={expandedUri === resource.uri}
                  onClick={() => handleToggleResource(resource.uri)}
                  className="cursor-pointer text-sm font-semibold wrap-anywhere after:absolute after:inset-0 hover:text-(--lb-link)"
                >
                  {resource.name}
                </button>
              ) : (
                <span className="text-sm font-semibold wrap-anywhere">
                  {resource.name}
                </span>
              )}
              {resource.mime_type && (
                <span className="text-xs text-muted-foreground font-mono">
                  {resource.mime_type}
                </span>
              )}
            </div>
            {resource.description && (
              <CardDescription className="text-xs">
                {resource.description}
              </CardDescription>
            )}
            <div className="text-xs text-muted-foreground font-mono break-all">
              {resource.uri}
            </div>
          </CardHeader>
          {expandedUri === resource.uri && (
            <CardContent>
              {loadingContent ? (
                <div className="text-xs text-muted-foreground">
                  {t('mcp.loading')}
                </div>
              ) : resourceContent?.type === 'text' && resourceContent.text ? (
                <div className="space-y-2">
                  <pre className="text-xs border border-border bg-muted/50 p-3 rounded-lg overflow-auto max-h-[200px] whitespace-pre-wrap break-all">
                    {resourceContent.text}
                  </pre>
                  {resourceContent.truncated && (
                    <div className="text-xs text-muted-foreground">
                      {t('mcp.resourceTruncated')}
                    </div>
                  )}
                </div>
              ) : resourceContent?.type === 'blob' ? (
                <div className="text-xs text-muted-foreground">
                  {resourceContent.binary_omitted
                    ? t('mcp.resourceBinaryOmitted')
                    : t('mcp.resourceBinaryContent')}
                </div>
              ) : (
                <div className="text-xs text-muted-foreground">
                  {t('mcp.resourceReadFailed')}
                </div>
              )}
            </CardContent>
          )}
        </Card>
      ))}
    </div>
  );
}

type RuntimePanelContent = 'all' | 'tools' | 'resources';

function RuntimePanel({
  mcpTesting,
  runtimeInfo,
  serverName,
  content = 'all',
  t,
}: {
  mcpTesting: boolean;
  runtimeInfo: MCPServerRuntimeInfo | null;
  serverName: string;
  content?: RuntimePanelContent;
  t: TFunction;
}) {
  // Show tools whenever we have runtime info — either an edit-mode server or a
  // create-mode test result captured from the transient session. Only fall back
  // to the placeholder when there is genuinely nothing to show.
  if (!runtimeInfo) {
    return (
      <div className="flex min-h-[280px] items-center justify-center text-sm text-muted-foreground">
        {mcpTesting
          ? t('mcp.testing')
          : content === 'resources'
            ? t('mcp.noResourcesFound')
            : t('mcp.noToolsFound')}
      </div>
    );
  }

  const isConnected =
    !mcpTesting && runtimeInfo.status === MCPSessionStatus.CONNECTED;
  const tools = runtimeInfo.tools || [];
  const resources = runtimeInfo.resources || [];
  const showTools = content === 'all' || content === 'tools';
  const showResources = content === 'all' || content === 'resources';
  const empty =
    content === 'tools'
      ? tools.length === 0
      : content === 'resources'
        ? resources.length === 0
        : tools.length === 0 && resources.length === 0;

  return (
    <section className="space-y-4">
      {!isConnected && (
        <div className="rounded-md bg-muted/40 p-3">
          <StatusDisplay testing={mcpTesting} runtimeInfo={runtimeInfo} t={t} />
        </div>
      )}

      {isConnected && showTools && tools.length > 0 && (
        <ToolsList tools={tools} t={t} />
      )}

      {isConnected && showResources && resources.length > 0 && (
        <div className="space-y-2">
          {content === 'all' && (
            <div className="text-sm font-medium">
              {t('mcp.resourceCount', { count: resources.length })}
            </div>
          )}
          <ResourcesList resources={resources} serverName={serverName} t={t} />
        </div>
      )}

      {isConnected && empty && (
        <div className="flex min-h-[220px] items-center justify-center text-sm text-muted-foreground">
          {content === 'resources'
            ? t('mcp.noResourcesFound')
            : t('mcp.noToolsFound')}
        </div>
      )}
    </section>
  );
}

const getFormSchema = (t: TFunction) =>
  z
    .object({
      name: z
        .string({ error: t('mcp.nameRequired') })
        .trim()
        .min(1, { message: t('mcp.nameRequired') }),
      mode: z.enum(['stdio', 'remote']),
      timeout: z.number({ error: t('mcp.timeoutMustBeNumber') }).default(30),
      tool_call_timeout_sec: z
        .number({ error: t('mcp.timeoutMustBeNumber') })
        .nonnegative({ message: t('mcp.timeoutNonNegative') })
        .default(300),
      ssereadtimeout: z
        .number({ error: t('mcp.sseTimeoutMustBeNumber') })
        .positive({ message: t('mcp.timeoutMustBePositive') })
        .default(300),
      url: z.string().optional(),
      command: z.string().optional(),
      args: z.array(z.object({ value: z.string() })).optional(),
      extra_args: z
        .array(
          z.object({
            key: z.string(),
            type: z.enum(['string', 'number', 'boolean']),
            value: z.string(),
          }),
        )
        .optional(),
    })
    .superRefine((data, ctx) => {
      if (data.mode === 'remote') {
        if (data.timeout <= 0) {
          ctx.addIssue({
            code: z.ZodIssueCode.custom,
            message: t('mcp.timeoutMustBePositive'),
            path: ['timeout'],
          });
        }
        if (!data.url?.trim()) {
          ctx.addIssue({
            code: z.ZodIssueCode.custom,
            message: t('mcp.urlRequired'),
            path: ['url'],
          });
        }
      } else if (data.mode === 'stdio') {
        if (!data.command?.trim()) {
          ctx.addIssue({
            code: z.ZodIssueCode.custom,
            message: t('mcp.commandRequired'),
            path: ['command'],
          });
        }
      }
    });

type FormValues = z.infer<ReturnType<typeof getFormSchema>> & {
  timeout: number;
  tool_call_timeout_sec: number;
  ssereadtimeout: number;
};

export type MCPFormDraft = Partial<FormValues>;

interface MCPFormProps {
  initServerName?: string;
  onCancel?: () => void;
  beforeCreate?: () => Promise<boolean>;
  limitReached?: boolean;
  initialDraft?: MCPFormDraft;
  onFormSubmit: () => void;
  onNewServerCreated: (serverName: string) => void;
  onDraftChange?: (draft: MCPFormDraft) => void;
  onDirtyChange?: (dirty: boolean) => void;
  onTestingChange?: (testing: boolean) => void;
  onRuntimeInfoChange?: (runtimeInfo: MCPServerRuntimeInfo | null) => void;
  onPersistedTestComplete?: (serverName: string) => void | Promise<void>;
  /** Reported when the form cannot be saved because the current mode is
   * ``stdio`` and the Box sandbox is disabled/unavailable. Parents that
   * render the Save button outside this component should disable it. */
  onSaveBlockedChange?: (blocked: boolean) => void;
  layout?: 'stacked' | 'split';
  activeTab?: string;
  onTabChange?: (value: string) => void;
  readOnly?: boolean;
  serverEnabled?: boolean;
  sideFooter?: ReactNode;
}

export interface MCPFormHandle {
  testMcp: () => void;
  isTesting: boolean;
}

const MCPForm = forwardRef<MCPFormHandle, MCPFormProps>(function MCPForm(
  {
    initServerName,
    onCancel,
    beforeCreate,
    limitReached,
    initialDraft,
    onFormSubmit,
    onNewServerCreated,
    onDraftChange,
    onDirtyChange,
    onTestingChange,
    onRuntimeInfoChange,
    onPersistedTestComplete,
    onSaveBlockedChange,
    layout = 'stacked',
    activeTab = 'tools',
    onTabChange,
    readOnly = false,
    serverEnabled = true,
    sideFooter,
  },
  ref,
) {
  const { t, i18n } = useTranslation();
  const formSchema = getFormSchema(t);
  const isEditMode = !!initServerName;
  const initialDraftRef = useRef(initialDraft);

  const form = useForm<FormValues>({
    resolver: zodResolver(formSchema) as unknown as Resolver<FormValues>,
    defaultValues: {
      name: '',
      mode: 'remote',
      url: '',
      command: '',
      args: [],
      timeout: 30,
      tool_call_timeout_sec: 300,
      ssereadtimeout: 300,
      extra_args: [],
      ...initialDraftRef.current,
    },
  });

  const isInitializing = useRef(true);
  const [extraArgs, setExtraArgs] = useState<
    { key: string; type: 'string' | 'number' | 'boolean'; value: string }[]
  >([]);
  const [stdioArgs, setStdioArgs] = useState<{ value: string }[]>([]);
  const [step, setStep] = useState(0);
  const [advanced, setAdvanced] = useState(false);
  // Keep remote headers separate from local environment variables across Back.
  const previousArgs = useRef<typeof extraArgs>([]);
  const [mcpTesting, setMcpTesting] = useState(false);
  const [liveRuntime, setRuntimeInfo] = useState<MCPServerRuntimeInfo | null>(
    null,
  );
  // A draft test runs in a transient session. Keep the result separate from
  // the saved connection status and never read its resources on the live server.
  const [draftResult, setDraftResult] = useState<MCPServerRuntimeInfo | null>(
    null,
  );
  const runtimeInfo = draftResult ?? liveRuntime;
  const testVersion = useRef(0);
  const testTimer = useRef<number | undefined>(undefined);
  useEffect(
    () => () => {
      ++testVersion.current;
      window.clearTimeout(testTimer.current);
    },
    [],
  );
  // README markdown captured from LangBot Space at install time, surfaced in
  // the Docs tab of the detail panel. Empty for manually-created servers.
  const [readme, setReadme] = useState<string>('');
  const watchMode = form.watch('mode');
  const {
    loading: boxLoading,
    available: boxAvailable,
    hint: boxHint,
    reason: boxReason,
  } = useBoxStatus();
  const { enabled: mcpStdioEnabled } = useMCPStdioPolicy();
  // stdio mode requires the Box sandbox at runtime. If the user picks
  // stdio while Box is disabled / unreachable, the server would refuse
  // to start anyway — block creation upfront so they aren't surprised
  // by an immediate "Connection failed" on the detail page.
  const stdioBlockedByPolicy = watchMode === 'stdio' && !mcpStdioEnabled;
  const stdioBlockedByBox =
    watchMode === 'stdio' && mcpStdioEnabled && !boxAvailable;
  const stdioBlocked = stdioBlockedByPolicy || stdioBlockedByBox;

  const [loadFailed, setLoadFailed] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [initialDataLoaded, setInitialDataLoaded] = useState(!isEditMode);
  const { isDirty } = form.formState;
  useEffect(() => {
    onDirtyChange?.(isDirty);
  }, [isDirty, onDirtyChange]);

  useEffect(() => {
    onSaveBlockedChange?.(stdioBlocked);
  }, [stdioBlocked, onSaveBlockedChange]);

  useEffect(() => {
    onTestingChange?.(mcpTesting);
  }, [mcpTesting, onTestingChange]);

  useEffect(() => {
    onRuntimeInfoChange?.(liveRuntime);
  }, [onRuntimeInfoChange, liveRuntime]);

  useImperativeHandle(ref, () => ({
    testMcp: () => testMcp(),
    isTesting: mcpTesting,
  }));

  const { reset } = form;
  const loadServerForEdit = useCallback(
    async (serverName: string) => {
      try {
        const resp = await httpClient.getMCPServer(serverName);
        const server = resp.server ?? resp;

        // Transport selection collapsed to two modes: 'stdio' (local) and
        // 'remote' (URL, auto-detected transport). Servers persisted under the
        // legacy 'sse'/'http' modes are surfaced as 'remote' so they remain
        // editable; saving rewrites them to 'remote'.
        const isRemote = server.mode !== 'stdio';

        const formValues: FormValues = {
          name: server.name.replace(/__/g, '/'),
          mode: isRemote ? 'remote' : 'stdio',
          url: '',
          command: '',
          args: [],
          timeout: 30,
          tool_call_timeout_sec: 300,
          ssereadtimeout: 300,
          extra_args: [],
        };

        if (typeof server.extra_args.tool_call_timeout_sec === 'number') {
          formValues.tool_call_timeout_sec =
            server.extra_args.tool_call_timeout_sec;
        }

        let newExtraArgs: {
          key: string;
          type: 'string' | 'number' | 'boolean';
          value: string;
        }[] = [];
        let newStdioArgs: { value: string }[] = [];

        if (isRemote) {
          formValues.url = server.extra_args.url;
          if (typeof server.extra_args.timeout === 'number') {
            formValues.timeout = server.extra_args.timeout;
          }

          if (server.extra_args.headers) {
            newExtraArgs = Object.entries(server.extra_args.headers).map(
              ([key, value]) => ({
                key,
                type: 'string' as const,
                value: String(value),
              }),
            );
            formValues.extra_args = newExtraArgs;
          }
        } else {
          formValues.command = server.extra_args.command;
          newStdioArgs = (server.extra_args.args || []).map((arg: string) => ({
            value: arg,
          }));
          formValues.args = newStdioArgs;

          if (server.extra_args.env) {
            newExtraArgs = Object.entries(server.extra_args.env).map(
              ([key, value]) => ({
                key,
                type: 'string' as const,
                value: String(value),
              }),
            );
            formValues.extra_args = newExtraArgs;
          }
        }

        setAdvanced(Boolean(server.unfilled_inputs?.length));
        setExtraArgs(newExtraArgs);
        setStdioArgs(newStdioArgs);
        reset(formValues);
        setRuntimeInfo(server.runtime_info ?? null);
        setReadme(server.readme ?? '');
      } catch (error) {
        setLoadFailed(true);
        console.error('Failed to load server:', error);
        toast.error(i18n.t('mcp.loadFailed'));
      }
    },
    [reset, i18n],
  );

  useEffect(() => {
    setLoadFailed(false);
    setInitialDataLoaded(!isEditMode);
    isInitializing.current = true;
    if (isEditMode && initServerName) {
      loadServerForEdit(initServerName).finally(() => {
        isInitializing.current = false;
        setInitialDataLoaded(true);
      });
    } else {
      reset({
        name: '',
        mode: 'remote',
        url: '',
        command: '',
        args: [],
        timeout: 30,
        tool_call_timeout_sec: 300,
        ssereadtimeout: 300,
        extra_args: [],
        ...initialDraftRef.current,
      });
      setExtraArgs(initialDraftRef.current?.extra_args ?? []);
      setStdioArgs(initialDraftRef.current?.args ?? []);
      setRuntimeInfo(null);
      isInitializing.current = false;
    }
  }, [initServerName, isEditMode, loadAttempt, loadServerForEdit, reset]);

  useEffect(() => {
    const subscription = form.watch(() => {
      ++testVersion.current;
      window.clearTimeout(testTimer.current);
      setMcpTesting(false);
      setDraftResult(null);
      if (!isEditMode) onDraftChange?.(form.getValues());
    });
    return () => subscription.unsubscribe();
  }, [form, isEditMode, onDraftChange]);

  // Poll only the live state. Refreshing the whole form can wipe unsaved
  // header values while a server is connecting.
  const wasEnabled = useRef(serverEnabled);
  const runtimeVersion = useRef(0);
  const refreshRuntime = useCallback(async (name: string) => {
    const version = ++runtimeVersion.current;
    try {
      const response = await httpClient.getMCPServer(name);
      if (version === runtimeVersion.current)
        setRuntimeInfo((response.server ?? response).runtime_info ?? null);
    } catch {
      // A transient poll failure must not replace or reset the editor.
    }
  }, []);
  useEffect(() => {
    const toggled = wasEnabled.current !== serverEnabled;
    wasEnabled.current = serverEnabled;
    if (!initServerName || !serverEnabled || mcpTesting) return;
    if (toggled) {
      setDraftResult(null);
      void refreshRuntime(initServerName);
    }
    const timer =
      liveRuntime?.status === MCPSessionStatus.CONNECTING
        ? window.setInterval(() => {
            void refreshRuntime(initServerName);
          }, 3000)
        : undefined;
    return () => {
      runtimeVersion.current = runtimeVersion.current + 1;
      window.clearInterval(timer);
    };
  }, [
    initServerName,
    serverEnabled,
    mcpTesting,
    liveRuntime?.status,
    refreshRuntime,
  ]);

  async function handleFormSubmit(value: z.infer<typeof formSchema>) {
    // Belt-and-suspenders: even though the Save button is disabled when
    // stdio is unselectable, intercept programmatic submits too.
    if (value.mode === 'stdio' && !mcpStdioEnabled) {
      toast.error(t('mcp.stdioDisabledByPolicy'));
      return;
    }
    if (value.mode === 'stdio' && !boxAvailable) {
      toast.error(t('mcp.stdioBlockedByBoxToast'));
      return;
    }
    if (
      !isEditMode &&
      (limitReached || (beforeCreate && !(await beforeCreate())))
    )
      return;
    try {
      let serverConfig: MCPServer;
      const serverName =
        isEditMode && initServerName ? initServerName : value.name;

      if (value.mode === 'remote') {
        const headers: Record<string, string> = {};
        value.extra_args?.forEach((arg) => {
          headers[arg.key] = String(arg.value);
        });

        serverConfig = {
          name: serverName,
          mode: 'remote',
          enable: serverEnabled,
          extra_args: {
            url: value.url!,
            headers,
            timeout: value.timeout,
            tool_call_timeout_sec: value.tool_call_timeout_sec,
          },
        };
      } else {
        const env: Record<string, string> = {};
        value.extra_args?.forEach((arg) => {
          env[arg.key] = String(arg.value);
        });

        serverConfig = {
          name: serverName,
          mode: 'stdio',
          enable: serverEnabled,
          extra_args: {
            command: value.command!,
            args: value.args?.map((arg) => arg.value) || [],
            env,
            tool_call_timeout_sec: value.tool_call_timeout_sec,
          },
        };
      }

      if (isEditMode && initServerName) {
        await httpClient.updateMCPServer(initServerName, serverConfig);
        toast.success(t('mcp.updateSuccess'));
        form.reset(form.getValues());
        void refreshRuntime(initServerName);
        onFormSubmit();
      } else {
        await httpClient.createMCPServer(serverConfig);
        toast.success(t('mcp.createSuccess'));
        onNewServerCreated(value.name);
      }
    } catch (error) {
      console.error('Failed to save MCP server:', error);
      const errMsg = (error as CustomApiError).msg || '';
      toast.error(
        (isEditMode ? t('mcp.updateFailed') : t('mcp.createFailed')) + errMsg,
      );
    }
  }

  async function testMcp() {
    const version = ++testVersion.current;
    const shouldTestPersistedServer =
      isEditMode &&
      !!initServerName &&
      !form.formState.isDirty &&
      serverEnabled;
    setMcpTesting(true);
    setDraftResult(null);

    const showConnectionFailure = (
      message: string,
      info?: MCPServerRuntimeInfo,
    ) => {
      toast.error(t('mcp.connectionFailedStatus'));
      const setResult = shouldTestPersistedServer
        ? setRuntimeInfo
        : setDraftResult;
      setResult({
        tool_count: 0,
        tools: [],
        resource_count: 0,
        resources: [],
        ...info,
        status: MCPSessionStatus.ERROR,
        error_message: info?.error_message || message,
      });
    };

    try {
      const mode = form.getValues('mode');
      if (mode === 'stdio' && !mcpStdioEnabled) {
        showConnectionFailure(t('mcp.stdioDisabledByPolicy'));
        setMcpTesting(false);
        return;
      }
      if (mode === 'stdio' && !boxAvailable) {
        showConnectionFailure(t('mcp.stdioBlockedByBoxToast'));
        setMcpTesting(false);
        return;
      }
      // The form is the source of truth for both draft tests and persisted tests.
      const serverName =
        isEditMode && initServerName ? initServerName : form.getValues('name');
      const formExtraArgs = form.getValues('extra_args') ?? [];
      const formStdioArgs = form.getValues('args') ?? [];
      let extraArgsData: MCPServerExtraArgsRemote | MCPServerExtraArgsStdio;

      if (mode === 'remote') {
        extraArgsData = {
          url: form.getValues('url')!,
          timeout: form.getValues('timeout'),
          tool_call_timeout_sec: form.getValues('tool_call_timeout_sec'),
          headers: Object.fromEntries(
            formExtraArgs.map((arg) => [arg.key, arg.value]),
          ),
        };
      } else {
        extraArgsData = {
          command: form.getValues('command')!,
          args: formStdioArgs.map((arg) => arg.value),
          env: Object.fromEntries(
            formExtraArgs.map((arg) => [arg.key, arg.value]),
          ),
          tool_call_timeout_sec: form.getValues('tool_call_timeout_sec'),
        };
      }

      const testTarget = shouldTestPersistedServer ? serverName : '_';
      const testPayload = shouldTestPersistedServer
        ? {}
        : ({
            name: serverName,
            mode,
            enable: true,
            extra_args: extraArgsData,
          } as MCPServer);

      const { task_id } = await httpClient.testMCPServer(
        testTarget,
        testPayload,
      );

      if (!task_id) {
        throw new Error(t('mcp.noTaskId'));
      }

      const checkTest = async () => {
        try {
          const taskResp = await httpClient.getAsyncTask(task_id);

          if (version !== testVersion.current) return;
          if (taskResp.runtime?.done) {
            setMcpTesting(false);

            if (taskResp.runtime.exception) {
              const errorMsg =
                taskResp.runtime.exception || t('mcp.unknownError');
              const runtimeInfoFromTest = taskResp.task_context?.metadata
                ?.runtime_info as MCPServerRuntimeInfo | undefined;
              showConnectionFailure(errorMsg, runtimeInfoFromTest);
              if (shouldTestPersistedServer) {
                await onPersistedTestComplete?.(serverName);
              }
            } else {
              if (shouldTestPersistedServer) {
                await refreshRuntime(serverName);
                await onPersistedTestComplete?.(serverName);
              } else {
                // Transient tests have no persisted server to reload tools from.
                // The backend stashes the discovered runtime info (status +
                // tools) in the task metadata before tearing the transient
                // session down — surface it so a successful test
                // shows the tool list instead of "no tools found".
                const runtimeInfoFromTest = taskResp.task_context?.metadata
                  ?.runtime_info as MCPServerRuntimeInfo | undefined;
                if (runtimeInfoFromTest) {
                  setDraftResult(runtimeInfoFromTest);
                }
              }
              toast.success(t('mcp.testSuccess'));
            }
          } else {
            testTimer.current = window.setTimeout(checkTest, 1000);
          }
        } catch (err) {
          if (version !== testVersion.current) return;
          setMcpTesting(false);
          const errorMsg =
            (err as CustomApiError).msg ||
            (err as Error).message ||
            t('mcp.getTaskFailed');
          showConnectionFailure(errorMsg);
        }
      };
      if (version === testVersion.current)
        testTimer.current = window.setTimeout(checkTest, 1000);
    } catch (err) {
      if (version !== testVersion.current) return;
      setMcpTesting(false);
      const errorMsg =
        (err as CustomApiError).msg ||
        (err as Error).message ||
        t('mcp.unknownError');
      showConnectionFailure(errorMsg);
    }
  }

  const addExtraArg = () => {
    const newArgs = [
      ...extraArgs,
      { key: '', type: 'string' as const, value: '' },
    ];
    setExtraArgs(newArgs);
    form.setValue('extra_args', newArgs, {
      shouldDirty: !isInitializing.current,
    });
  };

  const removeExtraArg = (index: number) => {
    const newArgs = extraArgs.filter((_, i) => i !== index);
    setExtraArgs(newArgs);
    form.setValue('extra_args', newArgs, {
      shouldDirty: !isInitializing.current,
    });
  };

  const updateExtraArg = (
    index: number,
    field: 'key' | 'type' | 'value',
    value: string,
  ) => {
    const newArgs = [...extraArgs];
    newArgs[index] = { ...newArgs[index], [field]: value };
    setExtraArgs(newArgs);
    form.setValue('extra_args', newArgs, {
      shouldDirty: !isInitializing.current,
    });
  };

  const addStdioArg = () => {
    const newArgs = [...stdioArgs, { value: '' }];
    setStdioArgs(newArgs);
    form.setValue('args', newArgs, { shouldDirty: !isInitializing.current });
  };

  const removeStdioArg = (index: number) => {
    const newArgs = stdioArgs.filter((_, i) => i !== index);
    setStdioArgs(newArgs);
    form.setValue('args', newArgs, { shouldDirty: !isInitializing.current });
  };

  const updateStdioArg = (index: number, value: string) => {
    const newArgs = [...stdioArgs];
    newArgs[index] = { value };
    setStdioArgs(newArgs);
    form.setValue('args', newArgs, { shouldDirty: !isInitializing.current });
  };

  // Switching transport must not copy remote headers into local environment variables.
  const selectMode = (mode: FormValues['mode']) => {
    if (mode === watchMode) return;
    const restored = previousArgs.current;
    previousArgs.current = extraArgs;
    setExtraArgs(restored);
    form.setValue('extra_args', restored, { shouldDirty: true });
    form.setValue('mode', mode, { shouldDirty: true });
    form.clearErrors();
  };
  const showErrors = (errors: typeof form.formState.errors) => {
    if (errors.timeout || errors.tool_call_timeout_sec || errors.extra_args)
      setAdvanced(true);
    if (isEditMode) onTabChange?.('config');
  };
  const nameField = (
    <FormField
      control={form.control}
      name="name"
      render={({ field }) => (
        <FormItem>
          <FormLabel>
            {t('mcp.name')}
            <span className="text-destructive">*</span>
          </FormLabel>
          <FormControl>
            <Input
              {...field}
              autoFocus={!isEditMode && layout === 'stacked'}
              disabled={isEditMode}
            />
          </FormControl>
          <FormMessage />
        </FormItem>
      )}
    />
  );
  const modeField = (
    <FormField
      control={form.control}
      name="mode"
      render={({ field }) => (
        <FormItem>
          <FormLabel>{t('mcp.serverMode')}</FormLabel>
          <Select
            onValueChange={selectMode}
            defaultValue={field.value}
            value={field.value}
          >
            <FormControl>
              <SelectTrigger>
                <SelectValue placeholder={t('mcp.selectMode')} />
              </SelectTrigger>
            </FormControl>
            <SelectContent>
              <SelectItem value="remote">{t('mcp.remote')}</SelectItem>
              <SelectItem
                value="stdio"
                disabled={!mcpStdioEnabled || !boxAvailable}
              >
                {t('mcp.local')}
                {!mcpStdioEnabled ? (
                  <span className="ml-2 text-xs text-muted-foreground">
                    ({t('mcp.disabledByPolicy')})
                  </span>
                ) : !boxAvailable ? (
                  <span className="ml-2 text-xs text-muted-foreground">
                    ({t('mcp.boxRequired')})
                  </span>
                ) : null}
              </SelectItem>
            </SelectContent>
          </Select>
          <FormDescription>
            {watchMode === 'stdio'
              ? t('mcp.localModeDescription')
              : t('mcp.remoteModeDescription')}
          </FormDescription>
          {stdioBlockedByPolicy && (
            <div
              role="alert"
              className="mt-2 rounded-md border border-amber-500/40 bg-amber-500/10 p-3 text-sm text-amber-800 dark:text-amber-200"
            >
              {t('mcp.stdioDisabledByPolicy')}
            </div>
          )}
          {stdioBlockedByBox && (
            <BoxUnavailableNotice
              hint={boxHint}
              reason={boxReason}
              className="mt-2"
            />
          )}
          <FormMessage />
        </FormItem>
      )}
    />
  );
  const toolTimeout = (
    <FormField
      control={form.control}
      name="tool_call_timeout_sec"
      render={({ field }) => (
        <FormItem>
          <FormLabel>{t('mcp.toolCallTimeout')}</FormLabel>
          <FormControl>
            <Input
              type="number"
              min={0}
              step={1}
              placeholder="300"
              {...field}
              onChange={(e) => field.onChange(Number(e.target.value))}
            />
          </FormControl>
          <FormDescription>
            {t('mcp.toolCallTimeoutDescription')}
          </FormDescription>
          <FormMessage />
        </FormItem>
      )}
    />
  );
  const remoteTimeout = (
    <FormField
      control={form.control}
      name="timeout"
      render={({ field }) => (
        <FormItem>
          <FormLabel>{t('mcp.timeout')}</FormLabel>
          <FormControl>
            <Input
              type="number"
              placeholder={t('mcp.timeout')}
              {...field}
              onChange={(e) => field.onChange(Number(e.target.value))}
            />
          </FormControl>
          <FormMessage />
        </FormItem>
      )}
    />
  );
  const remoteAddress = (
    <FormField
      control={form.control}
      name="url"
      render={({ field }) => (
        <FormItem>
          <FormLabel>
            {t('mcp.url')}
            <span className="text-destructive">*</span>
          </FormLabel>
          <FormControl>
            <Input {...field} placeholder={t('mcp.remoteUrlPlaceholder')} />
          </FormControl>
          <FormDescription>{t('mcp.remoteUrlDescription')}</FormDescription>
          <FormMessage />
        </FormItem>
      )}
    />
  );
  const localCommand = (
    <>
      {watchMode === 'stdio' && (
        <>
          <FormField
            control={form.control}
            name="command"
            render={({ field }) => (
              <FormItem>
                <FormLabel>
                  {t('mcp.command')}
                  <span className="text-destructive">*</span>
                </FormLabel>
                <FormControl>
                  <Input {...field} />
                </FormControl>
                <FormMessage />
              </FormItem>
            )}
          />

          <FormItem>
            <FormLabel>{t('mcp.args')}</FormLabel>
            <div className="space-y-2">
              {stdioArgs.map((arg, index) => (
                <div key={index} className="flex gap-2">
                  <Input
                    placeholder={t('mcp.args')}
                    value={arg.value}
                    onChange={(e) => updateStdioArg(index, e.target.value)}
                  />
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    className="shrink-0 text-destructive hover:text-destructive"
                    onClick={() => removeStdioArg(index)}
                  >
                    <Trash2 className="size-5" />
                  </Button>
                </div>
              ))}
              <Button type="button" variant="outline" onClick={addStdioArg}>
                {t('mcp.addArgument')}
              </Button>
            </div>
          </FormItem>
        </>
      )}
    </>
  );
  const parameters = (
    <FormItem>
      <FormLabel>
        {watchMode === 'remote' ? t('mcp.headers') : t('mcp.env')}
      </FormLabel>
      <div className="space-y-2">
        {extraArgs.map((arg, index) => (
          <div key={index} className="flex gap-2">
            <Input
              placeholder={t('models.keyName')}
              value={arg.key}
              onChange={(e) => updateExtraArg(index, 'key', e.target.value)}
            />
            <Input
              placeholder={t('models.value')}
              value={arg.value}
              onChange={(e) => updateExtraArg(index, 'value', e.target.value)}
            />
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="shrink-0 text-destructive hover:text-destructive"
              onClick={() => removeExtraArg(index)}
            >
              <Trash2 className="size-5" />
            </Button>
          </div>
        ))}
        <Button type="button" variant="outline" onClick={addExtraArg}>
          {watchMode === 'remote' ? t('mcp.addHeader') : t('mcp.addEnvVar')}
        </Button>
      </div>
      <FormDescription>{t('mcp.extraParametersDescription')}</FormDescription>
      <FormMessage />
    </FormItem>
  );

  const advancedSettings = (
    <details
      open={advanced}
      onToggle={(e) => setAdvanced(e.currentTarget.open)}
      className="space-y-4 rounded-(--lb-radius-card) border border-border bg-muted/40 p-4"
    >
      <summary className="cursor-pointer text-sm font-medium">
        {t('common.advancedSettings')} ·{' '}
        {t(watchMode === 'stdio' ? 'mcp.env' : 'mcp.headers')}
      </summary>
      {parameters}
      {toolTimeout}
      {watchMode === 'remote' && remoteTimeout}
    </details>
  );

  const configSection = (
    <section className="space-y-5 pt-4">
      <h2 className="text-lg font-semibold">{t('mcp.editServer')}</h2>
      {nameField}
      {modeField}
      {watchMode === 'remote' ? remoteAddress : localCommand}
      {advancedSettings}
    </section>
  );

  const persistedServerName =
    isEditMode && initServerName ? initServerName : form.getValues('name');

  const runtimePanel = (
    <RuntimePanel
      mcpTesting={mcpTesting}
      runtimeInfo={runtimeInfo}
      serverName={draftResult ? '' : persistedServerName}
      t={t}
    />
  );

  // The backend can retain a "connecting" snapshot on an inactive server.
  // A transient draft test still needs its own result, even in that state.
  const inactive = !serverEnabled && !mcpTesting && !draftResult;
  const disabledPanel = (
    <div
      role="status"
      className="flex min-h-52 flex-col items-center justify-center gap-2 rounded-(--lb-radius-card) bg-muted/50 px-6 py-8 text-center text-sm"
    >
      <PowerOff className="mb-1 size-5 text-muted-foreground" />
      <p className="font-medium">{t('mcp.statusDisabled')}</p>
      <p className="max-w-sm text-muted-foreground">
        {t('extensionUx.disabledTools')}
      </p>
      <Button
        className="mt-2"
        type="button"
        size="sm"
        variant="outline"
        onClick={() => onTabChange?.('config')}
      >
        {t('bots.configuration')}
      </Button>
    </div>
  );
  const runtimeConnected =
    !inactive &&
    !mcpTesting &&
    runtimeInfo?.status === MCPSessionStatus.CONNECTED;
  const toolsCount = runtimeInfo?.tools?.length ?? 0;
  const resourcesCount = runtimeInfo?.resources?.length ?? 0;
  const toolsTabLabel = runtimeConnected
    ? `${t('mcp.tabTools')} ${toolsCount}`
    : t('mcp.tabTools');
  const resourcesTabLabel = runtimeConnected
    ? `${t('mcp.tabResources')} ${resourcesCount}`
    : t('mcp.tabResources');

  const tabs: [string, string][] = [
    ['tools', toolsTabLabel],
    ['resources', resourcesTabLabel],
    ['config', t('bots.configuration')],
    ['docs', t('mcp.tabDocs')],
    ['logs', t('mcp.tabLogs')],
  ];
  const detailPanel = isEditMode ? (
    <Tabs
      value={tabs.some(([value]) => value === activeTab) ? activeTab : 'tools'}
      onValueChange={onTabChange}
      className="gap-0"
    >
      <ExtensionTabs tabs={tabs} />
      <TabsContent
        value="config"
        forceMount
        className="mx-auto w-full max-w-3xl space-y-6 data-[state=inactive]:hidden"
      >
        <fieldset disabled={readOnly} className="min-w-0">
          {configSection}
        </fieldset>
        {sideFooter}
      </TabsContent>
      <TabsContent value="docs" className="min-w-0">
        <MCPReadme readme={readme} />
      </TabsContent>
      {(['tools', 'resources'] as const).map((content) => (
        <TabsContent key={content} value={content} className="min-w-0">
          {inactive ? (
            disabledPanel
          ) : (
            <>
              {draftResult && (
                <p
                  role="status"
                  className="mb-3 rounded-xl bg-(--lb-selection) px-3 py-2 text-sm text-(--lb-link)"
                >
                  {t('extensionUx.draftResult')}
                </p>
              )}
              <RuntimePanel
                mcpTesting={mcpTesting}
                runtimeInfo={runtimeInfo}
                serverName={draftResult ? '' : persistedServerName}
                content={content}
                t={t}
              />
            </>
          )}
        </TabsContent>
      ))}
      <TabsContent
        value="logs"
        className="h-[max(24rem,calc(100dvh-22rem))] min-w-0 flex-none overflow-y-auto"
      >
        {persistedServerName && <MCPLogs serverName={persistedServerName} />}
      </TabsContent>
    </Tabs>
  ) : (
    runtimePanel
  );

  if (loadFailed)
    return (
      <EntityLoadState error onRetry={() => setLoadAttempt((n) => n + 1)} />
    );
  if (!initialDataLoaded || boxLoading) return <EntityLoadState />;

  if (!isEditMode) {
    const local = watchMode === 'stdio';
    const busy = mcpTesting || form.formState.isSubmitting;
    const compact = layout !== 'split';
    const blocked = busy || stdioBlocked || limitReached;
    const next = async (e: React.FormEvent) => {
      e.preventDefault();
      if (!blocked && (await form.trigger('name', { shouldFocus: true })))
        setStep(1);
    };
    return (
      <Form {...form}>
        <form
          id="mcp-form"
          className={compact ? undefined : 'h-full overflow-y-auto'}
          noValidate
          onSubmit={
            step === 0 ? next : form.handleSubmit(handleFormSubmit, showErrors)
          }
        >
          <CreateFlow
            compact={compact}
            step={step}
            steps={[t('mcp.serverMode'), t('extensionUx.connect')]}
            title={step === 0 ? t('mcp.createServer') : form.getValues('name')}
            description={step === 1 ? t('extensionUx.test') : undefined}
            onCancel={busy ? undefined : onCancel}
            onBack={step === 1 && !busy ? () => setStep(0) : undefined}
            actions={
              <>
                {step === 1 && (
                  <Button
                    type="button"
                    variant="outline"
                    disabled={busy || stdioBlocked}
                    onClick={form.handleSubmit(testMcp, showErrors)}
                  >
                    {mcpTesting && <Loader2 className="animate-spin" />}
                    {t('common.test')}
                  </Button>
                )}
                <Button type="submit" disabled={blocked}>
                  {step === 0 ? t('common.next') : t('common.submit')}
                </Button>
              </>
            }
          >
            <fieldset disabled={busy} className="min-w-0 space-y-5">
              {step === 0 ? (
                <>
                  {nameField}
                  <div
                    role="group"
                    aria-label={t('mcp.serverMode')}
                    className="space-y-3"
                  >
                    <CreateChoice
                      icon={<Globe />}
                      title={t('mcp.remote')}
                      selected={!local}
                      description={t('mcp.remoteModeDescription')}
                      onClick={() => selectMode('remote')}
                    />
                    <CreateChoice
                      icon={<Terminal />}
                      title={t('mcp.local')}
                      selected={local}
                      disabled={!mcpStdioEnabled || !boxAvailable}
                      description={
                        !mcpStdioEnabled
                          ? t('mcp.stdioDisabledByPolicy')
                          : !boxAvailable
                            ? t('mcp.boxRequired')
                            : t('mcp.localModeDescription')
                      }
                      onClick={() => selectMode('stdio')}
                    />
                  </div>
                </>
              ) : (
                <>
                  {local ? localCommand : remoteAddress}
                  {advancedSettings}
                  {runtimeInfo && runtimePanel}
                </>
              )}
              {stdioBlockedByBox && (
                <BoxUnavailableNotice hint={boxHint} reason={boxReason} />
              )}
            </fieldset>
          </CreateFlow>
        </form>
      </Form>
    );
  }

  return (
    <Form {...form}>
      <form
        id="mcp-form"
        onSubmit={form.handleSubmit(handleFormSubmit, showErrors)}
        className="min-w-0"
      >
        {detailPanel}
      </form>
    </Form>
  );
});

export default MCPForm;
