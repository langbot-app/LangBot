import { useCallback } from 'react';
import { httpClient } from '@/app/infra/http/HttpClient';
import ExtensionLogs from '@/app/home/plugins/components/extension-logs';

export default function PluginLogs({
  pluginAuthor,
  pluginName,
}: {
  pluginAuthor: string;
  pluginName: string;
}) {
  const load = useCallback(
    (level?: string) =>
      httpClient.getPluginLogs(pluginAuthor, pluginName, 500, level),
    [pluginAuthor, pluginName],
  );
  return <ExtensionLogs source="plugins" load={load} />;
}
