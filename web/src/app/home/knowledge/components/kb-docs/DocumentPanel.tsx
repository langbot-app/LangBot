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
import { toast } from 'sonner';
import {
  Code2,
  Ellipsis,
  FileText,
  History,
  ImagePlus,
  LoaderCircle,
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
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import DocumentCanvas, { type ReadingPosition } from './DocumentCanvas';
import DocumentReader, { DocumentMarkdown } from './DocumentReader';
import DocumentHistory from './DocumentHistory';
import { KnowledgeImageProvider } from './KnowledgeImage';
import type { MarkdownEditorHandle } from './MarkdownEditor';

const MarkdownEditor = lazy(() => import('./MarkdownEditor'));

export type DocumentDraft = {
  name: string;
  markdown: string;
  initial?: KnowledgeDocument;
  source: boolean;
};
type View = 'original' | 'text' | 'edit';
function isDirty(draft: DocumentDraft) {
  return draft.initial
    ? draft.markdown !== draft.initial.markdown
    : !!(draft.name || draft.markdown);
}
type ReadingPoint = {
  x: number;
  y: number;
  sourceOffset?: number;
  range?: { from: number; to: number };
};

// Keep a source-mode fallback near the paragraph the reader clicked.
function sourcePosition(event: MouseEvent<HTMLElement>) {
  const paragraph = (event.target as Element).closest<HTMLElement>(
    '[data-source-offset]',
  );
  if (!paragraph) return;
  const offset = Number(paragraph.dataset.sourceOffset);
  const caret = document.caretPositionFromPoint?.(event.clientX, event.clientY);
  return caret && caret.offsetNode === paragraph.firstChild
    ? offset + caret.offset
    : offset;
}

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
    if (node.parentElement?.closest('.kb-details,.kb-image')) continue;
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
  id,
  saving,
  setSaving,
  onDelete,
  positions,
  passage,
  updateDraft,
  file,
  files,
  kbId,
  workspaceUuid,
  canManage,
  engineReady,
  supportsDocuments,
  drafts,
  page,
  onSelect,
  onRetrieve,
  onSaved,
  onCancelNew,
  actionsContainer,
}: {
  id: string;
  saving: boolean;
  setSaving: (id: string, saving: boolean) => void;
  onDelete: (file: KnowledgeBaseFile) => void;
  positions: Map<string, ReadingPosition>;
  passage?: string;
  updateDraft: (id: string, draft?: DocumentDraft) => void;
  file?: KnowledgeBaseFile;
  files: KnowledgeBaseFile[];
  kbId: string;
  workspaceUuid: string;
  canManage: boolean;
  engineReady: boolean;
  supportsDocuments: boolean;
  drafts: Map<string, DocumentDraft>;
  page?: number;
  onSelect: (id: string) => void;
  onRetrieve?: () => void;
  onSaved: (doc: KnowledgeDocument, name: string, created: boolean) => void;
  onCancelNew: () => void;
  actionsContainer: HTMLDivElement | null;
}) {
  const { t } = useTranslation();
  const name = file?.display_name || file?.file_name || '';
  const isMarkdown = /\.(md|markdown)$/i.test(file?.file_name || '');
  const isPdf = /\.pdf$/i.test(file?.file_name || '');
  const isPlainText = /\.txt$/i.test(file?.file_name || '');
  const [unavailable, setUnavailable] = useState(false);
  const canRead =
    supportsDocuments &&
    !unavailable &&
    (engineReady || !!file?.document_version) &&
    (!file ||
      (file.status === 'completed' &&
        !!(file.document_version || file.artifact_id)));
  const canEdit = canManage && engineReady && canRead;
  // A citation can target a PDF page only when the original was retained.
  // Otherwise show revisions first and never send Word/HTML to a blank viewer.
  const defaultView =
    canRead &&
    file?.document_version &&
    !(isPdf && file.artifact_id && page) &&
    (passage ||
      !file.artifact_id ||
      file.document_version > 1 ||
      (!isPdf && !isPlainText))
      ? 'text'
      : 'original';
  const [draft, setDraft] = useState<DocumentDraft | null>(() =>
    canEdit
      ? (drafts.get(id) ??
        (file ? null : { name: '', markdown: '', source: false }))
      : null,
  );
  const [override, setView] = useState<View | null>(draft ? 'edit' : null);
  const view = override ?? defaultView;
  const [current, setCurrent] = useState<KnowledgeDocument | null>(
    draft?.initial ?? null,
  );
  const [source, setSource] = useState(draft?.source ?? false);
  const [sourceRequired, setSourceRequired] = useState(false);
  const [showHistory, setShowHistory] = useState(false);
  const [failed, setFailed] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [error, setError] = useState('');
  const [focusBody, setFocusBody] = useState(false);
  const focus = useRef<ReadingPoint | undefined>(undefined);
  const title = useRef<HTMLInputElement>(null);
  const editor = useRef<MarkdownEditorHandle>(null);
  const picker = useRef<HTMLInputElement>(null);
  const [uploading, setUploading] = useState(false);
  const busy = saving || uploading;
  const focusAfterMenu = useRef(false);
  const options = useRef<HTMLButtonElement>(null);
  const historyOpener = useRef<HTMLButtonElement | null>(null);
  function openHistory(event: MouseEvent<HTMLButtonElement>) {
    historyOpener.current = event.currentTarget;
    setShowHistory(true);
  }
  const mounted = useRef(true);
  const editing = view === 'edit' && canEdit;
  const dirty = !!draft && isDirty(draft);
  const needsRead =
    !!file && ((editing && !draft) || (view === 'text' && !current));
  const canSwitchOriginal =
    file?.artifact_id &&
    (isPdf || isPlainText || (isMarkdown && (file.document_version ?? 0) > 1));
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
    const frame = requestAnimationFrame(() =>
      title.current?.focus({ preventScroll: true }),
    );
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
    updateDraft(id, isDirty(next) ? next : undefined);
    setDraft(next);
  }

  function edit(asSource: boolean, event?: MouseEvent<HTMLElement>) {
    if (!canEdit || busy) return;
    focusAfterMenu.current = !event;
    focus.current = event
      ? {
          x: event.clientX,
          y: event.clientY,
          sourceOffset: sourcePosition(event),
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
        'a,button,input,textarea,select,img,.kb-image,.kb-title,.kb-details,[role=dialog]',
      )
    )
      return;
    edit(false, event);
  }

  function leaveEdit() {
    if (busy) return;
    updateDraft(id);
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
    updateDraft(id);
    setDraft(null);
    setSourceRequired(false);
    setCurrent(doc);
    setView('text');
    setShowHistory(false);
    onSaved(doc, fileName, created);
  };

  function documentError(error: CustomApiError, fallback: string) {
    switch (error.code) {
      case 'knowledge_invalid_image':
        return t('knowledge.documentsTab.invalidImage');
      case 'knowledge_image_too_large':
        return t('knowledge.documentsTab.imageLimit');
      case 'knowledge_image_budget':
        return t('knowledge.editor.imageTotalLimit');
      case 'knowledge_document_conflict':
      case 409:
        return t('knowledge.editor.conflict');
      default:
        return error.msg || fallback;
    }
  }

  async function insertImages(
    files: File[],
    point?: { left: number; top: number },
  ) {
    if (!editing || !editor.current || busy || !files.length) return;
    if (files.some((file) => file.size > 10 * 1024 * 1024)) {
      setError(t('knowledge.documentsTab.imageLimit'));
      return;
    }
    if (
      files.some(
        (file) =>
          !file.size ||
          !(file.type
            ? /^image\/(png|jpeg|gif|webp)$/i.test(file.type)
            : /\.(jpe?g|png|gif|webp)$/i.test(file.name)),
      )
    ) {
      setError(t('knowledge.documentsTab.invalidImage'));
      return;
    }
    if (
      files.length > 32 ||
      files.reduce((sum, file) => sum + file.size, 0) > 40 * 1024 * 1024
    ) {
      setError(t('knowledge.editor.imageTotalLimit'));
      return;
    }
    setUploading(true);
    setError('');
    try {
      const images = [];
      // Commit the whole selection in one edit so a failed upload changes no text.
      for (const file of files) {
        const { id } = await httpClient.uploadKnowledgeImage(
          kbId,
          file,
          workspaceUuid,
        );
        if (!mounted.current) return;
        images.push({
          src: 'kb-image:' + id,
          alt: file.name
            .replace(/\.[^.]+$/, '')
            .replace(/[\r\n]+/g, ' ')
            .trim(),
        });
      }
      editor.current?.insertImages(images, point);
    } catch (error) {
      setError(
        documentError(
          error as CustomApiError,
          t('knowledge.documentsTab.uploadError'),
        ),
      );
    } finally {
      setUploading(false);
    }
  }

  async function save() {
    if (!draft || !canEdit || !dirty || busy || !draft.markdown.trim()) return;
    const title = draft.name.trim() || t('knowledge.editor.untitled');
    const fileName =
      file || /\.(md|markdown)$/i.test(title) ? title : title + '.md';
    setSaving(id, true);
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
            fileName,
            draft.markdown,
            { workspaceUuid },
          );
      if (mounted.current) accept(doc, fileName, !file);
      else {
        if (drafts.get(id) === draft) updateDraft(id);
        onSaved(doc, fileName, !file);
      }
    } catch (err) {
      const message = documentError(err as CustomApiError, t('common.error'));
      if (mounted.current) setError(message);
      else toast.error(message);
    } finally {
      setSaving(id, false);
    }
  }

  function toggleOriginal() {
    setDraft(null);
    updateDraft(id);
    setSourceRequired(false);
    setError('');
    setView(view === 'original' ? 'text' : 'original');
  }
  const originalLabel =
    view === 'original'
      ? t(isMarkdown ? 'knowledge.editor.body' : 'knowledge.editor.parsedText')
      : t('knowledge.editor.original');
  const canShowOriginal = canRead && canSwitchOriginal && !dirty && !uploading;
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
      {editing && draft && (
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="size-8 text-muted-foreground hover:text-foreground"
              disabled={busy}
              aria-label={t(
                uploading
                  ? 'knowledge.documentsTab.uploadingFile'
                  : 'knowledge.editor.insertImage',
              )}
              aria-busy={uploading}
              onClick={() => picker.current?.click()}
            >
              {uploading ? (
                <LoaderCircle className="animate-spin" />
              ) : (
                <ImagePlus />
              )}
            </Button>
          </TooltipTrigger>
          <TooltipContent side="bottom">
            {t('knowledge.editor.insertImage')}
          </TooltipContent>
        </Tooltip>
      )}
      {editing && (!file || dirty || failed) && (
        <>
          <Button size="sm" variant="ghost" disabled={busy} onClick={leaveEdit}>
            {t('common.cancel')}
          </Button>
          {dirty && (
            <Button
              size="sm"
              disabled={busy || !draft?.markdown.trim()}
              aria-busy={saving}
              onClick={save}
            >
              {saving && (
                <LoaderCircle className="animate-spin" aria-hidden="true" />
              )}
              {t(saving ? 'common.saving' : 'common.save')}
            </Button>
          )}
        </>
      )}
      {canShowOriginal && !isMarkdown && (
        <div className="flex shrink-0 items-center rounded-lg bg-muted p-0.5">
          {(['original', 'text'] as const).map((option) => {
            const active =
              option === 'original' ? view === 'original' : view !== 'original';
            return (
              <button
                key={option}
                type="button"
                aria-pressed={active}
                title={
                  isPdf && option === 'text'
                    ? t('knowledge.editor.pdfHint')
                    : undefined
                }
                onClick={active ? undefined : toggleOriginal}
                className="rounded-md px-2 py-1 text-xs font-medium text-muted-foreground hover:text-foreground aria-pressed:bg-background aria-pressed:text-foreground aria-pressed:shadow-xs"
              >
                {t(
                  option === 'original'
                    ? 'knowledge.editor.original'
                    : 'knowledge.editor.parsedText',
                )}
              </button>
            );
          })}
        </div>
      )}
      {canRead && (canEdit || file) && (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              ref={options}
              variant="ghost"
              size="icon"
              className="size-8 text-muted-foreground hover:text-foreground"
              disabled={busy}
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
            {canManage && !editing && (
              <DropdownMenuItem
                disabled={!engineReady}
                onSelect={() => edit(false)}
              >
                <Pencil />
                {t('common.edit')}
              </DropdownMenuItem>
            )}
            {canManage && (
              <DropdownMenuItem
                disabled={!engineReady || (sourceActive && sourceRequired)}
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
                onSelect={() => {
                  historyOpener.current = options.current;
                  setShowHistory(true);
                }}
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
    <KnowledgeImageProvider
      kbId={kbId}
      fileId={file?.uuid}
      workspaceUuid={workspaceUuid}
    >
      <div
        className="flex h-full min-w-0 flex-col"
        onPasteCapture={(event) => {
          if (!editing || !event.clipboardData.files.length) return;
          event.preventDefault();
          event.stopPropagation();
          void insertImages(Array.from(event.clipboardData.files));
        }}
        onDragOverCapture={(event) => {
          if (!editing || !event.dataTransfer.types.includes('Files')) return;
          event.preventDefault();
          event.stopPropagation();
          event.dataTransfer.dropEffect = busy ? 'none' : 'copy';
        }}
        onDropCapture={(event) => {
          if (!editing || !event.dataTransfer.files.length) return;
          event.preventDefault();
          event.stopPropagation();
          void insertImages(Array.from(event.dataTransfer.files), {
            left: event.clientX,
            top: event.clientY,
          });
        }}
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
        {editing && (
          <input
            type="file"
            ref={picker}
            hidden
            multiple
            accept="image/png,image/jpeg,image/webp,image/gif"
            onChange={(event) => {
              const files = Array.from(event.target.files ?? []);
              event.target.value = '';
              void insertImages(files);
            }}
          />
        )}
        {error && (
          <p role="alert" className="px-4 py-2 text-sm text-destructive">
            {error}
          </p>
        )}
        {file && ['failed', 'interrupted'].includes(file.status) ? (
          <div
            role="alert"
            className="m-auto max-w-sm px-6 pb-12 text-center text-sm leading-relaxed text-muted-foreground"
          >
            <p>
              {file.status === 'interrupted'
                ? t(
                    canManage && supportsDocuments
                      ? 'knowledge.documentsTab.cleanupHint'
                      : 'knowledge.documentsTab.contactAdmin',
                  )
                : t('knowledge.documentsTab.parseFailed')}
            </p>
            {file.status === 'interrupted' &&
              canManage &&
              supportsDocuments && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="mt-3"
                  onClick={() => onDelete(file)}
                >
                  {t('knowledge.documentsTab.cleanup')}
                </Button>
              )}
          </div>
        ) : file && ['pending', 'processing'].includes(file.status) ? (
          <EntityLoadState />
        ) : needsRead ? (
          <EntityLoadState
            error={failed}
            onRetry={() => setRefresh((n) => n + 1)}
          />
        ) : (editing && draft) || (view === 'text' && current) ? (
          <DocumentCanvas
            positions={positions}
            passage={editing ? undefined : passage}
            documentId={id}
            mode={sourceActive ? 'source' : 'text'}
            onHistory={file && !editing ? openHistory : undefined}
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
                maxLength={252}
                disabled={busy}
                value={draft.name}
                onChange={(e) => {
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
                  onPickImages={() => picker.current?.click()}
                  value={draft.markdown}
                  source={source}
                  disabled={busy}
                  autoFocus={focusBody}
                  focusPoint={focus.current}
                  position={positions.get(id)}
                  onSourceChange={setSource}
                  onSourceRequiredChange={setSourceRequired}
                  onExit={() => {
                    if (!dirty) leaveEdit();
                  }}
                  onChange={(markdown) =>
                    change({ ...draft, markdown, source })
                  }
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
              positions={positions}
              onHistory={canRead ? openHistory : undefined}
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
            onReturnFocus={() => {
              const opener = historyOpener.current;
              (opener?.isConnected ? opener : options.current)?.focus({
                preventScroll: true,
              });
            }}
            onRestore={(doc) => accept(doc, name, false)}
          />
        )}
      </div>
    </KnowledgeImageProvider>
  );
}
