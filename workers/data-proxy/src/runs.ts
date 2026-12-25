// Scoring API: partners answer our questions over HTTP and we score them.
//
//   GET    /v1/benchmarks               question sets on offer         (no key)
//   GET    /v1/benchmarks/{id}          contract: schemas, rules       (no key)
//   POST   /v1/runs                     start a run, get the questions
//   GET    /v1/runs                     your recent runs
//   GET    /v1/runs/{id}                progress, then scores
//   GET    /v1/runs/{id}/questions      the questions again (?missing=true)
//   PUT    /v1/runs/{id}/answers        upload answers; resend to replace
//   POST   /v1/runs/{id}/submit         check completeness and send for scoring
//   DELETE /v1/runs/{id}                drop a run that isn't submitted
//
// Answers are kept in Postgres while a run is open, then staged to R2 as one
// bundle and handed to the same process-submission workflow as file uploads.
// Partner guide: docs/scoring-api.md. Scoring: src/synthbench/api_submission.py.

import {
  type AnswerError,
  type Benchmark,
  KEYS_URL,
  MAX_ANSWERS_BYTES,
  MAX_BATCH,
  MAX_OPEN_RUNS,
  MAX_SCORED_RUNS_PER_DAY,
  RUN_LIFETIME_DAYS,
  type Sample,
  benchmarkContract,
  benchmarkIds,
  benchmarkSummary,
  getBenchmark,
  publicQuestion,
  questionsOf,
  validateAnswer,
  validateMetadata,
} from "./benchmarks";
import { type InsertRowInput, insertSubmission, markRejected } from "./submissions";
import { stagingKeyFor } from "./submit";

const DAY_MS = 24 * 60 * 60 * 1000;
const MAX_START_BYTES = 64 * 1024;
/** A submit call that died midway can be retried after this long. */
const STALE_SUBMIT_MS = 10 * 60 * 1000;
/**
 * Rows of answers read at a time while building a bundle. Large enough that a
 * run of every question stays under 50 subrequests, Cloudflare's lowest limit.
 */
const ANSWER_PAGE = 300;
/** Bytes per part of a staged bundle. R2's minimum is 5 MiB. */
const STAGE_PART_BYTES = 8 * 1024 * 1024;
/** Most rows PostgREST returns for one request. */
const DB_PAGE = 1000;
/** Error details and missing ids listed in one response. */
const MAX_LISTED = 100;

export interface RunsConfig {
  supabaseUrl: string;
  serviceRoleKey: string;
  bucket: R2Bucket;
  dispatch: (input: { submissionId: number; filePath: string }) => Promise<void>;
}

export interface Caller {
  userId: string;
  apiKeyId: number;
  ip: string | null;
  userAgent: string | null;
}

interface RunRow {
  id: string;
  user_id: string;
  benchmark_id: string;
  metadata: Record<string, unknown>;
  status: "open" | "submitting" | "submitted" | "practice_complete";
  created_at: string;
  expires_at: string;
  submission_id: number | null;
}

interface SubmissionState {
  status: string;
  rejection_reason: string | null;
  results: Record<string, unknown>[] | null;
  review_url: string | null;
}

export interface ApiResult {
  status: number;
  body: unknown;
}

const reply = (status: number, body: unknown): ApiResult => ({ status, body });
const fail = (status: number, error: string, extra: object = {}): ApiResult =>
  reply(status, { error, ...extra });

// ---------- Database ----------

class DbError extends Error {
  constructor(
    readonly status: number,
    readonly code: string | null,
    what: string,
    detail: string,
  ) {
    super(`${what} failed (${status} ${code ?? ""}): ${detail}`);
  }
}

async function db(
  config: RunsConfig,
  method: string,
  table: string,
  query: Record<string, string>,
  opts: { body?: unknown; prefer?: string } = {},
): Promise<Response> {
  const url = new URL(`${config.supabaseUrl.replace(/\/+$/, "")}/rest/v1/${table}`);
  for (const [k, v] of Object.entries(query)) url.searchParams.set(k, v);
  const res = await fetch(url.toString(), {
    method,
    headers: {
      apikey: config.serviceRoleKey,
      Authorization: `Bearer ${config.serviceRoleKey}`,
      Accept: "application/json",
      ...(opts.body === undefined ? {} : { "Content-Type": "application/json" }),
      ...(opts.prefer ? { Prefer: opts.prefer } : {}),
    },
    ...(opts.body === undefined ? {} : { body: JSON.stringify(opts.body) }),
  });
  if (!res.ok) {
    const detail = (await res.json().catch(() => null)) as {
      code?: string;
      message?: string;
    } | null;
    throw new DbError(
      res.status,
      detail?.code ?? null,
      `${method} ${table}`,
      detail?.message ?? "no detail",
    );
  }
  return res;
}

