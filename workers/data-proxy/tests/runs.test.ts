// Scoring API, driven through the real Worker entrypoint. The fake below
// implements the slice of PostgREST the API uses.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { sha256Hex } from "../src/apiKey";
import {
  MAX_OPEN_RUNS,
  MAX_RAW_TEXT,
  MAX_SCORED_RUNS_PER_DAY,
  METADATA_FIELDS,
  benchmarkContract,
  benchmarkIds,
  questionsOf,
  validateMetadata,
} from "../src/benchmarks";
import worker from "../src/index";

const KEY = `sb_${"a".repeat(32)}`;
const OTHER_KEY = `sb_${"b".repeat(32)}`;
const READ_KEY = `sb_${"c".repeat(32)}`;

const METADATA = {
  system_name: "Acme Panel",
  system_version: "2.1",
  organization: "Acme Research",
  contact_email: "ops@example.com",
  method: "One simulated respondent per sample.",
  models: ["undisclosed"],
  survey_data_use: "none",
};

type Row = Record<string, unknown>;

class FakeDb {
  tables: Record<string, Row[]> = {
    api_keys: [],
    score_runs: [],
    score_run_answers: [],
    submissions: [],
  };
  dispatches: unknown[] = [];
  failOn: ((method: string, table: string, body: unknown) => boolean) | null = null;
  dispatchStatus = 204;

  matches(row: Row, params: URLSearchParams): boolean {
    for (const [col, cond] of params) {
      if (["select", "order", "limit", "offset", "on_conflict"].includes(col)) continue;
      const dot = cond.indexOf(".");
      const op = cond.slice(0, dot);
      const want = cond.slice(dot + 1);
      const have = row[col] === null || row[col] === undefined ? null : String(row[col]);
      const ok =
        op === "eq"
          ? have === want
          : op === "neq"
            ? have !== want
            : op === "is"
              ? have === null
              : op === "gte"
                ? have !== null && have >= want
                : op === "lt"
                  ? have !== null && have < want
                  : op === "lte"
                    ? have !== null && have <= want
                    : op === "in"
                      ? want
                          .slice(1, -1)
                          .split(",")
                          .includes(have ?? "")
                      : false;
      if (!ok) return false;
    }
    return true;
  }

  fetch = async (input: string | URL | Request, init?: RequestInit): Promise<Response> => {
    const url = new URL(String(input));
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    if (url.hostname === "api.github.com") {
      this.dispatches.push(body);
      return new Response(null, { status: this.dispatchStatus });
    }
    const table = url.pathname.split("/").pop() ?? "";
    const method = init?.method ?? "GET";
    if (this.failOn?.(method, table, body)) return new Response("{}", { status: 503 });
    const all = this.tables[table];
    if (!all) throw new Error(`unexpected table ${table}`);
    const hit = all.filter((r) => this.matches(r, url.searchParams));

    if (method === "GET") {
      const offset = Number(url.searchParams.get("offset") ?? 0);
      // PostgREST never returns more than 1000 rows, whatever the limit says.
      const limit = Math.min(Number(url.searchParams.get("limit") ?? 1000), 1000);
      const order = url.searchParams.get("order")?.split(".")[0];
      const sorted = order
        ? [...hit].sort((a, b) => (String(a[order]) < String(b[order]) ? -1 : 1))
        : hit;
      return Response.json(sorted.slice(offset, offset + limit), {
        headers: { "Content-Range": `0-0/${hit.length}` },
      });
    }
    if (method === "DELETE") {
      this.tables[table] = all.filter((r) => !hit.includes(r));
      return new Response(null, { status: 204 });
    }
    if (method === "PATCH") {
      for (const r of hit) Object.assign(r, body);
      return Response.json(hit);
    }
    const added: Row[] = (Array.isArray(body) ? body : [body]).map((r: Row) => ({ ...r }));
    for (const r of added) {
      if (table === "score_run_answers") {
        const run = this.tables.score_runs?.find((x) => x.id === r.run_id);
        if (run?.status !== "open") return Response.json({ code: "P0001" }, { status: 400 });
        this.tables[table] = (this.tables[table] ?? []).filter(
          (x) => x.run_id !== r.run_id || x.question_id !== r.question_id,
        );
      }
      if (table === "submissions") r.id = 100 + all.length;
      if (table === "score_runs") {
        Object.assign(r, {
          status: "open",
          submission_id: null,
          created_at: new Date().toISOString(),
        });
      }
      this.tables[table]?.push(r);
    }
    return Response.json(added, { status: 201 });
  };
}

