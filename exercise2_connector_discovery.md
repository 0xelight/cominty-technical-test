# Exercise 2 — Auto-Connector Discovery

## 1. System Design

### Overview

Given a natural-language query and a user context, return an ordered list of connector IDs that the agent should have access to for this run. The system must be fast (< 100ms), accurate (few false negatives), and permission-aware.

```
Input:  { query: string, user_id: string, tenant_id: string }
Output: [connector_id, ...] ordered by relevance, max K=7
```

---

### Components

```
                        User Query
                            │
                 ┌──────────▼──────────┐
                 │   Query Embedder     │  text-embedding-3-small
                 │   (+ cache lookup)   │  cache key: hash(query), TTL 5min
                 └──────────┬──────────┘
                            │ 1536-dim vector
          ┌─────────────────▼─────────────────────┐
          │         Connector Vector Index          │
          │  pgvector over Connector Registry       │
          │  Each connector embedded from:          │
          │   - name + description                  │
          │   - capabilities tags                   │
          │   - 10-15 curated example queries       │
          │   - LLM-generated paraphrases           │
          └─────────────────┬─────────────────────┘
                            │ top-20 candidates with scores
          ┌─────────────────▼─────────────────────┐
          │        Permission + Auth Filter         │
          │  Check (user_id, connector_id) in       │
          │  OAuth token store (Redis)              │
          │  Drop: no token, expired, revoked       │
          └─────────────────┬─────────────────────┘
                            │ top-20 → ~10-12 authorized
          ┌─────────────────▼─────────────────────┐
          │            Usage Signal Boost           │
          │  Fetch user's last-30d connector usage  │
          │  score = retrieval_score × (1 + α×freq) │
          │  α = 0.15 (tunable)                     │
          └─────────────────┬─────────────────────┘
                            │
          ┌─────────────────▼─────────────────────┐
          │              Re-ranker                  │
          │  Optional: cross-encoder for top-12     │
          │  (skip if latency budget < 50ms)        │
          └─────────────────┬─────────────────────┘
                            │ top-K connectors
                     Return to agent runtime
```

---

### Data Stores

| Store | What | Why |
|---|---|---|
| **Postgres + pgvector** | Connector registry + embeddings | ACID for registry ops, pgvector for ANN search |
| **Redis** | OAuth token store, query embedding cache, result cache | Sub-ms reads, TTL support |
| **ClickHouse** | Usage event log | Cheap async writes, fast aggregations for usage signals |

**Connector registry schema (simplified):**

```sql
CREATE TABLE connectors (
  id            UUID PRIMARY KEY,
  name          TEXT NOT NULL,
  description   TEXT NOT NULL,
  capabilities  TEXT[],          -- ["read_files", "send_messages", ...]
  example_queries TEXT[],        -- curated at connector onboarding
  embedding     vector(1536),    -- computed from name+desc+examples+paraphrases
  version       INT,
  updated_at    TIMESTAMPTZ
);
```

The embedding is recomputed whenever description or example_queries change. LLM-generated paraphrases (3–5 per connector, covering synonym variations) are included at embed time — this is the main defense against vocabulary gap false negatives.

---

### Failure Modes and Mitigations

| Failure | Description | Mitigation |
|---|---|---|
| **False negative (primary risk)** | Right connector not in top-K. User says "post to our feed" but LinkedIn not retrieved because description says "publish professional content." | Index paraphrases + example queries, not just descriptions. Monitor per-connector recall in production. |
| **False positive** | Irrelevant connector included. Adds noise, wastes tokens. | Less dangerous. Accept K slightly larger (7 instead of 5), let agent ignore irrelevant tools. |
| **Stale OAuth token** | Connector retrieved but token expired mid-session. | Refresh token proactively at session start; mark connector as "auth required" rather than dropping silently. |
| **Cold start — new connector** | No usage history, generic description → poor retrieval. | Require minimum 10 example queries at connector onboarding. Show in "available connectors" UI until it builds history. |
| **Ambiguous cross-domain query** | "Schedule a meeting with the sales team" → Calendar? Slack? CRM? | Intentionally include all plausible connectors. Ambiguity is resolved by the agent, not the retrieval layer. |
| **Vocabulary gap (systematic)** | All connectors in a category (e.g. ad platforms) miss because users say "budget" and connectors say "spend." | LLM generates 3–5 paraphrases per connector at indexing time. Also: weekly recall report by connector category. |
| **Cache poisoning** | Stale cached result served after connector permissions change. | OAuth filter runs on live Redis state, not cached result. Only the embedding lookup is cached. |

---

## 2. Evaluation

### Primary metric: Recall@K

> "For a given query, is the ground-truth connector present in the top-K results?"

- **K=5** for tight context budget.
- **K=7** in ablations (shows where the model is close to correct).
- Track also **MRR** (Mean Reciprocal Rank): penalizes the right connector appearing at position 6 vs 1.

### Dataset construction

**Offline (labeled):**
- Mine successful sessions: if agent called `connector X` tool after user query Y → `(Y, X)` is a positive pair.
- Filter: only sessions where the tool call was not retried (i.e. the call succeeded first time, implying it was the right connector).
- Size target: 5 000 labeled pairs across ≥ 50 connectors.

**Synthetic (coverage):**
- For each connector, ask an LLM to generate 20 realistic user queries that would require it.
- Use these for connectors with low session volume (cold-start coverage).
- Label: generated query → that connector.

**Adversarial:**
- Manually craft queries that use synonyms, indirect references, or cross-domain intent.
- These should stress-test the vocabulary gap mitigation.

### Online metrics

| Metric | Target |
|---|---|
| Recall@5 (offline eval) | ≥ 0.90 |
| Recall@5 (online, inferred from session success) | ≥ 0.85 |
| MRR | ≥ 0.75 |
| Retrieval latency p50 | < 50ms |
| Retrieval latency p99 | < 150ms |
| False positive rate (connector in result, never used) | < 40% |

### The failure I worry about most

**Systematic false negatives for a whole connector category.** If every ad platform connector (Facebook Ads, Google Ads, TikTok Ads, LinkedIn Campaign Manager) is consistently missed when users say "marketing budget" or "paid acquisition performance," then the retrieval layer has a vocabulary gap that silently affects a whole class of queries. This is worse than one-off misses because:

1. It's invisible until a user escalates or churns.
2. It affects multiple connectors simultaneously.
3. It doesn't show up in aggregate Recall@5 if the category is under-represented in the eval set.

**How I'd catch it:** Per-category recall breakdown in the weekly eval report. If any category drops below 0.80, that triggers a description + paraphrase audit for all connectors in that category.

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
