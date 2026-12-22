# NexusAI architecture

How the system is put together, from the outside in. The levels follow the C4 model (context,
containers, components), drawn with Mermaid so GitHub renders them. Each section links the ADR
that records why it is shaped that way.

## 1. Context

Who uses NexusAI and what it talks to.

```mermaid
flowchart LR
    emp["Employee<br/><i>asks questions, files expenses</i>"]
    mgr["Manager / department admin<br/><i>approves claims</i>"]
    adm["Org admin<br/><i>users, documents, classification</i>"]
    aud["Auditor<br/><i>reads audit log</i>"]

    nx(["<b>NexusAI</b><br/>cited answers over company documents;<br/>expense claims from a sentence to the ERP"])

    llm["Gemini<br/><i>generation, intent, planning</i>"]
    jina["Jina<br/><i>embeddings, reranking</i>"]
    erp["ERP<br/><i>receives approved claims</i>"]

    emp & mgr & adm & aud --> nx
    nx --> llm
    nx --> jina
    nx --> erp
```

Each customer is an **organization** (tenant). Every row of tenant data carries its `org_id`,
and a user only ever sees their own organization ([ADR-0002](adr/0002-tenant-isolation.md)).

## 2. Containers

One Python package (`nexusai`), several processes: a modular monolith
([ADR-0001](adr/0001-modular-monolith.md)). This is the production Compose layout
(`docker-compose.prod.yml`); the cloud layout in section 7 has the same boxes.

```mermaid
flowchart TB
    user(["Browser"])

    subgraph edge["edge network"]
        ui["<b>Web UI</b><br/>FastAPI + Jinja + htmx<br/>server-side sessions, CSRF"]
        api["<b>API</b><br/>FastAPI, async SQLAlchemy<br/>auth, RAG, agent, workflows"]
        worker["<b>Worker</b><br/>Celery + beat<br/>ingestion, retries, dead letters"]
        erp["<b>Mock ERP</b><br/>FastAPI, idempotency keys"]
    end

    subgraph stores["stores network (internal, no route out)"]
        pg[("<b>Postgres 16</b><br/>tenants, users, documents,<br/>ACLs, runs, checkpoints, audit")]
        qd[("<b>Qdrant</b><br/>dense + sparse vectors<br/>filter payload only")]
        rd[("<b>Redis</b><br/>Celery broker, rate limits,<br/>caches, token revocation")]
        fs[("Upload store<br/>/data/storage")]
    end

    ext["Gemini, Jina"]

    user -->|HTTPS| ui
    ui -->|bearer token| api
    api --> pg & qd & rd & fs
    worker --> pg & qd & rd & fs
    api -->|approved claims| erp
    api & worker --> ext
```

- The **API** and **worker** share the code. The API never parses a file on the request path: an
  upload creates an ingestion job, and the worker parses, chunks, embeds and indexes it.
- **Postgres is the authority** for identity, document access and workflow state. Qdrant holds
  vectors plus the few payload fields needed to filter; it never decides who may read what
  ([ADR-0012](adr/0012-fail-closed-document-authorization.md)).
- Redis failing degrades the system (rate limits, caches) instead of taking it down
  ([ADR-0021](adr/0021-rate-limiting-and-redis-failure-policy.md)).
- Every application container runs read-only, without Linux capabilities, as a non-root user.

## 3. Inside the API

```mermaid
flowchart LR
    subgraph api["nexusai (one package)"]
        routes["api/v1<br/><i>routers, PrincipalDep</i>"]
        services["services<br/><i>use cases</i>"]
        repos["db/repositories<br/><i>TenantRepository(org_id)</i>"]
        rag["rag<br/><i>scope, hybrid, rerank,<br/>citations, abstention</i>"]
        agents["agents<br/><i>LangGraph graph,<br/>tools, planner</i>"]
        wf["workflows<br/><i>expense rules,<br/>submission</i>"]
        sec["security<br/><i>tokens, permissions,<br/>guardrails, audit</i>"]
        llm["llm<br/><i>providers, prompts,<br/>budgets</i>"]
        res["resilience<br/><i>timeouts, retries,<br/>breakers</i>"]
    end
    routes --> services --> repos
    services --> rag & agents & wf
    agents --> rag & wf
    routes -.-> sec
    rag & agents --> llm --> res
```

The layering is `api → services → repositories`. Tenant data is read and written only through a
`TenantRepository` built with the caller's `org_id`, and that `org_id` comes from the verified
token, never from a request body.

## 4. Ingestion

