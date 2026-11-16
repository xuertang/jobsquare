import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useRef, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { api } from '../api';
import { useStatus } from '../App';
import type { Match, MatchState, RescoreState, Resume } from '../types';
import { Btn, Empty, PageHead, Pill, STATE_LABEL, STATE_TONE, Score, ago, day, useAct, useToast } from '../ui';

const TABS: [MatchState, string][] = [
  ['new', 'New'], ['approved', 'Approved'], ['snoozed', 'Snoozed'], ['dismissed', 'Dismissed'],
];

type BatchAction = 'approve' | 'dismiss' | 'restore';
type Skipped = { id: number; title: string; company: string; reason: string };
type Rescored = { count: number; against: Record<string, number> };

export default function Matches() {
  const [state, setState] = useState<MatchState>('new');
  const [q, setQ] = useState('');
  const { data: status } = useStatus();
  const act = useAct('matches', 'status', 'rescore', 'applications');
  const toast = useToast();
  const [picked, setPicked] = useState<Set<number>>(new Set());
  const [skipped, setSkipped] = useState<Skipped[]>([]);
  const [against, setAgainst] = useState('auto');   // 'auto', or a resume id: what a rescore of the ticked rows uses
  const anchor = useRef<number | null>(null);   // the last row ticked, for shift-click ranges
  const busy = !!status?.running.length;
  const qc = useQueryClient();
  const { data: rescore } = useQuery({
    queryKey: ['rescore'],
    queryFn: () => api.get<RescoreState>('/matches/rescore'),
    refetchInterval: (query) => (busy || query.state.data?.rescoring ? 4000 : false),
  });
  const live = busy || !!rescore?.rescoring;
  const { data, isLoading } = useQuery({
    queryKey: ['matches', state, q],
    queryFn: () => api.get<{
      matches: Match[]; counts: Record<string, number>;
      low: { below: number; count: number; held: number };
    }>(`/matches?state=${state}&q=${encodeURIComponent(q)}`),
    refetchInterval: live ? 4000 : false,
  });
  // One last look when background work ends: the final scores are saved after
  // the last poll, and without this the page would keep showing the old ones.
  const wasLive = useRef(false);
  useEffect(() => {
    if (wasLive.current && !live) {
      void qc.invalidateQueries({ queryKey: ['matches'] });
      void qc.invalidateQueries({ queryKey: ['rescore'] });
    }
    wasLive.current = live;
  }, [live, qc]);
  const { data: resumes } = useQuery({
    queryKey: ['resumes'], queryFn: () => api.get<Resume[]>('/settings/resumes'),
  });
  const scorable = (resumes ?? []).filter((r) => r.text.trim());   // a resume needs text to be scored against
  const chosenResume = scorable.find((r) => String(r.id) === against);
  const counts = data?.counts ?? {};
  const unscored = counts.unscored ?? 0;
  const canScore = !!status?.llm.available && !!rescore?.has_background;
  const plural = (n: number) => `${n} match${n === 1 ? '' : 'es'}`;
  const start = (scope: 'outdated' | 'all') =>
    act(() => api.post('/matches/rescore', { scope }), 'Rescoring started. Scores update as they finish.');
  const rescoreAll = async () => {
    if (!rescore) return;
    const basis = scorable.length > 1 ? 'the resume each one is judged against'
      : rescore.resume ? `the resume “${rescore.resume}”` : 'your work history';
    if (confirm(`Score all ${plural(rescore.scored)} again against ${basis} and your current preferences?\n\n`
      + 'This makes one Claude call per match. Each match keeps its current score until the new one is in.')) {
      await start('all');
    }
  };
  const low = data?.low;
  const dismissLow = async () => {
    if (!low) return;
    const held = low.held > 0
      ? `\n\n${low.held} more scored under ${low.below} on an outdated score and will stay until rescored.`
      : '';
    if (confirm(`Dismiss ${plural(low.count)} that scored under ${low.below}?\n\n`
      + `They move to the Dismissed tab and can be moved back from there.${held}`)) {
      const out = await act(() => api.post<{ dismissed: number }>('/matches/dismiss-low', { below: low.below }));
      if (out) toast(`Dismissed ${plural(out.dismissed)} scoring under ${low.below}.`);
    }
  };
  // Batch selection. Only rows on screen count: a tick hidden by the filter is never acted on.
  const matches = data?.matches ?? [];
  const selectable = state !== 'approved';
  const chosen = selectable ? matches.filter((m) => picked.has(m.id)) : [];
  const allChosen = matches.length > 0 && chosen.length === matches.length;
  const clearPicked = () => { setPicked(new Set()); anchor.current = null; };
  const pick = (index: number, on: boolean, range: boolean) => {
    const from = range && anchor.current !== null ? matches.findIndex((m) => m.id === anchor.current) : -1;
    const [lo, hi] = from < 0 ? [index, index] : [Math.min(from, index), Math.max(from, index)];
    setPicked((prev) => {
      const next = new Set(prev);
      for (const m of matches.slice(lo, hi + 1)) { if (on) next.add(m.id); else next.delete(m.id); }
      return next;
    });
    anchor.current = matches[index].id;
  };
  const batch = async (action: BatchAction) => {
    const n = chosen.length;
    const ask = action === 'approve'
      ? `Approve ${plural(n)} for apply?\n\nThey go to the apply queue. Nothing is filled or sent until you launch each one.`
      : action === 'dismiss'
        ? `Dismiss ${plural(n)}?\n\nThey move to the Dismissed tab and can be moved back from there.`
        : '';
    if (ask && !confirm(ask)) return;
    const out = await act(() => api.post<{ done: number; skipped: Skipped[] }>(
      '/matches/batch', { action, ids: chosen.map((m) => m.id) }));
    if (!out) return;
    clearPicked();
    setSkipped(out.skipped);
    toast(action === 'approve' ? `Added ${plural(out.done)} to the apply queue.`
      : action === 'dismiss' ? `Dismissed ${plural(out.done)}.`
        : `Moved ${plural(out.done)} back to New.`);
  };
  const rescoreChosen = async () => {
    const n = chosen.length;
    const how = chosenResume ? `the resume “${chosenResume.label}”`
      : scorable.length > 1 ? 'the resume that fits each one: the one whose keywords its title mentions, or your default'
        : rescore?.resume ? `the resume “${rescore.resume}”` : 'your work history';
    if (!confirm(`Score ${plural(n)} again against ${how}?\n\n`
      + 'This makes one Claude call per match. Each match keeps its current score until the new one is in, '
      + 'and keeps that resume for later rescores and for applying.')) return;
    const out = await act(() => api.post<Rescored>('/matches/rescore-selected', {
      ids: chosen.map((m) => m.id), resume: chosenResume ? chosenResume.id : 'auto',
    }));
    if (!out) return;
    clearPicked();
    const split = Object.entries(out.against).map(([label, k]) => `${k} against ${label}`).join(', ');
    toast(`Rescoring ${plural(out.count)}: ${split}. Scores update as they finish.`);
  };
  return (
    <>
      <PageHead title="Matches" sub="New postings that passed your filters, best fit first.">
        <input placeholder="Filter by title, company, location" value={q} style={{ width: 260 }}
               onChange={(e) => setQ(e.target.value)} aria-label="Filter matches" />
        {unscored > 0 && canScore && (
          <Btn onAct={() => act(() => api.post('/run/score'), 'Scoring started')}>Score {unscored} unscored</Btn>
        )}
        {state === 'new' && low && low.count > 0 && (
          <Btn kind="ghost" onAct={dismissLow} title={`Dismiss every new match that scored under ${low.below}`}>
            Dismiss {low.count} below {low.below}
          </Btn>
        )}
        {canScore && rescore!.scored > 0 && !rescore!.rescoring && (
          <Btn kind="ghost" onAct={rescoreAll} title="Score every match again against your current resume and preferences">
            Rescore all
          </Btn>
        )}
      </PageHead>
      {unscored > 0 && status && !status.llm.available && (
        <p className="notice" style={{ marginBottom: 14 }}>
          {unscored} match{unscored === 1 ? ' is' : 'es are'} unscored. Set ANTHROPIC_API_KEY in the API's
          environment and restart it to get fit scores and rationales.
        </p>
      )}
      {rescore && !rescore.has_background && (
        <p className="notice warn" style={{ marginBottom: 14 }}>
          No resume on file, so matches are not being scored: there is nothing to judge fit against.{' '}
          <Link to="/settings">Add a resume in Settings</Link>.
        </p>
      )}
      {rescore?.rescoring ? (
        <p className="notice bar" style={{ marginBottom: 14 }}>
          <span>
            Rescoring in the background{rescore.selected > 0 ? `: ${plural(rescore.selected)} still to go`
              : rescore.outdated > 0 ? `: ${plural(rescore.outdated)} still to go` : ''}.
            Scores update here as they finish.
          </span>
          <Btn small onAct={() => act(() => api.post('/matches/rescore/stop'), 'Rescoring stopped. Scores already replaced are kept.')}>
            Stop
          </Btn>
        </p>
      ) : rescore && rescore.outdated > 0 && (
        <p className="notice warn bar" style={{ marginBottom: 14 }}>
          <span>
            {plural(rescore.outdated)} {rescore.outdated === 1 ? 'was' : 'were'} scored before your current
            resume and preferences, so {rescore.outdated === 1 ? 'that score does' : 'those scores do'} not reflect them.
          </span>
          {canScore && (
            <Btn small kind="primary" onAct={() => start('outdated')}>Rescore {rescore.outdated}</Btn>
          )}
        </p>
      )}
      <div className="tabs" role="tablist">
        {TABS.map(([key, label]) => (
          <button key={key} role="tab" aria-selected={state === key} className={state === key ? 'on' : ''}
                  onClick={() => { setState(key); clearPicked(); setSkipped([]); }}>
            {label}<em className="num">{counts[key] ?? 0}</em>
          </button>
        ))}
      </div>
      {isLoading ? <p className="dim">Loading…</p> : !data?.matches.length ? (
        <Empty title={q ? 'Nothing matches that filter' : state === 'new' ? 'No new matches' : 'Nothing here'}>
          {state === 'new' && !q && 'The daily fetch adds postings that pass your criteria. Use “Fetch now” in the sidebar to run it.'}
        </Empty>
      ) : (
        <>
          {skipped.length > 0 && (
            <div className="notice warn" style={{ marginBottom: 14 }}>
              <div className="spread" style={{ alignItems: 'center' }}>
                <strong>{skipped.length} skipped</strong>
                <Btn small onClick={() => setSkipped([])}>Hide</Btn>
              </div>
              <ul>
                {skipped.map((s) => (
                  <li key={s.id}>
                    <strong>{s.title || `Match ${s.id}`}</strong>{s.company && ` at ${s.company}`}: {s.reason}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {selectable && (
            <div className={`selbar${chosen.length ? ' on' : ''}`}>
              <label className="row" title="Tick a row, then shift-click another to take everything between them">
                <input type="checkbox" checked={allChosen}
                       ref={(el) => { if (el) el.indeterminate = chosen.length > 0 && !allChosen; }}
                       onChange={(e) => (e.target.checked ? setPicked(new Set(matches.map((m) => m.id))) : clearPicked())} />
                <span>{chosen.length ? `${chosen.length} selected` : `Select all ${matches.length}`}</span>
              </label>
              {chosen.length > 0 && (
                <div className="row">
                  {state === 'new' ? (
                    <>
                      <Btn small kind="primary" onAct={() => batch('approve')}>Approve {chosen.length} for apply</Btn>
                      <Btn small onAct={() => batch('dismiss')}>Dismiss {chosen.length}</Btn>
                    </>
                  ) : (
                    <Btn small kind="primary" onAct={() => batch('restore')}>Move {chosen.length} back to New</Btn>
                  )}
                  {canScore && (
                    <span className="row rescore-pick">
                      {scorable.length > 1 && (
                        <select value={against} onChange={(e) => setAgainst(e.target.value)}
                                aria-label="Resume to rescore the selected matches against"
                                title="Which resume the selected matches are scored against">
                          <option value="auto">Best resume for each</option>
                          {scorable.map((r) => (
                            <option key={r.id} value={r.id}>{r.label}{r.is_default ? ' (default)' : ''}</option>
                          ))}
                        </select>
                      )}
                      <Btn small onAct={rescoreChosen}
                           title="Score the selected matches again against the chosen resume">
                        Rescore {chosen.length}
                      </Btn>
                    </span>
                  )}
                  <Btn small kind="ghost" onClick={clearPicked}>Clear</Btn>
                </div>
              )}
            </div>
          )}
          <div className="list">
            {matches.map((m, i) => (
              <MatchCard key={m.id} m={m} picked={picked.has(m.id)}
                         onPick={selectable ? (on, range) => pick(i, on, range) : undefined} />
            ))}
          </div>
        </>
      )}
    </>
  );
}

function MatchCard({ m, picked = false, onPick }: {
  m: Match; picked?: boolean; onPick?: (on: boolean, range: boolean) => void;
}) {
  const act = useAct('matches', 'status', 'applications', 'rescore');
  const navigate = useNavigate();
  const post = (path: string, body?: unknown, done?: string) => act(() => api.post(`/matches/${m.id}/${path}`, body), done);
  return (
    <article className={`card match${onPick ? ' pickable' : ''}${onPick && picked ? ' picked' : ''}`}>
      {onPick && (
        <input type="checkbox" className="pick" checked={picked} aria-label={`Select ${m.title} at ${m.company}`}
               onChange={(e) => onPick(e.target.checked, (e.nativeEvent as MouseEvent).shiftKey === true)} />
      )}
      <Score value={m.score} error={m.score_error} />
      <div className="grow">
        <h3><Link to={`/postings/${m.posting_id}`}>{m.title}</Link></h3>
        <div className="meta">
          <strong>{m.company}</strong>
          <span>{m.location || 'Location not stated'}</span>
          {m.remote && <Pill tone="accent">Remote</Pill>}
          {m.salary_range && <span>{m.salary_range}</span>}
          <span title={day(m.posted_at ?? m.first_seen)}>
            {m.posted_at ? `posted ${ago(m.posted_at)}` : `seen ${ago(m.first_seen)}`}
          </span>
          {m.contacts > 0 && (
            <Link to={`/postings/${m.posting_id}#referral`}>
              <Pill tone="good">{m.contacts} contact{m.contacts === 1 ? '' : 's'}</Pill>
            </Link>
          )}
          {m.application_state && <Pill tone={STATE_TONE[m.application_state]}>{STATE_LABEL[m.application_state]}</Pill>}
          {m.state === 'snoozed' && m.snoozed_until && <Pill>until {day(m.snoozed_until)}</Pill>}
          {m.resume_label && (
            <Pill title={`Judged against your “${m.resume_label}” resume. Approving it sends that resume.`}>{m.resume_label} resume</Pill>
          )}
          {m.rescoring ? (
            <Pill tone="accent" title="A new score is on its way; this one stays until it arrives">rescoring</Pill>
          ) : m.score_outdated && (
            <Pill tone="warn" title="Scored before your current resume and preferences">outdated score</Pill>
          )}
          {m.handled_before && !m.handled_before.exact && (
            <Pill tone="warn" title={`In your job-ops history: “${m.handled_before.title}”. ${m.handled_before.note}. This is a different posting id, so it may be a repost or another team.`}>
              same title handled{m.handled_before.on ? ` ${m.handled_before.on}` : ' before'}
            </Pill>
          )}
        </div>
        {m.note && <p className="why dim">{m.note}</p>}
        {m.also_listed.length > 0 && (
          <p className="why dim">
            Also listed as:{' '}
            {m.also_listed.map((d, i) => (
              <span key={d.posting_id}>
                {i > 0 && '; '}
                <Link to={`/postings/${d.posting_id}`}>{d.title === m.title ? d.location || 'another listing' : `${d.title} (${d.location || 'no location'})`}</Link>
              </span>
            ))}
            . One job, shown once.
          </p>
        )}
        {m.rationale && <p className="why pre">{m.rationale}</p>}
        {!m.rationale && m.score_error && <p className="why bad-text">Scoring failed: {m.score_error}</p>}
      </div>
      <div className="actions">
        {m.state === 'new' ? (
          <>
            <Btn small kind="primary" onAct={() => post('approve', undefined, 'Added to the apply queue')}>Approve for apply</Btn>
            <Btn small onClick={() => navigate(`/postings/${m.posting_id}#referral`)}>Start referral</Btn>
            <Btn small kind="ghost" onAct={() => post('snooze', { days: 7 })}>Snooze 7 days</Btn>
            <Btn small kind="ghost" onAct={() => post('dismiss')}>Dismiss</Btn>
          </>
        ) : m.state === 'approved' ? (
          <Btn small onClick={() => navigate('/queue')}>Open apply queue</Btn>
        ) : (
          <Btn small onAct={() => post('restore')}>Move back to New</Btn>
        )}
      </div>
    </article>
  );
}
