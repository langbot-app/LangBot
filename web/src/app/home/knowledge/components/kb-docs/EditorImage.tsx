import { Node } from '@tiptap/core';
import { NodeViewWrapper, ReactNodeViewRenderer } from '@tiptap/react';
import KnowledgeImage, { isKnowledgeImage } from './KnowledgeImage';

export type InsertedImage = { src: string; alt: string };

export function imageMarkdown({ src, alt }: InsertedImage) {
  return '![' + alt.replace(/[\\[\]]/g, '\\$&') + '](' + src + ')';
}

// Only KnowledgeImage resolves the URL. The ProseMirror clipboard and the
// temporary DOM created during parsing must never fetch it themselves.
export const EditorImage = Node.create({
  name: 'image',
  inline: true,
  group: 'inline',
  atom: true,
  addAttributes: () => ({
    src: { default: '', parseHTML: () => null },
    alt: { default: '', parseHTML: () => null },
    original: { default: null, rendered: false, parseHTML: () => null },
  }),
  parseMarkdown: (token, helpers) =>
    helpers.createNode('image', {
      src: token.href,
      alt: token.text ?? '',
      // Preserve the original escaping and optional title on a round trip.
      original: token.raw,
    }),
  renderMarkdown: ({ attrs }) =>
    attrs?.original ??
    imageMarkdown({ src: attrs?.src, alt: attrs?.alt ?? '' }),
  parseHTML: () => [
    {
      tag: 'span[data-kb-image]',
      getAttrs: (el) => {
        const src = el.dataset.kbImage;
        if (!src || !isKnowledgeImage(src)) return false;
        return { src, alt: el.textContent ?? '' };
      },
    },
  ],
  renderHTML: ({ node }) => [
    'span',
    { 'data-kb-image': node.attrs.src },
    node.attrs.alt,
  ],
  addNodeView() {
    return ReactNodeViewRenderer(({ node }) => (
      <NodeViewWrapper as="span" contentEditable={false}>
        <KnowledgeImage src={node.attrs.src} alt={node.attrs.alt} />
      </NodeViewWrapper>
    ));
  },
});
