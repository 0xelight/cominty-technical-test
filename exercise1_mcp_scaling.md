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

### Key insight: the first filter is free

The system already knows which connectors a user has set up. That's stored state, not a retrieval problem. So the search space isn't 200 servers — it's whatever the user has connected, typically 5–20. We eliminate everything else before any embedding happens.

That changes the problem: instead of "which of 200 servers is relevant?", the question becomes "within the user's connected connectors, which resource types does this query target?"

### The approach: trivial connector filter → resource-type cluster routing, auto-generated

**Step 1 — Trivial filter** (~1ms, Redis lookup)  
Fetch the user's connected connectors from session state. Drop everything else. No embedding, no retrieval.

**Step 2 — Resource-type routing** (~20ms, ANN search)  
Each MCP server exposes tools that operate on distinct resource types. Salesforce has Contacts, Opportunities, Companies, Tasks. Jira has Issues, Sprints, Projects. Google Drive has Files, Folders, Permissions.

Rather than routing at the server level or the individual tool level, we route at the **resource-type cluster** level. Each cluster is: `{connector_id, resource_type, description, example_queries, tool_ids}`.

At query time: embed query → ANN search over the resource-type clusters of the user's connected connectors → top-5 clusters → inject only those clusters' tools (~15–25 tools total).

If the user has Salesforce + HubSpot connected and asks `"log a new deal"`, we get `Salesforce/Opportunity` and `HubSpot/Deal` — two clusters from two connectors, which is exactly right. No noise from Salesforce's 30 other tools.

**Step 3 — Tool injection**  
Tool schemas for the selected clusters are served from Redis cache (no TTL, invalidated on schema change). The agent sees a clean, minimal tool set.

---

### Auto-generating the cluster index (offline pipeline)

The problem with resource-type routing at 200 servers is that you can't define clusters manually. The solution: generate them automatically when a new MCP server is onboarded.

```
for each MCP server:
  schemas = mcp.list_tools()               # tool names + descriptions + params
  clusters = LLM("""
    Group these tools by the resource type they operate on.
    For each cluster, output:
      - resource_type: short name (e.g. "Opportunity", "Contact")
      - description: 2 sentences describing what this cluster does
      - example_queries: 8-10 realistic user requests that target this cluster
      - tool_ids: list of tool names in this cluster
    Output JSON array.
  """, schemas)
  embed(clusters.description + clusters.example_queries) → store in pgvector
```

This runs once at connector onboarding, and is re-triggered when the MCP server bumps its schema version. The LLM generation step costs ~$0.01 per connector and takes a few seconds — entirely acceptable offline.

One caveat: generation quality depends on the richness of the tool descriptions in the MCP schema. Connectors with sparse descriptions ("creates a record") get weak clusters. Mitigation: validate generated clusters against a minimum quality rubric, flag connectors that fail for manual review.

**Caching layers:**
- User's connected connectors: Redis, TTL matches session.
- Resource-type cluster embeddings: pgvector, invalidated on schema change.
- Tool schemas (full JSON): Redis, no TTL.
- Query embeddings: Redis, TTL 5min.

---

## 3. Runtime Sketch — Single User Query, End-to-End

