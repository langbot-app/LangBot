import { AssistantAction } from '@/app/home/components/assistant/AssistantAction';
import { useCheckExtensionQuota } from '@/app/home/components/workspace-quota/useCheckExtensionQuota';
import MarketPage from '@/app/home/plugins/components/plugin-market/PluginMarketComponent';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
} from '@/components/ui/dialog';
import { Button } from '@/components/ui/button';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';
import {
  Download,
  PlusIcon,
  ChevronLeft,
  ChevronRight,
  Server,
  Github,
  BookOpen,
  FileArchive,
  Loader2,
  CircleHelp,
  Package,
  Check,
  FolderOpen,
  GitBranch,
  Search,
  Tag,
  Globe,
  Zap,
} from 'lucide-react';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { Badge } from '@/components/ui/badge';
import { Input } from '@/components/ui/input';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import React, { useState, useCallback, useEffect, useRef } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { useCurrentWorkspace } from '@/app/infra/http';
import { httpClient, systemInfo } from '@/app/infra/http/HttpClient';
import {
  getCloudServiceClient,
  getCloudServiceClientSync,
} from '@/app/infra/http';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { toast } from 'sonner';
import { useTranslation } from 'react-i18next';
import { installableVersion, PluginV4 } from '@/app/infra/entities/plugin';
import { resolveInstallVersion } from './resolve-install-version';
import type { GithubRefsResp, Skill } from '@/app/infra/entities/api';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import { usePluginInstallTasks } from '@/app/home/plugins/components/plugin-install-task';
import { useLibraryDialogFocus } from '@/app/home/components/space-share/useLibraryDialogFocus';
import MCPForm from '@/app/home/mcp/components/mcp-form/MCPForm';
import type { MCPFormDraft } from '@/app/home/mcp/components/mcp-form/MCPForm';
import SkillZipPreviewPanel from '@/app/home/skills/components/SkillZipPreviewPanel';
import PluginLocalPreviewPanel from '@/app/home/plugins/components/PluginLocalPreviewPanel';
import { useWorkspaceQuotaStatus } from '@/app/home/components/workspace-quota/useWorkspaceQuotaStatus';
import { WorkspaceQuotaTooltip } from '@/app/home/components/workspace-quota/WorkspaceQuotaTooltip';

import { uiLocale } from '@/i18n/locale';
type PopoverView = 'menu' | 'mcp' | 'github';

enum GithubInstallStatus {
  WAIT_INPUT = 'wait_input',
  SELECT_RELEASE = 'select_release',
  SELECT_ASSET = 'select_asset',
  ASK_CONFIRM = 'ask_confirm',
  INSTALLING = 'installing',
  SKILL_PREVIEW = 'skill_preview',
  SKILL_INSTALLING = 'skill_installing',
  ERROR = 'error',
}

interface GithubRelease {
  id: number;
  tag_name: string;
  name: string;
  published_at: string;
  prerelease: boolean;
  draft: boolean;
  source_type?: 'release' | 'tag' | 'branch';
  archive_url?: string;
}

interface GithubAsset {
  id: number;
  name: string;
  size: number;
  download_url: string;
  content_type: string;
}

interface GithubSkillMdInfo {
  owner: string;
  repo: string;
  ref: string;
  path: string;
}

function GithubSourceChip({ source }: { source: GithubRefsResp['source'] }) {
  const { t } = useTranslation();
  const mirror = source.kind === 'mirror';
  const Icon = mirror ? Zap : Globe;
  return (
    <span
      className="inline-flex min-w-0 items-center gap-1 rounded-full bg-muted px-2 py-0.5 text-[11px] text-muted-foreground"
      title={source.host}
    >
      <Icon className="size-3 shrink-0" />
      <span className="truncate">
        {mirror
          ? t('plugins.downloadSourceMirror', {
              host: source.host,
              latency: source.latency_ms,
            })
          : t('plugins.downloadSourceDirect', { latency: source.latency_ms })}
      </span>
    </span>
  );
}

function isGithubSkillMdUrl(rawUrl: string): boolean {
  try {
    const url = new URL(rawUrl.trim());
    return url.pathname.toLowerCase().endsWith('/skill.md');
  } catch {
    return rawUrl.trim().toLowerCase().split('?', 1)[0].endsWith('skill.md');
  }
}

function parseGithubSkillMdUrl(rawUrl: string): GithubSkillMdInfo {
  const url = new URL(rawUrl.trim());
  const parts = url.pathname.split('/').filter(Boolean);

  if (url.hostname === 'github.com') {
    if (parts.length < 5 || parts[2] !== 'blob') {
      throw new Error('Invalid GitHub SKILL.md URL');
    }
    return {
      owner: parts[0],
      repo: parts[1],
      ref: parts[3],
      path: parts.slice(4).join('/'),
    };
  }

  if (url.hostname === 'raw.githubusercontent.com') {
    if (parts.length < 4) {
      throw new Error('Invalid GitHub SKILL.md URL');
    }
    return {
      owner: parts[0],
      repo: parts[1],
      ref: parts[2],
      path: parts.slice(3).join('/'),
    };
  }

  throw new Error('Invalid GitHub SKILL.md URL');
}

enum PluginInstallStatus {
  ASK_CONFIRM = 'ask_confirm',
  INSTALLING = 'installing',
  ERROR = 'error',
}

export default function AddExtensionPage() {
  const { t } = useTranslation();

  if (!systemInfo?.enable_marketplace) {
    return (
      <div className="flex flex-col items-center justify-center h-[60vh] text-center">
        <p className="text-muted-foreground">{t('plugins.marketplace')}</p>
      </div>
    );
  }

  return <AddExtensionContent />;
}