let db: FakeDb;
let puts: { key: string; value: string }[];

beforeEach(async () => {
  db = new FakeDb();
  puts = [];
  aborted = 0;
  failPart = 0;
  for (const [id, key, user, scope] of [
    [1, KEY, "user-1", "submit"],
    [2, OTHER_KEY, "user-2", "both"],
    [3, READ_KEY, "user-3", "read"],
  ] as const) {
    db.tables.api_keys?.push({
      id,
      user_id: user,
      scope,
      key_prefix: key.slice(0, 8),
      key_hash: await sha256Hex(key),
      expires_at: null,
      revoked_at: null,
    });
  }
  vi.stubGlobal("fetch", db.fetch);
  vi.spyOn(console, "error").mockImplementation(() => undefined);
});
afterEach(() => vi.restoreAllMocks());

let aborted = 0;
let failPart = 0;
/** An R2 multipart upload with R2's own size rules. */
function fakeMultipart(key: string) {
  const parts = new Map<number, Uint8Array>();
  return {
    uploadPart: async (partNumber: number, value: Uint8Array) => {
      if (partNumber === failPart) throw new Error("R2 is down");
      parts.set(partNumber, value);
      return { partNumber, etag: `e${partNumber}` };
    },
    complete: async (listed: { partNumber: number }[]) => {
      const all = listed.map((p) => parts.get(p.partNumber) as Uint8Array);
      for (const p of all.slice(0, -1)) {
        if (p.length < 5 * 1024 * 1024 || p.length !== all[0]?.length) {
          throw new Error("every part but the last must be the same size, at least 5 MiB");
        }
      }
      puts.push({ key, value: await new Blob(all as Uint8Array<ArrayBuffer>[]).text() });
    },
    abort: async () => {
      aborted++;
    },
  };
}

async function call(
  method: string,
  path: string,
  body?: unknown,
  key: string | null = KEY,
  // biome-ignore lint/suspicious/noExplicitAny: response shapes vary per route
): Promise<{ status: number; json: any }> {
  const env = {
    SUBMISSIONS_BUCKET: {
      createMultipartUpload: async (key: string) => fakeMultipart(key),
    },
    SUPABASE_URL: "https://db.example",
    SUPABASE_JWT_AUD: "authenticated",
    SUPABASE_SERVICE_ROLE_KEY: "service",
    ALLOWED_ORIGINS: "https://synthbench.org",
    GITHUB_DISPATCH_TOKEN: "t",
    GITHUB_DISPATCH_REPO: "o/r",
    GITHUB_DISPATCH_WORKFLOW: "process-submission.yml",
    GITHUB_DISPATCH_REF: "main",
  } as unknown as Parameters<typeof worker.fetch>[1];
  const res = await worker.fetch(
    new Request(`https://api.synthbench.org${path}`, {
      method,
      headers: key ? { Authorization: `Bearer ${key}` } : {},
      ...(body === undefined
        ? {}
        : { body: typeof body === "string" ? body : JSON.stringify(body) }),
    }),
    env,
    { waitUntil() {}, passThroughOnException() {} } as unknown as ExecutionContext,
  );
  return { status: res.status, json: await res.json() };
}

const start = async (benchmark_id = "practice-v1", key = KEY): Promise<string> => {
  const res = await call("POST", "/v1/runs", { benchmark_id, metadata: METADATA }, key);
  expect(res.status).toBe(201);
  return res.json.run_id;
};
const answer = (question_id: string, n: number, option = "A") => ({
  question_id,
  samples: Array.from({ length: n }, () => ({ option, raw_text: `(${option})` })),
});
const ids = (benchmark: string) => [...questionsOf(benchmark).keys()];
async function answerAll(run: string, benchmark: string, n: number) {
  const all = ids(benchmark);
  for (let i = 0; i < all.length; i += 100) {
    const answers = all.slice(i, i + 100).map((id) => answer(id, n));
    const res = await call("PUT", `/v1/runs/${run}/answers`, { answers });
    expect(res.status).toBe(200);
  }
}
const completed = async (benchmark = "opinionsqa-100-v1") => {
  const run = await start(benchmark);
  await answerAll(run, benchmark, 30);
  return run;
};

