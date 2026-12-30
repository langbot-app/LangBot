import { spaceLink } from '@/lib/space-link';
import { BaseHttpClient } from './BaseHttpClient';
import {
  ApiRespMarketplacePluginDetail,
  ApiRespMarketplacePlugins,
} from '@/app/infra/entities/api';
import {
  MarketplacePluginVersion,
  PluginV4,
  RunnerUsage,
  supportsRunnerUsage,
} from '@/app/infra/entities/plugin';
import { I18nObject } from '@/app/infra/entities/common';

/**
 * 云服务客户端
 * 负责与 cloud service 的所有交互
 */
export class CloudServiceClient extends BaseHttpClient {
  private readonly getLangBotVersion: () => string;

  constructor(
    baseURL: string = '',
    getLangBotVersion: () => string = () => '',
  ) {
    // cloud service 不需要 token 认证
    super(baseURL, true);
    this.getLangBotVersion = getLangBotVersion;
  }

  /**
   * The running Core version for Space's compatibility filter. Space hides
   * plugins without a compatible release and returns `compatible_version`.
   * An empty value (system info not loaded yet) keeps the unfiltered list.
   */
  private langbotVersionParam(): { langbot_version?: string } {
    const version = (this.getLangBotVersion() || '').trim().replace(/^v/i, '');
    return version ? { langbot_version: version } : {};
  }

  public getMarketplacePlugins(
    page: number,
    page_size: number,
    sort_by?: string,
    sort_order?: string,
  ): Promise<ApiRespMarketplacePlugins> {
    return this.get<ApiRespMarketplacePlugins>('/api/v1/marketplace/plugins', {
      page,
      page_size,
      sort_by,
      sort_order,
      ...this.langbotVersionParam(),
    });
  }

  /**
   * Fetch every listed marketplace plugin by walking the paged list.
   * Update detection must see the whole catalog: a single 100-item page
   * silently missed plugins once the marketplace grew past it.
   */
  public async getAllMarketplacePlugins(
    pageSize = 100,
    maxPages = 20,
  ): Promise<PluginV4[]> {
    const plugins: PluginV4[] = [];
    for (let page = 1; page <= maxPages; page++) {
      const resp = await this.getMarketplacePlugins(page, pageSize);
      const batch = resp.plugins ?? [];
      plugins.push(...batch);
      if (batch.length < pageSize || plugins.length >= (resp.total ?? 0)) {
        break;
      }
    }
    return plugins;
  }

  public searchMarketplacePlugins(
    query: string,
    page: number,
    page_size: number,
    sort_by?: string,
    sort_order?: string,
    component_filter?: string,
    tags_filter?: string[],
    type_filter?: string,
    runner_usage?: RunnerUsage,
  ): Promise<ApiRespMarketplacePlugins> {
    // Use different endpoints based on type_filter
    if (type_filter === 'mcp') {
      return this.post<{ mcps: PluginV4[]; total: number }>(
        '/api/v1/marketplace/mcps/search',
        {
          query,
          page,
          page_size,
          sort_by,
          sort_order,
          tags_filter,
        },
      ).then((resp) => ({
        plugins: (resp?.mcps || []).map((mcp) => ({
          ...mcp,
          plugin_id: mcp.mcp_id || mcp.plugin_id,
          type: 'mcp' as const,
        })),
        total: resp?.total || 0,
      }));
    } else if (type_filter === 'skill') {
      return this.post<{ skills: PluginV4[]; total: number }>(
        '/api/v1/marketplace/skills/search',
        {
          query,
          page,
          page_size,
          sort_by,
          sort_order,
          tags_filter,
        },
      ).then((resp) => ({
        plugins: (resp?.skills || []).map((skill) => ({
          ...skill,
          plugin_id: skill.skill_id || skill.plugin_id,
          type: 'skill' as const,
        })),
        total: resp?.total || 0,
      }));
    }

    return this.post<ApiRespMarketplacePlugins>(
      '/api/v1/marketplace/plugins/search',
      {
        query,
        page,
        page_size,
        sort_by,
        sort_order,
        component_filter,
        runner_usage,
        tags_filter,
        type_filter,
        ...this.langbotVersionParam(),
      },
    );
  }

