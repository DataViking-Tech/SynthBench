# synthbench data-proxy (Cloudflare Worker)

Worker that enforces the gated-tier access contract introduced in the `cf-gate`
epic. It sits on `api.synthbench.org/data/*`, validates a Supabase-issued JWT
(signed-in browser) or an `sb_` API key with read scope (CLI and benchmark
runs), streams the requested artifact out of the private R2 bucket
(`synthbench-data-prod`), and writes an audit row to
Supabase via a fire-and-forget `ctx.waitUntil`.

## Responsibilities

1. Parse `Authorization: Bearer <token>`; reject missing/invalid tokens with 401.
   `sb_...` tokens are API keys: they need `read` or `both` scope (403
   otherwise) and are looked up in Supabase `api_keys`. Anything else is
   treated as a JWT.
2. Validate JWTs against Supabase's JWKS (cached via `jose`'s
   `createRemoteJWKSet`, which respects the `Cache-Control` headers Supabase
   returns). Checks signature, `iss`, `aud`, and `exp`.
3. Translate `/data/<key>` to an R2 object key, reject traversal.
4. Fetch from the `DATA_BUCKET` R2 binding; 404 on miss.
5. Log access to Supabase `data_access_log` via the REST API using the
   service-role secret — best-effort, errors never block the user response.
6. Return the object with its stored content type (JSON for publish
   artifacts, `application/gzip` for dataset archives),
   `Cache-Control: private, max-age=60`, and CORS headers for the configured
   synthbench origins.

Rate limiting is enforced by a Cloudflare Rulesets rate-limit rule on the
route (e.g. 100 req/min per JWT `sub`). That is configured out-of-band in the
Cloudflare dashboard, not in this Worker — see *Rate limiting* below.

## Scoring API (`/v1`)

Partners fetch questions, upload answers and submit them for scoring. The routes
are in `src/runs.ts`, the contract and limits in `src/benchmarks.ts`, and the
partner guide in [`docs/scoring-api.md`](../../docs/scoring-api.md). Questions are
bundled from `data/benchmarks/benchmarks.json` at the repo root.

## Environment

Bindings and vars are declared in `wrangler.toml`; secrets are set with
`wrangler secret put`.

| Name                         | Kind    | Purpose                                                               |
| ---------------------------- | ------- | --------------------------------------------------------------------- |
| `DATA_BUCKET`                | R2      | Private bucket name (for example `synthbench-data-prod`).             |
| `SUPABASE_URL`               | var     | e.g. `https://<project>.supabase.co`. Used for JWKS + REST endpoints. |
| `SUPABASE_JWT_AUD`           | var     | Expected `aud` claim. Supabase issues `authenticated`.                |
| `ALLOWED_ORIGINS`            | var     | Comma-separated list of allowed browser origins for CORS.             |
| `SUPABASE_SERVICE_ROLE_KEY`  | secret  | Server-only key used to INSERT audit rows. **Never expose to client.**|

### Local dev

```bash
npm install
cp .dev.vars.example .dev.vars   # fill in SUPABASE_SERVICE_ROLE_KEY
npm run dev                      # wrangler dev, uses preview R2 bucket
```

### Deploy

```bash
npm run deploy                   # prod
npm run deploy -- --env preview  # preview environment
```

## Path contract

The Worker mirrors the key layout emitted by `publish.py`:

| Request path                         | R2 key                          |
| ------------------------------------ | ------------------------------- |
| `/data/run/<run_id>.json`            | `run/<run_id>.json`             |
| `/data/config/<config_id>.json`      | `config/<config_id>.json`       |
| `/data/question/<dataset>/<key>.json`| `question/<dataset>/<key>.json` |
| `/data/question/<dataset>/index.json`| `question/<dataset>/index.json` |
| `/data/datasets/<dataset>/<file>`    | `datasets/<dataset>/<file>`     |

`datasets/` holds dataset archives that benchmark runs download. For
OpinionsQA that is the public variant built by
`scripts/build-opinionsqa-mirror.py`, with private-holdout answers withheld
(see `docs/held-out.md`). The full answer key (`canonical/`,
`human-distributions/`) and raw respondent-level data (`provenance/`) are in
the same bucket but are never served: only the four prefixes above are
routable. Traversal (`..`) and absolute keys are rejected with 400.

## Tests

```bash
npm test
```

Unit coverage includes CORS handling, path parsing, JWT validation happy/sad
paths against an in-process JWKS (signed with a locally-generated ES256 key),
and the audit-log fire-and-forget semantics. An integration test against a
live preview Worker is intentionally left as a manual verification step —
`wrangler dev` + a real Supabase JWT.

## Rate limiting

Configure a **Cloudflare Rulesets** rate-limit rule on the
`api.synthbench.org/data/*` route:

- **Match**: `http.request.uri.path starts_with "/data/"`
- **Counting**: `http.request.headers["authorization"][0]` (or JA3 fingerprint
  if unauthenticated)
- **Threshold**: 100 requests / 60 seconds
- **Action**: Managed Challenge or Block

This stays out of the Worker so we can tune aggressiveness without redeploys
and so the rule is visible alongside the rest of our WAF config.

## Out of scope

- Frontend integration (Astro UI calling this Worker).
- Audit dashboard for `data_access_log` visibility.
- Billing/quota enforcement — the audit log is the source of truth if we add
  per-user limits later.
