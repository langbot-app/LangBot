import type { DataLink } from './ports';

/** Lines of one variable share a net: its colour and its path. */
export const netOf = (link: Pick<DataLink, 'source' | 'key'>) =>
  `${link.source}:${link.key}`;

/** Apart from the green of a run and the grey of the execution order. */
const COLORS = [
  '#2563eb',
  '#ea580c',
  '#9333ea',
  '#0891b2',
  '#db2777',
  '#ca8a04',
  '#dc2626',
  '#4f46e5',
];

/** A colour per variable. Ones used by the same steps never look alike. */
export function netColors(links: DataLink[]): Map<string, string> {
  const colors = new Map<string, string>();
  for (const link of links) {
    const net = netOf(link);
    if (!colors.has(net)) colors.set(net, COLORS[colors.size % COLORS.length]);
  }
  return colors;
}