  public searchMarketplaceExtensions(data: {
    query?: string;
    page: number;
    page_size: number;
    sort_by?: string;
    sort_order?: string;
    type_filter?: string;
    component_filter?: string;
    runner_usage?: RunnerUsage;
    tags_filter?: string[];
  }): Promise<ApiRespMarketplacePlugins> {
    return this.post<{ extensions: PluginV4[]; total: number }>(
      '/api/v1/marketplace/extensions/search',
      { ...data, ...this.langbotVersionParam() },
    )
      .then((resp) => {
        const extensions = resp?.extensions || [];
        // Runner installation needs a concrete version. Older Space
        // deployments omit it from the unified extension response.
        if (
          data.component_filter &&
          extensions.some((extension) => !extension.latest_version)
        ) {
          return this.searchMarketplaceExtensionsLegacy(data);
        }
        return {
          plugins: extensions,
          total: resp?.total || 0,
        };
      })
      .catch(() => this.searchMarketplaceExtensionsLegacy(data))
      .then((result) => ({
        ...result,
        plugins: data.runner_usage
          ? result.plugins.filter((plugin) =>
              supportsRunnerUsage(plugin, data.runner_usage!),
            )
          : result.plugins,
      }));
  }

  public getMarketplaceLikedExtensions(
    fingerprint: string,
  ): Promise<{ extensions: Array<{ type: string; extension_id: string }> }> {
    return this.post('/api/v1/marketplace/extensions/likes/status', {
      fingerprint,
    });
  }

  public setMarketplaceExtensionLike(
    type: string,
    author: string,
    name: string,
    fingerprint: string,
    liked: boolean,
  ): Promise<{
    type: string;
    extension_id: string;
    liked: boolean;
    like_count: number;
  }> {
    return this.put(
      `/api/v1/marketplace/extensions/${encodeURIComponent(type)}/${encodeURIComponent(author)}/${encodeURIComponent(name)}/like`,
      { fingerprint, liked },
    );
  }

  private async searchMarketplaceExtensionsLegacy(data: {
    query?: string;
    page: number;
    page_size: number;
    sort_by?: string;
    sort_order?: string;
    type_filter?: string;
    component_filter?: string;
    runner_usage?: RunnerUsage;
    tags_filter?: string[];
  }): Promise<ApiRespMarketplacePlugins> {
    const query = data.query || '';
    const legacySortBy =
      data.sort_by === 'hot_score' ? 'install_count' : data.sort_by;

    if (
      data.type_filter === 'plugin' ||
      data.type_filter === 'mcp' ||
      data.type_filter === 'skill' ||
      data.component_filter
    ) {
      return this.searchMarketplacePlugins(
        query,
        data.page,
        data.page_size,
        legacySortBy,
        data.sort_order,
        data.component_filter,
        data.tags_filter,
        data.component_filter ? 'plugin' : data.type_filter,
        data.runner_usage,
      ).catch((error) => {
        if (data.type_filter === 'mcp' || data.type_filter === 'skill') {
          return { plugins: [], total: 0 };
        }
        throw error;
      });
    }

    const [pluginsResp, mcpsResp, skillsResp] = await Promise.all([
      this.searchMarketplacePlugins(
        query,
        data.page,
        data.page_size,
        legacySortBy,
        data.sort_order,
        undefined,
        data.tags_filter,
        'plugin',
      ).catch(() => ({ plugins: [], total: 0 })),
      this.searchMarketplacePlugins(
        query,
        data.page,
        data.page_size,
        legacySortBy,
        data.sort_order,
        undefined,
        data.tags_filter,
        'mcp',
      ).catch(() => ({ plugins: [], total: 0 })),
      this.searchMarketplacePlugins(
        query,
        data.page,
        data.page_size,
        legacySortBy,
        data.sort_order,
        undefined,
        data.tags_filter,
        'skill',
      ).catch(() => ({ plugins: [], total: 0 })),
    ]);

    return {
      plugins: [
        ...(pluginsResp.plugins || []),
        ...(mcpsResp.plugins || []),
        ...(skillsResp.plugins || []),
      ],
      total:
        (pluginsResp.total || 0) +
        (mcpsResp.total || 0) +
        (skillsResp.total || 0),
    };
  }

  public getPluginDetail(
    author: string,
    pluginName: string,
  ): Promise<ApiRespMarketplacePluginDetail> {
    return this.get<ApiRespMarketplacePluginDetail>(
      `/api/v1/marketplace/plugins/${author}/${pluginName}`,
      this.langbotVersionParam(),
    );
  }

  /**
   * Version history of a marketplace plugin. With a Core version, each entry
   * carries `compatible`; older Space deployments omit it.
   */
  public getPluginVersions(
    author: string,
    pluginName: string,
  ): Promise<{ versions: MarketplacePluginVersion[] }> {
    return this.get<{ versions: MarketplacePluginVersion[] }>(
      `/api/v1/marketplace/plugins/${author}/${pluginName}/versions`,
      this.langbotVersionParam(),
    );
  }

  public getMCPDetail(
    author: string,
    name: string,
  ): Promise<{ mcp: PluginV4 }> {
    return this.get<{ mcp: PluginV4 }>(
      `/api/v1/marketplace/mcps/${author}/${name}`,
    );
  }