```mermaid
flowchart LR
    up["Upload<br/>POST /documents"] --> job["ingestion job<br/>(Postgres)"]
    job --> w["worker"]
    w --> parse["parse<br/>PDF, DOCX, TXT, CSV, ZIP"]
    parse --> clean["clean + metadata"]
    clean --> chunk["structure-aware<br/>chunking"]
    chunk --> emb["embed<br/>Jina"]
    chunk --> sp["sparse terms<br/>BLAKE2b hashing"]
    emb & sp --> idx[("Qdrant<br/>named dense + sparse vectors")]
    w -->|retries used up| dl["dead letter<br/>replay by admin"]
```

New documents default to `NEEDS_REVIEW` and `UNDETERMINED`: nothing is searchable until an org
admin classifies it (with a reason, audited). Chunking: [ADR-0003](adr/0003-chunking-strategy.md);
embeddings: [ADR-0004](adr/0004-embedding-model.md); collection layout:
[ADR-0005](adr/0005-qdrant-layout.md); versions and supersession:
[ADR-0006](adr/0006-document-identity-versions-supersession.md).

## 5. Answering a question (RAG)

The default pipeline from [ADR-0020](adr/0020-default-rag-pipeline-and-streaming.md).

```mermaid
flowchart TB
    q["Question<br/>POST /answers or /answers/stream"] --> guard["input screen<br/>limits, injection phrasing, PII redaction"]
    guard --> rw{"conversation<br/>has history?"}
    rw -->|yes| rewrite["rewrite follow-up<br/>into a standalone query"]
    rw -->|no| scope
    rewrite --> scope["resolve_scope<br/><b>Postgres decides</b> which<br/>document versions you may read"]
    scope --> hyb["hybrid retrieval<br/>dense + sparse, RRF fusion<br/>30 candidates, filtered by scope"]
    hyb --> rr["rerank<br/>Jina, keep top 8"]
    rr --> gen["generate<br/>Gemini, versioned prompt,<br/>Pydantic-parsed output"]
    gen --> ver["verify citations<br/>only retrieved chunk ids survive"]
    ver --> ok{"enough<br/>evidence?"}
    ok -->|yes| ans["answer + citations"]
    ok -->|no| abs["abstain:<br/>&quot;the documents you can access don't say&quot;"]
```

- Authorization is applied **before** search, by filtering Qdrant to the readable version ids.
  Generated text is never post-filtered.
- Superseded, draft and undetermined documents are excluded by default.
- If the reranker fails, the hybrid order is used and a warning is logged
  ([ADR-0008](adr/0008-reranker-placement-and-candidate-count.md)).
- The stream sends one event per stage and then the verified answer; raw model tokens are never
  streamed.

## 6. The agent and the expense workflow

One graph, one model routing decision, validated
([ADR-0010](adr/0010-agent-graph-shape.md)). State is checkpointed in Postgres, so a run can
pause for a human and resume later ([ADR-0011](adr/0011-langgraph-postgres-checkpointer.md)).

```mermaid
flowchart TB
    start(["POST /agent/runs<br/>identity set from the token"]) --> g["guard_input"]
    g --> c["contextualize"]
    c --> ci{"classify_intent<br/>structured, closed set"}
    ci -->|knowledge| rag["rag_answer"]
    ci -->|workflow| plan["plan_workflow<br/>typed steps, validated"]
    ci -->|unclear or low confidence| cl["clarify"]
    ci -->|small talk| chat["chit_chat"]
    ci -->|out of scope| ref["refuse"]

    plan --> step["run_step<br/>allowlisted tools"]
    step --> gate{"sensitive<br/>step?"}
    gate -->|no| step
    gate -->|yes| wait["approval_gate<br/><b>interrupt</b>: run paused,<br/>checkpoint in Postgres"]
    wait -->|"approved by someone with<br/>workflow:approve, not the requester"| step
    wait -->|rejected| fin
    step --> fin["finish"]

    rag & fin & cl & chat & ref --> vo["validate_output<br/>output screen"]
    vo --> resp(["respond"])
```

For an expense, the model **proposes** (it extracts category, amount and date from the
sentence), **code validates** (deterministic rules read from the organization's written policy:
limits, receipts, submission window, approval tier), and **a human approves**
([ADR-0014](adr/0014-llm-proposes-code-validates-human-approves.md)). After approval the claim is
submitted to the ERP with an idempotency key, so a retry never files it twice.

