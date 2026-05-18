"""
Auto-connector discovery prototype for Cominty.

Implements the full retrieval pipeline:
  1. Embed query (real OpenAI or deterministic mock)
  2. ANN search over connector index
  3. Permission filter (fake OAuth store)
  4. Usage signal boost
  5. Return ranked connector list

Run:
    python connector_discovery_prototype.py
    OPENAI_API_KEY=sk-... python connector_discovery_prototype.py  # real embeddings
"""

import os
import math
import hashlib
import json
from dataclasses import dataclass, field
from typing import Optional


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class Connector:
    id: str
    name: str
    description: str
    capabilities: list[str]
    example_queries: list[str]
    category: str


@dataclass
class UserContext:
    user_id: str
    authorized_connectors: set[str]         # connectors with valid OAuth tokens
    usage_counts: dict[str, int] = field(default_factory=dict)  # connector_id → 30d call count


# ---------------------------------------------------------------------------
# Fake connector registry (25 connectors)
# ---------------------------------------------------------------------------

CONNECTORS: list[Connector] = [
    Connector(
        id="slack",
        name="Slack",
        description="Team messaging and collaboration platform. Send messages, create channels, search conversation history.",
        capabilities=["send_message", "search_messages", "create_channel", "list_channels"],
        example_queries=[
            "send a message to the engineering team",
            "notify the sales channel about the new deal",
            "find the conversation about the product launch",
            "DM John about the meeting",
            "post an update in #general",
        ],
        category="messaging",
    ),
    Connector(
        id="microsoft_teams",
        name="Microsoft Teams",
        description="Enterprise messaging and video conferencing. Send messages, schedule meetings, share files.",
        capabilities=["send_message", "schedule_meeting", "share_file", "list_teams"],
        example_queries=[
            "message the design team on Teams",
            "schedule a Teams call with the client",
            "share the document in the project channel",
            "create a new team for the Q4 initiative",
        ],
        category="messaging",
    ),
    Connector(
        id="gmail",
        name="Gmail",
        description="Email service. Send, read, search and organize emails. Manage labels and filters.",
        capabilities=["send_email", "read_email", "search_email", "create_label"],
        example_queries=[
            "send an email to the client",
            "find the invoice from last month",
            "reply to the proposal thread",
            "search for emails from the legal team",
        ],
        category="messaging",
    ),
    Connector(
        id="google_drive",
        name="Google Drive",
        description="Cloud file storage and document management. Search, upload, download, share files and folders.",
        capabilities=["search_files", "upload_file", "download_file", "share_file", "list_folder"],
        example_queries=[
            "find the Q3 proposal in the drive",
            "upload the report to the shared folder",
            "share the deck with the client",
            "list files in the Marketing folder",
            "download the latest contract",
        ],
        category="storage",
    ),
    Connector(
        id="onedrive",
        name="OneDrive",
        description="Microsoft cloud storage. Sync, share and manage files across devices.",
        capabilities=["search_files", "upload_file", "download_file", "share_file"],
        example_queries=[
            "find the presentation on OneDrive",
            "upload the spreadsheet to SharePoint",
            "share the file with the team",
        ],
        category="storage",
    ),
    Connector(
        id="salesforce",
        name="Salesforce CRM",
        description="Customer relationship management. Manage leads, opportunities, accounts, contacts, and deals in the sales pipeline.",
        capabilities=["get_opportunity", "create_opportunity", "update_opportunity", "list_leads", "attach_file"],
        example_queries=[
            "log a new deal in the pipeline",
            "update the opportunity stage to Closed Won",
            "find the account for Acme Corp",
            "attach the proposal to the Salesforce opportunity",
            "list open opportunities in Q4",
        ],
        category="crm",
    ),
    Connector(
        id="hubspot",
        name="HubSpot",
        description="CRM and marketing platform. Track contacts, deals, pipeline, and marketing campaigns.",
        capabilities=["create_contact", "update_deal", "list_deals", "send_sequence", "get_analytics"],
        example_queries=[
            "add a new contact in HubSpot",
            "check the deal status in the pipeline",
            "enroll the lead in the nurture sequence",
            "how many deals closed this month",
        ],
        category="crm",
    ),
    Connector(
        id="notion",
        name="Notion",
        description="Collaborative workspace for notes, docs, wikis and project management.",
        capabilities=["create_page", "search_pages", "update_page", "list_databases"],
        example_queries=[
            "create a new Notion page for the project",
            "find the product roadmap in Notion",
            "update the meeting notes",
            "search the company wiki for the onboarding guide",
        ],
        category="productivity",
    ),
    Connector(
        id="jira",
        name="Jira",
        description="Issue and project tracking for software teams. Create, update, and query tickets and sprints.",
        capabilities=["create_issue", "update_issue", "search_issues", "list_sprints"],
        example_queries=[
            "create a Jira ticket for the bug",
            "what issues are in the current sprint",
            "assign the ticket to Sarah",
            "move the issue to In Progress",
        ],
        category="project_management",
    ),
    Connector(
        id="asana",
        name="Asana",
        description="Project and task management. Create tasks, assign to team members, track project progress.",
        capabilities=["create_task", "update_task", "list_projects", "assign_task"],
        example_queries=[
            "create a task for the design review",
            "what tasks are overdue in the marketing project",
            "assign the task to the product team",
        ],
        category="project_management",
    ),
    Connector(
        id="google_calendar",
        name="Google Calendar",
        description="Calendar and scheduling. Create events, invite participants, check availability, set reminders.",
        capabilities=["create_event", "list_events", "check_availability", "invite_attendees"],
        example_queries=[
            "schedule a meeting with the sales team",
            "what meetings do I have tomorrow",
            "block two hours for deep work on Friday",
            "invite the client to a kickoff call",
        ],
        category="calendar",
    ),
    Connector(
        id="zoom",
        name="Zoom",
        description="Video conferencing. Create meetings, generate join links, list recordings.",
        capabilities=["create_meeting", "list_meetings", "get_recording", "start_meeting"],
        example_queries=[
            "create a Zoom meeting for the demo",
            "get the recording from yesterday's call",
            "schedule a Zoom call with the team",
        ],
        category="calendar",
    ),
    Connector(
        id="stripe",
        name="Stripe",
        description="Payment processing. View transactions, invoices, subscriptions, customers, and revenue metrics.",
        capabilities=["list_transactions", "get_invoice", "create_invoice", "list_customers"],
        example_queries=[
            "show me this month's revenue",
            "find the invoice for Acme Corp",
            "list customers who churned last week",
            "what was the MRR growth in Q3",
        ],
        category="finance",
    ),
    Connector(
        id="quickbooks",
        name="QuickBooks",
        description="Accounting software. Manage invoices, expenses, payroll, and financial reports.",
        capabilities=["create_invoice", "record_expense", "run_report", "list_vendors"],
        example_queries=[
            "create an invoice for the client",
            "what are the outstanding invoices",
            "record a travel expense",
            "run the P&L report for Q3",
        ],
        category="finance",
    ),
    Connector(
        id="workday",
        name="Workday",
        description="HR and workforce management. Access employee data, org charts, time-off, and performance reviews.",
        capabilities=["get_employee", "list_org", "submit_time_off", "get_performance_review"],
        example_queries=[
            "find John's manager in the org chart",
            "submit a vacation request",
            "list employees in the engineering department",
            "pull the Q2 performance reviews",
        ],
        category="hr",
    ),
    Connector(
        id="greenhouse",
        name="Greenhouse ATS",
        description="Applicant tracking system. Manage job postings, candidates, interviews, and hiring pipeline.",
        capabilities=["list_candidates", "get_job", "schedule_interview", "move_stage"],
        example_queries=[
            "how many candidates are in the final round",
            "schedule an interview for the senior engineer role",
            "move the candidate to the offer stage",
            "list open positions in engineering",
        ],
        category="hr",
    ),
    Connector(
        id="facebook_ads",
        name="Facebook Ads",
        description="Meta paid advertising. Manage campaigns, ad sets, creatives, budgets and performance analytics.",
        capabilities=["list_campaigns", "get_campaign_insights", "update_budget", "pause_campaign"],
        example_queries=[
            "show me the Facebook campaign performance this week",
            "increase the budget for the retargeting campaign",
            "what's the CPC on our awareness campaign",
            "pause the underperforming ad sets",
        ],
        category="advertising",
    ),
    Connector(
        id="google_ads",
        name="Google Ads",
        description="Google paid search and display advertising. Manage campaigns, keywords, bids, and performance.",
        capabilities=["list_campaigns", "get_performance", "update_bid", "create_campaign"],
        example_queries=[
            "check Google Ads ROAS for last week",
            "lower the bid on the branded keywords",
            "which campaigns are overspending",
            "create a new search campaign for the product launch",
        ],
        category="advertising",
    ),
    Connector(
        id="linkedin_ads",
        name="LinkedIn Campaign Manager",
        description="LinkedIn paid advertising for B2B. Manage sponsored content, lead gen forms, and audience targeting.",
        capabilities=["list_campaigns", "get_insights", "update_budget", "list_leads"],
        example_queries=[
            "how are the LinkedIn sponsored posts performing",
            "download leads from the LinkedIn lead gen form",
            "increase the budget on the account-based campaign",
        ],
        category="advertising",
    ),
    Connector(
        id="twitter_x",
        name="X (Twitter)",
        description="Post tweets, manage social media presence, search conversations, and track mentions.",
        capabilities=["post_tweet", "search_tweets", "list_mentions", "get_analytics"],
        example_queries=[
            "post our product update on X",
            "what are people saying about our brand on Twitter",
            "schedule a thread for tomorrow morning",
        ],
        category="social",
    ),
    Connector(
        id="linkedin",
        name="LinkedIn",
        description="Professional social network. Post updates, share articles, send connection requests, manage company page.",
        capabilities=["post_update", "share_article", "manage_page", "list_connections"],
        example_queries=[
            "post our monthly update on LinkedIn",
            "share the blog post on the company page",
            "write a LinkedIn post about the product launch",
        ],
        category="social",
    ),
    Connector(
        id="typeform",
        name="Typeform",
        description="Online forms and surveys. Create forms, collect responses, and analyze results.",
        capabilities=["create_form", "list_responses", "get_analytics", "export_responses"],
        example_queries=[
            "create a customer satisfaction survey",
            "export the NPS survey responses",
            "how many people completed the onboarding form",
        ],
        category="data_collection",
    ),
    Connector(
        id="segment",
        name="Segment",
        description="Customer data platform. Track user events, manage identities, and route data to destinations.",
        capabilities=["track_event", "identify_user", "list_sources", "get_events"],
        example_queries=[
            "what events did user X trigger last week",
            "check if the checkout event is firing correctly",
            "list all data sources connected to Segment",
        ],
        category="analytics",
    ),
    Connector(
        id="mixpanel",
        name="Mixpanel",
        description="Product analytics. Analyze user behavior, funnels, retention, and feature adoption.",
        capabilities=["get_funnel", "get_retention", "list_events", "create_report"],
        example_queries=[
            "what's the activation funnel drop-off this week",
            "show me D30 retention for the new cohort",
            "how many users completed the onboarding flow",
            "which features are most used by power users",
        ],
        category="analytics",
    ),
    Connector(
        id="zendesk",
        name="Zendesk",
        description="Customer support platform. Manage tickets, agents, queues, macros, and satisfaction scores.",
        capabilities=["list_tickets", "update_ticket", "assign_ticket", "get_csat"],
        example_queries=[
            "how many open support tickets do we have",
            "assign the urgent ticket to the senior agent",
            "what's our current CSAT score",
            "list tickets tagged with billing from this week",
        ],
        category="support",
    ),
]


