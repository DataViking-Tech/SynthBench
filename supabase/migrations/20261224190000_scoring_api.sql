-- Scoring API (/v1/runs): partners answer our questions over HTTP and we score
-- the answers. See docs/scoring-api.md.
--
-- score_runs         one row per run a partner starts
-- score_run_answers  the answers uploaded so far, one row per question; deleted
--                    once the run is staged to R2 for scoring
--
-- Both tables are Worker-only (service role). They hold contact emails and
-- unpublished answers, so RLS is on with no policies and browser roles have no
-- grants at all.

create table if not exists public.score_runs (
  id text primary key,
  user_id uuid not null references auth.users(id) on delete cascade,
  api_key_id bigint references public.api_keys(id) on delete set null,
  benchmark_id text not null,
  metadata jsonb not null,
  status text not null default 'open'
    check (status in ('open', 'submitting', 'submitted', 'practice_complete')),
  created_at timestamptz not null default now(),
  expires_at timestamptz not null,
  submit_started_at timestamptz,
  submission_id bigint references public.submissions(id) on delete set null
);

create index if not exists score_runs_user_created_idx
  on public.score_runs (user_id, created_at desc);

create table if not exists public.score_run_answers (
  run_id text not null references public.score_runs(id) on delete cascade,
  question_id text not null,
  samples jsonb not null,
  updated_at timestamptz not null default now(),
  primary key (run_id, question_id)
);

alter table public.score_runs enable row level security;
alter table public.score_run_answers enable row level security;
revoke all on public.score_runs from anon, authenticated;
revoke all on public.score_run_answers from anon, authenticated;

-- Answers can only change while their run is open. The Worker checks this too,
-- but an upload that races with the submit call would slip past that check and
-- be lost without the partner knowing. Locking the run row makes the two calls
-- take turns.
create or replace function public.score_run_answers_require_open_run()
returns trigger
language plpgsql
set search_path = ''
as $$
declare
  run_status text;
begin
  select status into run_status
    from public.score_runs where id = new.run_id for share;
  if run_status is distinct from 'open' then
    raise exception 'run is not open' using errcode = 'P0001';
  end if;
  return new;
end;
$$;

drop trigger if exists score_run_answers_open_run on public.score_run_answers;
create trigger score_run_answers_open_run
  before insert or update on public.score_run_answers
  for each row execute function public.score_run_answers_require_open_run();

-- Submissions now wait for a maintainer after validation, whichever way they
-- came in: 'in_review' means valid, scored, and waiting for its pull request to
-- be merged.
alter table public.submissions
  drop constraint if exists submissions_status_check;
alter table public.submissions
  add constraint submissions_status_check
  check (status in ('validating', 'in_review', 'rejected', 'published'));

alter table public.submissions add column if not exists results jsonb;
alter table public.submissions add column if not exists review_url text;

-- Anyone can read published submissions, and until now that included every
-- column: the submitter's IP address and user agent too. No submission has been
-- published yet, so nothing leaked. Browser roles now get only the columns the
-- site shows.
revoke select on public.submissions from anon, authenticated;
grant select (
  id, submitted_at, model_name, dataset, framework, n_questions, status,
  leaderboard_entry_id, results
) on public.submissions to anon;
grant select (
  id, user_id, submitted_at, model_name, dataset, framework, n_questions,
  file_path, status, rejection_reason, leaderboard_entry_id, results, review_url
) on public.submissions to authenticated;
