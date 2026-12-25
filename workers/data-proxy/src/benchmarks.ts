// The question sets the scoring API serves, and the contract partners build to.
//
// Questions come from data/benchmarks/benchmarks.json (built by
// scripts/build-api-benchmarks.py), which the Python scorer reads too. The file
// has no human answers in it.

import file from "../../../data/benchmarks/benchmarks.json";

export interface Question {
  id: string;
  text: string;
  options: string[];
  countries?: string[];
}

export interface Part {
  dataset: string;
  first: number;
  suite: string | null;
}

export interface Benchmark {
  title: string;
  description: string;
  samples_per_question: number;
  practice: boolean;
  parts: Part[];
}

interface BenchmarkFile {
  benchmarks: Record<string, Benchmark>;
  datasets: Record<
    string,
    {
      population: string;
      license: string;
      source: string;
      source_url: string;
      questions: Question[];
    }
  >;
}

const FILE = file as BenchmarkFile;

export const DOCS_URL =
  "https://github.com/DataViking-Tech/SynthBench/blob/main/docs/scoring-api.md";
export const KEYS_URL = "https://synthbench.org/account/";

export const OPTION_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ";

/** Longest raw_text accepted per sample, in characters. */
export const MAX_RAW_TEXT = 1000;
/** Most questions accepted per upload. */
export const MAX_BATCH = 100;
/** Largest upload body. A full batch at the raw_text limit fits. */
export const MAX_ANSWERS_BYTES = 4 * 1024 * 1024;
export const RUN_LIFETIME_DAYS = 30;
export const MAX_OPEN_RUNS = 10;
export const MAX_SCORED_RUNS_PER_DAY = 5;

export function getBenchmark(id: string): Benchmark | null {
  return Object.hasOwn(FILE.benchmarks, id) ? (FILE.benchmarks[id] ?? null) : null;
}

export interface ServedQuestion extends Question {
  dataset: string;
}

const questionCache = new Map<string, Map<string, ServedQuestion>>();

/** Every question of a benchmark by id, in order. Parts can overlap. */
export function questionsOf(id: string): Map<string, ServedQuestion> {
  const hit = questionCache.get(id);
  if (hit) return hit;
  const out = new Map<string, ServedQuestion>();
  for (const part of getBenchmark(id)?.parts ?? []) {
    for (const q of (FILE.datasets[part.dataset]?.questions ?? []).slice(0, part.first)) {
      if (!out.has(q.id)) out.set(q.id, { ...q, dataset: part.dataset });
    }
  }
  questionCache.set(id, out);
  return out;
}

/** A question as partners see it: lettered options, and who was surveyed. */
export function publicQuestion(q: ServedQuestion) {
  return {
    question_id: q.id,
    dataset: q.dataset,
    text: q.text,
    options: q.options.map((text, i) => ({ option: OPTION_LETTERS[i], text })),
    ...(q.countries ? { countries: q.countries } : {}),
  };
}

// ---------- Metadata ----------

interface MetadataField {
  type: "string" | "string[]";
  required: boolean;
  /** Shown on the public site and in the public repository. */
  public: boolean;
  max: number;
  description: string;
  values?: string[];
  pattern?: { source: string; explain: string };
}

// Names become ids, file names and URLs, so they're kept to plain characters.
const NAME = {
  source: "^[A-Za-z0-9][A-Za-z0-9 .,+-]*$",
  explain: "use only unaccented letters, digits, spaces and . , + -",
};