function AddExtensionContent() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const { refreshPlugins, refreshMCPServers, refreshSkills } = useSidebarData();
  const { extensions: extensionQuota, extensionsReached: atQuota } =
    useWorkspaceQuotaStatus();
  const canManage =
    !!useCurrentWorkspace()?.permissions.includes('resource.manage');
  const extensionsReached = atQuota || !canManage;
  const checkExtensionsLimit = useCheckExtensionQuota(extensionQuota);
  const extensionQuotaTooltip = t('limitation.createDisabledTooltip', {
    resource: t('sidebar.extensions'),
    max: extensionQuota.max,
  });

  // Localized label for an extension type, used in the install dialog.
  const extensionTypeLabel = (type: string) =>
    type === 'mcp'
      ? t('market.typeMCP')
      : type === 'skill'
        ? t('market.typeSkill')
        : t('market.typePlugin');
  const {
    addTask,
    setSelectedTaskId,
    selectedTask,
    registerOnTaskComplete,
    unregisterOnTaskComplete,
    clearCompletedTasks,
  } = usePluginInstallTasks();
  const [modalOpen, setModalOpen] = useState(false);
  const [installInfo, setInstallInfo] = useState<Record<string, string>>({});
  const [installExtensionType, setInstallExtensionType] = useState<
    'plugin' | 'mcp' | 'skill'
  >('plugin');
  const [pluginInstallStatus, setPluginInstallStatus] =
    useState<PluginInstallStatus>(PluginInstallStatus.ASK_CONFIRM);
  const [installError, setInstallError] = useState<string | null>(null);
  // Deep-link installs resolve a version compatible with this Core first.
  const [resolvingInstallVersion, setResolvingInstallVersion] = useState(false);
  const [installVersionNotice, setInstallVersionNotice] = useState<
    string | null
  >(null);
  const [installIconFailed, setInstallIconFailed] = useState(false);

  // Marketplace icon URL for the extension being installed, by type.
  const installIconURL = (() => {
    const cloud = getCloudServiceClientSync();
    const a = installInfo.plugin_author || '';
    const n = installInfo.plugin_name || '';
    return cloud.resolveMarketplaceIconURL(
      installExtensionType,
      a,
      n,
      installInfo.plugin_icon,
    );
  })();

  // When the resolved icon URL changes (e.g. the real external icon arrives
  // after an async fetch), clear any prior load failure so the <img> retries
  // instead of staying on the placeholder.
  useEffect(() => {
    setInstallIconFailed(false);
  }, [installIconURL]);

  const [popoverOpen, setPopoverOpen] = useState(false);
  const [popoverView, setPopoverView] = useState<PopoverView>('menu');
  const [isDragOver, setIsDragOver] = useState(false);
  const [skillUploadPreviewOpen, setSkillUploadPreviewOpen] = useState(false);
  const [skillUploadPreviewFile, setSkillUploadPreviewFile] =
    useState<File | null>(null);
  const [pluginUploadPreviewOpen, setPluginUploadPreviewOpen] = useState(false);
  const [pluginUploadPreviewFile, setPluginUploadPreviewFile] =
    useState<File | null>(null);
  const installFocus = useLibraryDialogFocus();
  const manualButtonRef = useRef<HTMLButtonElement>(null);
  const githubHeadingRef = useRef<HTMLHeadingElement>(null);
  const githubAddressRef = useRef<HTMLInputElement>(null);
  const manualOptionsRef = useRef<HTMLDivElement>(null);
  const previousView = useRef<PopoverView>('menu');
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [mcpDraft, setMcpDraft] = useState<MCPFormDraft | undefined>();

  // GitHub install state
  const [githubURL, setGithubURL] = useState('');
  const [githubReleases, setGithubReleases] = useState<GithubRelease[]>([]);
  const [selectedRelease, setSelectedRelease] = useState<GithubRelease | null>(
    null,
  );
  const [githubAssets, setGithubAssets] = useState<GithubAsset[]>([]);
  const [selectedAsset, setSelectedAsset] = useState<GithubAsset | null>(null);
  const [githubOwner, setGithubOwner] = useState('');
  const [githubRepo, setGithubRepo] = useState('');
  const [fetchingReleases, setFetchingReleases] = useState(false);
  const [fetchingAssets, setFetchingAssets] = useState(false);
  const [fetchingSkillPreview, setFetchingSkillPreview] = useState(false);
  const [githubSkillInfo, setGithubSkillInfo] =
    useState<GithubSkillMdInfo | null>(null);
  const [githubSkillPreview, setGithubSkillPreview] = useState<Skill | null>(
    null,
  );
  const [githubInstallStatus, setGithubInstallStatus] =
    useState<GithubInstallStatus>(GithubInstallStatus.WAIT_INPUT);
  const [githubInstallError, setGithubInstallError] = useState<string | null>(
    null,
  );
  const [githubSourceType, setGithubSourceType] = useState<
    'release' | 'branch'
  >('release');
  const [githubReleasesError, setGithubReleasesError] = useState<string | null>(
    null,
  );
  const [githubRefs, setGithubRefs] = useState<GithubRefsResp | null>(null);
  const [githubRefsError, setGithubRefsError] = useState<string | null>(null);
  const [branchQuery, setBranchQuery] = useState('');
  const [selectedBranch, setSelectedBranch] = useState('');
  const [githubSubdir, setGithubSubdir] = useState('');

  useEffect(() => {
    // Clear any stale completed tasks on mount
    clearCompletedTasks();
  }, [clearCompletedTasks]);

  useEffect(() => {
    if (!canManage || searchParams.get('manual') !== '1') return;

    setPopoverView('menu');
    setPopoverOpen(true);
    setSearchParams(
      (current) => {
        const next = new URLSearchParams(current);
        next.delete('manual');
        return next;
      },
      { replace: true },
    );
  }, [canManage, searchParams, setSearchParams]);

  // One-click install deep link from LangBot Space:
  // /home/add-extension?install=1&extension_type=mcp&author=X&name=Y&version=Z
  // Opens the install confirm dialog directly, then strips the params.
  useEffect(() => {
    if (searchParams.get('install') !== '1') return;
    const author = searchParams.get('author');
    const name = searchParams.get('name');
    if (!author || !name) return;
    const rawType =
      searchParams.get('extension_type') ||
      searchParams.get('type') ||
      'plugin';
    const extType = (
      ['plugin', 'mcp', 'skill'].includes(rawType) ? rawType : 'plugin'
    ) as 'plugin' | 'mcp' | 'skill';
    const version = searchParams.get('version') || '';

    setInstallInfo({
      plugin_author: author,
      plugin_name: name,
      plugin_version: version,
      plugin_label: name,
    });
    setInstallExtensionType(extType);
    setPluginInstallStatus(PluginInstallStatus.ASK_CONFIRM);
    setInstallError(null);
    setInstallVersionNotice(null);
    setInstallIconFailed(false);
    setModalOpen(true);

    // The link carries the version Space's web page showed, which may not
    // support this Core. Resolve a compatible one before allowing install.
    if (extType === 'plugin') {
      setResolvingInstallVersion(true);
      const sameTarget = (prev: Record<string, string>) =>
        prev.plugin_author === author && prev.plugin_name === name;
      void getCloudServiceClient()
        .then((client) =>
          Promise.all([
            client
              .getPluginVersions(author, name)
              .then((resp) => resp.versions)
              .catch(() => null),
            client.getPluginDetail(author, name).then((resp) => resp.plugin),
          ]),
        )
        .then(([versions, detail]) => {
          const resolution = resolveInstallVersion(version, versions, detail);
          if (resolution.kind === 'none') {
            setInstallInfo((prev) =>
              sameTarget(prev) ? { ...prev, plugin_version: '' } : prev,
            );
            setInstallError(
              t('pluginCompat.noCompatibleVersion', {
                current: systemInfo.version,
              }),
            );
            setPluginInstallStatus(PluginInstallStatus.ERROR);
            return;
          }
          setInstallInfo((prev) =>
            sameTarget(prev)
              ? { ...prev, plugin_version: resolution.version }
              : prev,
          );
          if (resolution.kind === 'switched') {
            setInstallVersionNotice(
              t('pluginCompat.switchedVersion', {
                requested: resolution.requested,
                version: resolution.version,
              }),
            );
          }
        })
        .catch(() => {
          // Space unreachable: keep the linked version; Core still rejects
          // an incompatible package at install time.
        })
        .finally(() => setResolvingInstallVersion(false));
    }

    // The icon is not carried in the URL params, so fetch it from the
    // marketplace record. Without this the confirm dialog falls back to the
    // /resources/icon endpoint, which 404s for extensions whose icon is an
    // external URL (simpleicons / iconify), showing a placeholder.
    const cloud = getCloudServiceClientSync();
    cloud
      .fetchMarketplaceIcon(extType, author, name)
      .then((icon) => {
        if (!icon) return;
        setInstallInfo((prev) =>
          prev.plugin_author === author && prev.plugin_name === name
            ? { ...prev, plugin_icon: icon }
            : prev,
        );
      })
      .catch(() => {});

    setSearchParams(
      (current) => {
        const next = new URLSearchParams(current);
        [
          'install',
          'extension_type',
          'type',
          'author',
          'name',
          'version',
        ].forEach((k) => next.delete(k));
        return next;
      },
      { replace: true },
    );
  }, [searchParams, setSearchParams, t]);

  useEffect(() => {
    const onComplete = (taskId: number, success: boolean) => {
      if (success) {
        if (selectedTask?.taskId !== taskId)
          toast.success(t('addExtension.installSuccess'));
        // Refresh every sidebar extension list so the newly-installed
        // plugin / MCP / skill shows up immediately, regardless of type.
        refreshPlugins();
        refreshMCPServers();
        refreshSkills();
      }
    };
    registerOnTaskComplete(onComplete);
    return () => {
      unregisterOnTaskComplete(onComplete);
    };
  }, [
    selectedTask?.taskId,
    registerOnTaskComplete,
    unregisterOnTaskComplete,
    refreshPlugins,
    refreshMCPServers,
    refreshSkills,
    t,
  ]);

  const handleInstallPlugin = useCallback(
    async (plugin: PluginV4) => {
      if (extensionsReached) return;
      const isPlugin = (plugin.type || 'plugin') === 'plugin';
      const version = isPlugin
        ? installableVersion(plugin)
        : plugin.latest_version;
      setInstallInfo({
        plugin_author: plugin.author,
        plugin_name: plugin.name,
        plugin_version: version || '',
        plugin_label: extractI18nObject(plugin.label) || plugin.name,
        plugin_description: extractI18nObject(plugin.description) || '',
        plugin_icon: plugin.icon || '',
      });
      setInstallExtensionType(plugin.type || 'plugin');
      setInstallVersionNotice(null);
      setResolvingInstallVersion(false);
      setInstallIconFailed(false);
      if (isPlugin && !version) {
        // Space lists only compatible plugins, but recommendation lists and
        // stale cards may still surface one without a compatible release.
        setInstallError(
          t('pluginCompat.noCompatibleVersion', {
            current: systemInfo.version,
          }),
        );
        setPluginInstallStatus(PluginInstallStatus.ERROR);
      } else {
        setInstallError(null);
        setPluginInstallStatus(PluginInstallStatus.ASK_CONFIRM);
      }
      setModalOpen(true);
    },
    [extensionsReached, t],
  );

  function handleModalConfirm() {
    if (extensionsReached) return;
    setPluginInstallStatus(PluginInstallStatus.INSTALLING);
    const pluginDisplayName = `${installInfo.plugin_author}/${installInfo.plugin_name}`;
    httpClient
      .installPluginFromMarketplace(
        installInfo.plugin_author,
        installInfo.plugin_name,
        installInfo.plugin_version,
      )
      .then((resp: { task_id: number }) => {
        const taskId = resp.task_id;
        const taskKey = `marketplace-${taskId}`;
        addTask({
          taskId,
          pluginName: pluginDisplayName,
          source: 'marketplace',
          extensionType: installExtensionType,
        });
        setSelectedTaskId(taskKey);
        setModalOpen(false);
      })
      .catch((err: { msg?: string }) => {
        setInstallError(err.msg || null);
        setPluginInstallStatus(PluginInstallStatus.ERROR);
      });
  }

  const validateFileType = (file: File): boolean => {
    const allowedExtensions = ['.lbpkg', '.zip'];
    const fileName = file.name.toLowerCase();
    return allowedExtensions.some((ext) => fileName.endsWith(ext));
  };

  const getExtensionTypeFromFile = (file: File): 'plugin' | 'skill' => {
    const fileName = file.name.toLowerCase();
    if (fileName.endsWith('.lbpkg')) return 'plugin';
    if (fileName.endsWith('.zip')) return 'skill';
    return 'plugin';
  };

  const uploadFile = useCallback(
    async (file: File) => {
      if (extensionsReached) return;
      if (!validateFileType(file)) {
        toast.error(t('addExtension.unsupportedFileType'));
        return;
      }

      const extType = getExtensionTypeFromFile(file);

      setPopoverOpen(false);
      // Clear any selected task to avoid showing stale dialogs
      setSelectedTaskId(null);

      if (extType === 'plugin') {
        setPluginUploadPreviewFile(file);
        setPluginUploadPreviewOpen(true);
      } else {
        setSkillUploadPreviewFile(file);
        setSkillUploadPreviewOpen(true);
      }
    },
    [extensionsReached, t, setSelectedTaskId],
  );

  const handleFileSelect = useCallback(() => {
    if (extensionsReached) return;
    if (fileInputRef.current) {
      fileInputRef.current.click();
    }
  }, [extensionsReached]);

  const handleFileChange = useCallback(
    (event: React.ChangeEvent<HTMLInputElement>) => {
      const file = event.target.files?.[0];
      if (file) {
        uploadFile(file);
      }
      event.target.value = '';
    },
    [uploadFile],
  );

  const handleDragOver = useCallback((event: React.DragEvent) => {
    event.preventDefault();
    setIsDragOver(true);
  }, []);

  const handleDragLeave = useCallback((event: React.DragEvent) => {
    event.preventDefault();
    setIsDragOver(false);
  }, []);

  const handleDrop = useCallback(
    (event: React.DragEvent) => {
      event.preventDefault();
      setIsDragOver(false);
      if (extensionsReached) return;
      const files = Array.from(event.dataTransfer.files);
      if (files.length > 0) {
        uploadFile(files[0]);
      }
    },
    [extensionsReached, uploadFile],
  );

  // Each step replaces the control that opened it. Keep keyboard focus in the
  // popover without focusing a confirmation button on the way in.
  useEffect(() => {
    if (!popoverOpen) return;
    if (popoverView === 'github') {
      (githubAddressRef.current ?? githubHeadingRef.current)?.focus();
    } else if (popoverView === 'menu' && previousView.current !== 'menu') {
      manualOptionsRef.current
        ?.querySelector<HTMLButtonElement>(
          `[data-manual-option="${previousView.current}"]`,
        )
        ?.focus();
    }
    previousView.current = popoverView;
  }, [popoverOpen, popoverView, githubInstallStatus]);

  function returnToManualButton(event: Event) {
    event.preventDefault();
    manualButtonRef.current?.focus();
  }

  function handleMCPCreated(_serverName: string) {
    setMcpDraft(undefined);
    refreshMCPServers();
    setPopoverView('menu');
    setPopoverOpen(false);
  }

  function resetGithubState() {
    setGithubURL('');
    setGithubReleases([]);
    setSelectedRelease(null);
    setGithubAssets([]);
    setSelectedAsset(null);
    setGithubOwner('');
    setGithubRepo('');
    setFetchingReleases(false);
    setFetchingAssets(false);
    setFetchingSkillPreview(false);
    setGithubSkillInfo(null);
    setGithubSkillPreview(null);
    setGithubInstallStatus(GithubInstallStatus.WAIT_INPUT);
    setGithubInstallError(null);
    setGithubSourceType('release');
    setGithubReleasesError(null);
    setGithubRefs(null);
    setGithubRefsError(null);
    setBranchQuery('');
    setSelectedBranch('');
    setGithubSubdir('');
  }

  async function handleGithubAddressSubmit() {
    if (fetchingReleases || fetchingSkillPreview || extensionsReached) return;
    if (isGithubSkillMdUrl(githubURL)) {
      await previewGithubSkillMd();
      return;
    }
    await fetchGithubReleases();
  }

  async function fetchGithubReleases() {
    if (!githubURL.trim()) {
      toast.error(t('plugins.enterRepoUrl'));
      return;
    }

    setFetchingReleases(true);
    setGithubInstallError(null);
    setGithubSkillInfo(null);
    setGithubSkillPreview(null);

    // Releases need api.github.com, which is often unreachable from
    // mainland China; branches go through git info/refs and the mirrors.
    const [releasesResult, refsResult] = await Promise.allSettled([
      httpClient.getGithubReleases(githubURL.trim()),
      httpClient.getGithubRefs(githubURL.trim()),
    ]);
    setFetchingReleases(false);

    const releases =
      releasesResult.status === 'fulfilled'
        ? releasesResult.value.releases
        : [];
    // Treat a refs payload without a branch list as unavailable instead of
    // letting a partial response crash the whole page.
    const refs =
      refsResult.status === 'fulfilled' &&
      Array.isArray(refsResult.value?.branches)
        ? {
            ...refsResult.value,
            tags: Array.isArray(refsResult.value.tags)
              ? refsResult.value.tags
              : [],
          }
        : null;
    setGithubReleases(releases);
    setGithubReleasesError(
      releasesResult.status === 'rejected'
        ? describeError(releasesResult.reason)
        : null,
    );
    setGithubRefs(refs);
    setGithubRefsError(
      refsResult.status === 'rejected'
        ? describeError(refsResult.reason)
        : null,
    );

    if (!refs && releasesResult.status === 'rejected') {
      setGithubInstallError(
        describeError(refsResult.status === 'rejected' && refsResult.reason) ||
          describeError(releasesResult.reason) ||
          t('plugins.fetchReleasesError'),
      );
      setGithubInstallStatus(GithubInstallStatus.ERROR);
      return;
    }

    const owner =
      releasesResult.status === 'fulfilled'
        ? releasesResult.value.owner
        : refs!.owner;
    const repo =
      releasesResult.status === 'fulfilled'
        ? releasesResult.value.repo
        : refs!.repo;
    setGithubOwner(owner);
    setGithubRepo(repo);
    setBranchQuery('');
    if (refs) {
      const requested = refs.branches.some(
        (branch) => branch.name === refs.requested_ref,
      );
      setSelectedBranch(
        requested ? refs.requested_ref : refs.default_branch || '',
      );
      setGithubSubdir(refs.source_subdir || '');
    }

    // A /tree/<branch> link or a repository without releases opens on
    // the branch tab.
    const preferBranch =
      !!refs && (!!refs.requested_ref || releases.length === 0);
    setGithubSourceType(preferBranch ? 'branch' : 'release');
    setGithubInstallStatus(GithubInstallStatus.SELECT_RELEASE);
  }

  const filteredBranches = (() => {
    if (!githubRefs) return [];
    const query = branchQuery.trim().toLowerCase();
    const branches = query
      ? githubRefs.branches.filter((branch) =>
          branch.name.toLowerCase().includes(query),
        )
      : githubRefs.branches;
    // Pin the branch from the pasted URL, then the default branch, so the
    // preselected row is always visible without scrolling.
    const rank = (name: string) =>
      name === githubRefs.requested_ref
        ? 0
        : name === githubRefs.default_branch
          ? 1
          : 2;
    return [...branches].sort((a, b) => rank(a.name) - rank(b.name));
  })();
  const selectedBranchSha =
    githubRefs?.branches.find((branch) => branch.name === selectedBranch)
      ?.commit_sha ?? '';

  function describeError(error: unknown): string {
    if (!error) return '';
    if (error instanceof Error) return error.message;
    if (typeof error === 'object') {
      if ('msg' in error && typeof error.msg === 'string') return error.msg;
      if ('message' in error && typeof error.message === 'string')
        return error.message;
      return '';
    }
    return String(error);
  }

  function handleBranchContinue() {
    if (!selectedBranch) return;
    setGithubInstallStatus(GithubInstallStatus.ASK_CONFIRM);
  }

  async function handleGithubBranchConfirm() {
    if (!selectedBranch) return;
    setGithubInstallStatus(GithubInstallStatus.INSTALLING);
    setGithubInstallError(null);
    if (!(await checkExtensionsLimit(setGithubInstallError))) {
      setGithubInstallStatus(GithubInstallStatus.ASK_CONFIRM);
      return;
    }
    const pluginDisplayName = `${githubOwner}/${githubRepo}@${selectedBranch}`;
    const install = (allowIncompatible: boolean) =>
      httpClient.installPluginFromGithubBranch(
        githubOwner,
        githubRepo,
        selectedBranch,
        githubSubdir.trim().replace(/^\/+|\/+$/g, ''),
        allowIncompatible,
      );
    install(false)
      .then((resp) => {
        const taskId = resp.task_id;
        addTask({
          taskId,
          pluginName: pluginDisplayName,
          source: 'github',
          extensionType: 'plugin',
          resubmitIncompatible: () => install(true),
        });
        setSelectedTaskId(`github-${taskId}`);
        resetGithubState();
        setPopoverOpen(false);
      })
      .catch((err) => {
        setGithubInstallError(describeError(err));
        setGithubInstallStatus(GithubInstallStatus.ERROR);
      });
  }

  async function previewGithubSkillMd() {
    if (!githubURL.trim()) {
      toast.error(t('addExtension.githubUrlRequired'));
      return;
    }

    setFetchingSkillPreview(true);
    setGithubInstallError(null);
    setGithubReleases([]);
    setGithubAssets([]);
    setSelectedRelease(null);
    setSelectedAsset(null);

    try {
      const skillInfo = parseGithubSkillMdUrl(githubURL);
      const result = await httpClient.previewSkillInstallFromGithub(
        githubURL.trim(),
        skillInfo.owner,
        skillInfo.repo,
        skillInfo.ref,
      );
      const preview = result.skills?.[0];
      if (!preview) {
        throw new Error(t('addExtension.noSkillPreviewFound'));
      }
      setGithubOwner(skillInfo.owner);
      setGithubRepo(skillInfo.repo);
      setGithubSkillInfo(skillInfo);
      setGithubSkillPreview(preview);
      setGithubInstallStatus(GithubInstallStatus.SKILL_PREVIEW);
    } catch (error: unknown) {
      setGithubInstallError(
        describeError(error) || t('skills.previewLoadError'),
      );
      setGithubInstallStatus(GithubInstallStatus.ERROR);
    } finally {
      setFetchingSkillPreview(false);
    }
  }

  async function handleReleaseSelect(release: GithubRelease) {
    setSelectedRelease(release);
    setFetchingAssets(true);
    setGithubInstallError(null);

    try {
      const result = await httpClient.getGithubReleaseAssets(
        githubOwner,
        githubRepo,
        release.id,
        release.tag_name,
        release.source_type,
        release.archive_url,
      );
      setGithubAssets(result.assets);

      if (result.assets.length === 0) {
        toast.warning(t('plugins.noAssetsFound'));
      } else {
        setGithubInstallStatus(GithubInstallStatus.SELECT_ASSET);
      }
    } catch (error: unknown) {
      setGithubInstallError(
        describeError(error) || t('plugins.fetchAssetsError'),
      );
      setGithubInstallStatus(GithubInstallStatus.ERROR);
    } finally {
      setFetchingAssets(false);
    }
  }

  function handleAssetSelect(asset: GithubAsset) {
    setSelectedAsset(asset);
    setGithubInstallStatus(GithubInstallStatus.ASK_CONFIRM);
  }

  async function handleGithubConfirm() {
    if (!selectedAsset || !selectedRelease) return;
    setGithubInstallStatus(GithubInstallStatus.INSTALLING);
    setGithubInstallError(null);
    if (!(await checkExtensionsLimit(setGithubInstallError))) {
      setGithubInstallStatus(GithubInstallStatus.ASK_CONFIRM);
      return;
    }
    const pluginDisplayName = `${githubOwner}/${githubRepo}`;
    const asset = selectedAsset;
    const release = selectedRelease;
    const owner = githubOwner;
    const repo = githubRepo;
    const install = (allowIncompatible: boolean) =>
      httpClient.installPluginFromGithub(
        asset.id,
        release.id,
        owner,
        repo,
        release.tag_name,
        allowIncompatible,
      );
    install(false)
      .then((resp) => {
        const taskId = resp.task_id;
        const taskKey = `github-${taskId}`;
        addTask({
          taskId,
          pluginName: pluginDisplayName,
          source: 'github',
          extensionType: 'plugin',
          fileSize: asset.size,
          resubmitIncompatible: () => install(true),
        });
        setSelectedTaskId(taskKey);
        resetGithubState();
        setPopoverOpen(false);
      })
      .catch((err) => {
        setGithubInstallError(err.msg);
        setGithubInstallStatus(GithubInstallStatus.ERROR);
      });
  }

  async function handleGithubSkillConfirm() {
    if (!githubSkillInfo) return;
    setGithubInstallStatus(GithubInstallStatus.SKILL_INSTALLING);
    setGithubInstallError(null);
    if (!(await checkExtensionsLimit(setGithubInstallError))) {
      setGithubInstallStatus(GithubInstallStatus.SKILL_PREVIEW);
      return;
    }
    try {
      await httpClient.installSkillFromGithub(
        githubURL.trim(),
        githubSkillInfo.owner,
        githubSkillInfo.repo,
        githubSkillInfo.ref,
      );
      toast.success(t('skills.installSuccess'));
      refreshPlugins();
      refreshSkills();
      resetGithubState();
      setPopoverOpen(false);
    } catch (err: unknown) {
      setGithubInstallError(describeError(err) || t('market.installFailed'));
      setGithubInstallStatus(GithubInstallStatus.ERROR);
    }
  }

  function formatFileSize(bytes: number): string {
    if (bytes === 0) return '0 Bytes';
    const k = 1024;
    const sizes = ['Bytes', 'KB', 'MB', 'GB'];
    const i = Math.floor(Math.log(bytes) / Math.log(k));
    return Math.round((bytes / Math.pow(k, i)) * 100) / 100 + ' ' + sizes[i];
  }

  function getPopoverWidth(): string {
    switch (popoverView) {
      case 'mcp':
        return 'w-[calc(100vw-2rem)] sm:w-[560px]';
      case 'github':
        return 'w-[calc(100vw-2rem)] sm:w-[560px]';
      default:
        return 'w-[calc(100vw-2rem)] sm:w-[380px]';
    }
  }

  const installingPlugin =
    githubInstallStatus === GithubInstallStatus.INSTALLING;
  const installingSkill =
    githubInstallStatus === GithubInstallStatus.SKILL_INSTALLING;
  const confirmPlugin =
    githubInstallStatus === GithubInstallStatus.ASK_CONFIRM || installingPlugin;
  const confirmSkill =
    githubInstallStatus === GithubInstallStatus.SKILL_PREVIEW ||
    installingSkill;
  const installFromGithub = confirmSkill
    ? handleGithubSkillConfirm
    : githubSourceType === 'branch'
      ? handleGithubBranchConfirm
      : handleGithubConfirm;

  const extensionActions = (
    <>
      <input
        ref={fileInputRef}
        type="file"
        accept=".lbpkg,.zip"
        onChange={handleFileChange}
        style={{ display: 'none' }}
      />

      <Popover
        open={popoverOpen}
        onOpenChange={(open) => {
          setPopoverOpen(open);
        }}
      >
        <WorkspaceQuotaTooltip
          quota={extensionQuota}
          resource={t('sidebar.extensions')}
        >
          <PopoverTrigger asChild>
            <Button
              ref={manualButtonRef}
              variant="default"
              disabled={extensionsReached}
              aria-disabled={extensionsReached}
              className="px-3 sm:px-4 py-2 cursor-pointer flex-shrink-0 disabled:cursor-not-allowed disabled:bg-muted disabled:text-muted-foreground disabled:opacity-100"
            >
              <PlusIcon className="w-4 h-4" />
              <span className="whitespace-nowrap">
                {t('addExtension.manualAdd')}
              </span>
            </Button>
          </PopoverTrigger>
        </WorkspaceQuotaTooltip>
        <PopoverContent
          ref={manualOptionsRef}
          collisionPadding={{ left: 16, right: 16, top: 8, bottom: 8 }}
          aria-label={t('addExtension.manualAdd')}
          forceMount
          className={`${getPopoverWidth()} max-h-[min(720px,80dvh,var(--radix-popover-content-available-height))] overflow-y-auto overscroll-contain p-0`}
          align="end"
        >
          {/* ===== Menu View ===== */}
          {popoverView === 'menu' && (
            <div className="space-y-4 p-4">
              {extensionsReached && (
                <div className="rounded-md border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-200">
                  {extensionQuotaTooltip}
                </div>
              )}
              {/* File upload area */}
              <button
                type="button"
                disabled={extensionsReached}
                className={`w-full rounded-(--lb-radius-card) border border-dashed p-6 text-center transition-colors focus-visible:outline-2 focus-visible:outline-ring ${
                  extensionsReached
                    ? 'cursor-not-allowed opacity-50'
                    : 'cursor-pointer'
                } ${
                  isDragOver
                    ? 'border-ring bg-(--lb-selection)'
                    : 'border-muted-foreground/40 hover:border-ring'
                }`}
                onClick={handleFileSelect}
                onDragOver={handleDragOver}
                onDragLeave={handleDragLeave}
                onDrop={handleDrop}
              >
                <FileArchive
                  className={`mx-auto h-10 w-10 mb-3 ${
                    isDragOver ? 'text-primary' : 'text-muted-foreground/50'
                  }`}
                />
                <span className="block text-sm font-medium">
                  {t('addExtension.uploadExtension')}
                </span>
                <span className="mt-1.5 block text-xs text-muted-foreground">
                  {t('addExtension.uploadHint')}
                </span>
              </button>

              <p className="text-center text-xs text-muted-foreground">
                {t('addExtension.orContinueWith')}
              </p>

              <div className="space-y-2">
                <button
                  type="button"
                  disabled={extensionsReached}
                  className="group flex w-full cursor-pointer items-center gap-3 rounded-(--lb-radius-button) p-3 text-left transition-colors hover:bg-muted focus-visible:bg-muted focus-visible:outline-2 focus-visible:outline-ring disabled:cursor-not-allowed disabled:opacity-50"
                  data-manual-option="mcp"
                  onClick={() => setPopoverView('mcp')}
                >
                  <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-background text-(--lb-link)">
                    <Server className="size-4" />
                  </span>
                  <span className="min-w-0 flex-1 space-y-0.5">
                    <span className="block text-sm font-medium leading-none">
                      {t('mcp.addMCPServer')}
                    </span>
                    <span className="block text-xs leading-relaxed text-muted-foreground">
                      {t('addExtension.addMCPServerHint')}
                    </span>
                  </span>
                  <ChevronRight className="size-4 shrink-0 text-muted-foreground transition-transform group-hover:translate-x-0.5" />
                </button>

                <button
                  type="button"
                  disabled={extensionsReached}
                  className="group flex w-full cursor-pointer items-center gap-3 rounded-(--lb-radius-button) p-3 text-left transition-colors hover:bg-muted focus-visible:bg-muted focus-visible:outline-2 focus-visible:outline-ring disabled:cursor-not-allowed disabled:opacity-50"
                  data-manual-option="github"
                  onClick={() => setPopoverView('github')}
                >
                  <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-background text-(--lb-link)">
                    <Github className="size-4" />
                  </span>
                  <span className="min-w-0 flex-1 space-y-0.5">
                    <span className="block text-sm font-medium leading-none">
                      {t('addExtension.installFromGithub')}
                    </span>
                    <span className="block text-xs leading-relaxed text-muted-foreground">
                      {t('addExtension.installFromGithubHint')}
                    </span>
                  </span>
                  <ChevronRight className="size-4 shrink-0 text-muted-foreground transition-transform group-hover:translate-x-0.5" />
                </button>

                <button
                  type="button"
                  disabled={extensionsReached}
                  className="group flex w-full cursor-pointer items-center gap-3 rounded-(--lb-radius-button) p-3 text-left transition-colors hover:bg-muted focus-visible:bg-muted focus-visible:outline-2 focus-visible:outline-ring disabled:cursor-not-allowed disabled:opacity-50"
                  onClick={async () => {
                    if (!(await checkExtensionsLimit())) return;
                    setPopoverOpen(false);
                    navigate('/home/skills?action=create');
                  }}
                >
                  <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-background text-(--lb-link)">
                    <BookOpen className="size-4" />
                  </span>
                  <span className="min-w-0 flex-1 space-y-0.5">
                    <span className="block text-sm font-medium leading-none">
                      {t('addExtension.createSkill')}
                    </span>
                    <span className="block text-xs leading-relaxed text-muted-foreground">
                      {t('addExtension.createSkillHint')}
                    </span>
                  </span>
                  <ChevronRight className="size-4 shrink-0 text-muted-foreground transition-transform group-hover:translate-x-0.5" />
                </button>
              </div>
            </div>
          )}

          {/* ===== MCP Form View ===== */}
          {popoverView === 'mcp' && (
            <div className="max-h-[min(720px,80dvh)] overflow-y-auto p-4">
              <MCPForm
                initialDraft={mcpDraft}
                onFormSubmit={() => {}}
                onNewServerCreated={handleMCPCreated}
                onDraftChange={setMcpDraft}
                onCancel={() => setPopoverView('menu')}
                beforeCreate={checkExtensionsLimit}
                limitReached={extensionsReached}
              />
            </div>
          )}

          {/* ===== GitHub Install View ===== */}
          {popoverView === 'github' && (
            <div className="flex max-h-[min(720px,80dvh,var(--radix-popover-content-available-height))] flex-col">
              <div className="flex items-center gap-2 px-4 pb-1 pt-3">
                {githubInstallStatus === GithubInstallStatus.WAIT_INPUT && (
                  <Button
                    variant="ghost"
                    size="icon"
                    className="size-8"
                    aria-label={t('common.back')}
                    disabled={fetchingReleases || fetchingSkillPreview}
                    onClick={() => setPopoverView('menu')}
                  >
                    <ChevronLeft className="size-4" />
                  </Button>
                )}
                <h4
                  ref={githubHeadingRef}
                  tabIndex={-1}
                  className="py-1.5 text-sm font-medium leading-snug outline-none"
                >
                  {t('addExtension.installFromGithub')}
                </h4>
              </div>

              <div className="min-h-0 flex-1 space-y-3 overflow-y-auto p-4">
                {githubInstallStatus === GithubInstallStatus.WAIT_INPUT && (
                  <div className="space-y-2">
                    <div className="flex items-center gap-1.5 text-xs text-muted-foreground">
                      <span>{t('addExtension.githubUrlHelp')}</span>
                      <Tooltip>
                        <TooltipTrigger asChild>
                          <button
                            type="button"
                            className="inline-flex size-4 items-center justify-center rounded-full transition-colors hover:text-foreground focus-visible:ring-[3px] focus-visible:ring-ring/50"
                            aria-label={t('addExtension.githubUrlTooltip')}
                          >
                            <CircleHelp className="size-3.5" />
                          </button>
                        </TooltipTrigger>
                        <TooltipContent side="top" className="max-w-[280px]">
                          {t('addExtension.githubUrlTooltip')}
                        </TooltipContent>
                      </Tooltip>
                    </div>
                    <Input
                      ref={githubAddressRef}
                      aria-label={t('addExtension.githubUrlHelp')}
                      readOnly={fetchingReleases || fetchingSkillPreview}
                      placeholder={t('addExtension.githubUrlPlaceholder')}
                      value={githubURL}
                      onChange={(e) => setGithubURL(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' && !e.nativeEvent.isComposing)
                          void handleGithubAddressSubmit();
                      }}
                    />
                    <Button
                      className="w-full"
                      onClick={handleGithubAddressSubmit}
                      disabled={
                        extensionsReached ||
                        !githubURL.trim() ||
                        fetchingReleases ||
                        fetchingSkillPreview
                      }
                    >
                      {(fetchingReleases || fetchingSkillPreview) && (
                        <Loader2 className="w-4 h-4 mr-2 animate-spin" />
                      )}
                      {fetchingReleases || fetchingSkillPreview
                        ? t('plugins.loading')
                        : t('common.confirm')}
                    </Button>
                  </div>
                )}

                {githubInstallStatus === GithubInstallStatus.SELECT_RELEASE && (
                  <div className="space-y-2">
                    <div className="flex items-center justify-between gap-2">
                      <p className="min-w-0 truncate text-xs font-medium">
                        {githubOwner}/{githubRepo}
                      </p>
                      <Button
                        variant="ghost"
                        size="sm"
                        disabled={fetchingAssets}
                        className="h-8 shrink-0 px-2 text-xs"
                        onClick={() => {
                          setGithubInstallStatus(
                            GithubInstallStatus.WAIT_INPUT,
                          );
                          setGithubReleases([]);
                          setGithubRefs(null);
                        }}
                      >
                        <ChevronLeft className="w-3 h-3 mr-1" />
                        {t('plugins.backToRepoUrl')}
                      </Button>
                    </div>
                    <Tabs
                      value={githubSourceType}
                      onValueChange={(value) =>
                        setGithubSourceType(value as 'release' | 'branch')
                      }
                    >
                      <TabsList className="w-full">
                        <TabsTrigger value="release" className="text-xs">
                          <Tag className="size-3.5" />
                          {t('plugins.githubSourceRelease')}
                        </TabsTrigger>
                        <TabsTrigger
                          value="branch"
                          disabled={fetchingAssets}
                          className="text-xs"
                        >
                          <GitBranch className="size-3.5" />
                          {t('plugins.githubSourceBranch')}
                        </TabsTrigger>
                      </TabsList>

                      <TabsContent value="release" className="space-y-2">
                        {githubReleases.length === 0 ? (
                          <div className="space-y-2 px-3 py-4 text-center">
                            <p className="text-xs text-muted-foreground">
                              {githubReleasesError
                                ? t('plugins.releasesUnavailable')
                                : t('plugins.noReleasesUseBranch')}
                            </p>
                            {githubRefs && (
                              <Button
                                variant="outline"
                                size="sm"
                                className="h-7 text-xs"
                                onClick={() => setGithubSourceType('branch')}
                              >
                                <GitBranch className="size-3.5" />
                                {t('plugins.useBranchInstead')}
                              </Button>
                            )}
                          </div>
                        ) : (
                          <>
                            <div className="max-h-[300px] overflow-y-auto space-y-1.5 rounded-lg border border-border p-1">
                              {githubReleases.map((release) => (
                                <button
                                  type="button"
                                  key={release.id}
                                  className="flex w-full cursor-pointer items-center justify-between rounded-md px-2 py-2 text-left focus-visible:outline-2 focus-visible:outline-ring text-sm hover:bg-accent"
                                  disabled={fetchingAssets}
                                  onClick={() => handleReleaseSelect(release)}
                                >
                                  <span className="min-w-0 flex-1">
                                    <span className="block font-medium truncate text-xs">
                                      {release.name || release.tag_name}
                                    </span>
                                    <span className="block wrap-anywhere text-[11px] text-muted-foreground">
                                      {release.tag_name} &bull;{' '}
                                      {new Date(
                                        release.published_at,
                                      ).toLocaleDateString(uiLocale())}
                                    </span>
                                  </span>
                                  {release.prerelease && (
                                    <span className="text-[10px] bg-yellow-100 dark:bg-yellow-900 text-yellow-800 dark:text-yellow-200 px-1.5 py-0.5 rounded ml-2 shrink-0">
                                      {t('plugins.prerelease')}
                                    </span>
                                  )}
                                </button>
                              ))}
                            </div>
                            {fetchingAssets && (
                              <p className="text-xs text-muted-foreground flex items-center gap-1">
                                <Loader2 className="w-3 h-3 animate-spin" />
                                {t('plugins.loading')}
                              </p>
                            )}
                          </>
                        )}
                      </TabsContent>

                      <TabsContent value="branch" className="space-y-2">
                        {!githubRefs ? (
                          <p className="px-3 py-4 text-center text-xs text-muted-foreground">
                            {t('plugins.fetchBranchesError')}
                            {githubRefsError}
                          </p>
                        ) : (
                          <>
                            <div className="relative">
                              <Search className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" />
                              <Input
                                className="h-8 pl-8 text-xs md:text-xs"
                                placeholder={t('plugins.searchBranches')}
                                value={branchQuery}
                                onChange={(e) => setBranchQuery(e.target.value)}
                              />
                            </div>
                            <div className="max-h-[220px] space-y-0.5 overflow-y-auto rounded-lg border border-border p-1">
                              {filteredBranches.length === 0 && (
                                <p className="py-4 text-center text-xs text-muted-foreground">
                                  {t('plugins.noBranchesFound')}
                                </p>
                              )}
                              {filteredBranches.map((branch) => {
                                const selected = branch.name === selectedBranch;
                                return (
                                  <button
                                    type="button"
                                    key={branch.name}
                                    aria-pressed={selected}
                                    title={branch.name}
                                    className={`flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left transition-colors hover:bg-accent ${
                                      selected ? 'bg-accent' : ''
                                    }`}
                                    onClick={() =>
                                      setSelectedBranch(branch.name)
                                    }
                                    onDoubleClick={() => {
                                      setSelectedBranch(branch.name);
                                      setGithubInstallStatus(
                                        GithubInstallStatus.ASK_CONFIRM,
                                      );
                                    }}
                                  >
                                    <Check
                                      className={`size-3.5 shrink-0 ${
                                        selected ? 'text-primary' : 'invisible'
                                      }`}
                                    />
                                    <span className="min-w-0 flex-1 truncate text-xs font-medium">
                                      {branch.name}
                                    </span>
                                    {branch.name ===
                                      githubRefs.default_branch && (
                                      <Badge
                                        variant="secondary"
                                        className="h-4 shrink-0 px-1.5 text-[10px]"
                                      >
                                        {t('plugins.defaultBranch')}
                                      </Badge>
                                    )}
                                    <span className="shrink-0 font-mono text-[10px] text-muted-foreground">
                                      {branch.commit_sha.slice(0, 7)}
                                    </span>
                                  </button>
                                );
                              })}
                            </div>
                            {githubRefs.truncated && (
                              <p className="text-[11px] text-muted-foreground">
                                {t('plugins.branchesTruncated')}
                              </p>
                            )}
                            <div className="space-y-1">
                              <div className="flex items-center gap-1.5 text-[11px] font-medium">
                                <FolderOpen className="size-3.5 text-muted-foreground" />
                                {t('plugins.pluginDirectory')}
                                <Tooltip>
                                  <TooltipTrigger asChild>
                                    <button
                                      type="button"
                                      className="inline-flex size-4 items-center justify-center rounded-full text-muted-foreground transition-colors hover:text-foreground"
                                      aria-label={t(
                                        'plugins.pluginDirectoryHelp',
                                      )}
                                    >
                                      <CircleHelp className="size-3" />
                                    </button>
                                  </TooltipTrigger>
                                  <TooltipContent
                                    side="top"
                                    className="max-w-[260px]"
                                  >
                                    {t('plugins.pluginDirectoryHelp')}
                                  </TooltipContent>
                                </Tooltip>
                              </div>
                              <Input
                                className="h-8 font-mono text-xs md:text-xs"
                                placeholder={t(
                                  'plugins.pluginDirectoryPlaceholder',
                                )}
                                value={githubSubdir}
                                onChange={(e) =>
                                  setGithubSubdir(e.target.value)
                                }
                              />
                            </div>
                            <div className="flex items-center justify-between gap-2 pt-1">
                              <GithubSourceChip source={githubRefs.source} />
                              <Button
                                size="sm"
                                className="h-8"
                                onClick={handleBranchContinue}
                                disabled={!selectedBranch || extensionsReached}
                              >
                                {t('common.next')}
                                <ChevronRight className="size-3.5" />
                              </Button>
                            </div>
                          </>
                        )}
                      </TabsContent>
                    </Tabs>
                  </div>
                )}

                {githubInstallStatus === GithubInstallStatus.SELECT_ASSET && (
                  <div className="space-y-2">
                    <div className="flex flex-wrap items-center justify-between gap-1">
                      <p className="text-xs font-medium">
                        {t('plugins.selectAsset')}
                      </p>
                      <Button
                        variant="ghost"
                        size="sm"
                        className="h-auto min-h-8 max-w-full whitespace-normal px-2 text-xs"
                        onClick={() => {
                          setGithubInstallStatus(
                            GithubInstallStatus.SELECT_RELEASE,
                          );
                          setGithubAssets([]);
                          setSelectedAsset(null);
                        }}
                      >
                        <ChevronLeft className="w-3 h-3 mr-1" />
                        {t('plugins.backToReleases')}
                      </Button>
                    </div>
                    {selectedRelease && (
                      <div className="rounded-md bg-muted/40 px-2 py-1.5 text-[11px] wrap-anywhere">
                        <span className="font-medium">
                          {selectedRelease.name || selectedRelease.tag_name}
                        </span>
                      </div>
                    )}
                    <div className="max-h-[300px] overflow-y-auto space-y-1.5 rounded-lg border border-border p-1">
                      {githubAssets.map((asset) => (
                        <button
                          type="button"
                          key={asset.id}
                          className="flex w-full cursor-pointer items-center justify-between rounded-md px-2 py-2 text-left focus-visible:outline-2 focus-visible:outline-ring hover:bg-accent"
                          onClick={() => handleAssetSelect(asset)}
                        >
                          <span className="text-xs truncate">{asset.name}</span>
                          <span className="text-[11px] text-muted-foreground ml-2 shrink-0">
                            {formatFileSize(asset.size)}
                          </span>
                        </button>
                      ))}
                    </div>
                  </div>
                )}

                {confirmPlugin && githubSourceType === 'release' && (
                  <div className="space-y-2">
                    <div className="flex flex-wrap items-center justify-between gap-1">
                      <p className="text-xs font-medium">
                        {t('plugins.confirmInstall')}
                      </p>
                      <Button
                        variant="ghost"
                        disabled={installingPlugin || installingSkill}
                        size="sm"
                        className="h-auto min-h-8 max-w-full whitespace-normal px-2 text-xs"
                        onClick={() => {
                          setGithubInstallError(null);
                          setGithubInstallStatus(
                            GithubInstallStatus.SELECT_ASSET,
                          );
                          setSelectedAsset(null);
                        }}
                      >
                        <ChevronLeft className="w-3 h-3 mr-1" />
                        {t('plugins.backToAssets')}
                      </Button>
                    </div>
                    {selectedRelease && selectedAsset && (
                      <div className="space-y-1 rounded-md bg-muted/40 px-2 py-2 text-xs wrap-anywhere">
                        <div>
                          <span className="font-medium">
                            {t('market.repository')}{' '}
                          </span>
                          <span>
                            {githubOwner}/{githubRepo}
                          </span>
                        </div>
                        <div>
                          <span className="font-medium">
                            {t('plugins.githubSourceRelease')}{' '}
                          </span>
                          <span>{selectedRelease.tag_name}</span>
                        </div>
                        <div>
                          <span className="font-medium">
                            {t('skills.files')}{' '}
                          </span>
                          <span>{selectedAsset.name}</span>
                        </div>
                      </div>
                    )}
                  </div>
                )}

                {confirmPlugin && githubSourceType === 'branch' && (
                  <div className="space-y-2">
                    <div className="flex flex-wrap items-center justify-between gap-1">
                      <p className="text-xs font-medium">
                        {t('plugins.confirmInstall')}
                      </p>
                      <Button
                        variant="ghost"
                        disabled={installingPlugin || installingSkill}
                        size="sm"
                        className="h-auto min-h-8 max-w-full whitespace-normal px-2 text-xs"
                        onClick={() => {
                          setGithubInstallError(null);
                          setGithubInstallStatus(
                            GithubInstallStatus.SELECT_RELEASE,
                          );
                        }}
                      >
                        <ChevronLeft className="mr-1 h-3 w-3" />
                        {t('plugins.backToBranches')}
                      </Button>
                    </div>
                    <div className="space-y-1 rounded-md bg-muted/40 px-2 py-2 text-xs wrap-anywhere">
                      <div>
                        <span className="font-medium">
                          {t('market.repository')}{' '}
                        </span>
                        <span>
                          {githubOwner}/{githubRepo}
                        </span>
                      </div>
                      <div>
                        <span className="font-medium">
                          {t('plugins.githubSourceBranch')}{' '}
                        </span>
                        <span>{selectedBranch}</span>
                        {selectedBranchSha && (
                          <span className="ml-1.5 font-mono text-[11px] text-muted-foreground">
                            {selectedBranchSha.slice(0, 7)}
                          </span>
                        )}
                      </div>
                      {githubSubdir.trim() && (
                        <div>
                          <span className="font-medium">
                            {t('storageAnalysis.directory')}{' '}
                          </span>
                          <span className="break-all font-mono">
                            {githubSubdir.trim()}
                          </span>
                        </div>
                      )}
                    </div>
                    {githubRefs && (
                      <GithubSourceChip source={githubRefs.source} />
                    )}
                  </div>
                )}

                {confirmSkill && (
                  <div className="space-y-3">
                    <div className="flex flex-wrap items-center justify-between gap-1">
                      <p className="text-xs font-medium">
                        {t('addExtension.previewSkill')}
                      </p>
                      <Button
                        variant="ghost"
                        disabled={installingPlugin || installingSkill}
                        size="sm"
                        className="h-auto min-h-8 max-w-full whitespace-normal px-2 text-xs"
                        onClick={() => {
                          setGithubInstallError(null);
                          setGithubInstallStatus(
                            GithubInstallStatus.WAIT_INPUT,
                          );
                          setGithubSkillInfo(null);
                          setGithubSkillPreview(null);
                        }}
                      >
                        <ChevronLeft className="w-3 h-3 mr-1" />
                        {t('plugins.backToRepoUrl')}
                      </Button>
                    </div>

                    {githubSkillPreview && (
                      <div className="space-y-2 rounded-md bg-muted/40 p-3 text-xs">
                        <div className="flex items-start gap-2">
                          <span className="mt-0.5 flex size-7 shrink-0 items-center justify-center rounded-md bg-background text-muted-foreground">
                            <BookOpen className="size-3.5" />
                          </span>
                          <div className="min-w-0 flex-1">
                            <div className="truncate text-sm font-medium">
                              {githubSkillPreview.display_name ||
                                githubSkillPreview.name}
                            </div>
                            <div className="truncate text-[11px] text-muted-foreground">
                              {githubSkillPreview.name}
                            </div>
                          </div>
                        </div>
                        {githubSkillPreview.description && (
                          <p className="leading-relaxed text-muted-foreground">
                            {githubSkillPreview.description}
                          </p>
                        )}
                        <div className="space-y-1 text-[11px] wrap-anywhere text-muted-foreground">
                          <div>
                            <span className="font-medium text-foreground">
                              {t('market.repository')}{' '}
                            </span>
                            {githubSkillInfo?.owner}/{githubSkillInfo?.repo}
                          </div>
                          <div>
                            <span className="font-medium text-foreground">
                              {t('skills.files')}{' '}
                            </span>
                            <span className="break-all">
                              {githubSkillInfo?.path}
                            </span>
                          </div>
                          {githubSkillPreview.package_root && (
                            <div>
                              <span className="font-medium text-foreground">
                                {t('storageAnalysis.directory')}{' '}
                              </span>
                              <span className="break-all">
                                {githubSkillPreview.package_root}
                              </span>
                            </div>
                          )}
                        </div>
                      </div>
                    )}
                  </div>
                )}

                {githubInstallStatus === GithubInstallStatus.ERROR && (
                  <div className="space-y-2">
                    <p className="text-xs text-destructive">
                      {isGithubSkillMdUrl(githubURL)
                        ? t('skills.installError')
                        : t('plugins.installFailed')}
                    </p>
                    {githubInstallError && (
                      <p className="text-xs text-muted-foreground break-all">
                        {githubInstallError}
                      </p>
                    )}
                    <Button
                      variant="outline"
                      size="sm"
                      className="w-full"
                      onClick={() => {
                        setGithubInstallError(null);
                        setGithubInstallStatus(GithubInstallStatus.WAIT_INPUT);
                      }}
                    >
                      {t('common.retry')}
                    </Button>
                  </div>
                )}
              </div>
              {(confirmPlugin || confirmSkill) && (
                <div className="shrink-0 space-y-2 px-4 pb-4">
                  {githubInstallError && (
                    <p
                      role="alert"
                      className="text-sm text-destructive wrap-anywhere"
                    >
                      {githubInstallError}
                    </p>
                  )}
                  {installingPlugin || installingSkill ? (
                    <div
                      role="status"
                      className="flex min-h-10 items-center justify-center gap-2 rounded-(--lb-radius-button) bg-muted text-sm text-(--lb-link)"
                    >
                      <Loader2 className="size-4 animate-spin" />
                      {installingSkill
                        ? t('skills.installing')
                        : t('plugins.installing')}
                    </div>
                  ) : (
                    <Button
                      className="w-full"
                      onClick={installFromGithub}
                      disabled={extensionsReached}
                    >
                      {t('common.confirm')}
                    </Button>
                  )}
                </div>
              )}
            </div>
          )}
        </PopoverContent>
      </Popover>
    </>
  );

  return (
    <>
      <MarketPage
        installPlugin={handleInstallPlugin}
        headerActions={
          canManage && (
            <div className="flex max-w-full flex-wrap items-center justify-end gap-2">
              {!extensionQuota.disabled && <AssistantAction task="plan" />}
              {extensionActions}
            </div>
          )
        }
        installDisabled={extensionsReached}
        installDisabledTooltip={
          canManage ? extensionQuotaTooltip : t('usePrompt.noPermissionHint')
        }
      />

      <Dialog
        open={modalOpen}
        onOpenChange={(open) => {
          setModalOpen(open);
          if (!open) {
            setInstallError(null);
          }
        }}
      >
        <DialogContent
          {...installFocus}
          className="w-[calc(100vw-2rem)] sm:w-[500px] sm:max-w-[500px] max-h-[80vh] p-4 sm:p-6 overflow-y-auto"
        >
          <DialogHeader className="text-left">
            <DialogTitle className="flex items-center gap-2 pr-6 text-left leading-snug">
              <Download className="size-5 shrink-0" />
              <span>
                {t('addExtension.installTitle', {
                  type: extensionTypeLabel(installExtensionType),
                })}
              </span>
            </DialogTitle>
          </DialogHeader>

          {pluginInstallStatus === PluginInstallStatus.ASK_CONFIRM && (
            <div className="min-w-0 space-y-3 wrap-anywhere">
              <p className="text-sm leading-relaxed text-muted-foreground">
                {t('addExtension.installConfirm', {
                  type: extensionTypeLabel(installExtensionType),
                  name: installInfo.plugin_label || installInfo.plugin_name,
                })}
              </p>
              <div className="flex gap-3 rounded-(--lb-radius-card) bg-muted p-4 wrap-anywhere">
                {installIconFailed ? (
                  <div className="flex size-12 shrink-0 items-center justify-center rounded-lg bg-muted text-muted-foreground">
                    <Package className="size-6" />
                  </div>
                ) : (
                  <img
                    src={installIconURL}
                    alt={installInfo.plugin_name}
                    className="size-12 shrink-0 rounded-lg object-cover"
                    onError={() => setInstallIconFailed(true)}
                  />
                )}
                <div className="min-w-0 flex-1 space-y-0.5">
                  <div className="truncate font-medium">
                    {installInfo.plugin_label || installInfo.plugin_name}
                  </div>
                  <div className="truncate text-xs text-muted-foreground">
                    {installInfo.plugin_author}/{installInfo.plugin_name}
                    {installInfo.plugin_version
                      ? ` · v${installInfo.plugin_version}`
                      : ''}
                  </div>
                  {installInfo.plugin_description && (
                    <div className="line-clamp-3 pt-0.5 text-xs text-muted-foreground">
                      {installInfo.plugin_description}
                    </div>
                  )}
                </div>
              </div>
              {resolvingInstallVersion && (
                <p className="flex items-center gap-2 text-xs text-muted-foreground">
                  <Loader2 className="size-3.5 animate-spin" />
                  {t('pluginCompat.resolvingVersion')}
                </p>
              )}
              {installVersionNotice && (
                <p
                  className="rounded-lg bg-(--lb-selection) px-3 py-2 text-xs text-(--lb-link)"
                  data-testid="install-version-switched"
                >
                  {installVersionNotice}
                </p>
              )}
            </div>
          )}

          {pluginInstallStatus === PluginInstallStatus.INSTALLING && (
            <div className="mt-4">
              <p className="mb-2">{t('plugins.installing')}</p>
            </div>
          )}

          {pluginInstallStatus === PluginInstallStatus.ERROR && (
            <p
              role="alert"
              className="rounded-lg border border-destructive/30 bg-destructive/5 p-3 text-sm wrap-anywhere text-destructive"
            >
              {installError || t('market.installFailed')}
            </p>
          )}

          <DialogFooter className="flex-row flex-wrap justify-end">
            {pluginInstallStatus === PluginInstallStatus.ASK_CONFIRM && (
              <>
                <Button variant="outline" onClick={() => setModalOpen(false)}>
                  {t('common.cancel')}
                </Button>
                <WorkspaceQuotaTooltip
                  quota={extensionQuota}
                  resource={t('sidebar.extensions')}
                >
                  <Button
                    onClick={handleModalConfirm}
                    disabled={
                      extensionsReached ||
                      resolvingInstallVersion ||
                      (installExtensionType === 'plugin' &&
                        !installInfo.plugin_version)
                    }
                  >
                    {t('common.confirm')}
                  </Button>
                </WorkspaceQuotaTooltip>
              </>
            )}
            {pluginInstallStatus === PluginInstallStatus.ERROR && (
              <Button variant="default" onClick={() => setModalOpen(false)}>
                {t('common.close')}
              </Button>
            )}
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Plugin Upload Preview Dialog */}
      <Dialog
        open={pluginUploadPreviewOpen}
        onOpenChange={(open) => {
          setPluginUploadPreviewOpen(open);
          if (!open) {
            setPluginUploadPreviewFile(null);
          }
        }}
      >
        <DialogContent
          onCloseAutoFocus={returnToManualButton}
          className="w-[calc(100vw-2rem)] sm:max-w-xl max-h-[85vh] overflow-y-auto p-4 sm:p-6"
        >
          <DialogHeader className="text-left">
            <DialogTitle className="flex items-center gap-2">
              <FileArchive className="size-5" />
              <span>{t('plugins.localPreview.title')}</span>
            </DialogTitle>
          </DialogHeader>
          {pluginUploadPreviewFile && (
            <PluginLocalPreviewPanel
              file={pluginUploadPreviewFile}
              quota={extensionQuota}
              quotaResource={t('sidebar.extensions')}
              onCancel={() => {
                setPluginUploadPreviewOpen(false);
                setPluginUploadPreviewFile(null);
              }}
              onInstallStarted={() => {
                setPluginUploadPreviewOpen(false);
                setPluginUploadPreviewFile(null);
              }}
            />
          )}
        </DialogContent>
      </Dialog>

      {/* Skill Upload Preview Dialog */}
      <Dialog
        open={skillUploadPreviewOpen}
        onOpenChange={(open) => {
          setSkillUploadPreviewOpen(open);
          if (!open) {
            setSkillUploadPreviewFile(null);
          }
        }}
      >
        <DialogContent
          onCloseAutoFocus={returnToManualButton}
          className="w-[calc(100vw-2rem)] sm:max-w-3xl max-h-[85vh] overflow-y-auto p-4 sm:p-6"
        >
          <DialogHeader className="text-left">
            <DialogTitle className="flex items-center gap-2">
              <FileArchive className="size-5" />
              <span>{t('skills.uploadZip')}</span>
            </DialogTitle>
          </DialogHeader>
          {skillUploadPreviewFile && (
            <SkillZipPreviewPanel
              file={skillUploadPreviewFile}
              quota={extensionQuota}
              quotaResource={t('sidebar.extensions')}
              onCancel={() => {
                setSkillUploadPreviewOpen(false);
                setSkillUploadPreviewFile(null);
              }}
              onImported={(skillNames) => {
                setSkillUploadPreviewOpen(false);
                setSkillUploadPreviewFile(null);
                void refreshSkills();
                const firstSkillName = skillNames[0];
                if (firstSkillName) {
                  navigate(
                    `/home/skills?id=${encodeURIComponent(firstSkillName)}`,
                  );
                }
              }}
            />
          )}
        </DialogContent>
      </Dialog>
    </>
  );
}
