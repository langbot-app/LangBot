import EntityLoadState from '@/components/EntityLoadState';
import { useState, useEffect, useRef } from 'react';
import { ApiRespPluginConfig } from '@/app/infra/entities/api';
import { Plugin } from '@/app/infra/entities/plugin';
import { backendClient } from '@/app/infra/http';
import DynamicFormComponent from '@/app/home/components/dynamic-form/DynamicFormComponent';
import { Button } from '@/components/ui/button';
import {
  Card,
  CardContent,
  CardDescription,
  CardFooter,
  CardHeader,
  CardTitle,
} from '@/components/ui/card';
import { toast } from 'sonner';
import { useTranslation } from 'react-i18next';

// 服务端会把敏感字段（含其中的 file_key）脱敏为该占位符，它不是真实文件
const REDACTED_FILE_KEY = '***';

const extractFileKeys = (obj: any): string[] => {
  const keys: string[] = [];
  if (obj && typeof obj === 'object') {
    if (
      'file_key' in obj &&
      typeof obj.file_key === 'string' &&
      obj.file_key !== REDACTED_FILE_KEY
    ) {
      keys.push(obj.file_key);
    }
    for (const value of Object.values(obj)) {
      if (Array.isArray(value)) {
        value.forEach((item) => keys.push(...extractFileKeys(item)));
      } else if (typeof value === 'object' && value !== null) {
        keys.push(...extractFileKeys(value));
      }
    }
  }
  return keys;
};

export default function PluginForm({
  pluginAuthor,
  pluginName,
  onFormSubmit,
}: {
  pluginAuthor: string;
  pluginName: string;
  onFormSubmit: (timeout?: number) => void;
}) {
  const { t } = useTranslation();
  const [loadFailed, setLoadFailed] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [pluginInfo, setPluginInfo] = useState<Plugin>();
  const [pluginConfig, setPluginConfig] = useState<ApiRespPluginConfig>();
  const [isSaving, setIsLoading] = useState(false);
  const [conflict, setConflict] = useState(false);
  const revision = useRef<string | undefined>(undefined);
  const currentFormValues = useRef<object>({});
  const uploadedFileKeys = useRef<Set<string>>(new Set());
  const initialFileKeys = useRef<Set<string>>(new Set());

  useEffect(() => {
    let cancelled = false;
    setLoadFailed(false);
    setConflict(false);
    revision.current = undefined;
    setPluginInfo(undefined);
    setPluginConfig(undefined);
    // 获取插件信息
    backendClient
      .getPlugin(pluginAuthor, pluginName)
      .then((res) => {
        if (cancelled) return;
        setPluginInfo(res.plugin);
      })
      .catch(() => {
        if (!cancelled) setLoadFailed(true);
      });
    // 获取插件配置
    backendClient
      .getPluginConfig(pluginAuthor, pluginName)
      .then((res) => {
        if (cancelled) return;
        setPluginConfig(res);
        revision.current = res.revision;

        // 提取初始配置中的所有文件 key
        const fileKeys = extractFileKeys(res.config);
        initialFileKeys.current = new Set(fileKeys);
      })
      .catch(() => {
        if (!cancelled) setLoadFailed(true);
      });
    return () => {
      cancelled = true;
    };
  }, [pluginAuthor, pluginName, loadAttempt]);

  const handleSubmit = async () => {
    setIsLoading(true);

    try {
      // 保存配置
      const result = await backendClient.updatePluginConfig(
        pluginAuthor,
        pluginName,
        currentFormValues.current,
        revision.current,
      );
      revision.current = result?.revision ?? revision.current;

      // 提取最终保存的配置中的所有文件 key
      const finalFileKeys = new Set(extractFileKeys(currentFormValues.current));

      // 计算需要删除的文件：
      // 1. 在编辑期间上传的，但最终未保存的文件
      // 2. 初始配置中有的，但最终配置中没有的文件（被删除的文件）
      const filesToDelete: string[] = [];

      // 上传了但未使用的文件
      uploadedFileKeys.current.forEach((key) => {
        if (!finalFileKeys.has(key)) {
          filesToDelete.push(key);
        }
      });

      // 初始有但最终没有的文件（被删除的）
      initialFileKeys.current.forEach((key) => {
        if (!finalFileKeys.has(key)) {
          filesToDelete.push(key);
        }
      });

      // 删除不需要的文件
      const deletePromises = filesToDelete.map((fileKey) =>
        backendClient.deletePluginConfigFile(fileKey).catch((err) => {
          console.warn(`Failed to delete file ${fileKey}:`, err);
        }),
      );

      await Promise.all(deletePromises);

      toast.success(t('plugins.saveConfigSuccessNormal'));
      onFormSubmit(1000);
    } catch (error) {
      if ((error as { code?: string })?.code === 'plugin_config_conflict') {
        setConflict(true);
        return;
      }
      toast.error(t('plugins.saveConfigError') + (error as Error).message);
    } finally {
      setIsLoading(false);
    }
  };

  if (loadFailed)
    return (
      <EntityLoadState error onRetry={() => setLoadAttempt((n) => n + 1)} />
    );
  if (!pluginInfo || !pluginConfig) return <EntityLoadState />;

  return (
    <div className="min-w-0 max-w-full space-y-4">
      <Card className="min-w-0 overflow-x-hidden">
        <CardHeader>
          <CardTitle>{t('plugins.pluginConfig')}</CardTitle>
          <CardDescription>{t('plugins.saveConfig')}</CardDescription>
        </CardHeader>
        <CardContent className="min-w-0 overflow-x-hidden">
          {pluginInfo.manifest.manifest.spec.config.length > 0 ? (
            <DynamicFormComponent
              itemConfigList={pluginInfo.manifest.manifest.spec.config}
              initialValues={pluginConfig.config as Record<string, object>}
              onSubmit={(values) => {
                // 只保存表单值的引用,不触发状态更新
                currentFormValues.current = values;
              }}
              onFileUploaded={(fileKey) => {
                // 追踪上传的文件
                uploadedFileKeys.current.add(fileKey);
              }}
            />
          ) : (
            <div className="text-sm text-muted-foreground">
              {t('plugins.pluginNoConfig')}
            </div>
          )}
        </CardContent>
        {pluginInfo.manifest.manifest.spec.config.length > 0 && (
          <CardFooter className="flex-wrap justify-end gap-2">
            {conflict && (
              <>
                <p role="alert" className="w-full text-sm text-destructive">
                  {t('plugins.configConflict')}
                </p>
                <Button
                  type="button"
                  variant="outline"
                  onClick={() => setLoadAttempt((n) => n + 1)}
                >
                  {t('plugins.reloadConfig')}
                </Button>
              </>
            )}
            <Button
              type="submit"
              onClick={() => handleSubmit()}
              disabled={isSaving || conflict}
            >
              {isSaving ? t('plugins.saving') : t('plugins.saveConfig')}
            </Button>
          </CardFooter>
        )}
      </Card>
    </div>
  );
}