const rows = async <T>(res: Promise<Response>): Promise<T[]> => (await (await res).json()) as T[];

const RUN_COLUMNS = "id,user_id,benchmark_id,metadata,status,created_at,expires_at,submission_id";

async function loadRun(config: RunsConfig, userId: string, id: string): Promise<RunRow | null> {
  const found = await rows<RunRow>(
    db(config, "GET", "score_runs", {
      id: `eq.${id}`,
      user_id: `eq.${userId}`,
      select: RUN_COLUMNS,
    }),
  );
  return found[0] ?? null;
}

/** Ids answered so far. PostgREST returns at most 1000 rows at a time. */
async function answeredIds(config: RunsConfig, run: RunRow): Promise<Set<string>> {
  const pages = Math.ceil(questionsOf(run.benchmark_id).size / DB_PAGE);
  const found = await Promise.all(
    Array.from({ length: pages }, (_, i) =>
      rows<{ question_id: string }>(
        db(config, "GET", "score_run_answers", {
          run_id: `eq.${run.id}`,
          select: "question_id",
          order: "question_id",
          limit: String(DB_PAGE),
          offset: String(i * DB_PAGE),
        }),
      ),
    ),
  );
  return new Set(found.flat().map((r) => r.question_id));
}

// ---------- Views ----------

const isExpired = (run: RunRow, now: Date) =>
  run.status === "open" && new Date(run.expires_at) <= now;

function missingIds(run: RunRow, answered: Set<string>): string[] {
  return [...questionsOf(run.benchmark_id).keys()].filter((id) => !answered.has(id));
}

function progress(run: RunRow, answered: Set<string>) {
  const missing = missingIds(run, answered);
  const total = questionsOf(run.benchmark_id).size;
  return {
    answered: total - missing.length,
    total,
    missing: missing.slice(0, MAX_LISTED),
  };
}

async function runView(config: RunsConfig, run: RunRow, now: Date) {
  const base = {
    run_id: run.id,
    benchmark_id: run.benchmark_id,
    system: `${run.metadata.system_name} ${run.metadata.system_version}`,
    created_at: run.created_at,
  };
  if (run.status === "practice_complete") {
    return { ...base, status: "practice_complete", message: PRACTICE_DONE };
  }
  if (run.status === "open") {
    return {
      ...base,
      status: isExpired(run, now) ? "expired" : "open",
      expires_at: run.expires_at,
      ...progress(run, await answeredIds(config, run)),
    };
  }
  let state: SubmissionState | undefined;
  if (run.submission_id !== null) {
    [state] = await rows<SubmissionState>(
      db(config, "GET", "submissions", {
        id: `eq.${run.submission_id}`,
        user_id: `eq.${run.user_id}`,
        select: "status,rejection_reason,results,review_url",
      }),
    );
  }
  const status = state?.status ?? "validating";
  return {
    ...base,
    status,
    submission_id: run.submission_id,
    message: STATUS_MESSAGES[status],
    ...(state?.rejection_reason ? { rejection_reason: state.rejection_reason } : {}),
    ...(state?.review_url ? { review_url: state.review_url } : {}),
    ...(state?.results
      ? {
          results: state.results.map((r) => ({
            ...r,
            // Stored as "counts for the leaderboard", so it's true before publication too.
            on_leaderboard: status === "published" && r.on_leaderboard === true,
            ...(status === "published" ? { url: `https://synthbench.org/run/${r.run}/` } : {}),
          })),
        }
      : {}),
  };
}

const PRACTICE_DONE =
  "Every answer was accepted. Practice runs aren't scored; your integration is ready for a real run.";