```
User: "Can you find the latest Q3 proposal in our Drive and attach it to the Salesforce opportunity?"

                         ┌─────────────────────────────────────────────┐
                         │              Query Ingestion                 │
                         │  normalize text, strip PII, assign trace_id │
                         └──────────────────────┬──────────────────────┘
                                                │
                         ┌──────────────────────▼──────────────────────┐
                         │   Step 1 — Trivial Filter (~1ms)             │
                         │   Fetch user's connected connectors          │
                         │   from session state (Redis lookup)          │
                         │                                              │
                         │   Connected: [google_drive, salesforce,      │
                         │              slack, gmail, notion]           │
                         │   → 5 connectors, not 200                   │
                         └──────────────────────┬──────────────────────┘
                                                │
                          ┌─────────────────────▼───────────────────────┐
                          │           Query Embedding (~30ms)            │
                          │  model: text-embedding-3-small               │
                          │  cache key: hash(query)  TTL: 5min           │
                          └─────────────────────┬───────────────────────┘
                                                │ 1536-dim vector
                         ┌──────────────────────▼──────────────────────┐
                         │  Step 2 — Resource-Type Cluster Search       │
                         │  (~20ms, ANN over user's clusters only)      │
                         │                                              │
                         │  Clusters in scope (5 connectors × ~5        │
                         │  resource types avg = ~25 clusters):         │
                         │                                              │
                         │  google_drive/File      score: 0.91  ✓      │
                         │  salesforce/Opportunity  score: 0.88  ✓      │
                         │  salesforce/File         score: 0.76  ✓      │
                         │  notion/Page             score: 0.61         │
                         │  slack/Message           score: 0.54         │
                         │                                              │
                         │  → top-3 clusters selected                   │
                         └─────────────────────┬───────────────────────┘
                                               │ 3 clusters → tool_ids list
                         ┌─────────────────────▼───────────────────────┐
                         │  Step 3 — Tool Schema Fetch (Redis cache)    │
                         │                                              │
                         │  google_drive/File  → 4 tools:               │
                         │    drive.search_files                        │
                         │    drive.get_file_metadata                   │
                         │    drive.download_file                       │
                         │    drive.list_recent_files                   │
                         │                                              │
                         │  salesforce/Opportunity → 4 tools:           │
                         │    sf.get_opportunity                        │
                         │    sf.list_opportunities                     │
                         │    sf.update_opportunity                     │
                         │    sf.attach_file_to_record                  │
                         │                                              │
                         │  salesforce/File → 2 tools:                  │
                         │    sf.upload_file                            │
                         │    sf.get_file                               │
                         └─────────────────────┬───────────────────────┘
                                               │ 10 tool schemas, ~2 500 tokens
                         ┌─────────────────────▼───────────────────────┐
                         │           Agent LLM Call                      │
                         │  context: system + user query + 10 tools     │
                         └──┬──────────────────────────────────────┬────┘
                            │ tool_call:                           │ tool_call:
                            │ drive.search_files                   │ sf.attach_file_to_record
                            │ {query: "Q3 proposal"}               │ {opp_id: "006...", file_id: "..."}
                         ┌──▼──────────┐                      ┌───▼────────────┐
                         │ MCP: Drive  │                       │ MCP: Salesforce │
                         │ OAuth token │                       │ OAuth token    │
                         └──┬──────────┘                      └───┬────────────┘
                            │ [{id, name, url}]                   │ {success: true}
                                               │
                                        Final response to user
```

**Total added latency** (retrieval overhead, not LLM): ~50ms warm cache. No cold MCP calls at query time — schema cache is populated offline at connector onboarding.

---

## Add-on 1 — Indexing Complex Excel Files

### Why chunk-and-embed doesn't work here

Excel is not a document. It's a computational, relational artifact — values depend on formulas, formulas reference other sheets, and the meaning of a cell is inseparable from its spatial context (column header, row label). Pre-indexing cell values creates a static snapshot of something that changes, and embeddings of individual cells or row-chunks carry no useful semantic signal: `"1 240 000"` alone means nothing.

The other failure modes that people underestimate:
- **Positional semantics**: cell B4 = "Q1 Revenue" only because A4 = "Revenue" and B1 = "Q1 2024." A row-level chunk loses the column context entirely.
- **Cross-sheet dependencies**: `=VLOOKUP(A5, Assumptions!B:C, 2, FALSE)` — the answer to "what drives headcount" is spread across three sheets. No chunk captures it.
- **Charts**: pure text extraction gets nothing. The bar chart comparing regions doesn't exist in the text layer.
- **Adjacent tables**: a single sheet often contains multiple independent tables. Naive chunking merges them, corrupting the structure.

Trying to fix all this with progressively smarter parsing (cell-by-cell, formula tracing, multimodal charts) gets complex fast, and still produces a stale index the moment the file changes.

### The right model: Excel as a live data source, not a document to embed

The agent should interact with Excel the same way a human does — by opening it and exploring. Give it a small set of real-time tools:

| Tool | What it does |
|---|---|
| `excel.list_sheets(file_id)` | Returns sheet names + row/col counts |
| `excel.read_range(file_id, sheet, range)` | Returns a structured table for A1:D20 |
| `excel.get_named_ranges(file_id)` | Returns named ranges — the explicit semantic anchors |
| `excel.search_columns(file_id, sheet, query)` | Returns column headers matching a keyword |
| `excel.get_formula(file_id, sheet, cell)` | Returns the raw formula, not the computed value |

The agent navigates the file dynamically: it lists sheets, finds the right range, reads it. No stale index, no loss of positional context, no chart problem (it can ask to read the underlying data range for a chart).

For a corpus of thousands of files where you need to find *which file* is relevant, you index at file level only: file name + sheet names + named ranges + column headers. That's a lightweight, stable index. Once the right file is identified, the agent switches to live tool calls to explore it. Same model as SQL databases — you don't embed the rows, you give the agent `query()`.

The one limitation: this requires the files to be accessible at query time (not just at ingest time). For a SaaS context with Drive/OneDrive connectors, that's a given.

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
