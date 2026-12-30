import {
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useRef,
  useState,
  type KeyboardEvent,
  type Ref,
} from 'react';
import { EditorContent, useEditor, useEditorState } from '@tiptap/react';
import { BubbleMenu } from '@tiptap/react/menus';
import type { ChainedCommands, Editor, JSONContent } from '@tiptap/core';
import { Markdown } from '@tiptap/markdown';
import { StarterKit } from '@tiptap/starter-kit';
import { TableKit } from '@tiptap/extension-table';
import {
  Heading1,
  Heading2,
  ImagePlus,
  List,
  ListOrdered,
  Pilcrow,
  Quote,
  SquareCode,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import EntityLoadState from '@/components/EntityLoadState';
import SelectionToolbar from './SelectionToolbar';
import { restorePosition, type ReadingPosition } from './DocumentCanvas';
import { EditorImage, imageMarkdown, type InsertedImage } from './EditorImage';

type ReadingRange = { from: number; to: number };

export type MarkdownEditorHandle = {
  focus: () => void;
  insertImages: (
    images: InsertedImage[],
    point?: { left: number; top: number },
    text?: string,
  ) => void;
};

type Props = {
  ref?: Ref<MarkdownEditorHandle>;
  onPickImages: () => void;
  value: string;
  disabled: boolean;
  source: boolean;
  autoFocus?: boolean;
  position?: ReadingPosition;
  focusPoint?: {
    x: number;
    y: number;
    range?: ReadingRange;
    sourceOffset?: number;
  };
  onChange: (value: string) => void;
  onSourceChange: (source: boolean) => void;
  onSourceRequiredChange?: (required: boolean) => void;
  onExit?: () => void;
};

// Reading view offsets count characters. TipTap also counts the opening and closing
// boundaries of each block, so translate both ends before restoring a drag selection.
function restoreSelection(editor: Editor, range: ReadingRange) {
  let offset = 0;
  let from: number | undefined;
  let to: number | undefined;
  editor.state.doc.descendants((node, pos) => {
    if (to !== undefined) return false;
    if (!node.isText) return;
    const end = offset + node.nodeSize;
    if (from === undefined && range.from < end)
      from = pos + range.from - offset;
    if (range.to <= end) to = pos + range.to - offset;
    offset = end;
  });
  if (from !== undefined && to !== undefined && from < to)
    editor.commands.setTextSelection({ from, to });
}

// TipTap column-aligns Markdown tables and pads them with blank lines.
// Keep other syntax (references, HTML, front matter) in source mode if it would change.
function comparableMarkdown(text: string) {
  return text
    .replace(/\r\n/g, '\n')
    .trimEnd()
    .replace(/\n{3,}(?=\|)/g, '\n\n')
    .replace(/\|\n{3,}/g, '|\n\n')
    .replace(/^\|.*\|$/gm, (line) =>
      line.replace(/ *\| */g, '|').replace(/(?<=\|:?)---+(?=:?\|)/g, '---'),
    );
}

function loadMarkdown(editor: Editor, value: string) {
  if (/<[a-z!/][^>]*>/i.test(value)) return false;
  try {
    editor
      .chain()
      .setMeta('addToHistory', false)
      .setContent(value, {
        contentType: 'markdown',
        emitUpdate: false,
      })
      .run();
    return (
      comparableMarkdown(editor.getMarkdown()) === comparableMarkdown(value)
    );
  } catch {
    return false;
  }
}

const blocks = [
  {
    key: 'paragraph',
    Icon: Pilcrow,
    run: (chain: ChainedCommands) => chain.setParagraph(),
  },
  {
    key: 'heading1',
    Icon: Heading1,
    run: (chain: ChainedCommands) => chain.setHeading({ level: 1 }),
  },
  {
    key: 'heading2',
    Icon: Heading2,
    run: (chain: ChainedCommands) => chain.setHeading({ level: 2 }),
  },
  {
    key: 'list',
    Icon: List,
    run: (chain: ChainedCommands) => chain.toggleBulletList(),
  },
  {
    key: 'orderedList',
    Icon: ListOrdered,
    run: (chain: ChainedCommands) => chain.toggleOrderedList(),
  },
  {
    key: 'quote',
    Icon: Quote,
    run: (chain: ChainedCommands) => chain.toggleBlockquote(),
  },
  {
    key: 'codeBlock',
    Icon: SquareCode,
    run: (chain: ChainedCommands) => chain.setCodeBlock(),
  },
  {
    key: 'insertImage',
    Icon: ImagePlus,
  },
];

function slashCommand(editor: Editor) {
  const { empty, $from } = editor.state.selection;
  if (!empty || $from.depth !== 1 || $from.parent.type.name !== 'paragraph')
    return '';
  const text = $from.parent.textContent;
  return $from.parentOffset === text.length && /^\/[^\s/]*$/.test(text)
    ? text
    : '';
}

function RichEditor({
  editor,
  onExit,
  onPickImages,
}: {
  editor: Editor;
  onExit?: () => void;
  onPickImages: () => void;
}) {
  const { t } = useTranslation();
  const [index, setIndex] = useState(0);
  const [dismissed, setDismissed] = useState(false);
  const currentOption = useRef<HTMLButtonElement>(null);
  const scrollTarget =
    editor.view.dom.closest<HTMLElement>('[data-kb-scroll]') ?? undefined;
  const { empty, slash } = useEditorState({
    editor,
    selector: ({ editor }) => ({
      empty: editor.isEmpty,
      slash: slashCommand(editor),
    }),
  });
  const query = slash.slice(1).toLowerCase();
  const matches = blocks.filter(
    ({ key }) =>
      key.toLowerCase().includes(query) ||
      t(`knowledge.editor.${key}`).toLowerCase().includes(query),
  );
  const open = !!slash && !dismissed && matches.length > 0;
  const active = Math.min(matches.length - 1, index);
  useEffect(() => {
    setDismissed(false);
    setIndex(0);
  }, [slash]);
  useLayoutEffect(() => {
    if (open) currentOption.current?.scrollIntoView({ block: 'nearest' });
  }, [active, open]);
  useLayoutEffect(() => {
    if (open) editor.commands.setMeta('kb-slash', 'updatePosition');
  }, [editor, open, matches.length]);

  function execute(command: (typeof blocks)[number]) {
    const to = editor.state.selection.from;
    editor.view.focus();
    const chain = editor.chain().deleteRange({ from: to - slash.length, to });
    if (command.run) command.run(chain).run();
    else {
      chain.run();
      onPickImages();
    }
  }

  function keyDown(event: KeyboardEvent) {
    if (
      event.nativeEvent.isComposing ||
      editor.view.composing ||
      event.target instanceof HTMLInputElement
    )
      return;
    if (
      open &&
      ['ArrowDown', 'ArrowUp', 'Enter', 'Escape'].includes(event.key)
    ) {
      event.preventDefault();
      event.stopPropagation();
      if (event.key === 'Escape') setDismissed(true);
      else if (event.key === 'Enter') execute(matches[active]);
      else
        setIndex(
          (active + (event.key === 'ArrowDown' ? 1 : -1) + matches.length) %
            matches.length,
        );
    } else if (event.key === 'Escape') {
      event.stopPropagation();
      event.preventDefault();
      if (!editor.state.selection.empty)
        editor.commands.setTextSelection(editor.state.selection.to);
      else onExit?.();
    }
  }

  return (
    <div className="relative flex flex-1 flex-col" onKeyDownCapture={keyDown}>
      {empty && editor.isActive('paragraph') && (
        <span
          aria-hidden="true"
          className="kb-body-text pointer-events-none absolute inset-x-0 top-0 text-muted-foreground/70"
        >
          {t('knowledge.editor.placeholder')}
        </span>
      )}
      <EditorContent className="flex flex-1 flex-col" editor={editor} />
      <SelectionToolbar editor={editor} scrollTarget={scrollTarget} />
      {/* Keep the plugin registered. Re-registering for every slash races
          TipTap's deferred removal of the previous menu element. */}
      <BubbleMenu
        editor={editor}
        pluginKey="kb-slash"
        updateDelay={0}
        shouldShow={({ view }) => view.hasFocus() && !!slashCommand(editor)}
        options={{
          placement: 'bottom-start',
          scrollTarget,
          shift: { padding: 8 },
          offset: 6,
        }}
        className="empty:hidden z-40 max-h-[min(320px,42dvh)] min-w-52 overflow-y-auto rounded-(--lb-radius-card) border border-(--lb-popup-border) bg-popover p-1 text-popover-foreground shadow-(--lb-shadow-popup)"
      >
        {open && (
          <div role="listbox" aria-label={t('knowledge.editor.commands')}>
            {matches.map((command, i) => (
              <button
                key={command.key}
                type="button"
                ref={i === active ? currentOption : null}
                role="option"
                tabIndex={-1}
                aria-selected={i === active}
                className="flex h-9 w-full cursor-pointer items-center gap-3 rounded-lg px-2.5 text-start text-sm aria-selected:bg-accent"
                onMouseMove={() => setIndex(i)}
                onMouseDown={(event) => event.preventDefault()}
                onClick={() => execute(command)}
              >
                <command.Icon className="size-4 text-muted-foreground" />
                {t(`knowledge.editor.${command.key}`)}
              </button>
            ))}
          </div>
        )}
      </BubbleMenu>
    </div>
  );
}

export default function MarkdownEditor({
  ref,
  onPickImages,
  value,
  disabled,
  onChange,
  source,
  autoFocus,
  position,
  focusPoint,
  onSourceChange,
  onSourceRequiredChange,
  onExit,
}: Props) {
  const { t } = useTranslation();
  const [ready, setReady] = useState(false);
  const [required, setRequired] = useState(false);
  const textarea = useRef<HTMLTextAreaElement>(null);
  const pendingFocus = useRef(autoFocus || !!focusPoint);
  const initialPoint = useRef(focusPoint);
  const label = t('knowledge.editor.body');
  const editor = useEditor({
    extensions: [
      StarterKit.configure({
        link: { openOnClick: false },
        underline: false,
        trailingNode: false,
      }),
      TableKit,
      EditorImage,
      Markdown,
    ],
    editorProps: {
      attributes: {
        role: 'textbox',
        // Retain keyboard focus when image uploads temporarily disable editing.
        tabindex: '0',
        'aria-multiline': 'true',
        'aria-label': label,
        class: 'markdown-body min-h-56 flex-1 outline-none',
      },
    },
    onUpdate: ({ editor }) => onChange(editor.getMarkdown()),
    onCreate: () => setReady(true),
  });

  useEffect(() => {
    editor?.setEditable(!disabled, false);
  }, [editor, disabled]);
  function focus() {
    if (source && textarea.current)
      textarea.current.focus({ preventScroll: true });
    else if (ready && editor) editor.view.focus();
    else pendingFocus.current = true;
  }
  useImperativeHandle(ref, () => ({
    focus,
    insertImages(images, point, text = '') {
      if (source && textarea.current) {
        const field = textarea.current;
        field.setRangeText(
          text + images.map(imageMarkdown).join('\n\n'),
          field.selectionStart,
          field.selectionEnd,
          'end',
        );
        onChange(field.value);
        field.focus({ preventScroll: true });
      } else if (editor && !editor.isDestroyed) {
        const { from, to } = editor.state.selection;
        const target = point ? editor.view.posAtCoords(point)?.pos : undefined;
        const nodes: JSONContent[] = [];
        text.split(/\r\n?|\n/).forEach((line, index) => {
          if (index) nodes.push({ type: 'hardBreak' });
          if (line) nodes.push({ type: 'text', text: line });
        });
        nodes.push(...images.map((attrs) => ({ type: 'image', attrs })));
        editor
          .chain()
          .insertContentAt(target ?? { from, to }, nodes)
          .focus()
          .run();
      }
    },
  }));

  // Only reload on a mode change. Replacing the document on each keystroke loses its selection.
  useLayoutEffect(() => {
    if (!editor || !ready) return;
    if (!source && !loadMarkdown(editor, value)) {
      setRequired(true);
      onSourceRequiredChange?.(true);
      onSourceChange(true);
      return;
    }
    const viewport = (
      source ? textarea.current : editor.view.dom
    )?.closest<HTMLElement>('[data-kb-scroll]');
    if (viewport)
      restorePosition(viewport, position, source ? 'source' : 'text');
    if (pendingFocus.current || autoFocus) {
      if (source && initialPoint.current?.sourceOffset !== undefined) {
        const offset = initialPoint.current.sourceOffset;
        textarea.current?.setSelectionRange(offset, offset);
      }
      if (!source && initialPoint.current?.range) {
        restoreSelection(editor, initialPoint.current.range);
      } else if (!source && initialPoint.current) {
        const { x: left, y: top } = initialPoint.current;
        const point = editor.view.posAtCoords({ left, top });
        if (point) editor.commands.setTextSelection(point.pos);
      }
      initialPoint.current = undefined;
      pendingFocus.current = false;
      focus();
      // A mode change may complete while its menu is still releasing focus.
      const frame = requestAnimationFrame(() => {
        if (document.activeElement === document.body) focus();
      });
      return () => cancelAnimationFrame(frame);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [editor, ready, source]);

  return (
    <div className="kb-editor flex flex-col">
      {required && (
        <p className="mb-4 text-sm text-muted-foreground">
          {t('knowledge.editor.sourceRequired')}
        </p>
      )}
      {source ? (
        <textarea
          ref={textarea}
          aria-label={label}
          readOnly={disabled}
          value={value}
          spellCheck={false}
          className="block min-h-[45dvh] w-full flex-1 resize-none border-0 bg-transparent p-0 font-mono text-[15px] leading-[1.85] outline-none [field-sizing:content]"
          onKeyDown={(event) => {
            if (event.key === 'Escape' && !event.nativeEvent.isComposing)
              onExit?.();
          }}
          onChange={(event) => {
            if (required) {
              setRequired(false);
              onSourceRequiredChange?.(false);
            }
            onChange(event.target.value);
          }}
        />
      ) : ready && editor ? (
        <RichEditor
          editor={editor}
          onExit={onExit}
          onPickImages={onPickImages}
        />
      ) : (
        <EntityLoadState />
      )}
    </div>
  );
}