const STATUS_MESSAGES: Record<string, string> = {
  validating: "Being scored. This usually takes a few minutes.",
  in_review: "Scored. A maintainer will check it before it goes on the leaderboard.",
  published: "On the leaderboard. The site can take about 10 minutes to update.",
  rejected: "Not published. See rejection_reason.",
};

// ---------- Handlers ----------

async function readJson(
  request: Request,
  maxBytes: number,
): Promise<{ ok: true; value: unknown } | { ok: false; result: ApiResult }> {
  const tooLarge = () =>
    ({
      ok: false,
      result: fail(413, `body is over ${Math.floor(maxBytes / 1024)} KB; send smaller batches`),
    }) as const;
  if (Number(request.headers.get("Content-Length") ?? "0") > maxBytes) return tooLarge();
  const bytes = await request.arrayBuffer();
  if (bytes.byteLength > maxBytes) return tooLarge();
  try {
    return { ok: true, value: JSON.parse(new TextDecoder().decode(bytes)) };
  } catch (err) {
    return { ok: false, result: fail(400, `invalid JSON: ${(err as Error).message}`) };
  }
}

const benchmarkHint = () => ({ benchmarks: benchmarkIds() });

async function startRun(
  request: Request,
  config: RunsConfig,
  caller: Caller,
  now: Date,
): Promise<ApiResult> {
  const body = await readJson(request, MAX_START_BYTES);
  if (!body.ok) return body.result;
  const input = (body.value ?? {}) as Record<string, unknown>;
  const id = input.benchmark_id;
  if (typeof id !== "string" || !getBenchmark(id)) {
    return fail(400, "benchmark_id is missing or unknown", benchmarkHint());
  }
  const metadata = validateMetadata(input.metadata);
  if (!metadata.ok) {
    return fail(422, "metadata needs fixing", {
      errors: metadata.errors,
      schema: `/v1/benchmarks/${id}`,
    });
  }

  // Abandoned runs shouldn't use up the open-run limit. Answers go with them.
  await db(config, "DELETE", "score_runs", {
    user_id: `eq.${caller.userId}`,
    status: "eq.open",
    expires_at: `lte.${now.toISOString()}`,
  });
  const open = await rows<{ id: string }>(
    db(config, "GET", "score_runs", {
      user_id: `eq.${caller.userId}`,
      status: "eq.open",
      select: "id",
    }),
  );
  if (open.length >= MAX_OPEN_RUNS) {
    return fail(429, `you already have ${MAX_OPEN_RUNS} open runs; submit or delete one first`, {
      open_runs: open.map((r) => r.id),
    });
  }

  const [run] = await rows<RunRow>(
    db(
      config,
      "POST",
      "score_runs",
      { select: RUN_COLUMNS },
      {
        prefer: "return=representation",
        body: {
          id: `run_${crypto.randomUUID().replaceAll("-", "")}`,
          user_id: caller.userId,
          api_key_id: caller.apiKeyId,
          benchmark_id: id,
          metadata: metadata.value,
          expires_at: new Date(now.getTime() + RUN_LIFETIME_DAYS * DAY_MS).toISOString(),
        },
      },
    ),
  );
  if (!run) throw new Error("run insert returned nothing");
  return reply(201, {
    run_id: run.id,
    status: "open",
    benchmark_id: id,
    expires_at: run.expires_at,
    samples_per_question: getBenchmark(id)?.samples_per_question,
    total: questionsOf(id).size,
    questions: [...questionsOf(id).values()].map(publicQuestion),
  });
}

async function listRuns(config: RunsConfig, caller: Caller, now: Date): Promise<ApiResult> {
  const found = await rows<RunRow>(
    db(config, "GET", "score_runs", {
      user_id: `eq.${caller.userId}`,
      select: RUN_COLUMNS,
      order: "created_at.desc",
      limit: "50",
    }),
  );
  const ids = found.flatMap((r) => (r.submission_id === null ? [] : [r.submission_id]));
  const states = ids.length
    ? await rows<{ id: number; status: string }>(
        db(config, "GET", "submissions", {
          id: `in.(${ids.join(",")})`,
          user_id: `eq.${caller.userId}`,
          select: "id,status",
        }),
      )
    : [];
  const scoring = new Map(states.map((s) => [Number(s.id), s.status]));
  // The same status GET /v1/runs/{run_id} gives.
  const statusOf = (r: RunRow) => {
    if (isExpired(r, now)) return "expired";
    if (r.status === "open" || r.status === "practice_complete") return r.status;
    return scoring.get(Number(r.submission_id)) ?? "validating";
  };
  return reply(200, {
    runs: found.map((r) => ({
      run_id: r.id,
      benchmark_id: r.benchmark_id,
      system: `${r.metadata.system_name} ${r.metadata.system_version}`,
      status: statusOf(r),
      created_at: r.created_at,
    })),
  });
}

