import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { Link } from 'react-router-dom';
import { api } from '../api';
import { useStatus } from '../App';
import { AnswerTable } from '../parts';
import type { Application } from '../types';
import { Btn, Empty, PageHead, Pill, STATE_LABEL, STATE_TONE, Score, useAct } from '../ui';

const OWN_BROWSER = 'Opened in your own browser. Fill and submit it there, then press Mark submitted.';

type Skipped = { id: number; title: string; company: string; reason: string };
type LaunchAll = { queued: number; skipped: Skipped[]; held: number; cap: number };

export default function ApplyQueue() {
  const { data: status } = useStatus();
  const act = useAct('applications', 'status', 'matches');
  const [result, setResult] = useState<LaunchAll | null>(null);
  const { data: apps, isLoading } = useQuery({
    queryKey: ['applications', 'queue'],
    queryFn: () => api.get<Application[]>('/applications?scope=queue'),
    refetchInterval: 3000,
  });
  const automatable = apps?.some((a) => a.state !== 'needs_manual');
  // What "Launch all fills" would take: waiting, and not already with the worker.
  // The server decides; this mirrors its rules so the button counts what will launch.
  const idle = apps?.filter((a) => a.state === 'waiting' && !a.fill_task && !a.closed) ?? [];
  const byId = new Map((apps ?? []).map((a) => [a.id, a]));
  const taken = new Set<number>();
  const launchable = idle.filter((a) => {
    if (a.handled_before) return false;
    const twin = a.duplicate_of && byId.get(a.duplicate_of.id);
    if (a.duplicate_of && (!twin || twin.fill_task || twin.state !== 'waiting' || taken.has(twin.id))) return false;
    taken.add(a.id);
    return true;
  });
  const left = idle.length - launchable.length;
  const queued = apps?.filter((a) => a.fill_task?.state === 'queued').length ?? 0;
  const open = apps?.filter((a) => a.state === 'filling' || a.state === 'paused').length ?? 0;
  // The worker opens forms in batches: this many together, then no more until all are done.
  const batch = status?.worker.open_at_once ?? 10;
  const withWorker = open > 0 && queued > 0
    ? `${open} open in the worker, ${queued} queued. The worker opens up to ${batch} forms together, `
      + 'then waits until every one of them is submitted or closed before opening more.'
    : open > 0 ? `${open} open in the worker.`
    : queued > 0 ? `${queued} queued. The worker opens up to ${batch} forms together.` : '';

  const launchAll = async () => {
    const n = launchable.length;
    const ask = `Queue a fill for ${n === 1 ? 'the 1 waiting application' : `all ${n} waiting applications`}, best score first?\n\n`
      + `The worker opens ${batch} at a time and fills them. The next ${batch} open once every form of that batch `
      + 'is submitted or closed. It never submits: you review and submit each one.'
      + (left ? `\n\n${left} will be left out: handled before in job-ops, or a second listing of a job already in hand.` : '');
    if (!confirm(ask)) return;
    const out = await act(() => api.post<LaunchAll>('/applications/launch-all'));
    if (out) setResult(out);
  };

  return (
    <>
      <PageHead title="Apply queue"
                sub="Approved postings. Have the worker fill a form, or open it in your own browser. You review and submit.">
        {queued > 0 && (
          <Btn onAct={async () => {
            await act(() => api.post('/applications/cancel-queued'), 'Queued fills cancelled');
            setResult(null);
          }} title="Take back the fills the worker has not opened yet. Forms already open stay open.">
            Cancel queued fills ({queued})
          </Btn>
        )}
        {launchable.length > 0 && (
          <Btn kind="primary" onAct={launchAll}
               title={`Queue a fill for every waiting application. The worker opens them ${batch} at a time.`}>
            Launch all fills ({launchable.length})
          </Btn>
        )}
      </PageHead>
      {status && !status.worker.running && automatable && (
        <p className="notice warn" style={{ marginBottom: 14 }}>
          The apply worker is not running, so fills will wait. Start it on this machine
          with <code>python -m worker</code> from <code>apps/platform/backend</code>.
        </p>
      )}
      {result && (
        <div className={`notice ${result.skipped.length || result.held ? 'warn' : ''}`} style={{ marginBottom: 14 }}>
          <div className="spread" style={{ alignItems: 'center' }}>
            <span>
              <strong>{result.queued} {result.queued === 1 ? 'fill' : 'fills'} queued.</strong>
              {result.queued > 0 && ` The worker opens them ${batch} at a time, best score first. `
                + 'The next batch opens when every open form is submitted or closed.'}
              {result.held > 0 && ` ${result.held} left waiting: the daily cap of ${result.cap} has no room for more today.`}
            </span>
            <Btn small onClick={() => setResult(null)}>Hide</Btn>
          </div>
          {result.skipped.length > 0 && (
            <details open={result.skipped.length <= 5}>
              <summary>{result.skipped.length} skipped. Each can still be launched on its own.</summary>
              <ul>
                {result.skipped.map((s) => (
                  <li key={s.id}><strong>{s.title}</strong> at {s.company}: {s.reason}</li>
                ))}
              </ul>
            </details>
          )}
        </div>
      )}
      {withWorker && <p className="dim" style={{ marginBottom: 10 }}>{withWorker}</p>}
      {isLoading ? <p className="dim">Loading…</p> : !apps?.length ? (
        <Empty title="The queue is empty">Approve a match and it shows up here.</Empty>
      ) : (
        <div className="list">{apps.map((a) => <QueueItem key={a.id} app={a} />)}</div>
      )}
    </>
  );
}