describe("contract", () => {
  it("is public and lists every benchmark", async () => {
    const list = await call("GET", "/v1/benchmarks", undefined, null);
    expect(list.status).toBe(200);
    expect(
      list.json.benchmarks.map((b: Row) => [b.benchmark_id, b.questions, b.total_answers]),
    ).toEqual([
      ["index-v1", 375, 11250],
      ["all-v1", 6737, 202110],
      ["opinionsqa-100-v1", 100, 3000],
      ["opinionsqa-full-v1", 684, 20520],
      ["subpop-full-v1", 3344, 100320],
      ["globalopinionqa-full-v1", 2555, 76650],
      ["gss-full-v1", 75, 2250],
      ["ntia-full-v1", 79, 2370],
      ["practice-v1", 5, 15],
    ]);
  });

  it("describes metadata and answers as JSON Schema", async () => {
    const { json } = await call("GET", "/v1/benchmarks/index-v1", undefined, null);
    expect(json.metadata_schema.required).toEqual(
      Object.keys(METADATA_FIELDS).filter((k) => METADATA_FIELDS[k]?.required),
    );
    expect(json.metadata_schema.properties.contact_email.description).toMatch(/Private\.$/);
    expect(json.answers_schema.properties.answers.items.properties.samples.minItems).toBe(30);
    expect(json.datasets.map((d: Row) => d.dataset)).toEqual([
      "opinionsqa",
      "subpop",
      "gss",
      "globalopinionqa",
    ]);
  });

  it("never mentions human answers or which questions are private", () => {
    for (const id of benchmarkIds()) {
      expect(JSON.stringify(benchmarkContract(id))).not.toMatch(/human_distribution|holdout/);
    }
  });

  it("404s unknown benchmarks, including Object.prototype names", async () => {
    for (const id of ["nope", "constructor", "__proto__"]) {
      expect((await call("GET", `/v1/benchmarks/${id}`, undefined, null)).status).toBe(404);
    }
  });
});

describe("access", () => {
  it("needs a key with submit access", async () => {
    expect((await call("GET", "/v1/runs", undefined, null)).status).toBe(401);
    expect((await call("GET", "/v1/runs", undefined, "sb_short")).status).toBe(401);
    expect((await call("GET", "/v1/runs", undefined, READ_KEY)).status).toBe(403);
    expect((await call("GET", "/v1/runs")).status).toBe(200);
  });

  it("hides other people's runs on every route", async () => {
    const run = await start();
    for (const [method, suffix] of [
      ["GET", ""],
      ["DELETE", ""],
      ["GET", "/questions"],
      ["PUT", "/answers"],
      ["POST", "/submit"],
    ] as const) {
      const res = await call(
        method,
        `/v1/runs/${run}${suffix}`,
        method === "PUT" ? {} : undefined,
        OTHER_KEY,
      );
      expect(res.status, `${method} ${suffix}`).toBe(404);
    }
    expect((await call("GET", "/v1/runs", undefined, OTHER_KEY)).json.runs).toEqual([]);
    expect(db.tables.score_runs).toHaveLength(1);
  });
});

describe("starting a run", () => {
  it("returns lettered questions", async () => {
    const res = await call("POST", "/v1/runs", { benchmark_id: "index-v1", metadata: METADATA });
    expect(res.status).toBe(201);
    expect(res.json.questions).toHaveLength(375);
    expect(res.json.questions[0].options[0]).toEqual({ option: "A", text: expect.any(String) });
    const global = res.json.questions.find((q: Row) => q.dataset === "globalopinionqa");
    expect(global.countries.length).toBeGreaterThan(0);
  });

  it("reports every metadata problem at once", async () => {
    const res = await call("POST", "/v1/runs", {
      benchmark_id: "practice-v1",
      metadata: {
        ...METADATA,
        organization: undefined,
        contact_email: "nope",
        system_name: "<b>x",
        extra: 1,
      },
    });
    expect(res.status).toBe(422);
    expect(res.json.errors.map((e: Row) => e.field).sort()).toEqual([
      "contact_email",
      "extra",
      "organization",
      "system_name",
    ]);
    expect(db.tables.score_runs).toHaveLength(0);
  });

  it("caps open runs, and expired ones don't count", async () => {
    for (let i = 0; i < MAX_OPEN_RUNS; i++) await start();
    const full = await call("POST", "/v1/runs", {
      benchmark_id: "practice-v1",
      metadata: METADATA,
    });
    expect(full.status).toBe(429);
    for (const r of db.tables.score_runs ?? []) r.expires_at = "2020-01-01T00:00:00.000Z";
    await start();
    expect(db.tables.score_runs).toHaveLength(1);
  });
});

