import EntityLoadState from '@/components/EntityLoadState';
import { useState, useEffect } from 'react';
import { httpClient } from '@/app/infra/http/HttpClient';
import { useTranslation } from 'react-i18next';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeRaw from 'rehype-raw';
import rehypeSanitize from 'rehype-sanitize';
import rehypeHighlight from 'rehype-highlight';
import rehypeSlug from 'rehype-slug';
import rehypeAutolinkHeadings from 'rehype-autolink-headings';
import { getAPILanguageCode } from '@/i18n/I18nProvider';
import '@/styles/github-markdown.css';
import styles from '@/app/home/plugins/plugins.module.css';
import { useAuthenticatedPluginAsset } from '@/hooks/useAuthenticatedPluginResource';

function AuthenticatedReadmeImage({
  author,
  name,
  filepath,
  alt,
  ...props
}: {
  author: string;
  name: string;
  filepath: string;
  alt?: string;
} & React.ImgHTMLAttributes<HTMLImageElement>) {
  const { url, error } = useAuthenticatedPluginAsset(author, name, filepath);
  if (error)
    return (
      <span className="text-sm text-muted-foreground">{alt || filepath}</span>
    );
  if (!url)
    return (
      <span className="inline-block h-6 w-24 animate-pulse rounded bg-muted" />
    );
  return (
    <img
      src={url}
      alt={alt || ''}
      className="max-w-full h-auto my-4"
      {...props}
    />
  );
}

function PluginReadmeImage({
  author,
  name,
  src,
  alt,
  ...props
}: {
  author: string;
  name: string;
  src?: string;
  alt?: string;
} & React.ImgHTMLAttributes<HTMLImageElement>) {
  const imageSrc = typeof src === 'string' ? src : '';
  if (!imageSrc || /^(https?:\/\/|data:)/i.test(imageSrc)) {
    return (
      <img
        src={imageSrc}
        alt={alt || ''}
        className="max-w-full h-auto my-4"
        {...props}
      />
    );
  }
  let filepath = imageSrc.replace(/^(\.\/|\/)+/, '');
  filepath = filepath.replace(/^assets\//, '');
  return (
    <AuthenticatedReadmeImage
      author={author}
      name={name}
      filepath={filepath}
      alt={alt}
      {...props}
    />
  );
}

export default function PluginReadme({
  pluginAuthor,
  pluginName,
}: {
  pluginAuthor: string;
  pluginName: string;
}) {
  const { t } = useTranslation();
  const [readme, setReadme] = useState<string>('');
  const [loadFailed, setLoadFailed] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [isLoadingReadme, setIsLoadingReadme] = useState(true);

  const language = getAPILanguageCode();

  useEffect(() => {
    // Fetch plugin README
    setLoadFailed(false);
    setIsLoadingReadme(true);
    httpClient
      .getPluginReadme(pluginAuthor, pluginName, language)
      .then((res) => {
        setReadme(res.readme);
      })
      .catch(() => {
        setLoadFailed(true);
        setReadme('');
      })
      .finally(() => {
        setIsLoadingReadme(false);
      });
  }, [pluginAuthor, pluginName, language, loadAttempt]);

  if (loadFailed)
    return (
      <EntityLoadState error onRetry={() => setLoadAttempt((n) => n + 1)} />
    );
  return (
    <div className="w-full min-w-0 overflow-x-auto">
      {isLoadingReadme ? (
        <EntityLoadState />
      ) : readme ? (
        <div
          className={`markdown-body ${styles.extensionReadme} mx-auto max-w-4xl py-3 wrap-anywhere [&_pre]:overflow-x-auto`}
        >
          <ReactMarkdown
            remarkPlugins={[remarkGfm]}
            rehypePlugins={[
              rehypeRaw,
              rehypeSanitize,
              rehypeHighlight,
              rehypeSlug,
              [
                rehypeAutolinkHeadings,
                {
                  behavior: 'wrap',
                  properties: {
                    className: ['anchor'],
                  },
                },
              ],
            ]}
            components={{
              ul: ({ children }) => <ul className="list-disc">{children}</ul>,
              ol: ({ children }) => (
                <ol className="list-decimal">{children}</ol>
              ),
              li: ({ children }) => <li className="ml-4">{children}</li>,
              img: ({ src, alt, ...props }) => (
                <PluginReadmeImage
                  author={pluginAuthor}
                  name={pluginName}
                  src={typeof src === 'string' ? src : undefined}
                  alt={alt}
                  {...props}
                />
              ),
            }}
          >
            {readme}
          </ReactMarkdown>
        </div>
      ) : (
        <div className="py-5 text-sm text-muted-foreground">
          {t('plugins.noReadme')}
        </div>
      )}
    </div>
  );
}
