# Budget (soft / hard spend)

Execution spend ceilings for graph and recipe runs. Module:
`mechaharness.budget`. Stability: evolving.

## Surface

| Item | Value |
|------|-------|
| Module | `mechaharness.budget` |
| Enforced by | `GraphExecutor` |
| Stability | evolving |

## Policy and ledger

`BudgetPolicy` declares optional `soft_limit` and `hard_limit` in abstract
cost units (`unit`: `units` | `usd` | `tokens`). `hard_limit=None` means
**unlimited**. Soft is optional; when both are set, soft must be `<=` hard.

`Budget` is the mutable spend ledger for one run. Nested subgraphs share the
ledger via `Budget.child()` so child `NodeOutcome.cost_units` count against
the parent ceiling.

| Level | Executor behavior |
|-------|-------------------|
| Soft | Wind down: cancel remaining open nodes; status `soft_exhausted`, error `soft_budget_exceeded` |
| Hard | Fail: status `failed`, error `hard_budget_exceeded` (charge is post-attempt) |

Default node cost is `1.0` when a runner does not set `cost_units`.

## SoftPoint `kind="budget"` is not this

Recipe soft-point `kind="budget"` means stop/turns / loop bounds — **not**
`BudgetPolicy`. Do not confuse the two.

## Host recipe-run pattern

Hosts pass spend ceilings the same way as authorization (see
[Access control](./access.md)):

1. **Per-run** — `run_recipe(..., budget_policy=BudgetPolicy(...))` or CLI
   `run_recipe` body field `budget: {soft_limit, hard_limit, unit}`.
2. **Instrumentor / story** — `environment.budget` on `user_story` binds a
   default on `CliInstrumentor`; omit → `BudgetPolicy.unlimited()`.
3. **Product verb** — `run_budgeted_graph` exercises a fixed compute graph
   under soft/hard or nested rollup (for acceptance walks).

```python
from mechaharness.budget import BudgetPolicy
from mechaharness.recipe_runner import run_recipe

await run_recipe(
    "verify_repair",
    runners=runners,
    budget_policy=BudgetPolicy(soft_limit=10, hard_limit=20),
    grants=["core:graph.execute"],
)
```

```yaml
environment:
  budget:
    soft_limit: 2
    hard_limit: null
    unit: units
```

Host-kit / adapters keep unlimited until a policy is supplied — intentional
no-op defaults.

## See also

- [Access control](./access.md) — grants + recipe-run kwargs
- [Host integration](../requirements/host-integration.md) — HOST-08

## Component-metered runners

`NodeOutcome.cost_units` is the actual cost of one runner attempt.
`precharged_cost_units=None` preserves executor charging for legacy runners.
A numeric value (including zero) declares how much of that attempt's cost was
already debited to its shared graph `Budget`; the executor charges only the
remainder. Both amounts must be finite and nonnegative, and the precharged
amount cannot exceed the total. The marker is a trusted-runner contract, not
proof that an arbitrary caller really made the debit.

The conversational CLI adapter checks admission before every inference/tool,
records incurred costs before later conversion can fail, and settles recorded
tool costs in `finally`. Its invocation-local callbacks share the graph ledger;
actual component costs remain in cost events and `component_cost_units` on the
controller outcome. No-op rejected escalation carries zero cost. Cancelled
runner outcomes are terminal during soft-budget wind-down, so it does not
masquerade as completed work. A cancelled outcome without a soft stop is rejected
as a non-success. Unadmitted loop components remain blocked in the child graph.
Soft exhaustion is terminal; a newly permitted retry must be started explicitly,
not interpreted as completion of those blocked components.

Budget admission stops later work after a limit is reached. A call whose actual
cost is unknown in advance may overshoot a positive remaining balance; this
contract does not introduce a reservation system.

Owning story: `fangore_host_metered_recipe_budget`. Regression matrices:
`tests/fixtures/graph_budget_charging/` and `tests/fixtures/runtime_ownership/`.
