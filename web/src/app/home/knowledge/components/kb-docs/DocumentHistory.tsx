import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type {
  KnowledgeDocument,
  KnowledgeDocumentVersion,
} from '@/app/infra/entities/api';
import type { CustomApiError } from '@/app/infra/entities/common';
import { parseUTCTimestamp } from '@/app/home/monitoring/utils/dateUtils';
import { backendClient } from '@/app/infra/http';
import EntityLoadState from '@/components/EntityLoadState';
import { Button } from '@/components/ui/button';
import { History, RotateCcw } from 'lucide-react';
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from '@/components/ui/sheet';
import { cn } from '@/lib/utils';
import { DocumentMarkdown } from './DocumentReader';

function staleHistory({ code }: CustomApiError) {
  return (
    code === 'resource_not_found' ||
    code === 404 ||
    code === 'knowledge_document_conflict' ||
    code === 409
  );
}

export default function DocumentHistory({
  kbId,
  fileId,
  workspaceUuid,
  canManage,
  onRestore,
  onUnavailable,
  onClose,
  onReturnFocus,
}: {
  kbId: string;
  fileId: string;
  workspaceUuid: string;
  canManage: boolean;
  onUnavailable: () => void;
  onClose: () => void;
  onReturnFocus: () => void;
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
  const reloading = useRef(false);
  const [restoring, setRestoring] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    setLoadFailed(false);
    setVersions(null);
    setSelected(null);
    setMarkdown(null);
    backendClient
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
    backendClient
      .getKnowledgeDocumentVersion(kbId, fileId, selected, {
        workspaceUuid,
        signal: controller.signal,
      })
      .then((row) => {
        if (controller.signal.aborted) return;
        reloading.current = false;
        setMarkdown(row.markdown);
      })
      .catch((error: CustomApiError) => {
        if (controller.signal.aborted) return;
        // A concurrent save can evict the selected revision. Reload once,
        // then leave a manual retry if the server still returns a stale list.
        if (staleHistory(error) && !reloading.current) {
          reloading.current = true;
          setError(t('knowledge.editor.historyChanged'));
          setRefresh((n) => n + 1);
        } else setVersionFailed(true);
      });
    return () => controller.abort();
  }, [kbId, fileId, workspaceUuid, selected, t]);

  async function restore() {
    if (restoring || !canManage || !versions?.length || selected === null)
      return;
    setRestoring(true);
    setError('');
    try {
      onRestore(
        await backendClient.restoreKnowledgeDocument(
          kbId,
          fileId,
          selected,
          versions[0].version,
          { workspaceUuid },
        ),
      );
    } catch (err) {
      const apiError = err as CustomApiError;
      if (staleHistory(apiError)) {
        setError(t('knowledge.editor.historyChanged'));
        setRefresh((n) => n + 1);
      } else setError(apiError.msg || t('common.error'));
    } finally {
      setRestoring(false);
    }
  }

  const canRestore =
    canManage && selected !== null && selected !== versions?.[0]?.version;
  const retry = () => setRefresh((n) => n + 1);
  return (
    <Sheet
      open
      onOpenChange={(open) => {
        if (!open && !restoring) onClose();
      }}
    >
      <SheetContent
        onCloseAutoFocus={(event) => {
          event.preventDefault();
          onReturnFocus();
        }}
        className="w-full gap-0 sm:max-w-[min(940px,90vw)]"
      >
        <SheetHeader className="px-6">
          <SheetTitle className="flex items-center gap-2 text-base">
            <History className="size-4 text-muted-foreground" />
            {t('knowledge.editor.history')}
          </SheetTitle>
          <SheetDescription>
            {t('knowledge.editor.historyRetention')}
          </SheetDescription>
        </SheetHeader>
        {error && (
          <p role="alert" className="px-6 py-3 text-sm text-destructive">
            {error}
          </p>
        )}
        {loadFailed || !versions ? (
          <EntityLoadState error={loadFailed} onRetry={retry} />
        ) : (
          <div className="flex min-h-0 flex-1 flex-col sm:flex-row-reverse">
            <nav
              aria-label={t('knowledge.editor.history')}
              className="flex shrink-0 gap-1 mx-4 overflow-x-auto rounded-(--lb-radius-card) border border-border/70 bg-muted/60 p-2 sm:mb-4 sm:ms-0 sm:w-56 sm:flex-col sm:overflow-y-auto"
            >
              {versions.map((v, index) => (
                <button
                  key={v.version}
                  type="button"
                  disabled={restoring}
                  aria-pressed={selected === v.version}
                  onClick={() => {
                    if (selected === v.version) return;
                    setError('');
                    setMarkdown(null);
                    setSelected(v.version);
                  }}
                  className={cn(
                    'shrink-0 rounded-lg px-3 py-2.5 text-start text-sm transition-colors hover:bg-background/70',
                    selected === v.version &&
                      'bg-(--lb-selection) text-(--lb-link) hover:bg-(--lb-selection)',
                  )}
                >
                  <span className="flex items-center justify-between gap-3 font-medium">
                    {t('knowledge.editor.version', { version: v.version })}
                    {index === 0 && (
                      <span className="text-xs font-normal text-muted-foreground">
                        {t('knowledge.editor.currentVersion')}
                      </span>
                    )}
                  </span>
                  <time className="mt-1 block whitespace-nowrap text-xs tabular-nums text-muted-foreground">
                    {parseUTCTimestamp(v.created_at).toLocaleString(
                      i18n.language,
                    )}
                  </time>
                </button>
              ))}
            </nav>
            <div className="flex min-h-0 min-w-0 flex-1 flex-col">
              <div
                key={selected}
                className="kb-document min-h-0 flex-1 overflow-y-auto px-6 py-8 sm:px-10"
              >
                {versionFailed || markdown === null ? (
                  <EntityLoadState error={versionFailed} onRetry={retry} />
                ) : (
                  <DocumentMarkdown text={markdown} />
                )}
              </div>
              {canRestore && (
                <div className="flex justify-end border-t border-border/70 p-4">
                  <Button
                    size="sm"
                    disabled={restoring || markdown === null || versionFailed}
                    onClick={restore}
                  >
                    <RotateCcw />
                    {t('knowledge.editor.restore')}
                  </Button>
                </div>
              )}
            </div>
          </div>
        )}
      </SheetContent>
    </Sheet>
  );
}
