import { useState } from 'react';
import { ArrowRight, Loader2, Search } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { useTranslation } from 'react-i18next';
import type {
  KnowledgeBaseFile,
  RetrieveResult,
} from '@/app/infra/entities/api';
import { knowledgeErrorMessage } from '../../knowledge-error';
import { DocumentMarkdown } from '../kb-docs/DocumentReader';

interface KBRetrieveGenericProps {
  disabled?: boolean;
  kbId: string;
  files?: KnowledgeBaseFile[];
  onOpenSource?: (fileId: string, page?: number, passage?: string) => void;
  showDistance?: boolean;
  retrieveFunction: (
    kbId: string,
    query: string,
  ) => Promise<{ results: RetrieveResult[] }>;
  getResultTitle?: (result: RetrieveResult) => string;
}

/**
 * Generic knowledge base retrieve component
 * Supports both builtin and external knowledge bases
 */
export default function KBRetrieveGeneric({
  kbId,
  disabled = false,
  retrieveFunction,
  getResultTitle,
  files = [],
  onOpenSource,
  showDistance = true,
}: KBRetrieveGenericProps) {
  const { t } = useTranslation();
  const [query, setQuery] = useState('');
  const [results, setResults] = useState<RetrieveResult[]>([]);
  const [searched, setSearched] = useState(false);
  const [loading, setLoading] = useState(false);
  const [failure, setFailure] = useState('');

  const handleRetrieve = async () => {
    if (disabled || loading || !query.trim()) return;

    setLoading(true);
    setFailure('');
    try {
      setResults([]);
      setSearched(false);
      const response = await retrieveFunction(kbId, query);
      if (!Array.isArray(response?.results)) {
        setFailure(t('common.loadFailed'));
        return;
      }
      setResults(response.results);
      setSearched(true);
    } catch (error) {
      const detail = knowledgeErrorMessage(error);
      setFailure(
        detail ? t('knowledge.retrieveError') + detail : t('common.loadFailed'),
      );
    } finally {
      setLoading(false);
    }
  };

  const getTitle = (result: RetrieveResult): string => {
    if (getResultTitle) {
      return getResultTitle(result);
    }
    // Default: use document_name from metadata, fallback to file_id or id
    return (
      (result.metadata.document_name as string) ||
      (result.metadata.file_id as string) ||
      result.id
    );
  };

  /**
   * Extract text content from the content array
   * The content array may contain multiple items with type 'text'
   */
  const extractTextFromContent = (result: RetrieveResult): string => {
    // First try to get content from the new format
    if (result.content && Array.isArray(result.content)) {
      const textParts = result.content
        .filter((item) => item.type === 'text' && item.text)
        .map((item) => item.text);

      if (textParts.length > 0) {
        return textParts.join('\n\n');
      }
    }

    return '';
  };

  return (
    <div className="space-y-4">
      <p className="text-sm leading-relaxed text-muted-foreground">
        {t('knowledge.page.retrieveDescription')}
      </p>
      <form
        className="flex flex-wrap items-center gap-2"
        onSubmit={(event) => {
          event.preventDefault();
          void handleRetrieve();
        }}
      >
        <Input
          className="min-w-0 flex-1 basis-40"
          aria-label={t('knowledge.queryPlaceholder')}
          disabled={disabled}
          value={query}
          onChange={(e) => {
            setQuery(e.target.value);
            setFailure('');
          }}
          placeholder={t('knowledge.queryPlaceholder')}
        />
        <Button type="submit" disabled={disabled || loading || !query.trim()}>
          {loading ? <Loader2 className="animate-spin" /> : <Search />}
          {t('knowledge.query')}
        </Button>
      </form>

      {failure && (
        <p role="alert" className="text-sm text-destructive wrap-anywhere">
          {failure}
        </p>
      )}

      <div aria-live="polite" className="space-y-6">
        {searched && results.length === 0 && !loading && (
          <p className="rounded-(--lb-radius-card) bg-muted px-5 py-8 text-center text-sm text-muted-foreground">
            {t('knowledge.noResults')}
          </p>
        )}

        {loading ? (
          <p className="text-muted-foreground">{t('common.loading')}</p>
        ) : (
          results.map((result) => {
            const source = files.find(
              (file) => file.uuid === result.metadata.file_id,
            );
            const title =
              source?.display_name || source?.file_name || getTitle(result);
            const page = result.metadata.page;
            return (
              <section key={result.id} className="min-w-0 space-y-3">
                <h3 className="flex min-w-0 flex-wrap items-center justify-between gap-2 text-sm font-medium">
                  {source && onOpenSource ? (
                    <button
                      type="button"
                      className="flex min-w-0 items-center gap-1.5 text-start wrap-anywhere text-(--lb-link) hover:underline"
                      title={title}
                      onClick={() =>
                        onOpenSource(
                          source.uuid,
                          source.artifact_id &&
                            /\.pdf$/i.test(source.file_name) &&
                            typeof page === 'number' &&
                            Number.isInteger(page) &&
                            page > 0
                            ? page
                            : undefined,
                          typeof result.metadata.text === 'string'
                            ? result.metadata.text
                            : extractTextFromContent(result),
                        )
                      }
                    >
                      {title}
                      <ArrowRight aria-hidden className="size-4 shrink-0" />
                    </button>
                  ) : (
                    <span className="truncate" title={title}>
                      {title}
                    </span>
                  )}
                  {showDistance && Number.isFinite(result.distance) && (
                    <span className="shrink-0 text-xs text-muted-foreground">
                      {t('knowledge.distance')}: {result.distance.toFixed(4)}
                    </span>
                  )}
                </h3>
                <div className="max-w-full overflow-auto text-sm wrap-anywhere">
                  <DocumentMarkdown
                    text={extractTextFromContent(result)}
                    files={files}
                    onSelect={onOpenSource}
                  />
                </div>
              </section>
            );
          })
        )}
      </div>
    </div>
  );
}
