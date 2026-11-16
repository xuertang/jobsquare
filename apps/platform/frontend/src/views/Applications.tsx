import { useQuery } from '@tanstack/react-query';
import { Fragment, useState } from 'react';
import { Link } from 'react-router-dom';
import { api } from '../api';
import { AnswerTable } from '../parts';
import type { Application, GmailState, MailEvent, MailKind } from '../types';
import { Btn, Empty, PageHead, Pill, ago, day, useAct } from '../ui';

const STATUSES = ['applied', 'screen', 'onsite', 'offer', 'rejected', 'withdrawn'];
const MAIL: Record<MailKind, [string, string]> = {
  confirmation: ['Confirmed', 'good'], rejection: ['Rejection', 'bad'], interview: ['Interview', 'accent'],
  assessment: ['Assessment', 'accent'], offer: ['Offer', 'good'], other: ['Email', 'muted'],
};

export default function Applications() {
  const [open, setOpen] = useState<number | null>(null);
  const { data: apps, isLoading } = useQuery({
    queryKey: ['applications', 'submitted'],
    queryFn: () => api.get<Application[]>('/applications?scope=submitted'),
  });
  const { data: gmail } = useQuery({
    queryKey: ['gmail'],
    queryFn: () => api.get<GmailState>('/gmail'),
    refetchInterval: (q) => (q.state.data?.syncing ? 3000 : false),
  });
  const act = useAct('gmail', 'applications');
  return (
    <>
      <PageHead title="Applications" sub="Everything you have submitted, with the answers that went in.">
        {gmail?.connected ? (
          <>
            <span className="dim">
              {gmail.syncing ? 'Checking Gmail…' : gmail.last_sync?.at ? `Gmail checked ${ago(gmail.last_sync.at)}` : 'Gmail connected'}
            </span>
            <Btn disabled={gmail.syncing} onAct={() => act(() => api.post('/gmail/sync'), 'Checking your mail')}>Check mail now</Btn>
          </>
        ) : gmail && (
          <Link className="btn" to="/settings?tab=gmail">Connect Gmail to track replies</Link>
        )}
      </PageHead>
      {gmail?.error && (
        <p className="notice warn" style={{ marginBottom: 14 }}>
          {gmail.error} <Link to="/settings?tab=gmail">Open Gmail settings</Link>.
        </p>
      )}
      {isLoading ? <p className="dim">Loading…</p> : !apps?.length ? (
        <Empty title="No applications yet">Submitted applications are recorded here with their answers.</Empty>
      ) : (
        <div className="card scroll-x" style={{ padding: 0 }}>
          <table className="data">
            <thead>
              <tr><th>Role</th><th>Submitted</th><th>Resume</th><th>Status</th><th>Notes</th><th /></tr>
            </thead>
            <tbody>
              {apps.map((a) => (
                <Fragment key={a.id}>
                  <Row app={a} open={open === a.id} toggle={() => setOpen(open === a.id ? null : a.id)} />
                  {open === a.id && <tr><td colSpan={6}><Detail app={a} email={gmail?.email ?? ''} /></td></tr>}
                </Fragment>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}

function Row({ app, open, toggle }: { app: Application; open: boolean; toggle: () => void }) {
  const act = useAct('applications');
  const [notes, setNotes] = useState(app.notes);
  return (
    <tr>
      <td>
        <Link to={`/postings/${app.posting_id}`}><strong>{app.title}</strong></Link>
        <div className="dim">{app.company}</div>
      </td>
      <td className="num">{day(app.submitted_at)}</td>
      <td>{app.resume_variant || <span className="dim">not recorded</span>}</td>
      <td>
        <select value={app.status} aria-label="Status"
                onChange={(e) => act(() => api.patch(`/applications/${app.id}`, { status: e.target.value }))}>
          {STATUSES.map((s) => <option key={s} value={s}>{s[0].toUpperCase() + s.slice(1)}</option>)}
        </select>
        {app.mail && (
          <div className="mail-latest" title={app.mail.subject}>
            <Pill tone={MAIL[app.mail.kind][1]}>{MAIL[app.mail.kind][0]}</Pill>
            <span className="dim">email {day(app.mail.received_at)}{(app.mail.count ?? 1) > 1 ? `, ${app.mail.count} in all` : ''}</span>
          </div>
        )}
      </td>
      <td style={{ minWidth: 200 }}>
        <input value={notes} placeholder="Add a note" aria-label="Notes" onChange={(e) => setNotes(e.target.value)}
               onBlur={() => notes !== app.notes && act(() => api.patch(`/applications/${app.id}`, { notes }))} />
      </td>
      <td><button type="button" className="btn small" onClick={toggle}>{open ? 'Hide' : 'Details'}</button></td>
    </tr>
  );
}

function MailList({ events, email }: { events: MailEvent[]; email: string }) {
  const act = useAct('applications', 'application', 'gmail');
  return (
    <div className="mail-list">
      {events.map((e) => {
        const link = `https://mail.google.com/mail/?authuser=${encodeURIComponent(email)}#all/${e.thread_id}`;
        const changed = e.status_after && !e.reverted;
        return (
          <div key={e.id} className="mail-item">
            <div className="row">
              <Pill tone={MAIL[e.kind][1]}>{MAIL[e.kind][0]}</Pill>
              <strong><a href={link} target="_blank" rel="noreferrer" title="Open in Gmail">{e.subject || '(no subject)'}</a></strong>
              <span className="dim">{e.from_name || e.from_email}, {day(e.received_at)}</span>
              {e.uncertain && (
                <Pill tone="warn" title="You have several applications at this company and the email did not name the role">
                  role is a guess
                </Pill>
              )}
            </div>
            <div className="dim">
              {e.reason}
              {e.status_after && ` Status moved from ${e.status_before} to ${e.status_after}${e.reverted ? ' (undone)' : ''}.`}
              {e.source === 'rules' ? ' Labelled by keyword rules.' : ' Labelled by Claude.'}
            </div>
            <div className="row">
              {changed && (
                <Btn small onAct={() => act(() => api.post(`/gmail/events/${e.id}/undo`), 'Status change undone')}>
                  Undo status change
                </Btn>
              )}
              <Btn small kind="ghost" onAct={async () => {
                if (confirm('Remove this email from this application? Any status change it made is undone.')) {
                  await act(() => api.del(`/gmail/events/${e.id}`), 'Email removed');
                }
              }}>Not about this application</Btn>
            </div>
          </div>
        );
      })}
    </div>
  );
}

function Detail({ app, email }: { app: Application; email: string }) {
  const { data } = useQuery({
    queryKey: ['application', app.id],
    queryFn: () => api.get<Application>(`/applications/${app.id}`),
  });
  const mail = data?.mail_events ?? [];
  return (
    <div className="stack" style={{ padding: '6px 0 10px' }}>
      <div>
        <h3 style={{ marginBottom: 6 }}>Email</h3>
        {mail.length ? <MailList events={mail} email={email} />
          : <p className="dim">No email matched to this application yet.</p>}
      </div>
      <AnswerTable applicationId={app.id} answers={data?.answers ?? []} editable={false} />
      {app.screenshot_path ? (
        <details>
          <summary>Confirmation screenshot</summary>
          <img className="shot" src={`/api/applications/${app.id}/screenshot`} alt="Confirmation page" />
        </details>
      ) : <p className="dim">No confirmation screenshot (marked submitted by hand).</p>}
    </div>
  );
}
