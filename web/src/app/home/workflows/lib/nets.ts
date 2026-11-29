import type { DataLink } from './ports';

/** Lines of one variable share a net: its colour and its path. */
export const netOf = (link: Pick<DataLink, 'source' | 'key'>) =>
  `${link.source}:${link.key}`;

/** Apart from the green of a run and the grey of the execution order; themed in global.css. */
const COLORS = [1, 2, 3, 4, 5, 6, 7, 8].map(
  (index) => `var(--workflow-line-${index})`,
);

/** A colour per variable. Ones used by the same steps never look alike. */
export function netColors(links: DataLink[]): Map<string, string> {
  const colors = new Map<string, string>();
  for (const link of links) {
    const net = netOf(link);
    if (!colors.has(net)) colors.set(net, COLORS[colors.size % COLORS.length]);
  }
  return colors;
}
