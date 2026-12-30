import {
  useState,
  useEffectEvent,
  useEffect,
  useCallback,
  useMemo,
  useRef,
  Suspense,
} from 'react';
import { useSearchParams } from 'react-router-dom';
import styles from '../../plugins.module.css';
import { Input } from '@/components/ui/input';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  ArrowUpRight,
  Search,
  Puzzle,
  Server,
  Sparkles,
  Wrench,
  AudioWaveform,
  Hash,
  Book,
  AppWindow,
  Bot,
  X,
  LayoutGrid,
  Tag,
} from 'lucide-react';
import PluginMarketCardComponent from './plugin-market-card/PluginMarketCardComponent';
import { PluginMarketCardVO } from './plugin-market-card/PluginMarketCardVO';
import { resolveInstalledState } from './marketplace-installed';
import { useMarketplaceInstalledIndex } from './useMarketplaceInstalledIndex';
import { RecommendationLists } from './RecommendationLists';
import { MarketChipRow, MarketTypeTiles } from './MarketTypeTiles';
import type { RecommendationList } from './RecommendationLists';
import {
  getCloudServiceClient,
  getCloudServiceClientSync,
} from '@/app/infra/http';
import { useTranslation } from 'react-i18next';
import { cn } from '@/lib/utils';
import {
  installableVersion,
  PluginV4,
  PluginV4Status,
} from '@/app/infra/entities/plugin';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { toast } from 'sonner';
import { ApiRespMarketplacePlugins } from '@/app/infra/entities/api';
import { LoadingSpinner } from '@/components/ui/loading-spinner';
import { Button } from '@/components/ui/button';
import { PluginTag } from '@/app/infra/http/CloudServiceClient';

interface SortOption {
  value: string;
  label: string;
  sortBy: string;
  sortOrder: string;
}

// Persist the market filter conditions (type / component / tags / sort) across
// visits via localStorage.
const MARKET_FILTERS_KEY = 'langbot_market_filters';
const MARKET_TYPE_VALUES = ['plugin', 'mcp', 'skill'];
const MARKET_COMPONENT_VALUES = [
  'Tool',
  'Command',
  'EventListener',
  'KnowledgeEngine',
  'Page',
  'Runner',
];

function getComponentFilterFromQuery(
  searchParams: Pick<URLSearchParams, 'get'>,
): string | null {
  const component = searchParams.get('component');
  return component && MARKET_COMPONENT_VALUES.includes(component)
    ? component
    : null;
}

interface MarketFilters {
  typeFilter?: string;
  componentFilter?: string;
  selectedTags?: string[];
  sortOption?: string;
}
function loadMarketFilters(): MarketFilters {
  try {
    return JSON.parse(localStorage.getItem(MARKET_FILTERS_KEY) || '{}');
  } catch {
    return {};
  }
}