export const METADATA_FIELDS: Record<string, MetadataField> = {
  system_name: {
    type: "string",
    required: true,
    public: true,
    max: 60,
    description: "Name to show on the leaderboard.",
    pattern: NAME,
  },
  system_version: {
    type: "string",
    required: true,
    public: true,
    max: 30,
    description: "Version of the system that answered. A new version gets its own row.",
    pattern: NAME,
  },
  organization: {
    type: "string",
    required: true,
    public: true,
    max: 60,
    description: "Company, lab or person responsible for the system.",
    pattern: NAME,
  },
  contact_email: {
    type: "string",
    required: true,
    public: false,
    max: 200,
    description: "Where we can reach you about this run. Never published.",
    pattern: { source: "^[^\\s@]+@[^\\s@]+\\.[^\\s@]+$", explain: "must be an email address" },
  },
  method: {
    type: "string",
    required: true,
    public: true,
    max: 1000,
    description:
      "How the system produces an answer, in a few sentences. Say what one sample is, for example one simulated respondent or one model call.",
  },
  models: {
    type: "string[]",
    required: true,
    public: true,
    max: 100,
    description:
      'Underlying AI models, for example ["gpt-6-luna"]. Use ["undisclosed"] if you can\'t say, or ["none"].',
  },
  survey_data_use: {
    type: "string",
    required: true,
    public: true,
    max: 20,
    values: ["none", "training", "retrieval", "both", "unknown"],
    description:
      "Whether the system saw results of the surveys behind these questions (Pew American Trends Panel, General Social Survey, Pew Global Attitudes, World Values Survey, NTIA Internet Use Survey): in training, by looking them up while answering, both, or none.",
  },
  survey_data_notes: {
    type: "string",
    required: false,
    public: true,
    max: 1000,
    description: "Anything to add about survey_data_use.",
  },
  url: {
    type: "string",
    required: false,
    public: true,
    max: 200,
    description: "Link to the system or its documentation.",
    pattern: { source: "^https://[^\\s\"'<>\\\\]+$", explain: "must be an https:// link" },
  },
};

const MAX_MODELS = 20;
// Line breaks and tabs are fine in descriptions; other control characters never are.
// biome-ignore lint/suspicious/noControlCharactersInRegex: rejecting them is the point
const CONTROL = /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/;

export interface FieldError {
  field: string;
  error: string;
}

export function validateMetadata(
  raw: unknown,
): { ok: true; value: Record<string, unknown> } | { ok: false; errors: FieldError[] } {
  if (raw === null || typeof raw !== "object" || Array.isArray(raw)) {
    return { ok: false, errors: [{ field: "metadata", error: "must be an object" }] };
  }
  const input = raw as Record<string, unknown>;
  const errors: FieldError[] = [];
  const value: Record<string, unknown> = {};
  for (const key of Object.keys(input)) {
    if (!Object.hasOwn(METADATA_FIELDS, key)) errors.push({ field: key, error: "unknown field" });
  }
  for (const [field, spec] of Object.entries(METADATA_FIELDS)) {
    const v = input[field];
    if (v === undefined || v === null || v === "") {
      if (spec.required) errors.push({ field, error: "required" });
      continue;
    }
    if (spec.type === "string[]") {
      const ok =
        Array.isArray(v) &&
        v.length > 0 &&
        v.length <= MAX_MODELS &&
        v.every(
          (x) => typeof x === "string" && x.trim() && x.length <= spec.max && !CONTROL.test(x),
        );
      if (ok) value[field] = (v as string[]).map((x) => x.trim());
      else
        errors.push({
          field,
          error: `must be a list of 1 to ${MAX_MODELS} strings, each up to ${spec.max} characters`,
        });
      continue;
    }
    const error = stringError(v, spec);
    if (error) errors.push({ field, error });
    else value[field] = (v as string).trim();
  }
  return errors.length ? { ok: false, errors } : { ok: true, value };
}

function stringError(v: unknown, spec: MetadataField): string | null {
  if (typeof v !== "string") return "must be a string";
  const text = v.trim();
  if (!text) return spec.required ? "required" : "must not be blank";
  if (text.length > spec.max) return `must be at most ${spec.max} characters`;
  if (CONTROL.test(text)) return "contains control characters";
  if (spec.values && !spec.values.includes(text)) {
    return `must be one of: ${spec.values.join(", ")}`;
  }
  if (spec.pattern && !new RegExp(spec.pattern.source).test(text)) return spec.pattern.explain;
  return null;
}

// ---------- Contract ----------

