# Exercise 1 — MCP Tools Scaling at Cominty

## 1. Design Space

### The core constraint

200+ MCP servers, each exposing ~10–30 tools. Naively injecting everything into every prompt means:
- ~4 000 tool schemas in context
- ~2M tokens at ~500 tokens/schema
- Latency, cost, and hallucination all blow up

The design goal: inject **the minimal, correct set of tools** into each agent call, without missing a relevant one.

---

### Approach A — Naive full-context loading

Inject all tools from all servers into every prompt.

| Tradeoff | Notes |
|---|---|
| Context | Catastrophic. Grows linearly with server count. |
| Latency | Every call embeds the full tool list. |
| Cost | 2M tokens × N calls/day = prohibitive. |
| Hallucination | Model confuses similar tools (e.g. 3 "send message" tools across Slack, Teams, Gmail). |
| Dev ergonomics | Simple to implement, impossible to operate. |

**Verdict: ships in a demo, dies in production.**

---

### Approach B — Static domain routing

Pre-assign servers to named domains (HR, CRM, Drive, Messaging…). At query time, classify the query into a domain, then load only that domain's tools.

| Tradeoff | Notes |
|---|---|
| Context | Good if domains are clean. |
| Latency | Near-zero — one lookup per query. |
| Hallucination | Controlled, small tool set per domain. |
| Auth | No change. |
| Dev ergonomics | Requires manual taxonomy maintenance. |
| Failure mode | **Cross-domain queries break it** ("pull the sales data from the drive and log it in the CRM"). |

**Verdict: works at small scale, requires constant gardening, and can't handle multi-domain intent.**

---

### Approach C — Semantic retrieval (vector search over tool registry)

Embed every tool's name + description. At query time, embed the user query, do ANN search, inject top-K tools.

| Tradeoff | Notes |
|---|---|
| Context | Good. K ≈ 15–25 tools. |
| Latency | +50–100ms for embedding + ANN search. Cacheable. |
| Cost | Embedding cheap (text-embedding-3-small). Tool schema tokens drastically reduced. |
| Hallucination | Low — only semantically relevant tools in context. |
| Caching | Query embeddings cacheable (short TTL). Tool embeddings static (recomputed on connector update). |
| Auth/OAuth | Must filter by user's active credentials after retrieval. |
| Failure mode | **Vocabulary gap**: user says "marketing spend" but tool description says "ad campaign budget." Mitigation: index synonym-expanded descriptions + example queries. |

**Verdict: strong baseline. Fails on vocabulary gaps and on tools with poor descriptions.**

---

### Approach D — Two-level hierarchical routing

Stage 1 (coarse): embed query → ANN search over *server-level* descriptions → select top-5 servers out of 200.  
Stage 2 (fine): within those 5 servers, embed query → select top-4 tools per server → inject ~20 tools.

| Tradeoff | Notes |
|---|---|
| Context | Excellent. ~20 tools max. |
| Latency | Two ANN hops, both fast if cached (~15ms each). |
| Cost | Minimal — each hop is cheap. |
| Caching | Server-level index is small and stable. Tool-level index per server cached with TTL. |
| Hallucination | Very low. |
| Auth | OAuth checked at server-level (stage 1 filter), before tool selection. |
| Failure mode | **Cascading miss**: if stage 1 misses the right server, no tool from that server can appear. Error propagates. |

**Verdict: best precision/recall tradeoff. The cascading miss risk is real and must be mitigated (see §2).**

---

### Approach E — Tool stubs + lazy schema expansion

Inject *stub records* (name + one-line description, ~50 tokens each) for a broader tool set. When the agent signals intent to call a tool, expand its full schema inline (another LLM turn or tool-use prefill).