describe("metadata rules", () => {
  it("rejects names that would break ids or spoof markup", () => {
    for (const bad of ["a/b", "a_b", "a@b", "a=b", "<x>", " ", "Société", "-x"]) {
      expect(validateMetadata({ ...METADATA, system_name: bad }).ok, bad).toBe(false);
    }
  });
  it("only takes https links", () => {
    expect(validateMetadata({ ...METADATA, url: "javascript:alert(1)" }).ok).toBe(false);
    expect(validateMetadata({ ...METADATA, url: 'https://x.y/"onclick=' }).ok).toBe(false);
    expect(validateMetadata({ ...METADATA, url: "https://acme.example/panel?x=1" }).ok).toBe(true);
  });
});

describe("answers", () => {
  it("saves the good ones, explains the bad ones, and tracks progress", async () => {
    const run = await start();
    const [q1, q2, q3, q4, q5] = ids("practice-v1") as [string, string, string, string, string];
    const res = await call("PUT", `/v1/runs/${run}/answers`, {
      answers: [
        {
          question_id: q1,
          samples: [
            { option: "A", raw_text: "a" },
            { refusal: true, raw_text: "no" },
            { invalid: true, raw_text: "??" },
          ],
        },
        answer(q2, 2),
        answer(q3, 3, "Z"),
        { question_id: q4, samples: [{ option: "A" }, { option: "A" }, { option: "A" }] },
        answer("NOPE", 3),
        answer(q1, 3),
      ],
    });
    expect(res.status).toBe(200);
    expect(res.json).toMatchObject({ saved: 1, answered: 1, total: 5, missing: [q2, q3, q4, q5] });
    expect(res.json.errors.map((e: Row) => e.question_id)).toEqual([q2, q3, q4, "NOPE", q1]);
    expect(res.json.errors[0].error).toBe("needs exactly 3 samples, got 2");
    expect(res.json.errors[1].error).toMatch(/letter from A to [B-Z]$/);
    const left = await call("GET", `/v1/runs/${run}/questions?missing=true`);
    expect(left.json.questions).toHaveLength(4);
  });

  it("replaces an answer that is sent again", async () => {
    const run = await start();
    const [q1] = ids("practice-v1") as [string];
    await call("PUT", `/v1/runs/${run}/answers`, { answers: [answer(q1, 3, "A")] });
    await call("PUT", `/v1/runs/${run}/answers`, { answers: [answer(q1, 3, "B")] });
    expect(db.tables.score_run_answers).toHaveLength(1);
    expect(JSON.stringify(db.tables.score_run_answers)).toContain('"option":"B"');
  });

  it.each([
    [{ option: "A", refusal: true, raw_text: "x" }, "exactly one"],
    [{ raw_text: "x" }, "exactly one"],
    [{ refusal: false, raw_text: "x" }, "can only be true"],
    [{ option: "a", raw_text: "x" }, "letter from"],
    [{ option: "", raw_text: "x" }, "letter from"],
    [{ option: "A", raw_text: "x".repeat(MAX_RAW_TEXT + 1) }, "over 1000"],
    [{ option: "A", raw_text: "x\u0000" }, "NUL"],
    [{ option: "A", raw_text: "x", persona: 1 }, "unknown field"],
  ])("refuses %j", async (sample, message) => {
    const run = await start();
    const [q1] = ids("practice-v1") as [string];
    const res = await call("PUT", `/v1/runs/${run}/answers`, {
      answers: [{ question_id: q1, samples: [sample, sample, sample] }],
    });
    expect(res.status).toBe(422);
    expect(res.json.errors[0].error).toContain(message);
  });

  it("refuses broken bodies and oversized batches", async () => {
    const path = `/v1/runs/${await start()}/answers`;
    expect((await call("PUT", path, "{")).status).toBe(400);
    expect((await call("PUT", path, "null")).status).toBe(400);
    expect((await call("PUT", path, { answers: [] })).status).toBe(400);
    expect((await call("PUT", path, { answers: Array(101).fill({}) })).status).toBe(400);
    expect((await call("PUT", path, `"${"x".repeat(4 * 1024 * 1024)}"`)).status).toBe(413);
  });

  it("refuses answers after expiry", async () => {
    const run = await start();
    for (const r of db.tables.score_runs ?? []) r.expires_at = "2020-01-01T00:00:00.000Z";
    const res = await call("PUT", `/v1/runs/${run}/answers`, { answers: [answer("x", 3)] });
    expect(res.status).toBe(410);
    expect((await call("GET", `/v1/runs/${run}`)).json.status).toBe("expired");
  });
});

