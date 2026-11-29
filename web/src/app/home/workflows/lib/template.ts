/** A template is plain text with `{{ step.key }}` references shown as chips. */
export type TemplateSegment =
  { kind: 'text'; text: string } | { kind: 'ref'; path: string };

const REF =
  /\{\{\s*([\p{L}_][\p{L}\p{M}\p{N}_]*(?:\.[\p{L}\p{M}\p{N}_]+)+)\s*\}\}/gu;

/** Characters a value's name may have. */
export const cleanName = (name: string) =>
  name.replace(/[^\p{L}\p{M}\p{N}_]/gu, '').replace(/^\p{N}+/u, '');

export function parseTemplate(value: string): TemplateSegment[] {
  const segments: TemplateSegment[] = [];
  let last = 0;
  for (const match of value.matchAll(REF)) {
    if (match.index! > last) {
      segments.push({ kind: 'text', text: value.slice(last, match.index) });
    }
    segments.push({ kind: 'ref', path: match[1] });
    last = match.index! + match[0].length;
  }
  if (last < value.length) {
    segments.push({ kind: 'text', text: value.slice(last) });
  }
  return segments;
}

export const refToken = (path: string) => `{{ ${path} }}`;

/** The path of a template that is one reference and nothing else. */
export function singleRef(value: unknown): string | null {
  if (typeof value !== 'string') return null;
  const segments = parseTemplate(value.trim());
  return segments.length === 1 && segments[0].kind === 'ref'
    ? segments[0].path
    : null;
}

/** Paths referenced by a template, e.g. `llm_1.text`. */
export function templateRefs(value: string): string[] {
  return [...value.matchAll(REF)].map((match) => match[1]);
}
