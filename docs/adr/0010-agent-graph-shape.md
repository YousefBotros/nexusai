# ADR-0010: One agent graph with a workflow subgraph, not a multi-agent supervisor

- **Status:** Accepted
- **Phase:** 4
- **Date:** 2026-12-21
- **Plan reference:** P4-01 (#12); ADR backlog item #10 (graph shape); AMD-025 (supervisor deferred)

## Context
Phase 4 puts one endpoint in front of four kinds of request: knowledge questions, workflow
requests (for example "submit my hotel expense"), ambiguous requests and out-of-scope requests.
Workflows call tools that read company data, and some of those tools write data or notify people.

LangGraph supports two common shapes. One is a single graph with routing. The other is a
supervisor agent that hands work to specialist agents. Model output is untrusted (CLAUDE.md), so
every place where a model decides what happens next is a place that needs validation and tests.

## Options considered
1. **Multi-agent supervisor.** A supervisor model routes to specialist agents, which may call each
   other. Flexible, but routing is model-driven at every hop. Trajectories are harder to test, and
   the loop risk is higher. Deferred by AMD-025.
2. **One graph with explicit routing and a workflow subgraph (chosen).** Exactly one model decision
   picks the route: the intent classifier. That decision is validated structured output. The
   workflow path is a subgraph: plan, then execute the steps in dependency order.
3. **Hand-written state machine without LangGraph.** Least magic, but checkpointing, interrupts and
   resume would be rebuilt by hand.

## Decision
1. **Graph.** `guard_input → contextualize → classify_intent → {rag_answer | workflow | clarify |
   chit_chat | refuse} → validate_output → respond`. `workflow` is a subgraph:
   `plan_workflow → (approval_gate? → run_step)* → finish`. `guard_input` is a pass-through until
   Phase 5 (P5-06). `contextualize` (added in P4-08, AMD-030) rewrites a follow-up into a standalone
   query from the conversation history; it is not a routing decision.
2. **State.** One typed `AgentState`. `org_id`, `user_id` and the request id are set by the server
   from the authenticated principal before the graph starts. Nodes read them and never take them
   from model output or tool input. Tools receive the caller's identity from state, not from
   arguments.
3. **Routing is validated.** `classify_intent` returns structured output: an intent from a closed
   set plus a confidence. Invalid output, or confidence below a threshold, routes to `clarify`.
   Every edge reads a validated field.
4. **Plans are validated before anything runs.** A workflow plan is a typed list of steps, each
   naming a registered tool, its arguments and its dependencies. The plan is rejected (graceful
   failure message, nothing executed) if a step names an unknown tool, has invalid arguments, or
   the dependencies form a cycle.
5. **Tools go through one registry.** Each `ToolSpec` declares its input and output models, the
   required permission and a risk level (`read`, `write` or `sensitive`). The registry checks
   permission before running a tool and writes an audit row for every call, including denied ones.
   Roles are read from Postgres for each run (D2), not from token claims.
6. **Bounded execution.** A step counter in the state, plus LangGraph's recursion limit, stops
   runaway loops with a graceful final message.
7. **Answers reuse the RAG pipeline.** `rag_answer` and the `search_knowledge_base` tool call the
   existing `AnswerService`, so citations, abstention and tenant scope come from Phase 3 unchanged.

## Consequences
- Each trajectory has one model-chosen branch point, so trajectory tests with a scripted fake LLM
  (P4-09) can cover every route.
- Adding a workflow means adding tools and planner examples, not a new agent.
- A future supervisor (Tier 3) could wrap this graph as one of its agents. Nothing here blocks
  that.
- Sensitive tools pause for human approval through LangGraph interrupts. Persistence is covered
  in ADR-0011.

## Amendments
- **2026-12-21 (P4-05, P4-08).** `contextualize` added before `classify_intent` (AMD-030). Steps
  run one per graph pass and sequentially, not in parallel (AMD-031). Both keep a single
  model-chosen branch point.