| Tradeoff | Notes |
|---|---|
| Context | Reduces per-tool cost 10×, allows ~200 stubs before context blows up. |
| Latency | Adds one round-trip per tool call (stub → expand → call). |
| Caching | Full schemas cached by tool ID indefinitely. |
| Dev ergonomics | Requires two-phase protocol between host and LLM. |
| Failure mode | Model may "hallucinate" a plausible tool name that doesn't exist in the stub list. |

**Verdict: useful as a complement to D, not a replacement. Good when a server has many tools but only a few are regularly used.**

---

### Approach F — Meta-agent orchestration

A lightweight router LLM reads the query and decides which specialist sub-agents to invoke (each sub-agent owns a few connectors). The main agent orchestrates results.

| Tradeoff | Notes |
|---|---|
| Context | Each sub-agent has minimal context. |
| Latency | Sequential: router → sub-agent(s) → main. Two to three LLM hops. |
| Cost | Multiple LLM calls per user query. |
| Hallucination | Very low within each specialist. |
| Dev ergonomics | Complex. Requires sub-agent protocol, error propagation logic, streaming coordination. |
| Failure mode | Router errors compound. Multi-hop latency is user-visible. |

**Verdict: right architecture for very complex workflows. Overkill for single-turn connector dispatch.**

---

## 2. What I'd Ship — and Why

### The approach: Two-level retrieval with server-level pre-filtering, OAuth-gated, schema-cached

**Stage 1 — Server selection** (coarse, ~10ms)
- Index: one vector per MCP server. Each server embedding is built from: server name + description + curated list of 10–15 example queries + capabilities tags.
- At query time: embed query (text-embedding-3-small), ANN search → top-7 servers.
- Filter: discard servers where the user has no active OAuth token.
- Result: 5–7 active servers with confirmed auth.

**Stage 2 — Tool selection** (fine, ~15ms)
- Per selected server: fetch tool list from Redis cache (TTL 1h). On cache miss, call MCP `list_tools`, cache result.
- Embed query against each server's tool descriptions → top-4 tools per server.
- Result: 20–30 tool definitions injected into the agent context.

**Why not F (meta-agent)?** Latency. Two LLM hops for every user message is visible. Semantic retrieval is fast enough and accurate enough for this problem.

**Why not pure C (flat tool retrieval)?** At 4 000+ tools, a flat ANN index has recall issues at K=20. The two-level structure lets us be aggressive at stage 2 because stage 1 already constrains the search space.

**Cascading miss mitigation:** Stage 1 is deliberately over-inclusive (top-7 servers, not top-3). If confidence at stage 1 is low (top score below threshold τ), expand to top-10. Also: maintain a small "always-include" list per user of their most-used servers (top-3 by 30-day usage), injected regardless of retrieval score.

**Caching layers:**
- Query embedding: Redis, TTL 5min (same query from same user hits cache).
- Server tool lists: Redis, TTL 1h.
- Tool schemas (full JSON): Redis, no TTL (invalidated on connector version bump).
- OAuth token validity: Redis, TTL matches token expiry.

**Auth handling:** OAuth tokens are stored in an encrypted session store keyed by `(user_id, connector_id)`. Stage 1 filters to servers with a valid token *before* stage 2 runs — we never inject a tool the user can't actually call.

---

## 3. Runtime Sketch — Single User Query, End-to-End

