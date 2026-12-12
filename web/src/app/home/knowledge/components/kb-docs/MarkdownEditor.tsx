import { useEffect, useState } from 'react';
import { EditorContent, useEditor } from '@tiptap/react';
import type { Editor } from '@tiptap/core';
import { Markdown } from '@tiptap/markdown';
import { StarterKit } from '@tiptap/starter-kit';
import { TableKit } from '@tiptap/extension-table';
import { Bold, Heading2, Italic, List } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import EntityLoadState from '@/components/EntityLoadState';
import { Button } from '@/components/ui/button';
import { Textarea } from '@/components/ui/textarea';

function loadRichText(editor: Editor, markdown: string) {
  // Source mode also covers HTML, which the reading view deliberately skips.
  if (/<[a-z!/][^>]*>/i.test(markdown)) return false;
  try {
    editor.commands.setContent(markdown, {
      contentType: 'markdown',
      emitUpdate: false,
    });
    const normalize = (text: string) =>
      text.replace(/\r\n/g, '\n').replace(/\n$/, '');
    return normalize(editor.getMarkdown()) === normalize(markdown);
  } catch {
    return false;
  }
}

export default function MarkdownEditor({
  value,
  disabled,
  onChange,
}: {
  value: string;
  disabled: boolean;
  onChange: (value: string) => void;
}) {
  const { t } = useTranslation();
  const [ready, setReady] = useState(false);
  const [source, setSource] = useState(false);
  const [sourceRequired, setSourceRequired] = useState(false);
  const label = t('knowledge.editor.body');
  const editor = useEditor({
    extensions: [
      StarterKit.configure({ link: { openOnClick: false }, underline: false }),
      TableKit,
      Markdown,
    ],
    content: '',
    editorProps: {
      attributes: {
        role: 'textbox',
        'aria-multiline': 'true',
        'aria-label': label,
        class: 'markdown-body min-h-56 outline-none',
      },
    },
    onCreate: ({ editor }) => {
      const required = !loadRichText(editor, value);
      setSourceRequired(required);
      setSource(required);
      setReady(true);
    },
    onUpdate: ({ editor }) => onChange(editor.getMarkdown()),
  });
  useEffect(() => {
    editor?.setEditable(!disabled, false);
  }, [editor, disabled]);

  function toggleMode() {
    if (!editor) return;
    if (source && !loadRichText(editor, value)) {
      setSourceRequired(true);
      return;
    }
    setSourceRequired(false);
    setSource(!source);
  }

  if (!ready || !editor) return <EntityLoadState />;

  const tools = [
    {
      Icon: Heading2,
      label: t('knowledge.editor.heading'),
      action: () => editor.commands.toggleHeading({ level: 2 }),
    },
    {
      Icon: Bold,
      label: t('knowledge.editor.bold'),
      action: () => editor.commands.toggleBold(),
    },
    {
      Icon: Italic,
      label: t('knowledge.editor.italic'),
      action: () => editor.commands.toggleItalic(),
    },
    {
      Icon: List,
      label: t('knowledge.editor.list'),
      action: () => editor.commands.toggleBulletList(),
    },
  ];

  return (
    <div className="mx-auto flex w-full max-w-4xl flex-col gap-3 px-5 py-4 md:px-10">
      <div className="flex flex-wrap items-center gap-1 border-b pb-2">
        {!source &&
          tools.map(({ Icon, label, action }) => (
            <Button
              type="button"
              key={label}
              variant="ghost"
              size="icon"
              className="size-8"
              disabled={!editor || disabled}
              title={label}
              aria-label={label}
              onMouseDown={(e) => e.preventDefault()}
              onClick={() => {
                editor.view.focus();
                action();
              }}
            >
              <Icon className="size-4" />
            </Button>
          ))}
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="ms-auto"
          disabled={!editor || disabled || (source && sourceRequired)}
          onClick={toggleMode}
        >
          {source ? t('knowledge.editor.richText') : 'Markdown'}
        </Button>
      </div>
      {sourceRequired && (
        <p className="text-xs text-muted-foreground">
          {t('knowledge.editor.sourceRequired')}
        </p>
      )}
      {source ? (
        <Textarea
          aria-label={label}
          className="min-h-56 font-mono"
          value={value}
          readOnly={disabled}
          onChange={(event) => {
            setSourceRequired(false);
            onChange(event.target.value);
          }}
        />
      ) : (
        <EditorContent editor={editor} />
      )}
    </div>
  );
}