function metadataSchema() {
  return {
    type: "object",
    additionalProperties: false,
    required: Object.entries(METADATA_FIELDS)
      .filter(([, f]) => f.required)
      .map(([k]) => k),
    properties: Object.fromEntries(
      Object.entries(METADATA_FIELDS).map(([k, f]) => {
        const text = {
          type: "string",
          minLength: 1,
          maxLength: f.max,
          ...(f.values ? { enum: f.values } : {}),
          ...(f.pattern ? { pattern: f.pattern.source } : {}),
        };
        return [
          k,
          {
            ...(f.type === "string[]"
              ? { type: "array", minItems: 1, maxItems: MAX_MODELS, items: text }
              : text),
            description: `${f.description} ${f.public ? "Public." : "Private."}`,
          },
        ];
      }),
    ),
  };
}

function answersSchema(samples: number) {
  const rawText = {
    type: "string",
    minLength: 1,
    maxLength: MAX_RAW_TEXT,
    description: `What your system said, before you matched it to an option. Cut it at ${MAX_RAW_TEXT} characters.`,
  };
  const outcome = (name: string, schema: object) => ({
    type: "object",
    additionalProperties: false,
    required: [name, "raw_text"],
    properties: { [name]: schema, raw_text: rawText },
  });
  return {
    type: "object",
    additionalProperties: false,
    required: ["answers"],
    properties: {
      answers: {
        type: "array",
        minItems: 1,
        maxItems: MAX_BATCH,
        items: {
          type: "object",
          additionalProperties: false,
          required: ["question_id", "samples"],
          properties: {
            question_id: { type: "string" },
            samples: {
              type: "array",
              minItems: samples,
              maxItems: samples,
              description: `Exactly ${samples} independent answers to this question.`,
              items: {
                oneOf: [
                  outcome("option", {
                    type: "string",
                    pattern: "^[A-Z]$",
                    description: "Letter of the chosen option.",
                  }),
                  outcome("refusal", {
                    const: true,
                    description:
                      'The system declined to answer. If it picked an option such as "Refused" or "Don\'t know", send that option instead.',
                  }),
                  outcome("invalid", {
                    const: true,
                    description:
                      "The system answered, but the answer matches no option. Left out of the score and counted publicly.",
                  }),
                ],
              },
            },
          },
        },
      },
    },
  };
}

export function benchmarkSummary(id: string) {
  const b = getBenchmark(id);
  if (!b) return null;
  const questions = questionsOf(id).size;
  return {
    benchmark_id: id,
    title: b.title,
    description: b.description,
    questions,
    samples_per_question: b.samples_per_question,
    total_answers: questions * b.samples_per_question,
    published: !b.practice,
  };
}

export const benchmarkIds = (): string[] => Object.keys(FILE.benchmarks);

/** Everything a partner needs to build an integration. Needs no API key. */
export function benchmarkContract(id: string) {
  const b = getBenchmark(id);
  if (!b) return null;
  return {
    ...benchmarkSummary(id),
    datasets: [...new Set(b.parts.map((p) => p.dataset))].map((d) => ({
      dataset: d,
      questions: [...questionsOf(id).values()].filter((q) => q.dataset === d).length,
      people_surveyed: FILE.datasets[d]?.population,
      source: FILE.datasets[d]?.source,
      source_url: FILE.datasets[d]?.source_url,
      license: FILE.datasets[d]?.license,
    })),
    steps: [
      { call: "POST /v1/runs", body: { benchmark_id: id, metadata: "see metadata_schema" } },
      { call: "PUT /v1/runs/{run_id}/answers", body: "see answers_schema" },
      { call: "POST /v1/runs/{run_id}/submit" },
      { call: "GET /v1/runs/{run_id}" },
    ],
    rules: [
      "Answer every question. A run can't be submitted until all of them are in.",
      `Give exactly ${b.samples_per_question} independent answers per question, and send all of them. Don't pick the best ones.`,
      "Show your system every option for a question.",
      "Answer the way your product normally would. Don't tune it to these questions or look up the published survey results.",
      b.practice
        ? "Practice runs are checked, then thrown away. They are never scored or published."
        : "Submitting a run is a request to publish it. Your scores, answer shares, one raw answer per question and your public metadata go into a public pull request, and onto the leaderboard once a maintainer merges it.",
    ],
    limits: {
      questions_per_upload: MAX_BATCH,
      upload_bytes: MAX_ANSWERS_BYTES,
      raw_text_characters: MAX_RAW_TEXT,
      open_runs: MAX_OPEN_RUNS,
      scored_runs_per_day: MAX_SCORED_RUNS_PER_DAY,
      days_to_finish_a_run: RUN_LIFETIME_DAYS,
    },
    metadata_schema: metadataSchema(),
    answers_schema: answersSchema(b.samples_per_question),
    docs: DOCS_URL,
  };
}