const NOT_OPEN = "this run was already submitted; start a new run to send different answers";

async function putAnswers(
  request: Request,
  config: RunsConfig,
  run: RunRow,
  benchmark: Benchmark,
  now: Date,
): Promise<ApiResult> {
  if (isExpired(run, now)) return fail(410, "this run has expired; start a new one");
  if (run.status !== "open") return fail(409, NOT_OPEN);
  const body = await readJson(request, MAX_ANSWERS_BYTES);
  if (!body.ok) return body.result;
  const list = (body.value as { answers?: unknown } | null)?.answers;
  if (!Array.isArray(list) || list.length === 0) {
    return fail(400, 'body must be {"answers": [...]} with at least one answer');
  }
  if (list.length > MAX_BATCH) {
    return fail(400, `send at most ${MAX_BATCH} questions at a time, got ${list.length}`);
  }

  const questions = questionsOf(run.benchmark_id);
  const good = new Map<string, Sample[]>();
  const errors: AnswerError[] = [];
  for (const item of list) {
    const res = validateAnswer(item, questions, benchmark.samples_per_question);
    if (!res.ok) errors.push(res.error);
    else if (good.has(res.questionId)) {
      errors.push({
        question_id: res.questionId,
        error: "sent twice in this upload; kept the first",
      });
    } else good.set(res.questionId, res.samples);
  }

  if (good.size) {
    try {
      await db(
        config,
        "POST",
        "score_run_answers",
        { on_conflict: "run_id,question_id" },
        {
          prefer: "resolution=merge-duplicates,return=minimal",
          body: [...good].map(([question_id, samples]) => ({
            run_id: run.id,
            question_id,
            samples,
            updated_at: now.toISOString(),
          })),
        },
      );
    } catch (err) {
      // The database refuses answers once a submit call has claimed the run.
      if (err instanceof DbError && err.code === "P0001") return fail(409, NOT_OPEN);
      throw err;
    }
  }
  return reply(good.size ? 200 : 422, {
    ...(good.size ? {} : { error: "no answer in this upload could be saved" }),
    saved: good.size,
    errors,
    ...progress(run, await answeredIds(config, run)),
  });
}

/**
 * Write the run and its answers to R2 as one JSON object.
 *
 * It's a multipart upload fed one page of answers at a time: a run of every
 * question has about 200,000 answers, too many to hold in a Worker's memory.
 */
async function stageBundle(config: RunsConfig, run: RunRow, key: string, now: Date): Promise<void> {
  const { contact_email: _private, ...metadata } = run.metadata;
  const upload = await config.bucket.createMultipartUpload(key, {
    httpMetadata: { contentType: "application/json" },
    customMetadata: { user_id: run.user_id, run_id: run.id, auth_method: "api_key" },
  });
  try {
    const parts: R2UploadedPart[] = [];
    const encoder = new TextEncoder();
    // R2 wants every part but the last to be the same size.
    const part = new Uint8Array(STAGE_PART_BYTES);
    let used = 0;
    const flush = async () => {
      parts.push(await upload.uploadPart(parts.length + 1, part.slice(0, used)));
      used = 0;
    };
    const write = async (text: string) => {
      let bytes = encoder.encode(text);
      while (bytes.length) {
        const n = Math.min(bytes.length, part.length - used);
        part.set(bytes.subarray(0, n), used);
        used += n;
        bytes = bytes.subarray(n);
        if (used === part.length) await flush();
      }
    };

    const head = JSON.stringify({
      kind: "synthbench-api-run",
      benchmark_id: run.benchmark_id,
      submitted_at: now.toISOString(),
      metadata,
    });
    await write(`${head.slice(0, -1)},"answers":{`);
    let count = 0;
    for (;;) {
      const page = await rows<{ question_id: string; samples: Sample[] }>(
        db(config, "GET", "score_run_answers", {
          run_id: `eq.${run.id}`,
          select: "question_id,samples",
          order: "question_id",
          limit: String(ANSWER_PAGE),
          offset: String(count),
        }),
      );
      for (const r of page) {
        const entry = `${JSON.stringify(r.question_id)}:${JSON.stringify(r.samples)}`;
        await write(count++ ? `,${entry}` : entry);
      }
      if (page.length < ANSWER_PAGE) break;
    }
    const total = questionsOf(run.benchmark_id).size;
    if (count !== total) throw new Error(`staged ${count} of ${total} answers`);
    await write("}}");
    if (used) await flush();
    await upload.complete(parts);
  } catch (err) {
    await upload.abort().catch(() => undefined);
    throw err;
  }
}

