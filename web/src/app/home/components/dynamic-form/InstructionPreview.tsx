import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';

// Plain formatting only. Keep link labels, never mount links, images or raw HTML.
const formatting = [
  'p',
  'br',
  'hr',
  'strong',
  'em',
  'del',
  'code',
  'pre',
  'blockquote',
  'h1',
  'h2',
  'h3',
  'h4',
  'h5',
  'h6',
  'ul',
  'ol',
  'li',
  'table',
  'thead',
  'tbody',
  'tr',
  'th',
  'td',
];

export default function InstructionPreview({ value }: { value: string }) {
  return (
    <div className="space-y-2 [&_blockquote]:border-l-2 [&_blockquote]:pl-3 [&_blockquote]:text-muted-foreground [&_code]:rounded [&_code]:bg-muted [&_code]:px-1 [&_h1]:text-xl [&_h2]:text-lg [&_li]:ml-5 [&_ol]:list-decimal [&_pre]:overflow-x-auto [&_pre]:rounded-md [&_pre]:bg-muted [&_pre]:p-2 [&_td]:border [&_td]:p-2 [&_th]:border [&_th]:p-2 [&_ul]:list-disc [&_:is(h1,h2,h3,h4,h5,h6)]:font-semibold">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        skipHtml
        allowedElements={formatting}
        unwrapDisallowed
      >
        {value}
      </ReactMarkdown>
    </div>
  );
}