```
User: "Can you find the latest Q3 proposal in our Drive and attach it to the Salesforce opportunity?"

                         ┌─────────────────────────────────────────────┐
                         │              Query Ingestion                 │
                         │  normalize text, strip PII, assign trace_id │
                         └──────────────────────┬──────────────────────┘
                                                │
                          ┌─────────────────────▼───────────────────────┐
                          │           Query Embedding (~30ms)            │
                          │  model: text-embedding-3-small               │
                          │  cache key: hash(query)  TTL: 5min           │
                          └─────────────────────┬───────────────────────┘
                                                │ 1536-dim vector
                         ┌──────────────────────▼──────────────────────┐
                         │    Stage 1 — Server ANN Search (~10ms)       │
                         │  index: 200 server embeddings (pgvector)     │
                         │  result: top-7 servers by cosine sim         │
                         │                                              │
                         │  #1  Google Drive        score: 0.91        │
                         │  #2  Salesforce CRM       score: 0.88        │
                         │  #3  OneDrive             score: 0.74        │
                         │  #4  HubSpot              score: 0.61        │
                         │  ...                                         │
                         └─────────────────────┬───────────────────────┘
                                               │
                         ┌─────────────────────▼───────────────────────┐
                         │      OAuth Filter (~1ms, Redis lookup)        │
                         │  user has tokens for: Drive ✓  Salesforce ✓  │
                         │  OneDrive ✗ (no token) → dropped             │
                         │  HubSpot ✗ (token expired) → dropped         │
                         │  Result: [Drive, Salesforce]                  │
                         └─────────────────────┬───────────────────────┘
                                               │
                         ┌─────────────────────▼───────────────────────┐
                         │  Stage 2 — Tool Selection per server (~15ms)  │
                         │                                               │
                         │  Drive tools cache hit → 18 tools             │
                         │  query × tools ANN → top 4:                   │
                         │    drive.search_files                         │
                         │    drive.get_file_metadata                    │
                         │    drive.download_file                        │
                         │    drive.list_recent_files                    │
                         │                                               │
                         │  Salesforce tools cache hit → 31 tools        │
                         │  query × tools ANN → top 4:                   │
                         │    sf.get_opportunity                         │
                         │    sf.update_opportunity                      │
                         │    sf.attach_file_to_record                   │
                         │    sf.list_opportunities                      │
                         └─────────────────────┬───────────────────────┘
                                               │ 8 tool schemas, ~2 000 tokens
                         ┌─────────────────────▼───────────────────────┐
                         │           Agent LLM Call                      │
                         │  context: system + user query + 8 tools       │
                         │  model: claude-sonnet-4-6                     │
                         └──┬──────────────────────────────────────┬────┘
                            │ tool_call:                           │ tool_call:
                            │ drive.search_files                   │ sf.attach_file_to_record
                            │ {query: "Q3 proposal"}               │ {opp_id: "006...", file_id: "..."}
                         ┌──▼──────────┐                      ┌───▼───────────┐
                         │ MCP: Drive  │                       │ MCP: Salesforce│
                         │ OAuth token │                       │ OAuth token   │
                         └──┬──────────┘                      └───┬───────────┘
                            │ [{id, name, url}]                   │ {success: true}
                         └──────────────────────────────────────┘
                                               │
                                        Final response to user
```

**Total added latency** (retrieval overhead, not LLM): ~55ms warm cache, ~300ms cold (MCP list_tools calls).

---

## Add-on 1 — Indexing Complex Excel Files

### What breaks with default chunk-and-embed

The standard pipeline splits a document into fixed-size text chunks, embeds each, stores in a vector index. For Excel, this fails at every layer:

1. **Positional semantics are destroyed.** In a P&L sheet, cell B4 means "Q1 Revenue" only because A4 = "Revenue" and B1 = "Q1 2024." A text extractor that reads row-by-row produces `"Q1 2024 Revenue 1 240 000"` as a single string — losing the two-dimensional table structure. A chunk containing row 10–20 has no idea what column B means.

2. **Cross-sheet references are broken.** `=VLOOKUP(A5, Assumptions!B:C, 2, FALSE)` means the value in this cell *is defined by another sheet*. Text extraction resolves the computed value but loses the semantic dependency. If the user asks "what drives the headcount in the model?", no chunk contains the answer — it's spread across three sheets.

3. **Charts are invisible.** A bar chart comparing regions contributes zero text. The extractor skips it. Multimodal pipelines that render-and-caption are needed, but default pipelines don't do this.

4. **Merged cells and sparse layouts confuse splitters.** A header like "North America" merged across columns B–E produces repeated or missing tokens. Row-based chunking splits a single logical table across multiple chunks with different headers.

