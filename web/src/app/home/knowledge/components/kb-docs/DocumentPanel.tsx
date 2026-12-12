import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useRef,
  useState,
} from 'react';
import { useTranslation } from 'react-i18next';
import { History, Pencil } from 'lucide-react';
import type {
  KnowledgeBaseFile,
  KnowledgeDocument,
} from '@/app/infra/entities/api';
import type { CustomApiError } from '@/app/infra/entities/common';
import { httpClient } from '@/app/infra/http/HttpClient';
import EntityLoadState from '@/components/EntityLoadState';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import DocumentReader, { DocumentMarkdown } from './DocumentReader';
import DocumentHistory from './DocumentHistory';

const MarkdownEditor = lazy(() => import('./MarkdownEditor'));

export type DocumentDraft = { name: string; markdown: string; version: number };
type View = 'original' | 'text' | 'edit' | 'history';

export default function DocumentPanel({
  file,
  files,
  kbId,
  workspaceUuid,
  canManage,
  supportsDocuments,
  drafts,
  page,
  onSelect,
  onRetrieve,
  onSaved,
  onCancelNew,
}: {
  file?: KnowledgeBaseFile;
  files: KnowledgeBaseFile[];
  kbId: string;
  workspaceUuid: string;
  canManage: boolean;
  supportsDocuments: boolean;
  drafts: Map<string, DocumentDraft>;
  page?: number;
  onSelect: (id: string) => void;
  onRetrieve: () => void;
  onSaved: (doc: KnowledgeDocument, name: string, created: boolean) => void;
  onCancelNew: () => void;
}) {
  const { t } = useTranslation();
  const id = file?.uuid ?? '';
  const name = file?.display_name || file?.file_name || '';
  const isMarkdown = /\.(md|markdown)$/i.test(file?.file_name || '');
  const canReadText =
    supportsDocuments &&
    (!file ||
      (file.status === 'completed' &&
        !!(file.document_version || file.artifact_id)));
  const canEdit = canManage && canReadText;
  const defaultView =
    canReadText && file?.document_version && (!file.artifact_id || isMarkdown)
      ? 'text'
      : 'original';
  const [draft, setDraft] = useState<DocumentDraft | null>(() =>
    canEdit
      ? (drafts.get(id) ??
        (file ? null : { name: '', markdown: '', version: 0 }))
      : null,
  );
  const [view, setView] = useState<View>(draft ? 'edit' : defaultView);
  const [current, setCurrent] = useState<KnowledgeDocument | null>(null);
  const [saving, setSaving] = useState(false);
  const [failed, setFailed] = useState(false);
  const [unavailable, setUnavailable] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [error, setError] = useState('');
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  function updateDraft(next: DocumentDraft) {
    drafts.set(id, next);
    setDraft(next);
  }
  const markUnavailable = useCallback(() => {
    setUnavailable(true);
    setError(t('knowledge.editor.unavailable'));
    setView('original');
  }, [t]);
  const needsRead =
    !!file &&
    ((view === 'edit' && canEdit && !draft) || (view === 'text' && !current));
  useEffect(() => {
    if (!needsRead) return;
    const controller = new AbortController();
    setFailed(false);
    httpClient
      .getKnowledgeDocument(kbId, id, {
        workspaceUuid,
        signal: controller.signal,
      })
      .then((doc) => {
        if (controller.signal.aborted) return;
        setCurrent(doc);
        if (view === 'edit')
          setDraft({ name, markdown: doc.markdown, version: doc.version });
      })
      .catch((err: CustomApiError) => {
        if (controller.signal.aborted) return;
        if (err.code === 'knowledge_document_unavailable' || err.code === 422) {
          markUnavailable();
        } else setFailed(true);
      });
    return () => controller.abort();
  }, [
    id,
    kbId,
    workspaceUuid,
    needsRead,
    name,
    view,
    refresh,
    markUnavailable,
  ]);

  async function save() {
    if (!draft || !canEdit || saving || !draft.name.trim()) return;
    setSaving(true);
    setError('');
    try {
      const doc = file
        ? await httpClient.saveKnowledgeDocument(
            kbId,
            id,
            draft.version,
            draft.markdown,
            { workspaceUuid },
          )
        : await httpClient.createKnowledgeDocument(
            kbId,
            draft.name.trim(),
            draft.markdown,
            { workspaceUuid },
          );
      drafts.delete(id);
      if (mounted.current) {
        setDraft(null);
        setCurrent(doc);
        setView('text');
        onSaved(doc, draft.name.trim(), !file);
      } else onSaved(doc, draft.name.trim(), false);
    } catch (err) {
      const apiError = err as CustomApiError;
      setError(
        apiError.code === 'knowledge_document_conflict' || apiError.code === 409
          ? t('knowledge.editor.conflict')
          : apiError.msg || t('common.error'),
      );
    } finally {
      setSaving(false);
    }
  }

  function leaveEdit() {
    drafts.delete(id);
    setError('');
    setFailed(false);
    setDraft(null);
    setCurrent(null);
    if (file) setView(defaultView);
    else onCancelNew();
  }

  const unchanged =
    current &&
    draft?.version === current.version &&
    draft.markdown === current.markdown;
  const showEditor = canEdit && view === 'edit';
  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="flex min-h-11 min-w-0 flex-wrap items-center gap-2 border-b px-4 py-1 text-sm">
        {!file && draft ? (
          <Input
            className="h-8 min-w-24 flex-1"
            aria-label={t('knowledge.fileName')}
            placeholder={t('knowledge.fileName')}
            maxLength={255}
            autoFocus
            disabled={saving}
            value={draft.name}
            onChange={(e) => updateDraft({ ...draft, name: e.target.value })}
          />
        ) : (
          <span className="min-w-0 flex-1 truncate font-medium" title={name}>
            {name}
          </span>
        )}
        {file && file.status !== 'completed' && (
          <span className="text-xs text-muted-foreground">
            {t(`knowledge.documentsTab.${file.status}`, {
              defaultValue: file.status,
            })}
          </span>
        )}
        {showEditor ? (
          <>
            <Button
              size="sm"
              variant="ghost"
              disabled={saving}
              onClick={leaveEdit}
            >
              {t('common.cancel')}
            </Button>
            <Button
              size="sm"
              disabled={saving || !draft?.name.trim() || !!unchanged}
              onClick={save}
            >
              {t('common.save')}
            </Button>
          </>
        ) : view === 'history' ? (
          <Button
            size="sm"
            variant="ghost"
            onClick={() => setView(defaultView)}
          >
            {t('common.back')}
          </Button>
        ) : (
          <>
            {canReadText &&
              file?.artifact_id &&
              (!isMarkdown || (file.document_version ?? 0) > 1) &&
              !unavailable && (
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => {
                    setError('');
                    setView(view === 'original' ? 'text' : 'original');
                  }}
                >
                  {t(
                    view === 'original'
                      ? isMarkdown
                        ? 'knowledge.editor.body'
                        : 'knowledge.editor.parsedText'
                      : 'knowledge.editor.original',
                  )}
                </Button>
              )}
            {canReadText && file && !unavailable && (
              <Button
                size="icon"
                className="size-8"
                variant="ghost"
                aria-label={t('knowledge.editor.history')}
                title={t('knowledge.editor.history')}
                onClick={() => {
                  setError('');
                  setView('history');
                }}
              >
                <History />
              </Button>
            )}
            {canEdit && !unavailable && (
              <Button
                size="icon"
                className="size-8"
                variant="ghost"
                aria-label={t('common.edit')}
                title={t('common.edit')}
                onClick={() => {
                  setError('');
                  setView('edit');
                }}
              >
                <Pencil />
              </Button>
            )}
          </>
        )}
      </div>
      {error && (
        <p role="alert" className="px-4 py-2 text-sm text-destructive">
          {error}
        </p>
      )}
      {showEditor && draft ? (
        <div className="min-h-0 flex-1 overflow-y-auto">
          <Suspense fallback={<EntityLoadState />}>
            <MarkdownEditor
              value={draft.markdown}
              disabled={saving}
              onChange={(markdown) => updateDraft({ ...draft, markdown })}
            />
          </Suspense>
        </div>
      ) : view === 'history' && file ? (
        <DocumentHistory
          kbId={kbId}
          fileId={id}
          workspaceUuid={workspaceUuid}
          canManage={canEdit}
          onUnavailable={markUnavailable}
          onRestore={(doc) => {
            setCurrent(doc);
            setView('text');
            onSaved(doc, name, false);
          }}
        />
      ) : view === 'text' && current ? (
        <article className="mx-auto w-full max-w-4xl overflow-y-auto px-5 pb-10 pt-4 md:px-10">
          <DocumentMarkdown
            text={current.markdown}
            files={files}
            onSelect={onSelect}
          />
        </article>
      ) : needsRead ? (
        <EntityLoadState
          error={failed}
          onRetry={() => setRefresh((n) => n + 1)}
        />
      ) : (
        file && (
          <DocumentReader
            file={file}
            kbId={kbId}
            files={files}
            page={page}
            workspaceUuid={workspaceUuid}
            onSelect={onSelect}
            onRetrieve={onRetrieve}
          />
        )
      )}
    </div>
  );
}
