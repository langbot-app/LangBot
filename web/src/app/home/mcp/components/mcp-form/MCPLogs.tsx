import { useCallback } from 'react';
import { backendClient } from '@/app/infra/http';
import ExtensionLogs from '@/app/home/plugins/components/extension-logs';

export default function MCPLogs({ serverName }: { serverName: string }) {
  const load = useCallback(
    (level?: string) => backendClient.getMcpServerLogs(serverName, 500, level),
    [serverName],
  );
  return <ExtensionLogs source="mcp" load={load} />;
}