// 内部组件，用于处理搜索参数
function MarketPageContent({
  installPlugin,
  headerActions,
  installDisabled,
  installDisabledTooltip,
}: {
  installPlugin: (plugin: PluginV4) => void;
  headerActions?: React.ReactNode;
  installDisabled?: boolean;
  installDisabledTooltip?: string;
}) {
  const { t } = useTranslation();
  const [searchParams, setSearchParams] = useSearchParams();

  const [searchQuery, setSearchQuery] = useState('');
  const [componentFilter, setComponentFilter] = useState<string>(
    () =>
      getComponentFilterFromQuery(searchParams) ??
      (searchParams.has('type')
        ? 'all'
        : loadMarketFilters().componentFilter) ??
      'all',
  );
  const [runnerUsage, setRunnerUsage] = useState(() => {
    const value = searchParams.get('runner_usage');
    return value === 'agent' || value === 'event' ? value : 'all';
  });
  const activeRunnerUsage =
    componentFilter === 'Runner' && runnerUsage !== 'all'
      ? (runnerUsage as 'agent' | 'event')
      : undefined;
  const [typeFilter, setTypeFilter] = useState<string>(() => {
    if (getComponentFilterFromQuery(searchParams)) {
      return 'plugin';
    }
    const type = searchParams.get('type');
    if (type && MARKET_TYPE_VALUES.includes(type)) {
      return type;
    }
    const saved = loadMarketFilters().typeFilter;
    return saved && MARKET_TYPE_VALUES.includes(saved) ? saved : 'all';
  });
  const [selectedTags, setSelectedTags] = useState<string[]>(() =>
    searchParams.has('type') || searchParams.has('component')
      ? []
      : (loadMarketFilters().selectedTags ?? []),
  );
  const [availableTags, setAvailableTags] = useState<PluginTag[]>([]);
  const [tagNames, setTagNames] = useState<Record<string, string>>({});
  const [recommendationLists, setRecommendationLists] = useState<
    RecommendationList[]
  >([]);
  // Installed extensions from the sidebar; used to mark market cards.
  const installedIndex = useMarketplaceInstalledIndex();
  const [plugins, setPlugins] = useState<PluginMarketCardVO[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [loadFailed, setLoadFailed] = useState(false);
  const [isLoadingMore, setIsLoadingMore] = useState(false);
  const [hasMore, setHasMore] = useState(false);
  const [currentPage, setCurrentPage] = useState(1);
  const [sortOption, setSortOption] = useState<string>(
    () => loadMarketFilters().sortOption ?? 'hot_score_desc',
  );

  // Persist filter conditions so they survive navigation / reload.
  useEffect(() => {
    try {
      localStorage.setItem(
        MARKET_FILTERS_KEY,
        JSON.stringify({
          typeFilter,
          componentFilter,
          selectedTags,
          sortOption,
        }),
      );
    } catch {
      // ignore storage errors
    }
  }, [typeFilter, componentFilter, selectedTags, sortOption]);

  const pageSize = 24; // 每页24个
  const searchInputRef = useRef<HTMLInputElement>(null);
  const searchTimeoutRef = useRef<NodeJS.Timeout | null>(null);
  const scrollContainerRef = useRef<HTMLDivElement | null>(null);
  const isComposingRef = useRef(false);

  // 排序选项
  const sortOptions: SortOption[] = [
    {
      value: 'hot_score_desc',
      label: t('market.sort.hottest'),
      sortBy: 'hot_score',
      sortOrder: 'DESC',
    },
    {
      value: 'created_at_desc',
      label: t('market.sort.recentlyAdded'),
      sortBy: 'created_at',
      sortOrder: 'DESC',
    },
    {
      value: 'updated_at_desc',
      label: t('market.sort.recentlyUpdated'),
      sortBy: 'updated_at',
      sortOrder: 'DESC',
    },
    {
      value: 'install_count_desc',
      label: t('market.sort.mostDownloads'),
      sortBy: 'install_count',
      sortOrder: 'DESC',
    },
    {
      value: 'install_count_asc',
      label: t('market.sort.leastDownloads'),
      sortBy: 'install_count',
      sortOrder: 'ASC',
    },
  ];

  const componentOptions = [
    { value: 'all', label: t('market.allComponents'), icon: null },
    { value: 'Tool', label: t('market.componentName.Tool'), icon: Wrench },
    { value: 'Command', label: t('market.componentName.Command'), icon: Hash },
    {
      value: 'EventListener',
      label: t('market.componentName.EventListener'),
      icon: AudioWaveform,
    },
    {
      value: 'KnowledgeEngine',
      label: t('market.componentName.KnowledgeEngine'),
      icon: Book,
    },
    {
      value: 'Page',
      label: t('market.componentName.Page'),
      icon: AppWindow,
    },
    {
      value: 'Runner',
      label: t('market.componentName.Runner'),
      icon: Bot,
    },
  ];

  const { sortBy, sortOrder } =
    sortOptions.find((option) => option.value === sortOption) ?? sortOptions[0];

  // 将API响应转换为VO对象
  const transformToVO = useCallback(
    (plugin: PluginV4): PluginMarketCardVO => {
      const cloudClient = getCloudServiceClientSync();
      const iconURL = cloudClient.resolveMarketplaceIconURL(
        plugin.type,
        plugin.author,
        plugin.name,
        plugin.icon,
      );

      return new PluginMarketCardVO({
        pluginId: plugin.author + ' / ' + plugin.name,
        author: plugin.author,
        pluginName: plugin.name,
        label: extractI18nObject(plugin.label),
        description:
          extractI18nObject(plugin.description) || t('market.noDescription'),
        installCount: plugin.install_count || 0,
        likeCount: plugin.like_count || 0,
        iconURL,
        githubURL: plugin.repository,
        version: installableVersion(plugin) || plugin.latest_version,
        certificationStatus: plugin.certification_status,
        components: plugin.components || {},
        tags: plugin.tags || [],
        type: plugin.type,
      });
    },
    [t],
  );

  // 获取插件列表
  // Latest page-1 request wins; quick type switches must not let an older
  // response overwrite the list the user switched to.
  const fetchSeq = useRef(0);
  const fetchPlugins = useCallback(
    async (
      page: number,
      isSearch: boolean = false,
      reset: boolean = false,
      queryOverride?: string,
    ) => {
      const seq = page === 1 ? ++fetchSeq.current : fetchSeq.current;
      if (page === 1) {
        setLoadFailed(false);
        setIsLoading(true);
        scrollContainerRef.current?.scrollTo(0, 0);
      } else {
        setIsLoadingMore(true);
      }

      try {
        const query = (queryOverride ?? searchQuery).trim();

        const response =
          await getCloudServiceClientSync().searchMarketplaceExtensions({
            query: isSearch ? query : '',
            page,
            page_size: pageSize,
            sort_by: sortBy,
            sort_order: sortOrder,
            type_filter: typeFilter === 'all' ? undefined : typeFilter,
            component_filter:
              componentFilter === 'all' ? undefined : componentFilter,
            runner_usage: activeRunnerUsage,
            tags_filter: selectedTags.length > 0 ? selectedTags : undefined,
          });

        if (seq !== fetchSeq.current) return;
        const data: ApiRespMarketplacePlugins = response;
        const newPlugins = data.plugins.map(transformToVO);
        const total = data.total;

        if (reset || page === 1) {
          setPlugins(newPlugins);
        } else {
          setPlugins((prev) => [...prev, ...newPlugins]);
        }

        setHasMore(
          newPlugins.length > 0 &&
            (reset || page === 1
              ? newPlugins.length
              : plugins.length + newPlugins.length) < total,
        );
      } catch (error) {
        if (seq !== fetchSeq.current) return;
        console.error('Failed to fetch plugins:', error);
        if (page === 1) {
          setPlugins([]);
          setHasMore(false);
          setLoadFailed(true);
        } else {
          setCurrentPage(page - 1);
          toast.error(t('market.loadFailed'));
        }
      } finally {
        if (seq === fetchSeq.current) {
          setIsLoading(false);
          setIsLoadingMore(false);
        }
      }
    },
    [
      searchQuery,
      componentFilter,
      activeRunnerUsage,
      selectedTags,
      pageSize,
      transformToVO,
      plugins.length,
      sortBy,
      sortOrder,
      t,
      typeFilter,
    ],
  );

  const [catalogReady, setCatalogReady] = useState(false);
  const [connectionAttempt, setConnectionAttempt] = useState(0);
  useEffect(() => {
    let active = true;
    setIsLoading(true);
    // Resolve the configured catalog endpoint before searching or loading metadata.
    void getCloudServiceClient()
      .then(() => {
        if (!active) return;
        setCatalogReady(true);
        void fetchAvailableTags();
        void fetchRecommendationLists();
      })
      .catch(() => {
        if (active) {
          setLoadFailed(true);
          setIsLoading(false);
        }
      });
    return () => {
      active = false;
    };
  }, [connectionAttempt]);

  // 获取推荐列表（精选，混合插件/MCP/Skill）
  const fetchRecommendationLists = async () => {
    try {
      const client = await getCloudServiceClient();
      const { lists } = await client.getRecommendationLists();
      setRecommendationLists(lists || []);
    } catch (error) {
      console.error('Failed to fetch recommendation lists:', error);
    }
  };

  // 获取可用标签
  const fetchAvailableTags = async () => {
    try {
      const response = await getCloudServiceClientSync().getAllTags();
      const tags = response.tags || [];
      setAvailableTags(tags);

      // Build tag names map for all components to use
      const nameMap: Record<string, string> = {};
      tags.forEach((tag: PluginTag) => {
        const displayName = {
          en_US: tag.display_name.en_US || tag.tag,
          zh_Hans: tag.display_name.zh_Hans || tag.tag,
          zh_Hant: tag.display_name.zh_Hant,
          ja_JP: tag.display_name.ja_JP,
        };
        nameMap[tag.tag] = extractI18nObject(displayName);
      });
      setTagNames(nameMap);
    } catch (error) {
      console.error('Failed to fetch tags:', error);
    }
  };

  // 搜索功能
  const handleSearch = useCallback(
    (query: string) => {
      setSearchQuery(query);
      if (!catalogReady) return;
      setCurrentPage(1);
      setPlugins([]);
      fetchPlugins(1, !!query.trim(), true, query);
    },
    [fetchPlugins, catalogReady],
  );

  // 防抖搜索
  const handleSearchInputChange = useCallback(
    (value: string) => {
      setSearchQuery(value);

      // 清除之前的定时器
      if (searchTimeoutRef.current) {
        clearTimeout(searchTimeoutRef.current);
      }

      if (isComposingRef.current) {
        return;
      }

      // 设置新的定时器
      searchTimeoutRef.current = setTimeout(() => {
        handleSearch(value);
      }, 500);
    },
    [handleSearch],
  );

  // 排序选项变化处理
  const handleSortChange = useCallback((value: string) => {
    setSortOption(value);
    setCurrentPage(1);
  }, []);

  // Handle type filter change
  const handleTypeFilterChange = useCallback(
    (value: string) => {
      setTypeFilter(value);
      setComponentFilter('all');
      setRunnerUsage('all');
      setCurrentPage(1);
      setSelectedTags([]);

      // Update URL query param to keep it in sync
      const params = new URLSearchParams(searchParams);
      if (value === 'all') {
        params.delete('type');
      } else {
        params.set('type', value);
      }
      params.delete('component');
      params.delete('runner_usage');
      setSearchParams(params, { replace: true });
    },
    [searchParams, setSearchParams],
  );

  const handleComponentFilterChange = useCallback(
    (value: string) => {
      setComponentFilter(value);
      setCurrentPage(1);

      const params = new URLSearchParams(searchParams);
      if (value !== 'Runner') {
        setRunnerUsage('all');
        params.delete('runner_usage');
      }
      if (value === 'all') {
        params.delete('component');
      } else {
        setTypeFilter('plugin');
        params.set('type', 'plugin');
        params.set('component', value);
      }
      setSearchParams(params, { replace: true });
    },
    [searchParams, setSearchParams],
  );

  // Only filters trigger immediate searches. Typed input is debounced separately.
  const refreshCatalog = useEffectEvent(() => {
    if (searchTimeoutRef.current) clearTimeout(searchTimeoutRef.current);
    setCurrentPage(1);
    void fetchPlugins(1, !!searchQuery.trim(), true);
  });
  useEffect(() => {
    if (catalogReady) refreshCatalog();
    // Effect events read the latest search text without bypassing the debounce.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    catalogReady,
    sortOption,
    componentFilter,
    typeFilter,
    activeRunnerUsage,
    selectedTags,
  ]);

  // 处理 tags 变化
  const handleTagsChange = useCallback((tags: string[]) => {
    setSelectedTags(tags);
  }, []);

  // 处理安装插件
  const handleInstallPlugin = useCallback(
    async (cardVO: PluginMarketCardVO) => {
      try {
        if (cardVO.type === 'mcp' || cardVO.type === 'skill') {
          // For MCP and Skill, directly pass the data - backend will fetch from Space
          const pluginV4: PluginV4 = {
            id: 0,
            plugin_id: `${cardVO.author}/${cardVO.pluginName}`,
            mcp_id:
              cardVO.type === 'mcp'
                ? `${cardVO.author}/${cardVO.pluginName}`
                : undefined,
            skill_id:
              cardVO.type === 'skill'
                ? `${cardVO.author}/${cardVO.pluginName}`
                : undefined,
            author: cardVO.author,
            name: cardVO.pluginName,
            label: { en_US: cardVO.label, zh_Hans: cardVO.label },
            description: {
              en_US: cardVO.description,
              zh_Hans: cardVO.description,
            },
            icon: cardVO.iconURL,
            repository: cardVO.githubURL,
            tags: cardVO.tags || [],
            install_count: cardVO.installCount,
            latest_version: cardVO.version,
            components: cardVO.components || {},
            status: PluginV4Status.Live,
            type: cardVO.type,
            created_at: '',
            updated_at: '',
          };
          installPlugin(pluginV4);
          return;
        }

        // For plugin type, fetch full details via API
        const response = await getCloudServiceClientSync().getPluginDetail(
          cardVO.author,
          cardVO.pluginName,
        );
        if (!response?.plugin) {
          console.error('Failed to install plugin: plugin not found', {
            author: cardVO.author,
            pluginName: cardVO.pluginName,
          });
          toast.error(t('market.installFailed'));
          return;
        }
        const pluginV4: PluginV4 = response.plugin;

        // Call the install function passed from parent
        installPlugin(pluginV4);
      } catch (error) {
        console.error('Failed to install plugin:', error);
        toast.error(t('market.installFailed'));
      }
    },
    [installPlugin, t],
  );

  // 清理定时器
  useEffect(() => {
    return () => {
      if (searchTimeoutRef.current) {
        clearTimeout(searchTimeoutRef.current);
      }
    };
  }, []);

  // Annotate cards with installed state derived from the sidebar index. This is
  // computed (rather than baked into `plugins`) so a finished install updates
  // the badges as soon as the sidebar refreshes.
  const visiblePlugins = useMemo(
    () =>
      plugins.map((plugin) => {
        const state = resolveInstalledState(installedIndex, plugin);
        if (
          state.installed === plugin.installed &&
          state.hasUpdate === plugin.hasUpdate
        ) {
          return plugin;
        }
        return new PluginMarketCardVO({
          ...plugin,
          installed: state.installed,
          hasUpdate: state.hasUpdate,
        });
      }),
    [plugins, installedIndex],
  );

  // 加载更多
  const loadMore = useCallback(() => {
    if (!isLoading && !isLoadingMore && hasMore) {
      const nextPage = currentPage + 1;
      setCurrentPage(nextPage);
      fetchPlugins(nextPage, !!searchQuery.trim());
    }
  }, [
    currentPage,
    isLoading,
    isLoadingMore,
    hasMore,
    fetchPlugins,
    searchQuery,
  ]);

  // Check if content fills the viewport and load more if needed
  const checkAndLoadMore = useCallback(() => {
    const scrollContainer = scrollContainerRef.current;
    if (!scrollContainer || isLoading || isLoadingMore || !hasMore) return;

    const { scrollHeight, clientHeight } = scrollContainer;
    // If content doesn't fill the viewport (no scrollbar), load more
    if (scrollHeight <= clientHeight) {
      loadMore();
    }
  }, [loadMore, isLoading, isLoadingMore, hasMore]);

  // Listen to scroll events on the scroll container
  useEffect(() => {
    const scrollContainer = scrollContainerRef.current;
    if (!scrollContainer) return;

    const handleScroll = () => {
      const { scrollTop, scrollHeight, clientHeight } = scrollContainer;
      // Load more when scrolled to within 100px of the bottom
      if (scrollTop + clientHeight >= scrollHeight - 100) {
        loadMore();
      }
    };

    scrollContainer.addEventListener('scroll', handleScroll);
    return () => scrollContainer.removeEventListener('scroll', handleScroll);
  }, [loadMore]);

  // Check if we need to load more after content changes or initial load
  useEffect(() => {
    // Small delay to ensure DOM has updated
    const timer = setTimeout(() => {
      checkAndLoadMore();
    }, 100);
    return () => clearTimeout(timer);
  }, [plugins, checkAndLoadMore]);

  // Also check on window resize
  useEffect(() => {
    const handleResize = () => {
      checkAndLoadMore();
    };

    window.addEventListener('resize', handleResize);
    return () => window.removeEventListener('resize', handleResize);
  }, [checkAndLoadMore]);

  const handleRunnerUsageChange = (value: string) => {
    setRunnerUsage(value);
    setCurrentPage(1);
    const params = new URLSearchParams(searchParams);
    if (value === 'all') params.delete('runner_usage');
    else params.set('runner_usage', value);
    setSearchParams(params, { replace: true });
  };

  const hasFilters =
    !!searchQuery.trim() ||
    typeFilter !== 'all' ||
    componentFilter !== 'all' ||
    selectedTags.length > 0;

  return (
    <div className="@container/market mx-auto flex h-full w-full min-w-0 max-w-[1104px] flex-col">
      {/* Fixed header section with search, sort, and status */}
      <div className="flex-none space-y-3 px-1 pt-3 pb-4 @lg/market:space-y-4 @lg/market:px-5 @lg/market:pt-6">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h1 className="text-[26px] font-semibold tracking-tight @lg/market:text-[30px]">
            {t('plugins.marketplace')}
          </h1>
          {headerActions}
        </div>
        <div
          className={cn(
            styles.catalogControls,
            'flex w-full flex-col gap-2 @4xl/market:flex-row @4xl/market:items-center @4xl/market:gap-3',
          )}
        >
          <div className="flex min-w-0 flex-1 items-center gap-2 @lg/market:gap-3">
            <div className="relative min-w-0 flex-1">
              <Search className="absolute left-3 top-1/2 transform -translate-y-1/2 text-muted-foreground h-4 w-4" />
              <Input
                ref={searchInputRef}
                aria-label={t('market.searchPlaceholder')}
                placeholder={t('market.searchPlaceholder')}
                value={searchQuery}
                onChange={(e) => handleSearchInputChange(e.target.value)}
                onCompositionStart={() => {
                  isComposingRef.current = true;
                }}
                onCompositionEnd={(e) => {
                  isComposingRef.current = false;
                  handleSearchInputChange((e.target as HTMLInputElement).value);
                }}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                    if (searchTimeoutRef.current) {
                      clearTimeout(searchTimeoutRef.current);
                    }
                    handleSearch(searchQuery);
                  }
                }}
                className="min-w-0 pl-10 pr-9 placeholder:text-ellipsis"
              />
              {searchQuery && (
                <button
                  type="button"
                  aria-label={t('common.clear')}
                  className="absolute right-1 top-1/2 grid size-8 -translate-y-1/2 place-items-center rounded-full text-muted-foreground hover:text-foreground"
                  onClick={() => {
                    if (searchTimeoutRef.current)
                      clearTimeout(searchTimeoutRef.current);
                    handleSearch('');
                    searchInputRef.current?.focus();
                  }}
                >
                  <X className="size-4" />
                </button>
              )}
            </div>

            <div className="flex shrink-0 items-center gap-2">
              <Select value={sortOption} onValueChange={handleSortChange}>
                <SelectTrigger
                  aria-label={t('market.sortBy')}
                  className="w-28 shrink-0 text-xs @lg/market:w-40 @lg/market:text-sm *:data-[slot=select-value]:block *:data-[slot=select-value]:truncate"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {sortOptions.map((option) => (
                    <SelectItem key={option.value} value={option.value}>
                      {option.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          </div>

          {/* Extension types as peer tiles (LANG-439) */}
          <MarketTypeTiles
            options={[
              {
                value: 'all',
                label: t('market.typeTiles.all'),
                description: t('market.typeTiles.allDesc'),
                icon: LayoutGrid,
              },
              {
                value: 'plugin',
                label: t('market.typePlugin'),
                description: t('market.typeTiles.pluginDesc'),
                icon: Puzzle,
              },
              {
                value: 'mcp',
                label: t('market.typeMCP'),
                description: t('market.typeTiles.mcpDesc'),
                icon: Server,
              },
              {
                value: 'skill',
                label: t('market.typeSkill'),
                description: t('market.typeTiles.skillDesc'),
                icon: Sparkles,
              },
            ]}
            value={componentFilter !== 'all' ? 'plugin' : typeFilter}
            onChange={handleTypeFilterChange}
            className="w-full @4xl/market:w-auto"
          />
        </div>
        <div
          className={cn(
            styles.catalogChoices,
            'flex min-w-0 items-center gap-4 overflow-x-auto empty:hidden',
          )}
        >
          {typeFilter === 'plugin' && (
            <div className="flex shrink-0 items-center gap-4">
              <MarketChipRow
                options={componentOptions}
                value={componentFilter}
                onChange={handleComponentFilterChange}
              />
              {componentFilter === 'Runner' && (
                <MarketChipRow
                  size="sm"
                  options={[
                    { value: 'all', label: t('market.runnerUsageAll') },
                    { value: 'agent', label: t('market.runnerUsageAgent') },
                    { value: 'event', label: t('market.runnerUsageEvent') },
                  ]}
                  value={runnerUsage}
                  onChange={handleRunnerUsageChange}
                />
              )}
            </div>
          )}

          {(availableTags.length > 0 || selectedTags.length > 0) && (
            <div className="flex shrink-0 items-center gap-1.5">
              <span className="inline-flex items-center gap-1.5 pl-1 pr-2 text-sm text-muted-foreground">
                <Tag className="size-3.5" />
                {t('market.tagLabel')}
              </span>
              {selectedTags.length > 0 && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="shrink-0 px-2.5 text-sm text-primary"
                  onClick={() => handleTagsChange([])}
                >
                  {t('market.tags.clearAll')}
                </Button>
              )}
              {availableTags.map((tag) => {
                const selected = selectedTags.includes(tag.tag);
                return (
                  <Button
                    key={tag.tag}
                    type="button"
                    variant="ghost"
                    aria-pressed={selected}
                    size="sm"
                    className="shrink-0 px-2.5 text-sm"
                    onClick={() => {
                      const newTags = selected
                        ? selectedTags.filter((t) => t !== tag.tag)
                        : [...selectedTags, tag.tag];
                      handleTagsChange(newTags);
                    }}
                  >
                    {tagNames[tag.tag] || tag.tag}
                    {selected && <X className="h-3 w-3" />}
                  </Button>
                );
              })}
            </div>
          )}
        </div>
      </div>

      {/* Scrollable extension list section */}
      <div
        ref={scrollContainerRef}
        className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-1 pb-6 @lg/market:px-5"
      >
        {/* 推荐列表（仅在无搜索/筛选时展示，混合插件/MCP/Skill） */}
        {!searchQuery &&
          typeFilter === 'all' &&
          componentFilter === 'all' &&
          selectedTags.length === 0 && (
            <RecommendationLists
              lists={recommendationLists}
              tagNames={tagNames}
              onInstall={handleInstallPlugin}
              installDisabled={installDisabled}
              installDisabledTooltip={installDisabledTooltip}
              installedIndex={installedIndex}
            />
          )}

        {isLoading && plugins.length === 0 ? (
          <div className="flex items-center justify-center py-12">
            <LoadingSpinner text={t('market.loading')} />
          </div>
        ) : loadFailed ? (
          <div
            role="alert"
            className="space-y-3 py-12 text-center text-sm text-muted-foreground"
          >
            <p>{t('market.loadFailed')}</p>
            <Button
              variant="outline"
              onClick={() =>
                catalogReady
                  ? handleSearch(searchQuery)
                  : setConnectionAttempt((n) => n + 1)
              }
            >
              {t('common.retry')}
            </Button>
          </div>
        ) : plugins.length === 0 ? (
          <div className="flex min-h-[48dvh] flex-col items-center justify-center gap-3 py-6 text-center">
            <div
              className="rounded-xl bg-muted p-3 text-muted-foreground"
              aria-hidden
            >
              {hasFilters ? (
                <Search className="size-6" />
              ) : (
                <Puzzle className="size-6" />
              )}
            </div>
            <p role="status" className="text-sm font-medium">
              {hasFilters ? t('market.noResults') : t('market.noPlugins')}
            </p>
            <div className="flex flex-wrap items-center justify-center gap-2">
              {hasFilters && (
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => {
                    setSearchQuery('');
                    handleTypeFilterChange('all');
                    searchInputRef.current?.focus();
                  }}
                >
                  {t('market.typeTiles.all')}
                </Button>
              )}
              <Button
                asChild
                variant={hasFilters ? 'ghost' : 'outline'}
                size="sm"
              >
                <a
                  href="https://github.com/langbot-app/LangBot/issues/new?template=plugin-request.yml"
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  {t('market.requestPlugin')}
                  <ArrowUpRight aria-hidden />
                </a>
              </Button>
            </div>
          </div>
        ) : (
          <>
            <div
              inert={isLoading}
              aria-busy={isLoading}
              className={cn(
                styles.pluginListContainer,
                'transition-opacity duration-150',
                isLoading && 'pointer-events-none opacity-50',
              )}
            >
              {visiblePlugins.map((plugin) => (
                <PluginMarketCardComponent
                  key={plugin.type + ':' + plugin.pluginId}
                  cardVO={plugin}
                  onInstall={handleInstallPlugin}
                  tagNames={tagNames}
                  showTypeBadge={typeFilter === 'all'}
                  installDisabled={installDisabled}
                  installDisabledTooltip={installDisabledTooltip}
                />
              ))}
            </div>

            {/* Loading more indicator */}
            {isLoadingMore && (
              <div className="flex items-center justify-center py-6">
                <LoadingSpinner size="sm" text={t('market.loadingMore')} />
              </div>
            )}

            {/* No more data hint */}
            {!hasMore && plugins.length > 0 && (
              <div className="text-center text-muted-foreground py-6">
                {t('market.allLoaded')}
                {' · '}
                <a
                  href="https://github.com/langbot-app/LangBot/issues/new?template=plugin-request.yml"
                  target="_blank"
                  rel="noopener noreferrer"
                  className="text-(--lb-link) hover:underline"
                >
                  {t('market.requestPlugin')}
                </a>
              </div>
            )}
          </>
        )}
      </div>
    </div>
  );
}

// 主组件，包装在 Suspense 中
export default function MarketPage({
  installPlugin,
  headerActions,
  installDisabled,
  installDisabledTooltip,
}: {
  installPlugin: (plugin: PluginV4) => void;
  headerActions?: React.ReactNode;
  installDisabled?: boolean;
  installDisabledTooltip?: string;
}) {
  const { t } = useTranslation();
  return (
    <Suspense
      fallback={
        <div className="container mx-auto px-4 py-6">
          <div className="flex items-center justify-center py-12">
            <LoadingSpinner text={t('market.loading')} />
          </div>
        </div>
      }
    >
      <MarketPageContent
        installPlugin={installPlugin}
        headerActions={headerActions}
        installDisabled={installDisabled}
        installDisabledTooltip={installDisabledTooltip}
      />
    </Suspense>
  );
}
