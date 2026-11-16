export type MatchState = 'new' | 'approved' | 'dismissed' | 'snoozed';
export type AppState = 'waiting' | 'filling' | 'paused' | 'submitted' | 'needs_manual';

export interface Match {
  id: number;
  posting_id: number;
  score: number | null;
  rationale: string | null;
  score_error: string | null;
  /** Scored from an earlier resume or preferences than the current ones. */
  score_outdated: boolean;
  /** The resume this match is judged against, when it has one of its own; null follows the default. */
  resume_id: number | null;
  resume_label: string | null;
  /** In a rescore of selected matches that has not reached it yet. */
  rescoring?: boolean;
  note: string;
  also_listed: { posting_id: number; title: string; location: string; url: string }[];
  handled_before: HandledBefore | null;
  state: MatchState;
  snoozed_until: string | null;
  title: string;
  company: string;
  location: string;
  remote: boolean;
  salary_range: string;
  url: string;
  ats_type: string;
  posted_at: string | null;
  first_seen: string;
  closed: boolean;
  contacts: number;
  application_id: number | null;
  application_state: AppState | null;
}

export interface Answer {
  id: number;
  field_key: string;
  question: string;
  answer: string;
  source: 'profile' | 'bank' | 'llm' | 'manual';
  edited: boolean;
  flagged: boolean;
  confidence: number | null;
  field_type: string;
  category: string;
  status: 'filled' | 'unfilled' | 'failed';
  note: string;
}

export interface HandledBefore {
  exact: boolean;      // this very posting, not just the same title at the company
  on: string | null;
  title: string;
  note: string;
  url: string;
}

export type MailKind = 'confirmation' | 'rejection' | 'interview' | 'assessment' | 'offer' | 'other';

export interface MailEvent {
  id: number;
  gmail_id: string;
  thread_id: string;
  application_id: number;
  kind: MailKind;
  from_name: string;
  from_email: string;
  subject: string;
  snippet: string;
  reason: string;
  source: 'rules' | 'claude';
  uncertain: boolean;
  status_before: string | null;
  status_after: string | null;
  reverted: boolean;
  received_at: string;
  count?: number;
}

export interface GmailState {
  configured: boolean;
  client_id: string;
  connected: boolean;
  email: string;
  connected_at: string | null;
  error: string;
  use_claude: boolean;
  redirect_uri: string;
  llm: boolean;
  syncing: boolean;
  last_sync: {
    at: string | null;
    error: string | null;
    result: { skipped?: string; listed?: number; checked?: number; matched?: number; status_changes?: number } | null;
  } | null;
  tracked: number;
  events: number;
}

export interface Application {
  id: number;
  posting_id: number;
  state: AppState;
  status: string;
  resume_id: number | null;
  resume_variant: string;
  submitted_at: string | null;
  screenshot_path: string | null;
  notes: string;
  manual_reason: string;
  fill_report: { captcha?: boolean; unfilled?: number; fields?: number; multi_step?: boolean; verification?: boolean };
  title: string;
  company: string;
  location: string;
  url: string;
  apply_url: string;
  ats_type: string;
  score: number | null;
  closed: boolean;
  answers?: Answer[];
  mail?: MailEvent | null;
  mail_events?: MailEvent[];
  handled_before?: HandledBefore | null;
  duplicate_of?: { id: number; title: string; state: string; location: string } | null;
  answer_count?: number;
  flagged_count?: number;
  unfilled_count?: number;
  fill_task?: { id: number; state: string } | null;
}

export interface Message {
  id: number;
  contact_id: number;
  posting_id: number | null;
  direction: 'out' | 'in';
  kind: 'initial' | 'followup' | 'reply';
  body: string;
  source: string;
  outcome: string | null;
  drafted_at: string;
  sent_at: string | null;
  contact_name: string;
  contact_company: string;
  profile_url: string;
  posting_title: string | null;
  posting_company: string | null;
  char_cap: number;
  problems: string[];
}

export interface Contact {
  id: number;
  name: string;
  company: string;
  title: string;
  profile_url: string;
  relationship_type: string;
  source: string;
  connected_on: string | null;
  shared_context: string;
  notes: string;
  strength?: number;
  reasons?: string[];
  hint?: string;
  status?: string;
  messages?: Message[];
}

export interface Posting {
  id: number;
  company_id: number;
  company: string;
  title: string;
  location: string;
  remote: boolean;
  department: string;
  salary_range: string;
  description: string | null;
  url: string;
  apply_url: string;
  ats_type: string;
  posted_at: string | null;
  first_seen: string;
  closed: boolean;
}

export interface PostingDetail {
  posting: Posting;
  match: Match | null;
  application: Application | null;
  contacts: Contact[];
  search_links: { label: string; url: string }[];
  duplicate: { id: number; posting_id: number; title: string; state: string } | null;
}

export interface RescoreState {
  llm: boolean;
  /** Label of the resume scores are based on, or null when there is none. */
  resume: string | null;
  /** False when there is neither a resume nor a work history to score against. */
  has_background: boolean;
  scored: number;
  outdated: number;
  rescoring: boolean;
  /** Matches in a rescore of selected matches that are still to be scored. */
  selected: number;
}
export interface Task {
  id: number;
  kind: string;
  state: string;
  created_at: string;
  finished_at: string | null;
  error: string | null;
  result: Record<string, unknown> | null;
}

export interface Status {
  llm: { available: boolean; model: string };
  scheduler: { enabled: boolean; next_run: string | null };
  worker: { running: boolean; open_at_once: number };
  counts: {
    matches: Record<string, number>;
    queue: number;
    paused: number;
    submitted: number;
    followups: number;
    contacts: number;
    companies: number;
    companies_attention: number;
  };
  last_daily: Task | null;
  running: Task[];
}

export interface Company {
  id: number;
  name: string;
  ats_type: string;
  board_token: string;
  board_config: Record<string, unknown>;
  aliases: string;
  active: boolean;
  last_fetch_at: string | null;
  last_status: string | null;
  last_error: string | null;
  last_count: number | null;
  open_postings: number;
}

export interface Resume {
  id: number;
  label: string;
  filename: string;
  keywords: string;
  text: string;
  is_default: boolean;
  has_file: boolean;
}

export interface BankEntry {
  id: number;
  question: string;
  answer: string;
  uses: number;
  last_used: string | null;
}

export interface Followup extends Contact {
  posting_id: number | null;
  posting_title: string | null;
  posting_company: string | null;
  last_sent_at: string;
  days_waiting: number;
  draft: Message | null;
}

export interface OutreachBoard {
  companies: {
    company_id: number;
    company: string;
    best_score: number;
    postings: { id: number; title: string; score: number | null; state: string; location: string }[];
    contacts: Contact[];
  }[];
  followups: Followup[];
  log: Message[];
  contact_total: number;
}

export type Profile = Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any
export type Criteria = { search: Record<string, any>; app: Record<string, any>; levels: string[] }; // eslint-disable-line @typescript-eslint/no-explicit-any