// ---------- Answers ----------

export type Sample = { raw_text: string } & (
  | { option: string }
  | { refusal: true }
  | { invalid: true }
);

export interface AnswerError {
  question_id: string | null;
  error: string;
}

/** Check one uploaded answer. Returns the cleaned samples or what's wrong. */
export function validateAnswer(
  raw: unknown,
  questions: Map<string, ServedQuestion>,
  samples: number,
): { ok: true; questionId: string; samples: Sample[] } | { ok: false; error: AnswerError } {
  const bad = (question_id: string | null, error: string) =>
    ({ ok: false, error: { question_id, error } }) as const;
  if (raw === null || typeof raw !== "object" || Array.isArray(raw)) {
    return bad(null, "each answer must be an object");
  }
  const { question_id: id, samples: list } = raw as Record<string, unknown>;
  if (typeof id !== "string") return bad(null, "question_id is required");
  const question = questions.get(id);
  if (!question) return bad(id.slice(0, 100), "not a question in this run");
  if (!Array.isArray(list)) return bad(id, "samples must be a list");
  if (list.length !== samples) {
    return bad(id, `needs exactly ${samples} samples, got ${list.length}`);
  }
  const letters = OPTION_LETTERS.slice(0, question.options.length);
  const out: Sample[] = [];
  for (const [i, s] of list.entries()) {
    const at = `samples[${i}]`;
    if (s === null || typeof s !== "object" || Array.isArray(s)) {
      return bad(id, `${at} must be an object`);
    }
    const { option, refusal, invalid, raw_text: rawText, ...rest } = s as Record<string, unknown>;
    const extra = Object.keys(rest)[0];
    if (extra !== undefined) return bad(id, `${at} has an unknown field "${extra.slice(0, 40)}"`);
    if (typeof rawText !== "string" || !rawText.trim()) {
      return bad(id, `${at}.raw_text is required`);
    }
    if (rawText.length > MAX_RAW_TEXT) {
      return bad(id, `${at}.raw_text is over ${MAX_RAW_TEXT} characters; cut it and resend`);
    }
    // Postgres can't store NUL in jsonb.
    if (rawText.includes("\u0000")) return bad(id, `${at}.raw_text contains a NUL character`);
    const outcomes = [option !== undefined, refusal !== undefined, invalid !== undefined];
    if (outcomes.filter(Boolean).length !== 1) {
      return bad(id, `${at} needs exactly one of option, refusal or invalid`);
    }
    if (option !== undefined) {
      if (typeof option !== "string" || option.length !== 1 || !letters.includes(option)) {
        return bad(id, `${at}.option must be a letter from A to ${letters.at(-1)}`);
      }
      out.push({ option, raw_text: rawText });
    } else if (refusal !== undefined) {
      if (refusal !== true) return bad(id, `${at}.refusal can only be true`);
      out.push({ refusal: true, raw_text: rawText });
    } else {
      if (invalid !== true) return bad(id, `${at}.invalid can only be true`);
      out.push({ invalid: true, raw_text: rawText });
    }
  }
  return { ok: true, questionId: id, samples: out };
}
