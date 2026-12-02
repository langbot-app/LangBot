import { useState } from 'react';
import { Download, LoaderCircle } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { backendClient } from '@/app/infra/http';
import { Button } from '@/components/ui/button';
import type { Message } from './types';

interface ExportedFile {
  path: string;
  artifact_id: string;
  size: number;
}

/** Files handed over in a turn; the last export of a path counts. */
export function exportedFiles(messages: Message[]): ExportedFile[] {
  const files = new Map<string, ExportedFile>();
  for (const { tool } of messages) {
    if (tool?.name !== 'export_files') continue;
    const listed = (tool.result as { files?: unknown } | null)?.files;
    if (!Array.isArray(listed)) continue;
    for (const file of listed as ExportedFile[])
      if (
        typeof file?.path === 'string' &&
        /^art_[\w-]+$/.test(file.artifact_id ?? '')
      )
        files.set(file.path, file);
  }
  return [...files.values()];
}

export default function AssistantFiles({ files }: { files: ExportedFile[] }) {
  const { t } = useTranslation();
  const [loading, setLoading] = useState<string | null>(null);
  const download = async (file: ExportedFile) => {
    setLoading(file.path);
    try {
      const response = await backendClient.downloadFile(
        `/api/v1/artifacts/${encodeURIComponent(file.artifact_id)}/content`,
      );
      const url = URL.createObjectURL(response.data);
      const link = document.createElement('a');
      link.href = url;
      link.download = file.path.split('/').at(-1)!;
      link.click();
      URL.revokeObjectURL(url);
    } catch {
      // Files are only kept for a while.
      toast.error(t('assistant.sandbox.fileGone'));
    } finally {
      setLoading(null);
    }
  };
  return (
    <div className="flex flex-wrap gap-1.5">
      {files.map((file) => (
        <Button
          key={file.path}
          variant="outline"
          size="sm"
          className="h-8 max-w-full gap-1.5 text-xs font-normal"
          disabled={loading !== null}
          title={file.path}
          onClick={() => void download(file)}
        >
          {loading === file.path ? (
            <LoaderCircle className="size-3.5 animate-spin" />
          ) : (
            <Download className="size-3.5" />
          )}
          <span className="truncate">{file.path.split('/').at(-1)}</span>
        </Button>
      ))}
    </div>
  );
}
