import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useRef,
  useState,
  type MouseEvent,
} from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import {
  Code2,
  Ellipsis,
  FileText,
  History,
  Pencil,
  TextCursorInput,
} from 'lucide-react';
import type {
  KnowledgeBaseFile,
  KnowledgeDocument,
} from '@/app/infra/entities/api';
import type { CustomApiError } from '@/app/infra/entities/common';
import { httpClient } from '@/app/infra/http/HttpClient';
import EntityLoadState from '@/components/EntityLoadState';
import { Button } from '@/components/ui/button';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import DocumentCanvas from './DocumentCanvas';
import DocumentReader, { DocumentMarkdown } from './DocumentReader';
import DocumentHistory from './DocumentHistory';

const MarkdownEditor = lazy(() => import('./MarkdownEditor'));

export type DocumentDraft = {
  name: string;
  markdown: string;
  initial?: KnowledgeDocument;
  source: boolean;
};
type View = 'original' | 'text' | 'edit';
type ReadingPoint = {
  x: number;
  y: number;
  scrollTop: number;
  range?: { from: number; to: number };
};

// ReactMarkdown puts a newline between blocks. Those separators aren't editor text.
function readingSelection(article: HTMLElement) {
  const selection = window.getSelection();
  const root = article.querySelector('.markdown-body');
  if (!root || !selection?.rangeCount || selection.isCollapsed) return;
  const range = selection.getRangeAt(0);
  if (!root.contains(range.commonAncestorContainer)) return;
  const nodes = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let offset = 0;
  let from: number | undefined;
  for (let node = nodes.nextNode(); node; node = nodes.nextNode()) {
    if (node === range.startContainer) from = offset + range.startOffset;
    if (node === range.endContainer) {
      if (from !== undefined) return { from, to: offset + range.endOffset };
      return;
    }
    if (
      node.nodeValue === '\n' &&
      node.parentElement?.matches(
        '.markdown-body,ul,ol,blockquote,table,thead,tbody,tr',
      )
    )
      continue;
    offset += node.nodeValue?.length ?? 0;
  }
}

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
  actionsContainer,
  onDraftNameChange,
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
  actionsContainer: HTMLDivElement | null;
  onDraftNameChange?: (name: string) => void;
}) {
  const { t } = useTranslation();
  const id = file?.uuid ?? '';
  const name = file?.display_name || file?.file_name || '';
  const isMarkdown = /\.(md|markdown)$/i.test(file?.file_name || '');
  const [unavailable, setUnavailable] = useState(false);
  const canRead =
    supportsDocuments &&
    !unavailable &&
    (!file ||
      (file.status === 'completed' &&
        !!(file.document_version || file.artifact_id)));
  const canEdit = canManage && canRead;
  const defaultView =
    canRead && file?.document_version && (!file.artifact_id || isMarkdown)
      ? 'text'
      : 'original';
  const [draft, setDraft] = useState<DocumentDraft | null>(() =>
    canEdit
      ? (drafts.get(id) ??
        (file ? null : { name: '', markdown: '', source: false }))
      : null,
  );
  const [view, setView] = useState<View>(draft ? 'edit' : defaultView);
  const [current, setCurrent] = useState<KnowledgeDocument | null>(
    draft?.initial ?? null,
  );
  const [source, setSource] = useState(draft?.source ?? false);
  const [sourceRequired, setSourceRequired] = useState(false);
  const [showHistory, setShowHistory] = useState(false);
  const [saving, setSaving] = useState(false);
  const [failed, setFailed] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [error, setError] = useState('');
  const [focusBody, setFocusBody] = useState(false);
  const focus = useRef<ReadingPoint | undefined>(undefined);
  const title = useRef<HTMLInputElement>(null);
  const editor = useRef<{ focus: () => void }>(null);
  const focusAfterMenu = useRef(false);
  const mounted = useRef(true);
  const editing = view === 'edit' && canEdit;
  const dirty =
    !!draft &&
    (file
      ? draft.markdown !== draft.initial?.markdown
      : !!(draft.name || draft.markdown));
  const needsRead =
    !!file && ((editing && !draft) || (view === 'text' && !current));
  const canSwitchOriginal =
    file?.artifact_id && (!isMarkdown || (file.document_version ?? 0) > 1);
  const canClickEdit =
    canEdit &&
    (view === 'text' ||
      (view === 'original' && isMarkdown && !canSwitchOriginal));
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  useEffect(() => {
    if (file) return;
    // Let the add menu restore focus to its trigger before focusing the new title.
    const frame = requestAnimationFrame(() => title.current?.focus());
    return () => cancelAnimationFrame(frame);
  }, [file]);
  const markUnavailable = useCallback(() => {
    setUnavailable(true);
    setShowHistory(false);
    setError(t('knowledge.editor.unavailable'));
    setView('original');
  }, [t]);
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
        if (editing)
          setDraft({ name, markdown: doc.markdown, initial: doc, source });
      })
      .catch((err: CustomApiError) => {
        if (controller.signal.aborted) return;
        if (err.code === 'knowledge_document_unavailable' || err.code === 422)
          markUnavailable();
        else setFailed(true);
      });
    return () => controller.abort();
  }, [
    id,
    kbId,
    workspaceUuid,
    needsRead,
    name,
    editing,
    source,
    refresh,
    markUnavailable,
  ]);

  function change(next: DocumentDraft) {
    drafts.set(id, next);
    setDraft(next);
  }

  function edit(asSource: boolean, event?: MouseEvent<HTMLElement>) {
    if (!canEdit || saving) return;
    focusAfterMenu.current = !event;
    focus.current = event
      ? {
          x: event.clientX,
          y: event.clientY,
          scrollTop: event.currentTarget.scrollTop,
          range: readingSelection(event.currentTarget),
        }
      : undefined;
    setError('');
    setFocusBody(true);
    setSource(asSource);
    if (draft) change({ ...draft, source: asSource });
    else if (current)
      setDraft({
        name,
        markdown: current.markdown,
        initial: current,
        source: asSource,
      });
    setView('edit');
  }

  function clickToEdit(event: MouseEvent<HTMLElement>) {
    if (
      event.defaultPrevented ||
      event.button !== 0 ||
      event.detail > 1 ||
      (event.target as Element).closest(
        'a,button,input,textarea,select,.kb-title',
      )
    )
      return;
    edit(false, event);
  }

  function leaveEdit() {
    if (saving) return;
    drafts.delete(id);
    setDraft(null);
    setSourceRequired(false);
    setError('');
    setFailed(false);
    setCurrent(null);
    if (file) setView(defaultView);
    else onCancelNew();
  }

  const accept = (
    doc: KnowledgeDocument,
    fileName: string,
    created: boolean,
  ) => {
    drafts.delete(id);
    setDraft(null);
    setSourceRequired(false);
    setCurrent(doc);
    setView('text');
    setShowHistory(false);
    onSaved(doc, fileName, created);
  };

  async function save() {
    if (!draft || !canEdit || !dirty || saving || !draft.name.trim()) return;
    setSaving(true);
    setError('');
    try {
      const doc = draft.initial
        ? await httpClient.saveKnowledgeDocument(
            kbId,
            id,
            draft.initial.version,
            draft.markdown,
            { workspaceUuid },
          )
        : await httpClient.createKnowledgeDocument(
            kbId,
            draft.name.trim(),
            draft.markdown,
            { workspaceUuid },
          );
      if (drafts.get(id) === draft) drafts.delete(id);
      if (mounted.current) accept(doc, draft.name.trim(), !file);
      else onSaved(doc, draft.name.trim(), false);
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

  function toggleOriginal() {
    setDraft(null);
    drafts.delete(id);
    setSourceRequired(false);
    setError('');
    setView(view === 'original' ? 'text' : 'original');
  }
  const originalLabel =
    view === 'original'
      ? t(isMarkdown ? 'knowledge.editor.body' : 'knowledge.editor.parsedText')
      : t('knowledge.editor.original');
  const canShowOriginal = canRead && canSwitchOriginal && !dirty;
  const sourceActive = editing && source;
  const actions = (
    <>
      {file && file.status !== 'completed' && (
        <span className="truncate text-xs text-muted-foreground">
          {t('knowledge.documentsTab.' + file.status, {
            defaultValue: file.status,
          })}
        </span>
      )}
      {editing && (!file || dirty || failed) && (
        <>
          <Button
            size="sm"
            variant="ghost"
            disabled={saving}
            onClick={leaveEdit}
          >
            {t('common.cancel')}
          </Button>
          {dirty && (
            <Button
              size="sm"
              disabled={saving || !draft?.name.trim()}
              onClick={save}
            >
              {t('common.save')}
            </Button>
          )}
        </>
      )}
      {canShowOriginal && !isMarkdown && (
        <Button size="sm" variant="ghost" onClick={toggleOriginal}>
          {originalLabel}
        </Button>
      )}
      {canRead && (canEdit || file) && (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              variant="ghost"
              size="icon"
              className="size-8 text-muted-foreground hover:text-foreground"
              disabled={saving}
              aria-label={t('knowledge.editor.actions')}
              title={t('knowledge.editor.actions')}
            >
              <Ellipsis />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent
            align="end"
            className="min-w-44"
            onCloseAutoFocus={(event) => {
              if (!focusAfterMenu.current) return;
              focusAfterMenu.current = false;
              event.preventDefault();
              editor.current?.focus();
            }}
          >
            {canEdit && !editing && (
              <DropdownMenuItem onSelect={() => edit(false)}>
                <Pencil />
                {t('common.edit')}
              </DropdownMenuItem>
            )}
            {canEdit && (
              <DropdownMenuItem
                disabled={sourceActive && sourceRequired}
                onSelect={() => edit(!sourceActive)}
              >
                {sourceActive ? <TextCursorInput /> : <Code2 />}
                {t(
                  sourceActive
                    ? 'knowledge.editor.richText'
                    : 'knowledge.editor.source',
                )}
              </DropdownMenuItem>
            )}
            {canShowOriginal && isMarkdown && (
              <DropdownMenuItem onSelect={toggleOriginal}>
                <FileText />
                {originalLabel}
              </DropdownMenuItem>
            )}
            {file && (
              <DropdownMenuItem
                disabled={dirty}
                onSelect={() => setShowHistory(true)}
              >
                <History />
                {t('knowledge.editor.history')}
              </DropdownMenuItem>
            )}
            {file && editing && !dirty && (
              <DropdownMenuItem onSelect={leaveEdit}>
                {t('common.cancel')}
              </DropdownMenuItem>
            )}
          </DropdownMenuContent>
        </DropdownMenu>
      )}
    </>
  );

  const markdown = draft?.markdown ?? current?.markdown;
  const hasHeading = markdown && /^\s*#\s/.test(markdown);
  const titleText = file && !hasHeading && !sourceActive ? name : undefined;
  return (
    <div
      className="flex h-full min-w-0 flex-col"
      onKeyDown={(event) => {
        if (!editing || event.nativeEvent.isComposing) return;
        if (
          (event.ctrlKey || event.metaKey) &&
          event.key.toLowerCase() === 's'
        ) {
          event.preventDefault();
          void save();
        }
      }}
    >
      {actionsContainer && createPortal(actions, actionsContainer)}
      {error && (
        <p role="alert" className="px-4 py-2 text-sm text-destructive">
          {error}
        </p>
      )}
      {needsRead ? (
        <EntityLoadState
          error={failed}
          onRetry={() => setRefresh((n) => n + 1)}
        />
      ) : (editing && draft) || (view === 'text' && current) ? (
        <DocumentCanvas
          title={titleText}
          editedAt={
            current?.created_at ??
            (current?.version === 1 ? file?.created_at : undefined)
          }
          onClick={canClickEdit ? clickToEdit : undefined}
        >
          {!file && draft && (
            <input
              ref={title}
              className="kb-title w-full min-w-0 bg-transparent outline-none placeholder:text-muted-foreground/60"
              aria-label={t('knowledge.editor.title')}
              placeholder={t('knowledge.editor.untitled')}
              maxLength={255}
              disabled={saving}
              value={draft.name}
              onChange={(e) => {
                onDraftNameChange?.(e.target.value);
                change({ ...draft, name: e.target.value });
              }}
              onKeyDown={(e) => {
                if (e.nativeEvent.isComposing) return;
                if (e.key === 'Enter') {
                  e.preventDefault();
                  setFocusBody(true);
                  editor.current?.focus();
                } else if (e.key === 'Escape' && !dirty) leaveEdit();
              }}
            />
          )}
          {editing && draft ? (
            <Suspense fallback={<EntityLoadState />}>
              <MarkdownEditor
                ref={editor}
                value={draft.markdown}
                source={source}
                disabled={saving}
                autoFocus={focusBody}
                focusPoint={focus.current}
                scrollTop={focus.current?.scrollTop}
                onSourceChange={setSource}
                onSourceRequiredChange={setSourceRequired}
                onExit={() => {
                  if (!dirty) leaveEdit();
                }}
                onChange={(markdown) => change({ ...draft, markdown, source })}
              />
            </Suspense>
          ) : (
            <DocumentMarkdown
              text={current!.markdown}
              files={files}
              onSelect={onSelect}
            />
          )}
        </DocumentCanvas>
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
            onEdit={canClickEdit ? clickToEdit : undefined}
          />
        )
      )}
      {showHistory && file && (
        <DocumentHistory
          kbId={kbId}
          fileId={id}
          workspaceUuid={workspaceUuid}
          canManage={canEdit}
          onUnavailable={markUnavailable}
          onClose={() => setShowHistory(false)}
          onRestore={(doc) => accept(doc, name, false)}
        />
      )}
    </div>
  );
}
