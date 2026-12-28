import type { WorkflowIssue } from '@/app/infra/entities/api';
import { netOf } from './nets';
import type { DataLink } from './ports';

interface CardLinks {
  outgoing: DataLink[];
  inputs: Map<string, Set<string>>;
  neighbors: Set<string>;
}

/** Index one link snapshot, retaining template order (including repeated outputs). */
export function indexCardLinks(links: DataLink[]) {
  const cards = new Map<string, CardLinks>();
  const card = (id: string) => {
    let row = cards.get(id);
    if (!row) {
      row = { outgoing: [], inputs: new Map(), neighbors: new Set() };
      cards.set(id, row);
    }
    return row;
  };
  for (const link of links) {
    const source = card(link.source);
    const target = card(link.target);
    source.outgoing.push(link);
    source.neighbors.add(link.target);
    target.neighbors.add(link.source);
    let nets = target.inputs.get(link.field);
    if (!nets) target.inputs.set(link.field, (nets = new Set()));
    nets.add(netOf(link));
  }
  return cards;
}

export function indexCardIssues(issues: WorkflowIssue[]) {
  const cards = new Map<
    string,
    { error: WorkflowIssue[]; warning: WorkflowIssue[] }
  >();
  for (const issue of issues) {
    if (issue.node_id === undefined) continue;
    let row = cards.get(issue.node_id);
    if (!row) {
      row = { error: [], warning: [] };
      cards.set(issue.node_id, row);
    }
    if (issue.severity === 'error') row.error.push(issue);
    else if (issue.severity === 'warning') row.warning.push(issue);
  }
  return cards;
}