describe("submitting", () => {
  it("won't take an incomplete run", async () => {
    const run = await start("opinionsqa-100-v1");
    const res = await call("POST", `/v1/runs/${run}/submit`);
    expect(res.status).toBe(422);
    expect(res.json).toMatchObject({ answered: 0, total: 100 });
    expect(res.json.missing).toHaveLength(100);
    expect(puts).toHaveLength(0);
  });

  it("finishes a practice run without scoring or publishing", async () => {
    const run = await start();
    await answerAll(run, "practice-v1", 3);
    const res = await call("POST", `/v1/runs/${run}/submit`);
    expect(res.json.status).toBe("practice_complete");
    expect(puts).toHaveLength(0);
    expect(db.dispatches).toHaveLength(0);
    expect(db.tables.submissions).toHaveLength(0);
  });

  it("stages one bundle with every answer and no contact email, then dispatches", async () => {
    const run = await start("opinionsqa-full-v1");
    await answerAll(run, "opinionsqa-full-v1", 30);
    const res = await call("POST", `/v1/runs/${run}/submit`);
    expect(res.status).toBe(202);
    expect(res.json).toMatchObject({ status: "validating", submission_id: 100 });
    expect(puts).toHaveLength(1);
    const bundle = JSON.parse(puts[0]?.value ?? "{}");
    expect(bundle.kind).toBe("synthbench-api-run");
    expect(Object.keys(bundle.answers).sort()).toEqual(ids("opinionsqa-full-v1").sort());
    expect(puts[0]?.value).not.toContain("ops@example.com");
    expect(db.dispatches).toEqual([
      { ref: "main", inputs: { submission_id: "100", file_path: puts[0]?.key } },
    ]);
    expect(db.tables.submissions?.[0]).toMatchObject({
      user_id: "user-1",
      model_name: "Acme Panel 2.1",
      dataset: "opinionsqa-full-v1",
    });
    expect(db.tables.score_run_answers).toHaveLength(0);
  });

  it("handles a run of every question, far more than one database page", async () => {
    const run = await start("all-v1");
    const all = ids("all-v1");
    const last = all.pop() as string;
    const raw_text = "Größtenteils, würde ich sagen. ".repeat(3);
    const samples = Array.from({ length: 30 }, () => ({ option: "A", raw_text }));
    // Straight into the table: 67 uploads would test nothing new.
    db.tables.score_run_answers = all.map((question_id) => ({ run_id: run, question_id, samples }));
    const early = await call("POST", `/v1/runs/${run}/submit`);
    expect(early.status).toBe(422);
    expect(early.json).toMatchObject({ answered: 6736, total: 6737, missing: [last] });
    const put = await call("PUT", `/v1/runs/${run}/answers`, { answers: [answer(last, 30)] });
    expect(put.json).toMatchObject({ saved: 1, answered: 6737, missing: [] });

    expect((await call("POST", `/v1/runs/${run}/submit`)).status).toBe(202);
    const text = puts[0]?.value ?? "";
    expect(new Blob([text]).size).toBeGreaterThan(16 * 1024 * 1024); // several parts
    const bundle = JSON.parse(text);
    expect(Object.keys(bundle.answers)).toHaveLength(6737);
    expect(bundle.answers[all[0] as string]).toEqual(samples);
    expect(bundle.answers[last]).toEqual(answer(last, 30).samples);
  });

  it("reopens the run and drops the upload if storage fails", async () => {
    const run = await completed();
    failPart = 1;
    expect((await call("POST", `/v1/runs/${run}/submit`)).status).toBe(502);
    expect(aborted).toBe(1);
    expect(db.tables.submissions).toHaveLength(0);
    expect((await call("GET", `/v1/runs/${run}`)).json).toMatchObject({
      status: "open",
      answered: 100,
    });
    failPart = 0;
    expect((await call("POST", `/v1/runs/${run}/submit`)).status).toBe(202);
  });

  it("submits once however often it's asked", async () => {
    const run = await completed();
    const both = await Promise.all([
      call("POST", `/v1/runs/${run}/submit`),
      call("POST", `/v1/runs/${run}/submit`),
    ]);
    // The loser sees 409 mid-submit, or 200 if the winner had already finished.
    const statuses = both.map((r) => r.status);
    expect(statuses.filter((x) => x === 202)).toHaveLength(1);
    expect([200, 409]).toContain(statuses.find((x) => x !== 202));
    expect((await call("POST", `/v1/runs/${run}/submit`)).status).toBe(200);
    expect(db.tables.submissions).toHaveLength(1);
    expect(db.dispatches).toHaveLength(1);
  });

  it("lets a submit that died be retried, but only once it's clearly dead", async () => {
    const run = await completed();
    const row = db.tables.score_runs?.[0] as Row;
    const ago = (min: number) => new Date(Date.now() - min * 60_000).toISOString();
    Object.assign(row, { status: "submitting", submit_started_at: ago(9) });
    expect((await call("POST", `/v1/runs/${run}/submit`)).status).toBe(409);
    row.submit_started_at = ago(11);
    expect((await call("POST", `/v1/runs/${run}/submit`)).status).toBe(202);
  });

  it("freezes a submitted run", async () => {
    const run = await completed();
    await call("POST", `/v1/runs/${run}/submit`);
    const [q1] = ids("opinionsqa-100-v1") as [string];
    const put = await call("PUT", `/v1/runs/${run}/answers`, { answers: [answer(q1, 30)] });
    expect(put.status).toBe(409);
    expect((await call("DELETE", `/v1/runs/${run}`)).status).toBe(409);
  });

  it.each([
    ["recording the submission", (m: string, t: string) => m === "POST" && t === "submissions"],
    [
      "linking it to the run",
      (m: string, t: string, b: unknown) =>
        m === "PATCH" && t === "score_runs" && (b as Row).status === "submitted",
    ],
  ])("reopens the run with its answers if %s fails", async (_what, failOn) => {
    const run = await completed();
    db.failOn = failOn;
    expect((await call("POST", `/v1/runs/${run}/submit`)).status).toBe(502);
    expect(db.dispatches).toHaveLength(0);
    db.failOn = null;
    expect((await call("GET", `/v1/runs/${run}`)).json).toMatchObject({
      status: "open",
      answered: 100,
    });
    expect((await call("POST", `/v1/runs/${run}/submit`)).status).toBe(202);
    expect(db.dispatches).toHaveLength(1);
  });

  it("still accepts the run if the workflow can't be started", async () => {
    const run = await completed();
    db.dispatchStatus = 500;
    const res = await call("POST", `/v1/runs/${run}/submit`);
    expect(res.status).toBe(202);
    expect(res.json.status).toBe("validating");
  });

  it("caps scored runs per day", async () => {
    const run = await completed();
    for (let i = 0; i < MAX_SCORED_RUNS_PER_DAY; i++) {
      db.tables.score_runs?.push({
        id: `old-${i}`,
        user_id: "user-1",
        status: "submitted",
        submit_started_at: new Date().toISOString(),
      });
    }
    expect((await call("POST", `/v1/runs/${run}/submit`)).status).toBe(429);
    expect(puts).toHaveLength(0);
  });
});