function QueueItem({ app }: { app: Application }) {
  const act = useAct('applications', 'status', 'matches');
  const [open, setOpen] = useState(app.state === 'paused' || app.state === 'needs_manual');
  const queued = app.fill_task?.state === 'queued';
  return (
    <article className="card stack">
      <div className="spread">
        <div className="row grow" style={{ alignItems: 'flex-start' }}>
          <Score value={app.score} />
          <div className="grow">
            <h3><Link to={`/postings/${app.posting_id}`}>{app.title}</Link></h3>
            <div className="row dim">
              <strong>{app.company}</strong>
              <span>{app.ats_type}</span>
              <Pill tone={STATE_TONE[app.state]}>{queued ? 'Waiting for the worker' : STATE_LABEL[app.state]}</Pill>
              {app.closed && <Pill tone="bad">Posting closed</Pill>}
              {app.resume_variant && <span>Resume: {app.resume_variant}</span>}
              {(app.answer_count ?? 0) > 0 && (
                <span className="num">
                  {app.answer_count} fields
                  {app.flagged_count ? `, ${app.flagged_count} to review` : ''}
                  {app.unfilled_count ? `, ${app.unfilled_count} left for you` : ''}
                </span>
              )}
            </div>
          </div>
        </div>
        <div className="row">
          {(app.state === 'waiting' && !queued) && (
            <Btn small kind="primary" onAct={() => act(() => api.post(`/applications/${app.id}/launch`), 'Fill queued')}>
              Launch fill
            </Btn>
          )}
          {(queued || app.state === 'filling') && (
            <Btn small onAct={() => act(() => api.post(`/applications/${app.id}/cancel-fill`))}>Cancel fill</Btn>
          )}
          {app.state === 'paused' && (
            <Btn small onAct={() => act(() => api.post(`/applications/${app.id}/launch`), 'Fill queued')}>Fill again</Btn>
          )}
          {app.state !== 'needs_manual' && (
            <a className="btn small" href={app.apply_url} target="_blank" rel="noreferrer"
               title="Skip the worker: fill and submit this one in your own browser"
               onClick={() => { void act(() => api.post(`/applications/${app.id}/manual`, { reason: OWN_BROWSER })); }}>
              Open in my browser
            </a>
          )}
          {app.state === 'needs_manual' && (
            <a className="btn small primary" href={app.apply_url} target="_blank" rel="noreferrer">Open form</a>
          )}
          {app.state === 'needs_manual' && app.ats_type !== 'workday' && !app.closed && (
            <Btn small onAct={() => act(() => api.post(`/applications/${app.id}/launch`), 'Fill queued')}>Fill with worker</Btn>
          )}
          <Btn small onClick={() => setOpen(!open)}>{open ? 'Hide answers' : 'Review answers'}</Btn>
          <Btn small onAct={async () => {
            if (confirm('Record this application as submitted? Only do this after you submitted the form yourself.')) {
              await act(() => api.post(`/applications/${app.id}/submitted`), 'Recorded as submitted');
            }
          }}>Mark submitted</Btn>
        </div>
      </div>
      {app.handled_before && (
        <p className="notice warn">
          You handled this posting before, in job-ops{app.handled_before.on ? ` (${app.handled_before.on})` : ''}: {app.handled_before.note}.
          Remove it from the queue unless you mean to apply again.
        </p>
      )}
      {app.duplicate_of && (
        <p className="notice warn">
          Same job as another one {app.duplicate_of.state === 'submitted' ? 'you already submitted' : 'in this queue'}:
          {' '}“{app.duplicate_of.title}”{app.duplicate_of.location ? ` (${app.duplicate_of.location})` : ''}. It is listed twice; apply once.
        </p>
      )}
      {app.manual_reason && <p className={`notice ${app.state === 'needs_manual' ? 'warn' : ''}`}>{app.manual_reason}</p>}
      {app.state === 'paused' && (
        <p className="notice">
          The form is filled and waiting in the worker's browser window. Check the highlighted answers,
          fill what was left for you, then press submit there yourself.
          {app.fill_report.captcha && ' There is a CAPTCHA on the form: solve it before submitting.'}
          {app.fill_report.verification && ' The site emailed you a security code: type it into the form yourself, then submit again. The worker never enters it.'}
          {app.fill_report.multi_step && ' This form has several steps: later steps are filled as you reach them.'}
        </p>
      )}
      {open && <QueueDetail app={app} />}
    </article>
  );
}

