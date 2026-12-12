import { useCallback, useEffect, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { useTranslation } from 'react-i18next';
import { httpClient } from '@/app/infra/http/HttpClient';
import type {
  KnowledgeBaseFile,
  KnowledgeFileChunk,
} from '@/app/infra/entities/api';
import EntityLoadState from '@/components/EntityLoadState';
import { Button } from '@/components/ui/button';
import '@/styles/github-markdown.css';
import DocumentCanvas from './DocumentCanvas';

export function DocumentMarkdown({
  text,
  files = [],
  onSelect,
}: {
  text: string;
  files?: KnowledgeBaseFile[];
  onSelect?: (id: string) => void;
}) {
  return (
    <div className="markdown-body min-w-0">
      <ReactMarkdown
        skipHtml
        remarkPlugins={[remarkGfm]}
        components={{
          img: ({ alt }) => alt || null,
          a: ({ href, children }) => {
            if (href && /^https?:\/\//i.test(href))
              return (
                <a href={href} target="_blank" rel="noopener noreferrer">
                  {children}
                </a>
              );
            if (href && onSelect) {
              // Uploaded filenames are flat; a relative link can only select a known file in this KB.
              let name: string;
              try {
                name = decodeURIComponent(
                  href.replace(/^\.\//, '').split('#')[0],
                );
              } catch {
                return <>{children}</>;
              }
              const named = files.filter(
                (file) => (file.display_name || file.file_name) === name,
              );
              // Links written before a rename may still reference the uploaded filename.
              const targets = named.length
                ? named
                : files.filter((file) => file.file_name === name);
              if (targets.length === 1)
                return (
                  <button
                    type="button"
                    className="text-primary underline"
                    onClick={() => onSelect(targets[0].uuid)}
                  >
                    {children}
                  </button>
                );
            }
            return <>{children}</>;
          },
        }}
      >
        {text}
      </ReactMarkdown>
    </div>
  );
}

type Original =
  | { type: 'markdown' | 'text'; text: string }
  | { type: 'pdf'; url: string }
  | { type: 'unavailable' };

function decodeText(bytes: ArrayBuffer): string | undefined {
  const bom = new Uint8Array(bytes, 0, Math.min(bytes.byteLength, 2));
  const encoding =
    bom[0] === 0xff && bom[1] === 0xfe
      ? 'utf-16le'
      : bom[0] === 0xfe && bom[1] === 0xff
        ? 'utf-16be'
        : 'utf-8';
  try {
    return new TextDecoder(encoding, { fatal: true }).decode(bytes);
  } catch {
    return undefined;
  }
}

function OriginalReader({
  file,
  kbId,
  workspaceUuid,
  files,
  onSelect,
  page,
  onMissing,
  onEdit,
}: ReaderProps & { onMissing: () => void }) {
  const { t } = useTranslation();
  const [original, setOriginal] = useState<Original | null>(null);
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    let url: string | undefined;
    setOriginal(null);
    setFailed(false);
    async function load() {
      const blob = await httpClient.getKnowledgeFileOriginal(kbId, file.uuid, {
        workspaceUuid,
        signal: controller.signal,
      });
      const mime = blob.type.split(';')[0];
      let preview: Original = { type: 'unavailable' };
      if (mime === 'text/markdown' || mime === 'text/plain') {
        const text = decodeText(await blob.arrayBuffer());
        if (text !== undefined)
          preview = {
            type: mime === 'text/markdown' ? 'markdown' : 'text',
            text,
          };
      } else if (
        mime === 'application/pdf' &&
        (await blob.slice(0, 5).text()) === '%PDF-' &&
        !controller.signal.aborted
      ) {
        url = URL.createObjectURL(blob);
        preview = { type: 'pdf', url };
      }
      if (!controller.signal.aborted) setOriginal(preview);
    }
    load().catch((error) => {
      if (controller.signal.aborted) return;
      if (error?.code === 404 || error?.code === 410) onMissing();
      else setFailed(true);
    });
    return () => {
      controller.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [file.uuid, kbId, workspaceUuid, attempt, onMissing]);

  if (failed)
    return <EntityLoadState error onRetry={() => setAttempt((n) => n + 1)} />;
  if (!original) return <EntityLoadState />;
  if (original.type === 'pdf')
    return (
      <iframe
        className="min-h-80 w-full flex-1 border-0"
        title={file.display_name || file.file_name}
        src={page ? original.url + '#page=' + page : original.url}
        referrerPolicy="no-referrer"
      />
    );
  if (original.type === 'unavailable')
    return (
      <p className="p-6 text-sm text-muted-foreground">
        {t('knowledge.previewUnavailable')}
      </p>
    );
  return (
    <DocumentCanvas
      editedAt={file.created_at}
      title={
        original.type === 'markdown' && /^\s*#\s/.test(original.text)
          ? undefined
          : file.display_name || file.file_name
      }
      onClick={original.type === 'markdown' ? onEdit : undefined}
    >
      {original.type === 'markdown' ? (
        <DocumentMarkdown
          text={original.text}
          files={files}
          onSelect={onSelect}
        />
      ) : (
        <pre className="whitespace-pre-wrap break-words text-sm">
          {original.text}
        </pre>
      )}
    </DocumentCanvas>
  );
}

type ReaderProps = {
  kbId: string;
  workspaceUuid: string;
  file: KnowledgeBaseFile;
  files: KnowledgeBaseFile[];
  onSelect: (id: string) => void;
  page?: number;
  onEdit?: React.MouseEventHandler<HTMLElement>;
};

function ChunkReader({
  file,
  kbId,
  workspaceUuid,
  onRetrieve,
}: ReaderProps & { onRetrieve: () => void }) {
  const { t } = useTranslation();
  const [offset, setOffset] = useState(0);
  const [attempt, setAttempt] = useState(0);
  const [result, setResult] = useState<{
    items: KnowledgeFileChunk[];
    total: number;
  } | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    setResult(null);
    setFailed(false);
    httpClient
      .getKnowledgeFileChunks(kbId, file.uuid, offset, {
        workspaceUuid,
        signal: controller.signal,
      })
      .then((rows) => {
        if (!controller.signal.aborted) setResult(rows);
      })
      .catch(() => {
        if (!controller.signal.aborted) setFailed(true);
      });
    return () => controller.abort();
  }, [file.uuid, file.status, kbId, workspaceUuid, offset, attempt]);
  return (
    <article className="mx-auto w-full max-w-4xl space-y-4 overflow-y-auto px-5 py-6 md:px-10">
      <h2 className="text-lg font-medium">{t('knowledge.documentExcerpts')}</h2>
      <p className="text-sm text-muted-foreground">
        {t('knowledge.originalUnavailable')}
      </p>
      {failed ? (
        <EntityLoadState error onRetry={() => setAttempt((n) => n + 1)} />
      ) : !result ? (
        <EntityLoadState />
      ) : (
        <>
          {result.items.map((item, i) => (
            <section key={item.id} className="space-y-1 border-s-2 ps-4">
              <h3 className="text-xs font-medium text-muted-foreground">
                {t('knowledge.passageNumber', { number: offset + i + 1 })}
              </h3>
              <p className="whitespace-pre-wrap break-words leading-relaxed">
                {item.document || item.metadata?.text}
              </p>
            </section>
          ))}
          {!result.items.length && (
            <p className="text-sm text-muted-foreground">
              {t('knowledge.passagesUnavailable')}
            </p>
          )}
          <div className="flex flex-wrap gap-2">
            {offset > 0 && (
              <Button
                size="sm"
                variant="outline"
                onClick={() => setOffset(Math.max(0, offset - 20))}
              >
                {t('common.previous')}
              </Button>
            )}
            {(result.total < 0
              ? result.items.length === 20
              : offset + result.items.length < result.total) && (
              <Button
                size="sm"
                variant="outline"
                onClick={() => setOffset(offset + 20)}
              >
                {t('common.next')}
              </Button>
            )}
            <Button size="sm" variant="outline" onClick={onRetrieve}>
              {t('knowledge.retrieve')}
            </Button>
          </div>
        </>
      )}
    </article>
  );
}
export default function DocumentReader(
  props: ReaderProps & { onRetrieve: () => void },
) {
  const [originalMissing, setOriginalMissing] = useState(false);
  const markOriginalMissing = useCallback(() => setOriginalMissing(true), []);
  if (props.file.artifact_id && !originalMissing)
    return <OriginalReader {...props} onMissing={markOriginalMissing} />;
  return <ChunkReader {...props} />;
}