# ---------------------------------------------------------------------------
# Embedding layer
# ---------------------------------------------------------------------------

def _deterministic_embedding(text: str, dim: int = 64) -> list[float]:
    """Reproducible pseudo-embedding based on character n-gram hashing.

    Not semantically meaningful, but deterministic and fast — used as fallback
    when OPENAI_API_KEY is absent. Demonstrates the pipeline structure.
    """
    vec = [0.0] * dim
    for i in range(len(text) - 1):
        bigram = text[i:i+2].lower()
        h = int(hashlib.md5(bigram.encode()).hexdigest(), 16)
        vec[h % dim] += 1.0
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


def _openai_embedding(text: str) -> list[float]:
    import openai  # type: ignore
    client = openai.OpenAI()
    resp = client.embeddings.create(model="text-embedding-3-small", input=text)
    return resp.data[0].embedding


def embed(text: str) -> list[float]:
    if os.environ.get("OPENAI_API_KEY"):
        return _openai_embedding(text)
    return _deterministic_embedding(text)


def cosine_similarity(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(x * x for x in b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


# ---------------------------------------------------------------------------
# Connector index (built once at startup)
# ---------------------------------------------------------------------------

class ConnectorIndex:
    def __init__(self, connectors: list[Connector]):
        self.connectors = connectors
        print("Building connector index...")
        self._embeddings: dict[str, list[float]] = {}
        for c in connectors:
            # Combine name + description + example queries into one rich string
            index_text = (
                f"{c.name}. {c.description} "
                + " ".join(c.example_queries)
                + " " + " ".join(c.capabilities)
            )
            self._embeddings[c.id] = embed(index_text)
        print(f"Indexed {len(connectors)} connectors.\n")

    def search(self, query_embedding: list[float], top_k: int = 20) -> list[tuple[str, float]]:
        scored = [
            (c.id, cosine_similarity(query_embedding, self._embeddings[c.id]))
            for c in self.connectors
        ]
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:top_k]


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

def discover_connectors(
    query: str,
    user: UserContext,
    index: ConnectorIndex,
    top_k: int = 7,
    usage_boost_alpha: float = 0.15,
    verbose: bool = True,
) -> list[dict]:
    """
    Full retrieval pipeline:
      1. Embed query
      2. ANN search over connector index
      3. Permission filter (drop unauthorized connectors)
      4. Usage signal boost
      5. Return top_k

    Returns a list of dicts with {id, name, score, category}.
    """

    # 1. Embed query
    q_emb = embed(query)

    # 2. ANN search — top 20 candidates
    candidates = index.search(q_emb, top_k=20)

    if verbose:
        print(f"Query: \"{query}\"")
        print(f"  [retrieval] top-20 raw scores:")
        connector_map = {c.id: c for c in index.connectors}
        for cid, score in candidates[:10]:
            print(f"    {connector_map[cid].name:<30} {score:.4f}")
        print()

    # 3. Permission filter
    authorized = [
        (cid, score)
        for cid, score in candidates
        if cid in user.authorized_connectors
    ]

    if verbose:
        dropped = len(candidates) - len(authorized)
        print(f"  [auth filter] dropped {dropped} unauthorized connectors")

    # 4. Usage signal boost: score = raw_score × (1 + α × normalized_usage)
    max_usage = max(user.usage_counts.values(), default=1) or 1
    boosted = []
    for cid, score in authorized:
        usage_norm = user.usage_counts.get(cid, 0) / max_usage
        final_score = score * (1 + usage_boost_alpha * usage_norm)
        boosted.append((cid, final_score))

    boosted.sort(key=lambda x: x[1], reverse=True)

    # 5. Return top_k
    connector_map = {c.id: c for c in index.connectors}
    results = []
    for cid, score in boosted[:top_k]:
        c = connector_map[cid]
        results.append({
            "id": cid,
            "name": c.name,
            "score": round(score, 4),
            "category": c.category,
        })

    if verbose:
        print(f"  [result] top-{top_k} connectors:")
        for r in results:
            print(f"    {r['name']:<30} score={r['score']:.4f}  [{r['category']}]")
        print()

    return results


# ---------------------------------------------------------------------------
# Demo
# ---------------------------------------------------------------------------

def make_demo_user() -> UserContext:
    """A user with most connectors authorized, and some usage history."""
    authorized = {
        c.id for c in CONNECTORS
        if c.id not in {"workday", "greenhouse", "typeform"}  # simulate missing OAuth
    }
    return UserContext(
        user_id="user_42",
        authorized_connectors=authorized,
        usage_counts={
            "slack": 120,
            "google_drive": 85,
            "salesforce": 60,
            "gmail": 45,
            "notion": 30,
            "google_calendar": 20,
        },
    )


DEMO_QUERIES = [
    "send a message to the engineering team",
    "find the Q3 proposal in our shared drive and attach it to the Salesforce opportunity",
    "log a new deal in the pipeline",
    "post our monthly update on social media",
    "check our paid campaign performance this week",   # vocabulary gap test: "paid" vs "campaign"
    "how many support tickets are open right now",
    "schedule a meeting with the client for next Tuesday",
    "what's our activation funnel drop-off",
]


if __name__ == "__main__":
    using_real_embeddings = bool(os.environ.get("OPENAI_API_KEY"))
    print("=" * 60)
    print("Connector Discovery Prototype")
    print(f"Embeddings: {'OpenAI text-embedding-3-small' if using_real_embeddings else 'deterministic mock (set OPENAI_API_KEY for real embeddings)'}")
    print("=" * 60)
    print()

    index = ConnectorIndex(CONNECTORS)
    user = make_demo_user()

    for query in DEMO_QUERIES:
        print("-" * 60)
        discover_connectors(query, user, index, top_k=5, verbose=True)
