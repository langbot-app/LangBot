import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type {
  KnowledgeDocument,
  KnowledgeDocumentVersion,
} from '@/app/infra/entities/api';
import type { CustomApiError } from '@/app/infra/entities/common';
import { parseUTCTimestamp } from '@/app/home/monitoring/utils/dateUtils';
import { httpClient } from '@/app/infra/http/HttpClient';
import EntityLoadState from '@/components/EntityLoadState';
import { Button } from '@/components/ui/button';
import { DocumentMarkdown } from './DocumentReader';

export default function DocumentHistory({
  kbId,
  fileId,
  workspaceUuid,
  canManage,
  onRestore,
  onUnavailable,
}: {
  kbId: string;
  fileId: string;
  workspaceUuid: string;
  canManage: boolean;
  onUnavailable: () => void;
  onRestore: (document: KnowledgeDocument) => void;
}) {
  const { t, i18n } = useTranslation();
  const [versions, setVersions] = useState<KnowledgeDocumentVersion[] | null>(
    null,
  );
  const [selected, setSelected] = useState<number | null>(null);
  const [markdown, setMarkdown] = useState<string | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const [versionFailed, setVersionFailed] = useState(false);
  const [error, setError] = useState('');
  const [refresh, setRefresh] = useState(0);
  const [restoring, setRestoring] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    setLoadFailed(false);
    setVersions(null);
    setSelected(null);
    setMarkdown(null);
    httpClient
      .listKnowledgeDocumentVersions(kbId, fileId, {
        workspaceUuid,
        signal: controller.signal,
      })
      .then(({ versions }) => {
        if (!controller.signal.aborted) {
          setVersions(versions);
          setSelected(versions[0]?.version ?? null);
        }
      })
      .catch((error: CustomApiError) => {
        if (controller.signal.aborted) return;
        if (
          error.code === 'knowledge_document_unavailable' ||
          error.code === 422
        )
          onUnavailable();
        else setLoadFailed(true);
      });
    return () => controller.abort();
  }, [kbId, fileId, workspaceUuid, refresh, onUnavailable]);

  useEffect(() => {
    if (selected === null) return;
    const controller = new AbortController();
    setVersionFailed(false);
    setMarkdown(null);
    httpClient
      .getKnowledgeDocumentVersion(kbId, fileId, selected, {
        workspaceUuid,
        signal: controller.signal,
      })
      .then((row) => {
        if (!controller.signal.aborted) setMarkdown(row.markdown);
      })
      .catch(() => {
        if (!controller.signal.aborted) setVersionFailed(true);
      });
    return () => controller.abort();
  }, [kbId, fileId, workspaceUuid, selected, refresh]);

  async function restore() {
    if (restoring || !canManage || !versions?.length || selected === null)
      return;
    setRestoring(true);
    setError('');
    try {
      onRestore(
        await httpClient.restoreKnowledgeDocument(
          kbId,
          fileId,
          selected,
          versions[0].version,
          { workspaceUuid },
        ),
      );
    } catch (err) {
      const apiError = err as CustomApiError;
      if (
        apiError.code === 'knowledge_document_conflict' ||
        apiError.code === 409
      ) {
        setError(t('knowledge.editor.historyChanged'));
        setRefresh((n) => n + 1);
      } else setError(apiError.msg || t('common.error'));
    } finally {
      setRestoring(false);
    }
  }

  if (loadFailed)
    return <EntityLoadState error onRetry={() => setRefresh((n) => n + 1)} />;
  if (!versions) return <EntityLoadState />;
  return (
    <div className="mx-auto w-full max-w-4xl space-y-4 overflow-y-auto px-5 py-4 md:px-10">
      {error && (
        <p role="alert" className="text-destructive">
          {error}
        </p>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <select
          aria-label={t('knowledge.editor.history')}
          className="rounded-md border bg-background px-2 py-1 text-sm"
          value={selected ?? ''}
          disabled={restoring}
          onChange={(event) => {
            setMarkdown(null);
            setSelected(Number(event.target.value));
          }}
        >
          {versions.map((v) => (
            <option key={v.version} value={v.version}>
              {t('knowledge.editor.version', { version: v.version })} ·{' '}
              {parseUTCTimestamp(v.created_at).toLocaleString(i18n.language)}
            </option>
          ))}
        </select>
        {canManage && selected !== versions[0]?.version && (
          <Button
            size="sm"
            variant="outline"
            disabled={restoring || markdown === null}
            onClick={restore}
          >
            {t('knowledge.editor.restore')}
          </Button>
        )}
      </div>
      {versionFailed ? (
        <EntityLoadState error onRetry={() => setRefresh((n) => n + 1)} />
      ) : markdown === null ? (
        <EntityLoadState />
      ) : (
        <DocumentMarkdown text={markdown} />
      )}
    </div>
  );
}
