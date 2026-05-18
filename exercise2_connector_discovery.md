# Exercise 2 — Auto-Connector Discovery

## 1. System Design

### Overview

The problem has a natural two-part structure:

1. **Which connectors does this user have?** — This is stored state, not a retrieval problem. The system already knows which connectors a user has set up. Everything else is eliminated trivially before any embedding happens.

2. **Within those connectors, which resource types does this query target?** — This is the actual routing problem. Each connector exposes tools that operate on distinct objects (Salesforce → Contact, Opportunity, Company; Jira → Issue, Sprint, Project). Routing at the resource-type level gives the right granularity: specific enough to inject a small tool set, coarse enough to not require per-tool classification.

```
Input:  { query: string, user_id: string }
Output: [{connector_id, resource_type, tool_ids}, ...] — top-K clusters
```

---

### Components

```
                        User Query
                            │
          ┌─────────────────▼─────────────────────┐
          │   Step 1 — Connected Connector Filter   │
          │   Redis lookup: user's connected        │
          │   connectors (set at OAuth time)        │
          │   ~1ms, no embedding                    │
          │                                         │
          │   e.g. [salesforce, google_drive,        │
          │          slack, gmail, notion]           │
          └─────────────────┬─────────────────────┘
                            │ 5 connectors (not 200)
                 ┌──────────▼──────────┐
                 │   Query Embedder     │  text-embedding-3-small
                 │   (+ cache lookup)   │  cache key: hash(query), TTL 5min
                 └──────────┬──────────┘
                            │ 1536-dim vector
          ┌─────────────────▼─────────────────────┐
          │   Step 2 — Resource-Type Cluster ANN   │
          │   Search scoped to user's connectors   │
          │                                        │
          │   Index: resource-type clusters,        │
          │   each embedded from:                   │
          │    - resource_type name                 │
          │    - LLM-generated description          │
          │    - 8-10 auto-generated example queries│
          │                                         │
          │   e.g. salesforce/Opportunity  0.91 ✓  │
          │        google_drive/File       0.88 ✓  │
          │        salesforce/File         0.76 ✓  │
          │        notion/Page             0.54     │
          └─────────────────┬─────────────────────┘
                            │ top-K clusters
          ┌─────────────────▼─────────────────────┐
          │         Usage Signal Boost              │
          │  score = retrieval_score × (1 + α×freq)│
          │  freq = user's 30d call count per       │
          │  connector (ClickHouse aggregation)     │
          │  α = 0.15 (tunable)                     │
          └─────────────────┬─────────────────────┘
                            │ ranked clusters → tool_ids
                     Return to agent runtime
```

---

### Data Stores

| Store | What | Why |
|---|---|---|
| **Postgres + pgvector** | Resource-type cluster registry + embeddings | ACID for registry ops, pgvector for ANN search |
| **Redis** | User's connected connectors, query cache, tool schema cache | Sub-ms reads, TTL support |
| **ClickHouse** | Usage event log | Cheap async writes, fast aggregations for usage boost |

**Resource-type cluster schema:**

```sql
CREATE TABLE connector_clusters (
  id              UUID PRIMARY KEY,
  connector_id    TEXT NOT NULL,             -- e.g. "salesforce"
  resource_type   TEXT NOT NULL,             -- e.g. "Opportunity"
  description     TEXT NOT NULL,             -- LLM-generated
  example_queries TEXT[],                    -- LLM-generated, 8-10 items
  tool_ids        TEXT[],                    -- tool names in this cluster
  embedding       vector(1536),              -- computed from desc + examples
  schema_version  INT,
  updated_at      TIMESTAMPTZ
);
```

**How clusters are generated (offline pipeline):**

When a new MCP server is onboarded, or when its schema version changes:

```python
schemas = mcp.list_tools(connector_id)   # tool names + descriptions + params
clusters = llm("""
  Group these tools by the resource type they operate on.
  For each cluster output:
    resource_type: short name (e.g. "Opportunity")
    description: 2 sentences on what this cluster enables
    example_queries: 8-10 realistic user requests targeting this cluster
    tool_ids: list of tool names
  Return JSON array.
""", schemas)
for cluster in clusters:
    embed(cluster.description + " ".join(cluster.example_queries))
    upsert into connector_clusters
```

Runs once at onboarding (~seconds, ~$0.01/connector). Re-triggered on schema version bump. Quality gate: validate that every tool appears in exactly one cluster; flag connectors with sparse descriptions for manual review.

---

### Failure Modes and Mitigations

