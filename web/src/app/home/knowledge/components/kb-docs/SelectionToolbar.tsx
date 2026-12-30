import { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { Editor } from '@tiptap/core';
import { useEditorState } from '@tiptap/react';
import { BubbleMenu } from '@tiptap/react/menus';
import {
  Bold,
  Check,
  Code,
  Heading2,
  Italic,
  Link2,
  List,
  Quote,
  Strikethrough,
  Unlink,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';

const tools = [
  {
    key: 'heading2',
    Icon: Heading2,
    mark: 'heading',
    attrs: { level: 2 },
    run: (e: Editor) => e.commands.toggleHeading({ level: 2 }),
  },
  {
    key: 'list',
    Icon: List,
    mark: 'bulletList',
    run: (e: Editor) => e.commands.toggleBulletList(),
  },
  {
    key: 'quote',
    Icon: Quote,
    mark: 'blockquote',
    run: (e: Editor) => e.commands.toggleBlockquote(),
  },
  {
    key: 'bold',
    Icon: Bold,
    mark: 'bold',
    run: (e: Editor) => e.commands.toggleBold(),
  },
  {
    key: 'italic',
    Icon: Italic,
    mark: 'italic',
    run: (e: Editor) => e.commands.toggleItalic(),
  },
  {
    key: 'strike',
    Icon: Strikethrough,
    mark: 'strike',
    run: (e: Editor) => e.commands.toggleStrike(),
  },
  {
    key: 'inlineCode',
    Icon: Code,
    mark: 'code',
    run: (e: Editor) => e.commands.toggleCode(),
  },
  { key: 'link', Icon: Link2, mark: 'link' },
];

export default function SelectionToolbar({
  editor,
  scrollTarget,
}: {
  editor: Editor;
  scrollTarget?: HTMLElement;
}) {
  const { t } = useTranslation();
  const [url, setUrl] = useState<string | null>(null);
  const options = useMemo(
    () => ({
      scrollTarget,
      offset: 9,
      shift: { padding: 8 },
      onHide: () => setUrl(null),
    }),
    [scrollTarget],
  );
  const active = useEditorState({
    editor,
    selector: ({ editor }) =>
      tools.map((tool) => editor.isActive(tool.mark, tool.attrs)),
  });
  const editingLink = url !== null;
  useEffect(() => {
    editor.commands.setMeta('kb-format', 'updatePosition');
  }, [editor, editingLink]);

  function closeLink() {
    setUrl(null);
    editor.view.focus();
  }
  return (
    <BubbleMenu
      editor={editor}
      pluginKey="kb-format"
      updateDelay={70}
      options={options}
      className="z-40 rounded-(--lb-radius-card) border border-(--lb-popup-border) bg-popover p-1 text-popover-foreground shadow-(--lb-shadow-popup)"
    >
      {url === null ? (
        <div
          role="toolbar"
          aria-label={t('knowledge.editor.format')}
          className="flex items-center gap-px"
        >
          {tools.map(({ key, Icon, run }, index) => {
            const label = t(`knowledge.editor.${key}`);
            return (
              <div
                key={key}
                className={key === 'bold' ? 'ms-1 border-s ps-1' : undefined}
              >
                <Tooltip>
                  <TooltipTrigger asChild>
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon"
                      className="size-8 aria-pressed:bg-(--lb-selection) aria-pressed:text-(--lb-link)"
                      aria-label={label}
                      aria-pressed={active[index]}
                      onMouseDown={(event) => event.preventDefault()}
                      onClick={() => {
                        if (!run) {
                          setUrl(editor.getAttributes('link').href ?? '');
                          return;
                        }
                        editor.view.focus();
                        run(editor);
                      }}
                    >
                      <Icon className="size-4" />
                    </Button>
                  </TooltipTrigger>
                  <TooltipContent sideOffset={6}>{label}</TooltipContent>
                </Tooltip>
              </div>
            );
          })}
        </div>
      ) : (
        <form
          className="flex items-center gap-1"
          onKeyDown={(event) => {
            if (event.key === 'Escape') {
              event.preventDefault();
              event.stopPropagation();
              closeLink();
            }
          }}
          onBlur={(event) => {
            if (
              !event.currentTarget.contains(event.relatedTarget) &&
              event.relatedTarget !== editor.view.dom
            )
              editor.commands.setMeta('kb-format', 'hide');
          }}
          onSubmit={(event) => {
            event.preventDefault();
            if (editor.commands.setLink({ href: url.trim() })) closeLink();
          }}
        >
          <Link2 className="ms-2 size-4 text-muted-foreground" />
          <input
            autoFocus
            className="w-44 min-w-0 bg-transparent px-1 text-sm outline-none"
            value={url}
            placeholder={t('knowledge.editor.linkUrl')}
            aria-label={t('knowledge.editor.linkUrl')}
            onChange={(e) => setUrl(e.target.value)}
          />
          {editor.isActive('link') && (
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="size-8"
              aria-label={t('knowledge.editor.removeLink')}
              onClick={() => {
                editor.commands.unsetLink();
                closeLink();
              }}
            >
              <Unlink />
            </Button>
          )}
          <Button
            type="submit"
            size="icon"
            variant="ghost"
            className="size-8"
            aria-label={t('common.confirm')}
            disabled={
              !url.trim() || !editor.can().setLink({ href: url.trim() })
            }
          >
            <Check />
          </Button>
        </form>
      )}
    </BubbleMenu>
  );
}