async function submitRun(
  config: RunsConfig,
  run: RunRow,
  benchmark: Benchmark,
  caller: Caller,
  now: Date,
): Promise<ApiResult> {
  // Asking again after a lost response must not submit twice.
  if (run.status === "submitted" || run.status === "practice_complete") {
    return reply(200, await runView(config, run, now));
  }
  if (isExpired(run, now)) return fail(410, "this run has expired; start a new one");
  const done = progress(run, await answeredIds(config, run));
  if (done.missing.length) {
    return fail(422, `${done.total - done.answered} question(s) have no answers yet`, done);
  }

  if (!benchmark.practice) {
    const recent = await rows<{ id: string }>(
      db(config, "GET", "score_runs", {
        user_id: `eq.${run.user_id}`,
        id: `neq.${run.id}`,
        status: "in.(submitting,submitted)",
        submit_started_at: `gte.${new Date(now.getTime() - DAY_MS).toISOString()}`,
        select: "id",
      }),
    );
    // Scores come back automatically, so unlimited tries would let someone
    // work out the private answers one submission at a time.
    if (recent.length >= MAX_SCORED_RUNS_PER_DAY) {
      return fail(429, `limit reached: ${MAX_SCORED_RUNS_PER_DAY} scored runs per day`);
    }
  }

  // Claim the run. Only one call can win, and from here answers are frozen.
  // Two plain updates rather than one or=(): PostgREST checks or=() again on
  // the updated row, which no longer matches.
  const claim = async (from: Record<string, string>): Promise<boolean> => {
    const claimed = await rows<{ id: string }>(
      db(
        config,
        "PATCH",
        "score_runs",
        { id: `eq.${run.id}`, ...from, select: "id" },
        {
          prefer: "return=representation",
          body: {
            status: benchmark.practice ? "practice_complete" : "submitting",
            submit_started_at: now.toISOString(),
          },
        },
      ),
    );
    return claimed.length > 0;
  };
  const stale = new Date(now.getTime() - STALE_SUBMIT_MS).toISOString();
  const won =
    (await claim({ status: "eq.open" })) ||
    (await claim({ status: "eq.submitting", submit_started_at: `lt.${stale}` }));
  if (!won) return fail(409, "this run is already being submitted");
  if (benchmark.practice) {
    await dropAnswers(config, run.id);
    return reply(200, await runView(config, { ...run, status: "practice_complete" }, now));
  }

  let submissionId: number | null = null;
  let filePath: string;
  try {
    filePath = stagingKeyFor(run.user_id, now);
    await stageBundle(config, run, filePath, now);
    const input: InsertRowInput = {
      userId: run.user_id,
      filePath,
      requestIp: caller.ip,
      userAgent: caller.userAgent,
      apiKeyId: caller.apiKeyId,
      meta: {
        modelName: `${run.metadata.system_name} ${run.metadata.system_version}`,
        dataset: run.benchmark_id,
        framework: "scoring API",
        nQuestions: done.total,
      },
    };
    submissionId = (await insertSubmission(input, config)).id;
    await db(
      config,
      "PATCH",
      "score_runs",
      { id: `eq.${run.id}` },
      {
        prefer: "return=minimal",
        body: { status: "submitted", submission_id: submissionId },
      },
    );
  } catch (err) {
    // Reopen, so the partner can simply call submit again.
    console.error("[runs] submit failed", (err as Error).message);
    await db(
      config,
      "PATCH",
      "score_runs",
      { id: `eq.${run.id}` },
      { prefer: "return=minimal", body: { status: "open", submit_started_at: null } },
    ).catch(() => undefined);
    if (submissionId !== null) {
      await markRejected(
        submissionId,
        "submit was interrupted; the run was reopened",
        config,
      ).catch(() => undefined);
    }
    return fail(502, "couldn't submit the run; your answers are safe, so try again");
  }

  await dropAnswers(config, run.id).catch((err: unknown) => {
    console.warn("[runs] leftover answers", run.id, (err as Error).message);
  });
  try {
    await config.dispatch({ submissionId, filePath });
  } catch (err) {
    // The answers are staged; an operator can start the workflow by hand.
    console.error("[runs] dispatch failed", submissionId, (err as Error).message);
  }
  const submitted: RunRow = { ...run, status: "submitted", submission_id: submissionId };
  return reply(202, await runView(config, submitted, now));
}

