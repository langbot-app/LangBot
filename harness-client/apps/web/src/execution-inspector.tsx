import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { AssociatedMessage } from '@langbot-harness/core/conversations';
import type { InspectorExecutionRequest } from '@langbot-harness/core/rpc-transport';
import type { BindingSession } from './binding-client';

const sections = ['overview', 'inputs', 'outputs', 'deliveries', 'conversation', 'events', 'llm_calls', 'tool_calls', 'errors'] as const;
type Section = NonNullable<InspectorExecutionRequest['section']>;
type DetailPage = { items: unknown[]; has_more: boolean; next_offset: number };
type Trace = { run?: { run_id?: string; status?: string }; row?: { duration_ms?: number }; pages?: Partial<Record<Section, DetailPage>> };
type Result = { detail: Trace } | { error: 'sessionExpired' | 'unavailable' | 'tooLarge' | 'loadError' };

export function ExecutionInspector({ message, session, onClose }: {
  message: AssociatedMessage; session: BindingSession; onClose: () => void;
}) {
  const { t } = useTranslation(undefined, { keyPrefix: 'inspector' });
  const dialog = useRef<HTMLDialogElement>(null);
  const [section, setSection] = useState<Section>('overview');
  const [offsets, setOffsets] = useState([0]);
  const [limit, setLimit] = useState(10);
  const [retry, setRetry] = useState(0);
  const [result, setResult] = useState<Result>();
  const offset = offsets[offsets.length - 1];

  useEffect(() => {
    const node = dialog.current;
    node?.showModal();
    return () => node?.close();
  }, []);

  useEffect(() => {
    const abort = new AbortController();
    if (message.execution) void session.getExecutionDetail({
      execution_id: message.execution.id, workspace_uuid: message.workspaceUuid,
      processor_uuid: message.processorUuid, conversation_id: message.conversationId, section, offset, limit,
    }, abort.signal).then(({ status, body }) => {
      if (abort.signal.aborted) return;
      if (status === 200 && typeof body === 'object' && body !== null) setResult({ detail: body as Trace });
      else setResult({ error: status === 401 ? 'sessionExpired' : status === 403 || status === 404
        ? 'unavailable' : status === 413 ? 'tooLarge' : 'loadError' });
    }).catch(() => { if (!abort.signal.aborted) setResult({ error: 'loadError' }); });
    return () => abort.abort();
  }, [message, session, section, offset, limit, retry]);

  const detail = result && 'detail' in result ? result.detail : undefined;
  const error = result && 'error' in result ? result.error : undefined;
  const page = detail?.pages?.[section];
  const change = (update: () => void) => { setResult(undefined); update(); };
  return <dialog ref={dialog} className="execution-inspector" aria-labelledby="inspector-title"
    onCancel={event => { event.preventDefault(); onClose(); }}>
    <header><h2 id="inspector-title">{t('title')}</h2><button type="button" className="button secondary" onClick={onClose}>{t('close')}</button></header>
    <label htmlFor="inspector-section">{t('section')}</label>
    <select id="inspector-section" value={section} onChange={event => {
      const next = event.target.value as Section;
      change(() => { setSection(next); setOffsets([0]); });
    }}>{sections.map(value => <option key={value} value={value}>{t(value)}</option>)}</select>
    <label htmlFor="inspector-page-size">{t('pageSize')}</label>
    <select id="inspector-page-size" value={limit} onChange={event => {
      const next = Number(event.target.value);
      change(() => { setLimit(next); setOffsets([0]); });
    }}>{[1, 5, 10, 25, 50].map(size => <option key={size} value={size}>{size}</option>)}</select>
    {!result && <p role="status">{t('loading')}</p>}
    {error && <><p role="alert">{t(error)}</p>
      {(error === 'loadError' || (error === 'tooLarge' && limit > 1)) && <button type="button" className="button secondary"
        onClick={() => change(() => {
          if (error === 'tooLarge') { setLimit(1); setOffsets([0]); }
          else setRetry(n => n + 1);
        })}>
        {t(error === 'tooLarge' ? 'retrySmaller' : 'retry')}</button>}</>}
    {detail && <>
      <dl className="inspector-run"><dt>{t('runId')}</dt><dd>{detail.run?.run_id}</dd>
        <dt>{t('status')}</dt><dd>{detail.run?.status}</dd>
        {typeof detail.row?.duration_ms === 'number' && <><dt>{t('duration')}</dt><dd>{detail.row.duration_ms} ms</dd></>}
      </dl>
      {(section === 'overview' ? sections.filter(key => detail.pages?.[key]) : [section]).map(key => {
        const items = detail.pages?.[key]?.items;
        return <section key={key}><h3>{t(key)}</h3>{items?.length
          ? <pre>{JSON.stringify(items, null, 2)}</pre> : <p>{t('empty')}</p>}</section>;
      })}
      {page && <nav className="inspector-pages" aria-label={t('pagination')}>
        <button type="button" className="button secondary" disabled={offsets.length < 2}
          onClick={() => change(() => setOffsets(rows => rows.slice(0, -1)))}>{t('previous')}</button>
        {page.items.length > 0 && <span>{t('range', { start: offset + 1, end: offset + page.items.length })}</span>}
        <button type="button" className="button secondary" disabled={!page.has_more || page.next_offset <= offset || page.next_offset > 10000}
          onClick={() => change(() => setOffsets(rows => [...rows, page.next_offset]))}>{t('next')}</button>
      </nav>}
    </>}
  </dialog>;
}