5. **Nested and adjacent tables.** A single sheet can contain a summary table at the top and a detail table ten rows below, separated by blank rows. Naive chunking merges them into one "document," losing the fact that they are independent structures.

### A better approach

- **Structure-aware parsing**: use `openpyxl` cell-by-cell. Detect header rows (bold / frozen pane / first non-empty row pattern). Reconstruct each table as a typed object: `{sheet, table_name, headers: [{col, name}], rows: [{row_idx, cells}]}`.
- **Named ranges as semantic anchors**: Excel named ranges (`COGS_2024`, `HeadcountTable`) are explicit semantic labels. Index them as primary retrieval units.
- **Sheet-level summaries**: before indexing rows, generate a one-paragraph LLM summary of each sheet ("This sheet is a 5-year DCF model. Inputs in column B, outputs in column D. Key driver: discount rate in cell C3."). Store as high-level chunk.
- **Formula tracing**: for each formula cell, extract the dependency graph and store it as metadata (e.g., `cell B4 depends_on [Assumptions.C12, Assumptions.C13]`). This enables "what drives X" queries.
- **Multimodal chart handling**: render each chart as PNG → pass to vision model → extract structured caption ("Bar chart: Q1–Q4 2024 revenue by region. North America leads at 42%.") → embed caption.
- **Hierarchical index with breadcrumbs**: every chunk is prefixed with its path: `"[Workbook: FY2024_Model.xlsx > Sheet: P&L > Table: Revenue by Product > Row: 2024-Q3]"`. Retrieval returns the chunk + its structural context.

---

## Add-on 2 — Filesystem in an Agentic Context

### Minimal tool surface

Seven tools, nothing more:

| Tool | Signature | Notes |
|---|---|---|
| `read` | `(path, offset?, length?) → content` | Returns typed content (see below) |
| `write` | `(path, content, mode?)` → `{ok, bytes}` | mode: overwrite \| append |
| `list` | `(path) → [{name, type, size, mtime}]` | Non-recursive by default |
| `mkdir` | `(path, recursive?)` → `ok` | |
| `delete` | `(path)` → `ok` | Files only; directories require `recursive` flag and confirmation |
| `move` | `(src, dst)` → `ok` | Rename or relocate |
| `stat` | `(path)` → `{size, mtime, mime, type}` | Without reading content |

No `exec`, no `chmod`, no symlink creation (sandbox escape vector), no `glob` that traverses outside the sandbox root.

Large files: `read` gates at 512KB by default. Above that, the agent must specify `offset` and `length`. This forces explicit range handling instead of silently truncating.

### Multimodal handling

The key principle: **binary content is transformed to text/structured data at the filesystem boundary, before it enters the agent's reasoning loop.**

- **Images** (`image/*`): `read` detects MIME type via magic bytes. Instead of returning raw bytes, it returns `{type: "image", mime: "image/png", data: "<base64>", width: 1024, height: 768}`. The host layer passes this directly to the LLM's vision input — the agent never handles base64 manually.

- **Audio** (`audio/*`): `read` does *not* return raw bytes. It triggers a transcription sidecar (Whisper or equivalent), then returns `{type: "transcript", text: "...", duration_s: 47, language: "en"}`. The agent reasons over text. If the transcription service is unavailable, `read` returns an error — not garbage bytes.

- **PDFs**: return extracted text pages as `{type: "document", pages: [{page: 1, text: "..."}]}`. Page-aware so the agent can issue a second `read` with a page range.

- **Spreadsheets**: return a structured representation (see Add-on 1) — not raw CSV, not raw binary.

- **Unknown binary**: return `{type: "binary", size: 82340, mime: "application/octet-stream"}` with no data. The agent can `stat` and decide; it cannot accidentally embed binary noise into its context.

This design means the agent's tool protocol is always text/JSON-native. Multimodal complexity is isolated in the filesystem adapter layer, not spread across agent logic.