const dropAnswers = (config: RunsConfig, runId: string) =>
  db(config, "DELETE", "score_run_answers", { run_id: `eq.${runId}` });

// ---------- Routing ----------

const notAllowed = (methods: string): ApiResult => fail(405, `method not allowed; use ${methods}`);

/** Routes that need no API key. Returns null for anything else. */
export function handlePublicV1(method: string, pathname: string): ApiResult | null {
  const path = pathname.replace(/\/+$/, "");
  if (path === "/v1" || path === "/v1/benchmarks") {
    if (method !== "GET") return notAllowed("GET");
    return reply(200, {
      benchmarks: benchmarkIds().map(benchmarkSummary),
      next: "GET /v1/benchmarks/{benchmark_id} for the full contract. Runs need an API key.",
      get_an_api_key: KEYS_URL,
    });
  }
  const m = /^\/v1\/benchmarks\/([^/]+)$/.exec(path);
  if (!m) return null;
  if (method !== "GET") return notAllowed("GET");
  const contract = benchmarkContract(m[1] ?? "");
  return contract ? reply(200, contract) : fail(404, "unknown benchmark", benchmarkHint());
}

/** Everything under /v1/runs. The caller is already authenticated. */
export async function handleRuns(
  request: Request,
  url: URL,
  config: RunsConfig,
  caller: Caller,
  now: Date = new Date(),
): Promise<ApiResult> {
  const path = url.pathname.replace(/\/+$/, "");
  const method = request.method;
  if (path === "/v1/runs") {
    if (method === "POST") return startRun(request, config, caller, now);
    if (method === "GET") return listRuns(config, caller, now);
    return notAllowed("GET or POST");
  }
  const m = /^\/v1\/runs\/(run_[0-9a-f]{32})(?:\/(questions|answers|submit))?$/.exec(path);
  if (!m?.[1]) return fail(404, "not found");
  // Someone else's run looks the same as one that doesn't exist.
  const run = await loadRun(config, caller.userId, m[1]);
  const benchmark = run && getBenchmark(run.benchmark_id);
  if (!run || !benchmark) return fail(404, "no such run");

  switch (m[2]) {
    case "questions": {
      if (method !== "GET") return notAllowed("GET");
      const all = [...questionsOf(run.benchmark_id).values()];
      const skip =
        url.searchParams.get("missing") === "true"
          ? await answeredIds(config, run)
          : new Set<string>();
      return reply(200, {
        run_id: run.id,
        samples_per_question: benchmark.samples_per_question,
        questions: all.filter((q) => !skip.has(q.id)).map(publicQuestion),
      });
    }
    case "answers":
      return method === "PUT"
        ? putAnswers(request, config, run, benchmark, now)
        : notAllowed("PUT");
    case "submit":
      return method === "POST"
        ? submitRun(config, run, benchmark, caller, now)
        : notAllowed("POST");
    default:
      if (method === "GET") return reply(200, await runView(config, run, now));
      if (method !== "DELETE") return notAllowed("GET or DELETE");
      if (run.status !== "open") return fail(409, "only a run that isn't submitted can be deleted");
      await db(config, "DELETE", "score_runs", { id: `eq.${run.id}`, status: "eq.open" });
      return reply(200, { run_id: run.id, deleted: true });
  }
}