function QueueDetail({ app }: { app: Application }) {
  const act = useAct('applications', 'application', 'status', 'matches');
  const [question, setQuestion] = useState('');
  const { data } = useQuery({
    queryKey: ['application', app.id],
    queryFn: () => api.get<Application>(`/applications/${app.id}`),
    refetchInterval: app.state === 'paused' || app.state === 'filling' ? 3000 : false,
  });
  return (
    <div className="stack">
      <AnswerTable applicationId={app.id} answers={data?.answers ?? []} />
      {app.state === 'needs_manual' && (
        <div className="row">
          <input className="grow" placeholder="Paste a question from the form to get a saved or drafted answer"
                 value={question} onChange={(e) => setQuestion(e.target.value)} aria-label="Question from the form" />
          <Btn kind="primary" disabled={!question.trim()} onAct={async () => {
            const out = await act(() => api.post(`/applications/${app.id}/answers`, { question }));
            if (out) setQuestion('');
          }}>Get answer</Btn>
        </div>
      )}
      <div className="row">
        {app.state !== 'needs_manual' && (
          <Btn small kind="ghost" onAct={() => act(() => api.post(`/applications/${app.id}/manual`, {
            reason: 'Moved to the manual queue by you.',
          }))}>Move to manual queue</Btn>
        )}
        <Btn small kind="danger" onAct={async () => {
          if (confirm('Remove this posting from the apply queue? Its match goes back to New.')) {
            await act(() => api.del(`/applications/${app.id}`));
          }
        }}>Remove from queue</Btn>
      </div>
    </div>
  );
}
