import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useRef,
  useState,
  type MouseEvent,
  type ComponentProps,
} from 'react';
import { AssistantAction } from '@/app/home/components/assistant/AssistantAction';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import {
  Code2,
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
import { backendClient } from '@/app/infra/http';
import EntityLoadState from '@/components/EntityLoadState';
import { Button } from '@/components/ui/button';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import DocumentCanvas, { type ReadingPosition } from './DocumentCanvas';
import DocumentReader, { DocumentMarkdown } from './DocumentReader';
import DocumentHistory from './DocumentHistory';
import { KnowledgeImageProvider, isDocumentImage } from './KnowledgeImage';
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
type ImageBatch = {
  files: File[];
  point?: { left: number; top: number };
  text?: string;
};

// Some clipboards expose a copied image only inside an HTML fragment.
// Keep the fragment inert. Only decode a single bounded, embedded bitmap.
function clipboardImage(html: string) {
  const template = document.createElement('template');
  template.innerHTML = html;
  const images = template.content.querySelectorAll('img');
  if (images.length !== 1) return;
  const src = images[0].getAttribute('src');
  if (!src || !/^data:image\//i.test(src) || !isDocumentImage(src)) return;
  try {
    const type = src.slice(5, src.indexOf(';')).toLowerCase();
    const bytes = Uint8Array.from(atob(src.slice(src.indexOf(',') + 1)), (c) =>
      c.charCodeAt(0),
    );
    return new File([bytes], 'image.' + type.slice(6), { type });
  } catch {
    return;
  }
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

function DocumentAction({
  label,
  hint,
  children,
  ...props
}: ComponentProps<typeof Button> & { label: string; hint?: string }) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="size-8 text-muted-foreground hover:text-foreground"
          aria-label={label}
          {...props}
        >
          {children}
        </Button>
      </TooltipTrigger>
      <TooltipContent side="bottom">{hint ?? label}</TooltipContent>
    </Tooltip>
  );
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
  onRename,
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
  onRename?: (name: string) => Promise<void>;
  onSaved: (doc: KnowledgeDocument, name: string, created: boolean) => void;
  onCancelNew: () => void;
  actionsContainer: HTMLDivElement | null;
}) {
  const { t } = useTranslation();
  const name = file?.display_name || file?.file_name || '';
  const isMarkdown = /\.(md|markdown)$/i.test(file?.file_name || '');
  const isPdf = /\.pdf$/i.test(file?.file_name || '');
  const isWord = /\.docx$/i.test(file?.file_name || '');
  // Creating the first PDF or Word revision can write image artifacts.
  const needsConversion = (isPdf || isWord) && !file?.document_version;
  const isPlainText = /\.txt$/i.test(file?.file_name || '');
  const [unavailable, setUnavailable] = useState(false);
  const canRead =
    supportsDocuments &&
    (!needsConversion || canManage) &&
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
  const imageQueue = useRef<ImageBatch[]>([]);
  const [uploading, setUploading] = useState(false);
  const busy = saving || uploading;
  const historyButton = useRef<HTMLButtonElement>(null);
  const historyOpener = useRef<HTMLButtonElement | null>(null);
  function openHistory(event: MouseEvent<HTMLButtonElement>) {
    historyOpener.current = event.currentTarget;
    setShowHistory(true);
  }
  const mounted = useRef(true);
  const editing = view === 'edit' && canEdit;
  const dirty = !!draft && isDirty(draft);
  const canSave =
    canEdit &&
    dirty &&
    !busy &&
    !!(draft.markdown.trim() || (!draft.initial && draft.name.trim()));
  const needsRead =
    !!file && ((editing && !draft) || (view === 'text' && !current));
  const canSwitchOriginal =
    file?.artifact_id &&
    (isPdf || isPlainText || (isMarkdown && (file.document_version ?? 0) > 1));
  const canClickEdit =
    canEdit &&
    (view === 'text' ||
      (view === 'original' &&
        ((isMarkdown && !canSwitchOriginal) ||
          (isPlainText && (file?.document_version ?? 0) <= 1))));
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  useEffect(() => {
    if (file) return;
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
    backendClient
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
    // Loading a retained Word original created a revision even if edits are discarded.
    if (isWord && needsConversion && current) {
      setView('text');
      onSaved(current, name, false);
      return;
    }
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

  async function insertImages(batch: ImageBatch) {
    const { files } = batch;
    if (!editing || !editor.current || saving || !files.length) return;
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
    const queue = imageQueue.current;
    const pending = queue.flatMap((item) => item.files).concat(files);
    if (
      pending.length > 32 ||
      pending.reduce((sum, file) => sum + file.size, 0) > 40 * 1024 * 1024
    ) {
      setError(t('knowledge.editor.imageTotalLimit'));
      return;
    }
    // Keep the caret and upload order across separate paste events.
    queue.push(batch);
    if (queue.length > 1) return;
    setUploading(true);
    setError('');
    while (queue.length && mounted.current) {
      try {
        await uploadImages(queue[0]);
      } catch (error) {
        if (mounted.current)
          setError(
            documentError(
              error as CustomApiError,
              t('knowledge.documentsTab.uploadError'),
            ),
          );
      }
      queue.shift();
    }
    if (mounted.current) setUploading(false);
  }

  async function uploadImages({ files, point, text }: ImageBatch) {
    const images = [];
    // Commit the whole selection in one edit so a failed upload changes no text.
    for (const file of files) {
      const { id } = await backendClient.uploadKnowledgeImage(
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
    editor.current?.insertImages(images, point, text);
  }

  async function save() {
    if (!draft || !canSave) return;
    const title = draft.name.trim() || t('knowledge.editor.untitled');
    const fileName =
      file || /\.(md|markdown)$/i.test(title) ? title : title + '.md';
    setSaving(id, true);
    setError('');
    try {
      const doc = draft.initial
        ? await backendClient.saveKnowledgeDocument(
            kbId,
            id,
            draft.initial.version,
            draft.markdown,
            { workspaceUuid },
          )
        : await backendClient.createKnowledgeDocument(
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
      {canShowOriginal && !isMarkdown && (
        <div className="flex shrink-0 items-center rounded-(--lb-radius-button) bg-muted p-0.5">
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
                className="cursor-pointer rounded-lg px-2 py-1.5 text-xs font-medium text-muted-foreground hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring aria-pressed:bg-background aria-pressed:text-(--lb-link)"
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
      {canShowOriginal && isMarkdown && (
        <DocumentAction label={originalLabel} onClick={toggleOriginal}>
          <FileText />
        </DocumentAction>
      )}
      {canRead && file && !dirty && (
        <DocumentAction
          ref={historyButton}
          label={t('knowledge.editor.history')}
          disabled={busy}
          onClick={openHistory}
        >
          <History />
        </DocumentAction>
      )}
      {canRead && canManage && (
        <DocumentAction
          label={t(
            sourceActive
              ? 'knowledge.editor.richText'
              : 'knowledge.editor.source',
          )}
          disabled={busy || !engineReady || (sourceActive && sourceRequired)}
          onClick={() => edit(!sourceActive)}
        >
          {sourceActive ? <TextCursorInput /> : <Code2 />}
        </DocumentAction>
      )}
      {canRead && canManage && !editing && (
        <Button
          variant="outline"
          size="sm"
          disabled={!engineReady || busy}
          aria-label={t('common.edit')}
          onClick={() => edit(false)}
        >
          <Pencil />
          <span className="hidden @lg/panel:inline">{t('common.edit')}</span>
        </Button>
      )}
      {editing && draft && (
        <DocumentAction
          label={t(
            uploading
              ? 'knowledge.documentsTab.uploadingFile'
              : 'knowledge.editor.insertImage',
          )}
          hint={
            t('knowledge.editor.pasteImageHint') +
            ' (' +
            (/Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent)
              ? '⌘V'
              : 'Ctrl+V') +
            ')'
          }
          disabled={busy}
          aria-busy={uploading}
          onClick={() => picker.current?.click()}
        >
          {uploading ? (
            <LoaderCircle className="animate-spin" />
          ) : (
            <ImagePlus />
          )}
        </DocumentAction>
      )}
      {editing && (
        <>
          <Button size="sm" variant="ghost" disabled={busy} onClick={leaveEdit}>
            {t('common.cancel')}
          </Button>
          <Button
            size="sm"
            disabled={!canSave}
            aria-busy={saving}
            onClick={save}
          >
            {saving && (
              <LoaderCircle className="animate-spin" aria-hidden="true" />
            )}
            {t(saving ? 'common.saving' : 'common.save')}
          </Button>
        </>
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
          if (!editing || saving) return;
          const data = event.clipboardData;
          const text = data.getData('text/plain');
          const files = Array.from(data.files);
          if (!files.length) {
            if (event.target === title.current) return;
            const html = data.getData('text/html');
            if (!/<img[\s/>]/i.test(html)) return;
            const image = clipboardImage(html);
            if (!image) {
              setError(t('knowledge.editor.pasteImageUnavailable'));
              // Let the editor handle the text, but don't erase a selection
              // when an image-only paste has no usable clipboard bytes.
              if (!text) {
                event.preventDefault();
                event.stopPropagation();
              }
              return;
            }
            files.push(image);
          }
          event.preventDefault();
          event.stopPropagation();
          void insertImages({ files, text });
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
          if (!busy)
            void insertImages({
              files: Array.from(event.dataTransfer.files),
              point: { left: event.clientX, top: event.clientY },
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
              void insertImages({ files });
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
            <div className="mt-3 flex flex-wrap items-center justify-center gap-2">
              <AssistantAction
                task="diagnose"
                reference={t('knowledgeTasks.fileRef', { id: file.uuid })}
              />
              {file.status === 'interrupted' &&
                canManage &&
                supportsDocuments && (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={() => onDelete(file)}
                  >
                    {t('knowledge.documentsTab.cleanup')}
                  </Button>
                )}
            </div>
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
            onRename={onRename}
            editedAt={
              current?.created_at ??
              (current?.version === 1 ? file?.created_at : undefined)
            }
            onClick={canClickEdit ? clickToEdit : undefined}
          >
            {!file && draft && (
              <input
                ref={title}
                id="kb-document-title"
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
        ) : canEdit && isWord && needsConversion ? (
          <div className="m-auto flex max-w-full flex-col items-center gap-3 p-6">
            <p className="max-w-full truncate text-sm text-muted-foreground">
              {name}
            </p>
            <Button
              variant="outline"
              disabled={busy}
              onClick={() => edit(false)}
            >
              <Pencil />
              {t('knowledge.editor.convertAndEdit')}
            </Button>
          </div>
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
              onRename={onRename}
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
              (opener?.isConnected ? opener : historyButton.current)?.focus({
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