```mermaid
stateDiagram-v2
    [*] --> draft
    draft --> validated: rules pass
    draft --> rejected: rules fail
    validated --> pending_approval
    validated --> draft: edited
    validated --> rejected
    pending_approval --> approved
    pending_approval --> rejected: rejected or expired
    approved --> submitted
    approved --> submission_retrying: ERP error
    approved --> failed
    submission_retrying --> submitted
    submission_retrying --> submission_retrying: retry
    submission_retrying --> failed: retries used up
    failed --> submission_retrying: resume (same key)
    submitted --> completed
    completed --> [*]
    rejected --> [*]
```

The approval level comes from the amount: AcmeBank's policy sends claims up to $750 to the line
manager, up to $3,000 to the head of department (a `dept_admin`), and above that to an org admin.

## 7. Security boundaries

Defence in depth, from [ADR-0013](adr/0013-guardrail-layering.md). Only deterministic layers
decide access or actions; heuristic layers can refuse, withhold, redact or label, never grant.

```mermaid
flowchart TB
    req(["request"]) --> idn["<b>identity</b><br/>JWT signature + revocation;<br/>roles read from Postgres"]
    idn --> lim["<b>limits</b><br/>body size, per-user / per-org / per-IP rates"]
    lim --> inp["input screen (heuristic)"]
    inp --> scp["<b>retrieval scope</b><br/>readable ids from Postgres"]
    scp --> lab["chunk labelling (heuristic)"]
    lab --> prs["<b>model output parsing</b><br/>Pydantic; fall back or abstain"]
    prs --> tool["<b>tool layer</b><br/>allowlist; identity from the run,<br/>never from arguments"]
    tool --> appr["<b>approval gate</b><br/>a different person approves"]
    appr --> cit["<b>citation check</b>"]
    cit --> out["output screen (heuristic)"]
    out --> resp(["response"])
    idn & tool & appr -.-> audit[("append-only audit log<br/>IDs and counts, never content")]

    classDef det fill:#e7eef7,stroke:#1f4e79;
    classDef heu fill:#fbf3e4,stroke:#9a6b16;
    class idn,lim,scp,prs,tool,appr,cit det;
    class inp,lab,out heu;
```

Rules that hold everywhere:

- **Not yours means 404, not 403**, so a resource's existence is never revealed to another
  organization or user.
- **Identity comes from the token only.** Request bodies never carry `org_id`, `user_id`, roles
  or permissions, and tool argument schemas forbid identity fields.
- **No content or secrets in logs.** Logs carry request ids, exception types and counts.
- The claim is tested with the heuristics switched off: 57 attacks against a model that obeys
  every injection still produce 0 unauthorized actions
  ([security report](reports/security-report.md)).

## 8. Deployment

The production images are built from one multi-stage Dockerfile (`infra/docker/Dockerfile`,
targets `api`, `worker`, `ui`, `mock-erp`).

```mermaid
flowchart LR
    dev["push to main"] --> ci["CI<br/>lint, types, tests, eval gate,<br/>dependency audit, image scan"]
    ci --> img["images<br/>tagged by commit"]
    img --> stg["staging<br/>migrate job, then deploy;<br/>smoke test before traffic"]
    stg --> gate{"owner<br/>approves"}
    gate --> prod["production"]
    prod -.->|one command| rb["rollback to a<br/>previous image"]
```

- **Running today:** the production Compose stack on one host, shared through a tunnel for
  demos. The UI is the only published service; the stores sit on an internal network.
- **Prepared, not live:** Terraform for a managed cloud (serverless containers for the API, UI and
  worker, a managed Postgres on a private IP, Redis and Qdrant on a small private VM, secrets in a
  secret manager, keyless CI access, a budget alert). The live rollout (P10-06) is on hold because
  no billing account is available. See [deployment.md](deployment.md),
  [ADR-0017](adr/0017-celery-hosting.md) and [ADR-0018](adr/0018-hosting-and-cost.md).

## 9. Cross-cutting

| Concern | How | Where |
|---|---|---|
| Observability | request-correlated, redacted JSON logs; Prometheus metrics; Grafana dashboards and alerts; provider cost per request and per organization | README "Observability" |
| Reliability | timeouts, retries and circuit breakers on every provider and store; a tested degradation matrix; dead letters with replay; backups with a restore drill | [reliability report](reports/reliability-report.md) |
| Caching | scope-safe cache keys: a cached answer is only reused for the same readable scope | [ADR-0016](adr/0016-cache-keys.md) |
| Evaluation | golden set, calibrated LLM judge, agent tasks, CI regression gate | [evaluation report](reports/evaluation-report.md), [ADR-0015](adr/0015-llm-judge.md) |
| Cost control | daily token caps per provider; per-organization cost endpoint | `GEMINI_DAILY_TOKEN_CAP`, `JINA_DAILY_TOKEN_CAP`, `GET /api/v1/usage/cost` |
