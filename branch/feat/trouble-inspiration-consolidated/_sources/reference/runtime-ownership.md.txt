# Runtime ownership contracts

Host configuration controls effects and shared services throughout CLI execution.
The owning public paths are `CliInstrumentor`, `graph_walk`, and
`run_recipe: conversational_tool_loop`. Composition goes through Config;
handlers consume the supplied services.

## Authorization and budgets

Tool execution uses the exact host `AccessControl` and preserves the host
`CapabilityEnvelope`. The harness validates expiry, tool scope and grants before
invocation, using the injected `DateTimeService`. Graph effects use the same
host clock. Missing tools and tool failures are errors, not synthetic successes.

A stepped graph retains one mutable `Budget` for its logical run. Independent
graphs get independent ledgers. The host event sink receives graph lifecycle,
inference and cost records; the executor and inference runners do not create
separate event streams. A supplied accountant or filesystem remains the host's
instance. The facade may wrap the event log to stamp/tap its own emissions;
queries still include independently supplied collaborators' emissions to the
underlying host sink.

Stories: `fangore_host_controller_denial`, `fangore_host_envelope_expiry`,
`fangore_host_zero_budget`, `fangore_host_resume_budget`, and
`fangore_host_shared_runtime`. Regression matrix:
`tests/fixtures/runtime_ownership/` via `tests/test_runtime_ownership.py`.

## Real conversational dispatch

The conversational adapter preserves the original user/assistant/tool transcript
and supplies registered tool schemas. Tool-call IDs and arguments are retained;
actual dispatch reuses the configured harness's authorization, lifecycle and
accounting path. Unknown tools and tool errors fail the corresponding child
node, leaving its failed state visible in the nested graph. No default fake
lookup tool is installed in production; test hosts explicitly bind their doubles.
A final answer without tool calls ends a generic conversation, including long
answers. Coding-specific recovery prompts are enabled only by the coding host.
The inference watchdog also reads the bound `Environment`.

Stories: `fangore_conversational_tool_loop` and
`fangore_host_real_conversation`. Existing node-component kinds (`inference`,
`tool_call`, `tool_result`) remain under their parent nodes; no new event system
or executor is introduced.

## Binding and configuration failures

Coding tools resolve final filesystem/VCS/forge bindings, including class hooks.
Reason HTTP requests resolve credentials and deadlines through
`ReasonConnectionConfig` and the bound `Environment`. Invalid recipe catalog
construction and unknown explicit harness families propagate errors rather than
selecting working defaults.

Stories: `fangore_host_coding_bindings`, `fangore_host_reason_environment`, and
`fangore_host_invalid_catalog`. Structural tests:
`tests/test_di_ownership_contracts.py`.

GitHub logs use a separately bound `GitHubLogTransport` for no-redirect, bounded
HTTP reads. Authorization is sent only on the initial API request. Subsequent
HTTPS redirects use unsigned headers; invalid or excessive redirects fail.
Hosts controlling all network access must override this transport as well as
`AsyncHttpClient`. `max_bytes` bounds transport bytes and a truncation flag
reports omitted data.

Story: `nubble_redirect_log_transport`. Matrix:
`tests/fixtures/github_logs/` via `tests/test_github_log_transport.py`.

## Compaction budgets and provenance

`max_chars` counts the sum of delivered message content characters, excluding
message-envelope metadata. Non-string content counts its JSON representation.
`distill_max_chars` bounds individual textual distillation; `max_messages` bounds
retained messages. Limits must be nonnegative integers, excluding booleans.

Deduplication requires complete message equality, including tool-call identities
and source revisions. Output does not alias nested input data. Structured JSON
that cannot be retained validly is omitted with out-of-band deficit provenance;
a deficit marker is never inserted beyond the declared character budget. Zero
budget may therefore deliver no messages. `delivery_complete=false` identifies
loss; the original payload remains the caller's responsibility.

The Config-bound `ContextCompactionStrategy` is used by both CLI compaction and
paired memory evaluation. Explicit Python strategy parameters remain supported.
Stories: `fangore_compaction_strategy_binding`, `fangore_compaction_total_budget`,
and the existing context-attrition walks. Matrix:
`tests/fixtures/context_compaction/` via
`tests/test_context_compaction_contracts.py`.

Conversational component metering also checks admission between rounds and
before each tool. `NodeOutcome.precharged_cost_units` prevents a second executor
debit while `cost_units` and `component_cost_units` retain the real attempt cost.
Failed tools and later parsing failures retain incurred spending. See
[component-metered runners](./budget.md#component-metered-runners) and owning
story `fangore_host_metered_recipe_budget`.