| Failure | Description | Mitigation |
|---|---|---|
| **False negative on resource type** | Query targets Salesforce/Opportunity but cluster not retrieved. More likely when user query is indirect ("track the deal progress"). | Auto-generated example queries must cover indirect phrasings. LLM prompt explicitly asks for synonym variants. |
| **Cluster generation quality** | MCP server has sparse tool descriptions → LLM groups poorly. | Quality gate at onboarding: verify cluster coverage (all tools assigned), flag low-confidence connectors. |
| **Cross-cluster query** | Query spans multiple resource types ("attach this file to the opportunity") → both File and Opportunity clusters needed. | Top-K is intentionally > 1. Cross-cluster queries naturally retrieve multiple clusters. |
| **Stale connected-connector list** | User revokes OAuth mid-session; stale Redis entry exposes revoked connector. | Connected-connector set is invalidated on OAuth revocation event (webhook → Redis delete). |
| **Cold start — new connector** | No usage history → no boost signal. | Boost defaults to 0 for new connectors; they compete on retrieval score alone, which is fine. |
| **Vocabulary gap in cluster description** | All ad platform clusters miss "marketing budget" queries because LLM described them as "campaign management." | Monitor per-connector recall weekly. Trigger description regeneration with an enriched prompt if recall drops. |

---

## 2. Evaluation

### Primary metric: Recall@K at cluster level

> "For a given query, is the ground-truth resource-type cluster present in the top-K results?"

The unit of evaluation is now the cluster (connector × resource_type), not the connector. A query about "logging a deal" needs `salesforce/Opportunity` in the results — surfacing `salesforce` as a whole is too coarse.

- **K=5** for tight context budget.
- **K=7** in ablations.
- **MRR** (Mean Reciprocal Rank): penalizes the right cluster appearing at position 5 vs 1 — relevant because the top cluster's tools appear first in the agent context.

### Dataset construction

**Offline (labeled):**
- Mine successful sessions: if agent called tool `T` after user query `Y`, and `T` belongs to cluster `(connector, resource_type)` → `(Y, connector, resource_type)` is a positive pair.
- Filter: tool calls that succeeded on first attempt (no retry = correct cluster was retrieved).
- Size target: 5 000 labeled pairs across ≥ 100 clusters.

**Synthetic (coverage):**
- For each cluster, use the auto-generated `example_queries` as a silver label set.
- For clusters with low session volume, ask an LLM to generate 20 additional queries covering indirect phrasings.

**Adversarial:**
- Manually craft queries using synonyms, indirect intent, and cross-domain phrasing.
- Focus on the vocabulary gap cases (e.g. "paid performance" → ad platform clusters).

### Online metrics

| Metric | Target |
|---|---|
| Recall@5 cluster-level (offline) | ≥ 0.90 |
| Recall@5 cluster-level (online, inferred) | ≥ 0.85 |
| MRR | ≥ 0.75 |
| Retrieval latency p50 | < 50ms |
| Retrieval latency p99 | < 150ms |

### The failure I worry about most

**Systematic false negatives for a whole connector's clusters**, caused by poor cluster generation at onboarding. If the LLM grouped Salesforce's tools into vague clusters ("data management", "record operations") instead of resource-typed ones ("Contact", "Opportunity", "Company"), then every query targeting Salesforce will miss — not just some of them. This is silent: the connector is connected, the tools exist, but the routing never finds them.

This is worse than a vocabulary gap because it's an indexing failure, not a query-time failure. The mitigation is at generation time: a validation step that checks cluster names are resource-typed (not action-typed), and that example queries are specific enough to be discriminative. And a weekly Recall@5 breakdown by connector that would surface a connector stuck at 0.20 across all its clusters.

---

## 3. Bonus — Runnable Prototype

See `connector_discovery_prototype.py`.

Run with: `python connector_discovery_prototype.py`

The prototype implements the full pipeline over a fake 25-connector registry:
1. Generates embeddings for connector descriptions + example queries (using a local cosine sim over mock vectors, or real OpenAI embeddings if `OPENAI_API_KEY` is set)
2. Applies permission filtering
3. Applies usage signal boosting
4. Returns ranked results

Try these queries:
- `"send a message to the engineering team"` → should surface Slack, Teams
- `"find the Q3 proposal in the shared drive"` → should surface Google Drive, OneDrive
- `"log a new deal in the pipeline"` → should surface Salesforce, HubSpot
- `"post our monthly update on social"` → should surface LinkedIn, Twitter
- `"check our paid campaign performance"` → tests vocabulary gap (ad platforms use "campaign" not "paid")