  public getSkillDetail(
    author: string,
    name: string,
  ): Promise<{ skill: PluginV4 }> {
    return this.get<{ skill: PluginV4 }>(
      `/api/v1/marketplace/skills/${author}/${name}`,
    );
  }

  /**
   * Resolve the marketplace ``icon`` field for an extension by author/name/type.
   * Used when the icon is not already known locally (e.g. an install confirm
   * dialog opened from a URL query param carries no icon). Returns the raw
   * ``icon`` value from the marketplace record (often an absolute external URL),
   * or an empty string if it cannot be fetched.
   */
  public async fetchMarketplaceIcon(
    type: 'plugin' | 'mcp' | 'skill' | undefined,
    author: string,
    name: string,
  ): Promise<string> {
    try {
      if (type === 'mcp') {
        const resp = await this.getMCPDetail(author, name);
        return resp?.mcp?.icon || '';
      }
      if (type === 'skill') {
        const resp = await this.getSkillDetail(author, name);
        return resp?.skill?.icon || '';
      }
      const resp = await this.getPluginDetail(author, name);
      return resp?.plugin?.icon || '';
    } catch {
      return '';
    }
  }

  public getPluginREADME(
    author: string,
    pluginName: string,
    language?: string,
  ): Promise<{ readme: string }> {
    return this.get<{ readme: string }>(
      `/api/v1/marketplace/plugins/${author}/${pluginName}/resources/README`,
      language ? { language } : undefined,
    );
  }

  public getPluginIconURL(author: string, name: string): string {
    return `${this.baseURL}/api/v1/marketplace/plugins/${author}/${name}/resources/icon`;
  }

  public getMCPMarketplaceIconURL(author: string, name: string): string {
    return `${this.baseURL}/api/v1/marketplace/mcps/${author}/${name}/resources/icon`;
  }

  public getSkillMarketplaceIconURL(author: string, name: string): string {
    return `${this.baseURL}/api/v1/marketplace/skills/${author}/${name}/resources/icon`;
  }

  /**
   * Resolve the best icon URL for a marketplace extension.
   *
   * Many MCP / skill records store their ``icon`` as an absolute external URL
   * (e.g. simpleicons.org / iconify.design logos) rather than a file uploaded
   * to Space storage. For those, the ``/resources/icon`` endpoint 404s, so we
   * must use the external URL directly. Records whose ``icon`` is empty or a
   * relative path fall back to the ``/resources/icon`` endpoint (real uploads).
   */
  public resolveMarketplaceIconURL(
    type: 'plugin' | 'mcp' | 'skill' | undefined,
    author: string,
    name: string,
    icon?: string,
  ): string {
    if (icon && /^https?:\/\//i.test(icon)) {
      return icon;
    }
    if (type === 'mcp') return this.getMCPMarketplaceIconURL(author, name);
    if (type === 'skill') return this.getSkillMarketplaceIconURL(author, name);
    return this.getPluginIconURL(author, name);
  }

  public getPluginAssetURL(
    author: string,
    pluginName: string,
    filepath: string,
  ): string {
    return `${this.baseURL}/api/v1/marketplace/plugins/${author}/${pluginName}/resources/assets/${filepath}`;
  }

  public getPluginMarketplaceURL(
    cloud_service_url: string,
    author: string,
    name: string,
  ): string {
    return spaceLink(
      `${cloud_service_url}/market/${author}/${name}`,
      'installed_plugin',
    );
  }

  public getLangBotReleases(): Promise<GitHubRelease[]> {
    return this.get<GitHubRelease[]>('/api/v1/dist/info/releases');
  }

  public getGitHubRepoInfo(): Promise<GitHubRepoInfo> {
    return this.get<GitHubRepoInfo>('/api/v1/dist/info/repo');
  }

  public getAllTags(): Promise<{ tags: PluginTag[] }> {
    return this.get<{ tags: PluginTag[] }>('/api/v1/marketplace/tags');
  }

  public getRecommendationLists(): Promise<{ lists: RecommendationList[] }> {
    return this.get<{ lists: RecommendationList[] }>(
      '/api/v1/marketplace/recommendation-lists',
    );
  }
}

export interface RecommendationList {
  uuid: string;
  label: I18nObject;
  sort_order: number;
  plugins: PluginV4[];
}

export interface PluginTag {
  tag: string;
  display_name: {
    zh_Hans?: string;
    en_US?: string;
    zh_Hant?: string;
    ja_JP?: string;
  };
}

export interface GitHubRelease {
  tag_name: string;
  name: string;
  body: string;
  html_url: string;
  published_at: string;
  prerelease: boolean;
  draft: boolean;
}

export interface GitHubRepoInfo {
  repo: {
    stargazers_count: number;
    forks_count: number;
    open_issues_count: number;
    [key: string]: unknown;
  };
  contributors: unknown[];
}
