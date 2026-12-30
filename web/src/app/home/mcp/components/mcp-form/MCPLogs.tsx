import { useCallback } from 'react';
import { httpClient } from '@/app/infra/http/HttpClient';
import ExtensionLogs from '@/app/home/plugins/components/extension-logs';

export default function MCPLogs({ serverName }: { serverName: string }) {
  const load = useCallback(
    (level?: string) => httpClient.getMcpServerLogs(serverName, 500, level),
    [serverName],
  );
  return <ExtensionLogs source="mcp" load={load} />;
}