describe("results", () => {
  it("shows scores in review, and links once published", async () => {
    const run = await completed();
    await call("POST", `/v1/runs/${run}/submit`);
    const row = db.tables.submissions?.[0] as Row;
    Object.assign(row, {
      status: "in_review",
      results: [{ run: "api_acme_x", on_leaderboard: true, sps: 0.8 }],
      review_url: "https://github.com/o/r/pull/1",
      rejection_reason: null,
    });
    const review = (await call("GET", `/v1/runs/${run}`)).json;
    expect(review).toMatchObject({ status: "in_review", review_url: row.review_url });
    expect(review.results[0]).toEqual({ run: "api_acme_x", on_leaderboard: false, sps: 0.8 });
    const listed = async () => (await call("GET", "/v1/runs")).json.runs[0].status;
    expect(await listed()).toBe("in_review");
    row.status = "rejected";
    expect(await listed()).toBe("rejected");
    const declined = (await call("GET", `/v1/runs/${run}`)).json;
    expect(declined.results[0].on_leaderboard).toBe(false);
    row.status = "published";
    const done = (await call("GET", `/v1/runs/${run}`)).json;
    expect(done.results[0].url).toBe("https://synthbench.org/run/api_acme_x/");
    expect(done.results[0].on_leaderboard).toBe(true);
  });

  it("hides database trouble behind a plain 502", async () => {
    db.failOn = (_m, t) => t === "score_runs";
    const res = await call("GET", "/v1/runs");
    expect(res.status).toBe(502);
    expect(JSON.stringify(res.json)).not.toMatch(/score_runs|503/);
  });
});
