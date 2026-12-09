"""Injectable execution-graph runner (schedule, authorize, retry, escalate).

Hosts define node behavior as :class:`GraphNodeRunner` injectables and bind a
:class:`GraphNodeRunnerRegistry` via Config. The executor walks
:class:`~mechaharness.graph.ExecutionGraph` ready nodes, enforces grants,
emits lifecycle events, checkpoints through
:class:`~mechaharness.checkpoint_store.CheckpointStore`, and applies a
:class:`GraphFailurePolicy` / :class:`GraphEscalation` on failure.

Effectful runners opt into :class:`EffectfulGraphNodeRunner` so external
side effects get durable intent/acceptance and resume reconciliation
(DR-03..11). A host coding-job adapter + SQLite store looks like::

    >>> import asyncio, tempfile
    >>> from pathlib import Path
    >>> from pyiv.time import PythonDateTimeService
    >>> from mechaharness.budget import BudgetPolicy
    >>> from mechaharness.checkpoint_store import CheckpointStore
    >>> from mechaharness.core.access import GraphExecute
    >>> from mechaharness.di import MechaHarnessConfig, get_injector
    >>> from mechaharness.external_effect import (
    ...     EffectDispatchResult, EffectRecord, EffectReconciliation,
    ...     EffectReconciliationAction, EffectState,
    ... )
    >>> from mechaharness.graph import ExecutionGraph, GraphNode
    >>> from mechaharness.graph_executor import (
    ...     EffectfulGraphNodeRunner, GraphExecutor, GraphNodeRunnerRegistry,
    ...     GraphRunContext,
    ... )
    >>> from mechaharness.harness.pass_through import PassThroughHarness
    >>> from mechaharness.inference.mock import MockInferenceStrategy
    >>> from mechaharness.sqlite_checkpoint_store import SqliteCheckpointStore
    >>> class CodingJob(EffectfulGraphNodeRunner):
    ...     def __init__(self):
    ...         self.dispatches = 0
    ...     def kinds(self):
    ...         return ["coding_job"]
    ...     def backend_id(self):
    ...         return "host.coding_job"
    ...     async def reconcile(self, node, *, effect, context):
    ...         if effect.state is EffectState.INTENDED:
    ...             return EffectReconciliation(
    ...                 action=EffectReconciliationAction.DISPATCH,
    ...             )
    ...         return EffectReconciliation(
    ...             action=EffectReconciliationAction.COMPLETE,
    ...             external_handle=effect.external_handle or "job-1",
    ...             outcome_payload={"diff": "ok"},
    ...         )
    ...     async def dispatch(self, node, *, effect, context):
    ...         self.dispatches += 1
    ...         return EffectDispatchResult(external_handle="job-1")
    ...     async def observe(self, node, *, effect, context):
    ...         return EffectReconciliation(
    ...             action=EffectReconciliationAction.COMPLETE,
    ...             external_handle=effect.external_handle or "job-1",
    ...             outcome_payload={"diff": "ok"},
    ...         )
    >>> path = Path(tempfile.mkdtemp()) / "ckpt.sqlite"
    >>> runner = CodingJob()
    >>> class Cfg(MechaHarnessConfig):
    ...     def get_inference_class(self):
    ...         return MockInferenceStrategy
    ...     def get_harness_class(self):
    ...         return PassThroughHarness
    ...     def get_grants(self):
    ...         return [GraphExecute]
    ...     def get_node_runner_registry(self):
    ...         return GraphNodeRunnerRegistry([runner])
    ...     def get_checkpoint_store(self):
    ...         return SqliteCheckpointStore(
    ...             path, datetime_service=PythonDateTimeService()
    ...         )
    >>> executor = get_injector(Cfg()).inject(GraphExecutor)
    >>> graph = ExecutionGraph(goal="ship feature")
    >>> _ = graph.add_node(GraphNode(id="job", kind="coding_job"))
    >>> result = asyncio.run(executor.run(
    ...     graph, budget_policy=BudgetPolicy.unlimited(), run_id="demo",
    ...     skip_linkage=True,
    ... ))
    >>> result.status, runner.dispatches
    ('ok', 1)
    >>> executor.store.durability
    'durable'
"""

from __future__ import annotations

import inspect
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal, Union
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pyiv.time import DateTimeService

from mechaharness._graph_walk_state import (
    bag_path_bindings,
    cancel_open_nodes,
    fail_open_nodes,
    merge_child_bag_outputs,
    project_child_bag,
    terminal_status,
)
from mechaharness.budget import Budget, BudgetLevel, BudgetPolicy
from mechaharness.capability_envelope import CapabilityEnvelope
from mechaharness.checkpoint_store import CheckpointStore
from mechaharness.core.access import (
    AccessControl,
    GraphEscalate,
    GraphExecute,
    grant_key,
)
from mechaharness.core.events import (
    Event,
    EventLog,
    EventType,
    GraphEnd,
    GraphNodeEnd,
    GraphNodeStart,
    GraphStart,
    event_type_key,
)
from mechaharness.core.exceptions import GraphExecutorError
from mechaharness.effect_revalidation import revalidate_before_effect
from mechaharness.event_correlators import graph_trace_context
from mechaharness.external_effect import (
    CrashProbe,
    EffectDispatchResult,
    EffectReconciliation,
    EffectReconciliationAction,
    EffectRecord,
    EffectState,
    InjectedProcessCrash,
)
from mechaharness.graph import (
    ExecutionGraph,
    GraphNode,
    NodeStatus,
    RecoveryBoundary,
)
from mechaharness.lifecycle_extension import (
    AfterGraphNode,
    BeforeGraphNode,
    LifecycleExtensionContext,
    LifecycleExtensionRegistry,
    ObserveAfter,
    ObserveBefore,
    empty_lifecycle_extension_registry,
)
from mechaharness.linkage_resolver import (
    LinkageError,
    LinkageResolver,
)
from mechaharness.walk_bag import WalkBag


class GraphFailureAction(str, Enum):
    """What to do after a node attempt fails verification or raises."""

    RETRY = "retry"
    ESCALATE = "escalate"
    FAIL = "fail"


class NodeOutcome(BaseModel):
    """Result of one runner attempt against a node."""

    model_config = ConfigDict(extra="allow")

    status: NodeStatus = NodeStatus.SUCCEEDED
    payload: dict[str, Any] = Field(default_factory=dict)
    evidence: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    cost_units: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    # Amount already debited to this attempt's shared graph budget. None keeps
    # legacy executor charging; numeric zero selects explicit component metering.
    precharged_cost_units: float | None = Field(default=None, ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def _valid_precharged_cost(self) -> NodeOutcome:
        if self.precharged_cost_units is not None:
            if self.cost_units is None or self.precharged_cost_units > self.cost_units:
                raise ValueError("precharged cost requires total cost >= the applied debit")
        return self


@dataclass
class _PauseMarkers:
    """Mutable pause bookkeeping nested under frozen :class:`GraphRunContext`."""

    stopped_before: str | None = None
    entered_node_id: str | None = None
    active_run_id: str | None = None


@dataclass(frozen=True)
class GraphRunContext:
    """Per-run identity passed to node runners and escalation.

    ``bag`` is a mutable :class:`~mechaharness.walk_bag.WalkBag` held by the
    frozen context (register ABI for node→node data; see ``walk_bag``).
    ``resource_ledger`` is the host-supplied ``{resource_id, operation}`` set
    checked at effect time when a node payload declares a resource (MH-REALM-01).
    """

    graph: ExecutionGraph
    run_id: str
    agent_id: str
    budget: Budget
    parent_agent_id: str | None = None
    envelope: CapabilityEnvelope | None = None
    config_fingerprint: str | None = None
    bag: WalkBag = field(default_factory=WalkBag)
    pause: _PauseMarkers = field(default_factory=_PauseMarkers)
    resource_ledger: tuple[dict[str, str], ...] = ()
    resource_authorization_epoch: str | None = None


class RunControl(BaseModel):
    """Stepped / until control for :meth:`GraphExecutor.run` (SG-01..07).

    Default ``to_completion`` preserves historical behavior. ``one_step`` and
    ``until`` return ``GraphResult.status=paused`` with a checkpoint so the
    host can mutate live authority (or answer soft points) before continuing.
    """

    model_config = ConfigDict(extra="forbid")

    mode: Literal["to_completion", "one_step", "until"] = "to_completion"
    until: str | None = None
    stop: Literal["before", "after"] = "before"

    @model_validator(mode="after")
    def _until_needs_id(self) -> RunControl:
        if self.mode == "until" and not self.until:
            raise ValueError("RunControl.mode=until requires until=node_id")
        return self


class GraphResult(BaseModel):
    """Outcome of :meth:`GraphExecutor.run`."""

    model_config = ConfigDict(extra="allow")

    status: Literal[
        "ok", "failed", "denied", "stalled", "soft_exhausted", "paused"
    ]
    graph: ExecutionGraph
    run_id: str
    events: list[Event] = Field(default_factory=list)
    error: str | None = None
    budget_spent: float = 0.0
    budget_level: str = BudgetLevel.OK.value
    diagnostics: dict[str, Any] = Field(default_factory=dict)
    # Stepped control (SG-07): set when status is paused.
    stopped_before: str | None = None
    entered_node_id: str | None = None
    active_run_id: str | None = None
    frame_path: list[str] = Field(default_factory=list)


@dataclass
class _FrameCall:
    graph: ExecutionGraph
    run_id: str
    resume: bool
    control: RunControl
    skip_linkage: bool


NodeHandler = Callable[
    [GraphNode, GraphRunContext],
    Union[Awaitable[NodeOutcome], NodeOutcome],
]


class GraphNodeRunner(ABC):
    """Host-supplied handler for one or more ``GraphNode.kind`` values."""

    @abstractmethod
    def kinds(self) -> Sequence[str]:
        """Node kinds this runner accepts (open string identity)."""

    def required_grants(self) -> Sequence[object]:
        """Extra grants checked before each node this runner handles."""
        return ()

    @abstractmethod
    async def run(self, node: GraphNode, *, context: GraphRunContext) -> NodeOutcome:
        """Execute ``node`` once; return success or failure outcome."""


class EffectfulGraphNodeRunner(GraphNodeRunner):
    """Opt-in runner for non-idempotent external side effects (DR-11).

    :meth:`GraphExecutor` orchestrates durable intent → uncertain → dispatch →
    accept → reduce. Hosts implement reconcile/dispatch/observe; pure
    :meth:`run` is unused for this path.
    """

    @abstractmethod
    def backend_id(self) -> str:
        """Stable provider identity (generic; not a Cursor type)."""

    def effect_id_for(self, node: GraphNode, *, run_id: str) -> str:
        """Stable effect identity for this node attempt context."""
        return f"{run_id}:{node.id}:{node.attempt}"

    @abstractmethod
    async def reconcile(
        self,
        node: GraphNode,
        *,
        effect: EffectRecord,
        context: GraphRunContext,
    ) -> EffectReconciliation:
        """Decide what to do with an intended/uncertain/accepted effect on resume."""

    @abstractmethod
    async def dispatch(
        self,
        node: GraphNode,
        *,
        effect: EffectRecord,
        context: GraphRunContext,
    ) -> EffectDispatchResult:
        """Perform the non-idempotent external call (only when allowed)."""

    @abstractmethod
    async def observe(
        self,
        node: GraphNode,
        *,
        effect: EffectRecord,
        context: GraphRunContext,
    ) -> EffectReconciliation:
        """Poll/complete an accepted effect into a terminal reconciliation."""

    async def run(self, node: GraphNode, *, context: GraphRunContext) -> NodeOutcome:
        del node, context
        raise TypeError(
            "EffectfulGraphNodeRunner is orchestrated by GraphExecutor; do not call run()"
        )


class CallableGraphNodeRunner(GraphNodeRunner):
    """Adapter: bind a callable (sync or async) to one or more kinds."""

    def __init__(
        self,
        kinds: Sequence[str],
        handler: NodeHandler,
        *,
        grants: Sequence[object] | None = None,
    ) -> None:
        if not kinds:
            raise ValueError("CallableGraphNodeRunner requires at least one kind")
        self._kinds = list(kinds)
        self._handler = handler
        self._grants = [grant_key(item) for item in (grants or [])]

    def kinds(self) -> Sequence[str]:
        return list(self._kinds)

    def required_grants(self) -> Sequence[object]:
        return list(self._grants)

    async def run(self, node: GraphNode, *, context: GraphRunContext) -> NodeOutcome:
        result = self._handler(node, context)
        if inspect.isawaitable(result):
            result = await result
        if not isinstance(result, NodeOutcome):
            raise TypeError(f"node handler must return NodeOutcome, got {type(result)!r}")
        return result


class GraphNodeRunnerRegistry:
    """Map of node kind → runner. Hosts populate via Config hooks."""

    def __init__(self, runners: Sequence[GraphNodeRunner] | None = None) -> None:
        self._by_kind: dict[str, GraphNodeRunner] = {}
        for runner in runners or []:
            self.register(runner)

    def register(self, runner: GraphNodeRunner) -> None:
        for kind in runner.kinds():
            if not kind:
                raise ValueError("node kind must be non-empty")
            existing = self._by_kind.get(kind)
            if existing is not None and existing is not runner:
                raise ValueError(f"duplicate graph node runner for kind {kind!r}")
            self._by_kind[kind] = runner

    def get(self, kind: str) -> GraphNodeRunner | None:
        return self._by_kind.get(kind)

    def kinds(self) -> list[str]:
        return sorted(self._by_kind)


class GraphFailurePolicy(ABC):
    """Decide retry / escalate / fail after a failed node attempt."""

    @abstractmethod
    def decide(self, node: GraphNode, *, error: str | None) -> GraphFailureAction:
        """Return the next action for ``node`` after a failed attempt."""


class DefaultGraphFailurePolicy(GraphFailurePolicy):
    """Retry while attempts remain; then escalate; callers may still FAIL."""

    def decide(self, node: GraphNode, *, error: str | None) -> GraphFailureAction:
        del error
        if node.attempt < node.max_attempts:
            return GraphFailureAction.RETRY
        return GraphFailureAction.ESCALATE


class GraphEscalation(ABC):
    """Host hook when failure policy chooses escalate."""

    @abstractmethod
    async def handle(self, node: GraphNode, *, context: GraphRunContext) -> NodeOutcome:
        """Attempt recovery or mark the node terminal."""


class RejectGraphEscalation(GraphEscalation):
    """Default: escalation is unavailable; leave the node failed."""

    async def handle(self, node: GraphNode, *, context: GraphRunContext) -> NodeOutcome:
        del context
        return NodeOutcome(
            status=NodeStatus.FAILED,
            cost_units=0, precharged_cost_units=0,
            payload=dict(node.payload),
            evidence=dict(node.evidence),
            error=node.error or "escalation_rejected",
        )


class GraphExecutor:
    """Authorize and walk an :class:`~mechaharness.graph.ExecutionGraph`.

    Constructor dependencies are pyiv-injectable. Hosts subclass Config and
    override ``get_node_runner_registry`` / ``get_graph_failure_policy`` /
    ``get_graph_escalation`` / ``get_linkage_resolver`` /
    ``get_checkpoint_store`` rather than hand-building the executor.
    """

    def __init__(
        self,
        event_log: EventLog,
        access: AccessControl,
        runners: GraphNodeRunnerRegistry,
        failure_policy: GraphFailurePolicy,
        escalation: GraphEscalation,
        linkage_resolver: LinkageResolver,
        checkpoint_store: CheckpointStore,
        crash_probe: CrashProbe,
        datetime_service: DateTimeService,
        lifecycle_extensions: LifecycleExtensionRegistry | None = None,
        *,
        agent_id: str | None = None,
        parent_agent_id: str | None = None,
    ) -> None:
        self.event_log = event_log
        self.access = access
        self.runners = runners
        self.failure_policy = failure_policy
        self.escalation = escalation
        self.linkage_resolver = linkage_resolver
        self.store = checkpoint_store
        self.crash_probe = crash_probe
        self._datetime = datetime_service
        self.lifecycle_extensions = (
            lifecycle_extensions
            if lifecycle_extensions is not None
            else empty_lifecycle_extension_registry()
        )
        self.agent_id = agent_id or str(uuid4())
        self.parent_agent_id = parent_agent_id
        # Not a constructor DI param: Mapping[...] | None is not pyiv-injectable
        # on Python 3.10+ (GenericAlias). Hosts assign after inject when needed.
        self.fingerprint_parts: dict[str, Any] = {}
        # Optional live authorization epoch source (e.g. grant-revocation counter);
        # assigned post-inject like ``fingerprint_parts`` (Callable is not injectable).
        self.live_authorization_epoch: Callable[[], int] | None = None
        # Optional host resource ledger for MH-REALM-01 effect-time binding
        # (list of ``{resource_id, operation}``); assigned post-inject.
        self.resource_ledger: list[dict[str, str]] = []
        self.resource_authorization_epoch: str | None = None
        self._diagnostics: dict[str, Any] = {
            "reconciliation_invoked": False,
            "runner_reentered": False,
            "effect_dispatches": 0,
        }
        # run_id -> correlator fields merged into every emit for that run.
        self._trace_contexts: dict[str, dict[str, Any]] = {}

    def _emit(self, event_type: type[EventType], payload: dict[str, Any], run_id: str) -> None:
        """Emit with the run's warehouse correlators merged under ``payload``.

        Explicit payload keys win over correlators (OBS-A01..A06).
        """
        context = self._trace_contexts.get(run_id)
        self.event_log.emit(
            Event(
                type=event_type_key(event_type),
                agent_id=self.agent_id,
                parent_agent_id=self.parent_agent_id,
                run_id=run_id,
                payload={**context, **payload} if context else payload,
            )
        )

    def _allows(
        self,
        required: Sequence[object],
        *,
        tool_name: str,
        run_id: str,
    ) -> bool:
        return self.access.allows(
            required,
            tool_name=tool_name,
            agent_id=self.agent_id,
            run_id=run_id,
            parent_agent_id=self.parent_agent_id,
        )

    def _apply_outcome(self, node: GraphNode, outcome: NodeOutcome) -> None:
        if outcome.payload:
            node.payload = {**node.payload, **outcome.payload}
        if outcome.evidence:
            node.evidence = {**node.evidence, **outcome.evidence}
        node.error = outcome.error
        node.status = outcome.status

    _terminal_status = staticmethod(terminal_status)

    _cancel_open_nodes = staticmethod(cancel_open_nodes)

    _fail_open_nodes = staticmethod(fail_open_nodes)

    def _charge_node(
        self,
        node: GraphNode,
        outcome: NodeOutcome | None,
        budget: Budget,
        *,
        subgraph: bool = False,
    ) -> BudgetLevel:
        """Charge cost for a finished node attempt into ``budget``."""
        if subgraph:
            # Nested run already charged the shared ledger.
            return budget.status()
        if outcome is not None and outcome.precharged_cost_units is not None:
            assert outcome.cost_units is not None
            amount = outcome.cost_units - outcome.precharged_cost_units
        elif outcome is not None and outcome.cost_units is not None:
            amount = float(outcome.cost_units)
        else:
            raw = node.payload.get("cost_units", 1.0)
            try:
                amount = float(raw)
            except (TypeError, ValueError):
                amount = 1.0
        return budget.charge(amount, node_id=node.id, kind=node.kind)

    def _result(
        self,
        *,
        status: Literal[
            "ok", "failed", "denied", "stalled", "soft_exhausted", "paused"
        ],
        graph: ExecutionGraph,
        run_id: str,
        budget: Budget,
        error: str | None = None,
        stopped_before: str | None = None,
        entered_node_id: str | None = None,
        active_run_id: str | None = None,
    ) -> GraphResult:
        active = graph
        if status == "paused" and active_run_id and active_run_id != run_id:
            active = self.store.latest(run_id=active_run_id) or graph
        if status != "paused":
            graph.frame_path = []
        return GraphResult(
            frame_path=list(active.frame_path) if status == "paused" else [],
            status=status,
            graph=graph,
            run_id=run_id,
            events=self.event_log.query(run_id=run_id),
            error=error,
            budget_spent=budget.spent,
            budget_level=budget.status().value,
            diagnostics=dict(self._diagnostics),
            stopped_before=stopped_before,
            entered_node_id=entered_node_id,
            active_run_id=active_run_id or run_id,
        )

    async def run(
        self,
        graph: ExecutionGraph,
        *,
        budget_policy: BudgetPolicy,
        budget: Budget | None = None,
        run_id: str | None = None,
        resume: bool = False,
        envelope: CapabilityEnvelope | None = None,
        skip_linkage: bool = False,
        parent_run_id: str | None = None,
        control: RunControl | None = None,
        resource_ledger: Sequence[Mapping[str, str]] | None = None,
        resource_authorization_epoch: str | None = None,
    ) -> GraphResult:
        """Execute ``graph`` until completion, denial, stall, budget failure, or pause.

        Every event emitted for the run carries ``graph_id``, ``graph_goal``,
        recipe stamp, ``authorization_epoch``, and (for nested runs)
        ``parent_run_id`` / ``nest_depth`` — see
        :func:`mechaharness.event_correlators.graph_trace_context`.

        ``budget_policy`` is required. Pass a shared ``budget`` for nested
        subgraphs so spend aggregates; otherwise a fresh :class:`Budget` is
        created from the policy.

        Soft limit: cancel remaining open work and return ``soft_exhausted``.
        Hard limit: fail open nodes and return ``failed`` with prejudice.
        ``BudgetPolicy.hard_limit=None`` means unlimited hard ceiling.

        ``control`` (SG-01): default ``to_completion``. ``one_step`` / ``until``
        return ``status=paused`` without a terminal ``GraphEnd``.
        """
        rid = run_id or graph.id
        ledger = budget if budget is not None else Budget(budget_policy)
        frames: list[tuple[str, AsyncGenerator[_FrameCall | GraphResult, GraphResult]]] = []
        run_resource_ledger = tuple(
            dict(row)
            for row in (
                resource_ledger
                if resource_ledger is not None
                else self.resource_ledger
            )
        )
        run_resource_epoch = (
            resource_authorization_epoch
            if resource_authorization_epoch is not None
            else self.resource_authorization_epoch
        )

        def push(call: _FrameCall, parent: str | None) -> None:
            parent_trace = self._trace_contexts.get(parent) if parent else None
            self._trace_contexts[call.run_id] = graph_trace_context(
                call.graph, envelope=envelope, parent_run_id=parent,
                live_authorization_epoch=(
                    self.live_authorization_epoch() if self.live_authorization_epoch else None
                ),
                nest_depth=int(parent_trace.get("nest_depth", 0)) + 1 if parent_trace else 1,
            )
            frame = self._run_graph(
                call.graph, rid=call.run_id, budget_policy=budget_policy, budget=ledger,
                resume=call.resume, envelope=envelope, skip_linkage=call.skip_linkage,
                control=call.control, frame_path=[key for key, _ in frames] + [call.run_id],
                resource_ledger=run_resource_ledger,
                resource_authorization_epoch=run_resource_epoch,
            )
            frames.append((call.run_id, frame))

        previous_spend = 0.0
        if resume and budget is None:
            checkpoint = self.store.latest(run_id=rid)
            previous_spend = checkpoint.frame_spent if checkpoint else 0.0
        push(_FrameCall(graph, rid, resume, control or RunControl(), skip_linkage), parent_run_id)
        returned: GraphResult | None = None
        try:
            while frames:
                current, frame = frames[-1]
                if returned is None:
                    outcome = await frame.__anext__()
                else:
                    outcome = await frame.asend(returned)
                if isinstance(outcome, _FrameCall):
                    push(outcome, current)
                    returned = None
                else:
                    returned = outcome
                    await frame.aclose()
                    frames.pop()
                    self._trace_contexts.pop(current, None)
            assert returned is not None
            # The durable ledger enforces lifetime limits. Existing callers that
            # resume with a fresh budget report only spend from this invocation.
            if previous_spend:
                returned.budget_spent = max(0.0, returned.budget_spent - previous_spend)
            return returned
        finally:
            while frames:
                current, frame = frames.pop()
                await frame.aclose()
                self._trace_contexts.pop(current, None)

    async def _run_graph(
        self,
        graph: ExecutionGraph,
        *,
        rid: str,
        budget_policy: BudgetPolicy,
        budget: Budget | None,
        resume: bool,
        envelope: CapabilityEnvelope | None,
        skip_linkage: bool,
        control: RunControl,
        frame_path: list[str],
        resource_ledger: tuple[dict[str, str], ...] = (),
        resource_authorization_epoch: str | None = None,
    ) -> AsyncGenerator[_FrameCall | GraphResult, GraphResult]:
        ledger = budget if budget is not None else Budget(budget_policy)
        self._diagnostics = {
            "reconciliation_invoked": False,
            "runner_reentered": False,
            "effect_dispatches": 0,
            "resumed": resume,
            "checkpoint_durability": self.store.durability,
        }
        restored: ExecutionGraph | None = None
        if resume:
            restored = self.store.latest(run_id=rid)
            if restored is not None:
                graph = restored
                ledger.spent = max(ledger.spent, graph.frame_spent)
            # Interrupted mid-node work is re-queued; effect reconciliation
            # prevents duplicate external dispatch (DR-06 / DR-07).
            # Soft/subgraph call frames that are entered-but-paused stay RUNNING
            # so stepped resume continues the child (SG-05/06).
            for node in graph.nodes.values():
                if node.status is NodeStatus.RUNNING:
                    if node.payload.get("entered"):
                        continue
                    node.status = NodeStatus.READY

        graph.frame_path = frame_path
        if not self._allows([GraphExecute], tool_name="graph_executor", run_id=rid):
            self._emit(
                GraphStart,
                {"goal": graph.goal, "node_count": len(graph.nodes), "status": "denied"},
                rid,
            )
            self._emit(
                GraphEnd,
                {"status": "denied", "error": "missing_grant:core:graph.execute"},
                rid,
            )
            yield self._result(
                status="denied",
                graph=graph,
                run_id=rid,
                budget=ledger,
                error="missing_grant:core:graph.execute",
            )
            return

        if restored is not None and envelope is not None:
            # Fail closed when authority was revoked/advanced since the checkpoint.
            checkpoint_epoch = graph.authorization_epoch
            if checkpoint_epoch != envelope.authorization_epoch:
                err = (
                    "authorization_epoch_mismatch:"
                    f"{checkpoint_epoch}!={envelope.authorization_epoch}"
                )
                self._emit(GraphStart, {"goal": graph.goal, "status": "failed"}, rid)
                self._emit(GraphEnd, {"status": "failed", "error": err}, rid)
                yield self._result(
                    status="failed", graph=graph, run_id=rid, budget=ledger, error=err
                )
                return

        if envelope is not None:
            graph.authorization_epoch = envelope.authorization_epoch

        report = None
        fingerprint = graph.config_fingerprint
        if not skip_linkage:
            report = self.linkage_resolver.resolve(
                graph,
                envelope=envelope,
                fingerprint_parts=self.fingerprint_parts,
            )
            fingerprint = report.fingerprint or fingerprint
            if resume:
                prior = self.store.latest_fingerprint(run_id=rid) or graph.config_fingerprint
                if prior and fingerprint and prior != fingerprint:
                    err = f"incompatible_checkpoint_fingerprint:{prior}!={fingerprint}"
                    self._emit(GraphStart, {"goal": graph.goal, "status": "failed"}, rid)
                    self._emit(GraphEnd, {"status": "failed", "error": err}, rid)
                    yield self._result(
                        status="failed", graph=graph, run_id=rid, budget=ledger, error=err
                    )
                    return
            if not report.ok:
                err = f"linkage_failed:{';'.join(e.code for e in report.edges)}"
                self._emit(
                    GraphStart,
                    {
                        "goal": graph.goal,
                        "node_count": len(graph.nodes),
                        "status": "failed",
                        "linkage_edges": [e.model_dump() for e in report.edges],
                    },
                    rid,
                )
                self._emit(GraphEnd, {"status": "failed", "error": err}, rid)
                yield self._result(
                    status="failed", graph=graph, run_id=rid, budget=ledger, error=err
                )
                return

        if fingerprint:
            graph.config_fingerprint = fingerprint

        if resume and graph.frame_return is not None and (
            len(frame_path) > 1 or not graph.ready_nodes()
        ):
            receipt = graph.frame_return
            graph.frame_path = []
            yield self._result(status=receipt["status"], graph=graph, run_id=rid,
                               budget=ledger, error=receipt.get("error"))
            return
        graph.frame_return = None
        context = GraphRunContext(
            graph=graph,
            run_id=rid,
            agent_id=self.agent_id,
            budget=ledger,
            parent_agent_id=self.parent_agent_id,
            envelope=envelope,
            config_fingerprint=fingerprint,
            bag=WalkBag.deserialize(graph.walk_bag),
            resource_ledger=resource_ledger,
            resource_authorization_epoch=resource_authorization_epoch,
        )
        self._emit(
            GraphStart,
            {
                "goal": graph.goal,
                "node_count": len(graph.nodes),
                "kinds": self.runners.kinds(),
                "config_fingerprint": fingerprint,
                "budget_soft": budget_policy.soft_limit,
                "budget_hard": budget_policy.hard_limit,
                "budget_spent": ledger.spent,
            },
            rid,
        )
        self._save_checkpoint(
            graph,
            context.bag, budget=ledger,
            run_id=rid,
            boundary="dispatch",
            fingerprint=fingerprint,
        )

        # Soft-enter resume: parent already RUNNING with an entered child frame —
        # step/continue the child run_id instead of re-entering the call site.
        if resume and control.mode in {"one_step", "until", "to_completion"}:
            child = self._entered_child_target(graph)
            if child is not None:
                child_graph, child_run_id = child
                child_control = (
                    RunControl(mode="one_step")
                    if control.mode == "one_step"
                    else control
                    if control.mode == "until"
                    else RunControl()
                )
                parent_diagnostics = self._diagnostics
                child_result = yield _FrameCall(
                    child_graph, child_run_id, True, child_control, True
                )
                self._diagnostics = parent_diagnostics
                if child_result.status == "paused":
                    self._save_checkpoint(
                        graph,
                        context.bag, budget=ledger,
                        run_id=rid,
                        boundary="reduce",
                        fingerprint=fingerprint,
                    )
                    yield self._result(
                        status="paused",
                        graph=graph,
                        run_id=rid,
                        budget=ledger,
                        stopped_before=child_result.stopped_before,
                        entered_node_id=child_result.entered_node_id
                        or self._entered_parent_id(graph),
                        active_run_id=child_result.active_run_id or child_run_id,
                    )
                    return
                # Child terminal: close the soft call site on the parent.
                parent_id = self._entered_parent_id(graph)
                if parent_id is not None:
                    parent = graph.nodes[parent_id]
                    self._return_child(parent, context, child_result)
                if control.mode == "one_step":
                    self._save_checkpoint(
                        graph,
                        context.bag, budget=ledger,
                        run_id=rid,
                        boundary="reduce",
                        fingerprint=fingerprint,
                    )
                    yield self._result(
                        status="paused",
                        graph=graph,
                        run_id=rid,
                        budget=ledger,
                        stopped_before=None,
                        entered_node_id=None,
                        active_run_id=rid,
                    )
                    return
                # Fall through: continue parent after soft child completed.
                control = RunControl() if control.mode == "to_completion" else control

        try:
            loop = self._run_loop(graph, context, control=control)
            try:
                transition = await loop.__anext__()
                while isinstance(transition, _FrameCall):
                    parent_diagnostics = self._diagnostics
                    child_result = yield transition
                    self._diagnostics = parent_diagnostics
                    transition = await loop.asend(child_result)
                paused = transition
            finally:
                await loop.aclose()
        except InjectedProcessCrash:
            raise
        except (GraphExecutorError, LinkageError) as exc:
            if str(exc) == "hard_budget_exceeded":
                self._fail_open_nodes(graph, reason=str(exc))
                yield self._finish_graph(context, "failed", str(exc))
                return
            status = self._terminal_status(graph)
            yield self._finish_graph(context, status if status != "ok" else "failed", str(exc))
            return

        if paused:
            self._save_checkpoint(
                graph, context.bag, budget=ledger, run_id=rid,
                boundary="reduce", fingerprint=fingerprint,
            )
            yield self._result(
                status="paused", graph=graph, run_id=rid, budget=ledger,
                stopped_before=context.pause.stopped_before,
                entered_node_id=context.pause.entered_node_id,
                active_run_id=context.pause.active_run_id or rid,
            )
            return

        status = self._terminal_status(graph)
        error = None
        if status == "soft_exhausted":
            error = "soft_budget_exceeded"
        elif status != "ok":
            error = "graph_incomplete"
        yield self._finish_graph(context, status, error)

    def _finish_graph(
        self, context: GraphRunContext,
        status: Literal["ok", "failed", "stalled", "soft_exhausted"], error: str | None,
    ) -> GraphResult:
        graph = context.graph
        rid = context.run_id
        ledger = context.budget
        graph.frame_return = {"status": status, "error": error}
        graph.frame_path = []
        self._save_checkpoint(
            graph, context.bag, budget=ledger, run_id=rid,
            boundary="commit", fingerprint=context.config_fingerprint,
        )
        self.crash_probe.maybe_crash(
            "after_final_commit", run_id=rid, revision=self.store.latest_revision(run_id=rid),
        )
        end_payload: dict[str, Any] = {
            "status": status, "node_count": len(graph.nodes),
            "budget_spent": ledger.spent, "budget_level": ledger.status().value,
        }
        if error:
            end_payload["error"] = error
        self._emit(GraphEnd, end_payload, rid)
        return self._result(status=status, graph=graph, run_id=rid, budget=ledger, error=error)

    def _save_checkpoint(
        self,
        graph: ExecutionGraph,
        bag: WalkBag,
        *,
        run_id: str,
        budget: Budget,
        boundary: RecoveryBoundary | None = None,
        fingerprint: str | None = None,
    ) -> None:
        """Persist graph + serialized walk bag at a recovery boundary."""
        graph.frame_spent = budget.spent
        graph.walk_bag = bag.serialize()
        self.store.save(
            graph, run_id=run_id, boundary=boundary, fingerprint=fingerprint
        )

    _bag_path_bindings = staticmethod(bag_path_bindings)

    _project_child_bag = staticmethod(project_child_bag)

    _merge_child_bag_outputs = staticmethod(merge_child_bag_outputs)

    def _entered_parent_id(self, graph: ExecutionGraph) -> str | None:
        for node in graph.nodes.values():
            if (
                node.status is NodeStatus.RUNNING
                and node.executes_subgraph
                and node.payload.get("entered")
            ):
                return node.id
        return None

    def _entered_child_target(
        self, graph: ExecutionGraph
    ) -> tuple[ExecutionGraph, str] | None:
        parent_id = self._entered_parent_id(graph)
        if parent_id is None:
            return None
        parent = graph.nodes[parent_id]
        child_run_id = str(parent.payload.get("child_run_id") or "")
        if not child_run_id:
            return None
        child = self.store.latest(run_id=child_run_id)
        if child is None:
            raise GraphExecutorError(f"missing_child_checkpoint:{child_run_id}")
        return child, child_run_id

    async def _run_loop(
        self,
        graph: ExecutionGraph,
        context: GraphRunContext,
        *,
        control: RunControl,
    ) -> AsyncGenerator[_FrameCall | bool, GraphResult]:
        """Walk ready nodes. Returns True when paused under stepped control."""
        # Bound iterations: each node may attempt up to max_attempts (+ escalation).
        loop_budget = (
            sum(max(1, n.max_attempts) for n in graph.nodes.values()) + len(graph.nodes) + 1
        )
        for _ in range(loop_budget):
            level = context.budget.status()
            if level is BudgetLevel.HARD:
                raise GraphExecutorError("hard_budget_exceeded")
            if level is BudgetLevel.SOFT:
                self._cancel_open_nodes(graph, reason="soft_budget_exceeded")
                yield False
                return
            ready = graph.ready_nodes()
            if not ready:
                yield False
                return
            conflicts = graph.concurrent_write_conflicts([n.id for n in ready])
            if conflicts and len(ready) > 1:
                # Sequential safety: pick one non-conflicting node; if all conflict, run first.
                ready = [ready[0]]
            node = ready[0]

            is_soft = node.executes_subgraph

            if (
                control.mode == "until"
                and control.until == node.id
                and control.stop == "before"
            ):
                context.pause.stopped_before = node.id
                context.pause.active_run_id = context.run_id
                yield True
                return

            if control.mode == "one_step" and is_soft:
                await self._enter_subgraph_node(graph, node, context)
                context.pause.entered_node_id = node.id
                child_run_id = str(node.payload.get("child_run_id") or "")
                context.pause.active_run_id = child_run_id or context.run_id
                child = self.store.latest(run_id=child_run_id) if child_run_id else None
                if child is not None:
                    child_ready = child.ready_nodes()
                    context.pause.stopped_before = (
                        child_ready[0].id if child_ready else None
                    )
                self._save_checkpoint(
                    graph, context.bag, budget=context.budget,
                    run_id=context.run_id, boundary="reduce"
                )
                yield True
                return

            if is_soft:
                await self._enter_subgraph_node(graph, node, context)
                if node.payload.get("entered"):
                    self._save_checkpoint(
                        graph, context.bag, budget=context.budget,
                        run_id=context.run_id, boundary="reduce"
                    )
                    target = self._entered_child_target(graph)
                    if target is None:
                        raise GraphExecutorError("missing_child_checkpoint")
                    child, child_id = target
                    child_result = yield _FrameCall(child, child_id, False, RunControl(), False)
                    self._return_child(node, context, child_result)
            else:
                await self._run_node(graph, node, context)
            if context.budget.status() is BudgetLevel.HARD:
                raise GraphExecutorError("hard_budget_exceeded")
            self._save_checkpoint(
                graph, context.bag, budget=context.budget, run_id=context.run_id,
                boundary="reduce"
            )

            if (
                control.mode == "until"
                and control.until == node.id
                and control.stop == "after"
            ):
                context.pause.stopped_before = None
                context.pause.active_run_id = context.run_id
                yield True
                return

            if control.mode == "one_step":
                # Last frontier node finished the graph — do not report paused.
                if not graph.ready_nodes() and self._terminal_status(graph) == "ok":
                    yield False
                    return
                context.pause.active_run_id = context.run_id
                yield True
                return
        raise GraphExecutorError("exceeded graph execution budget")

    async def _enter_subgraph_node(
        self,
        graph: ExecutionGraph,
        node: GraphNode,
        context: GraphRunContext,
    ) -> None:
        """Open a soft/subgraph call frame without running the first child (SG-05)."""
        node.attempt += 1
        node.status = NodeStatus.RUNNING
        self._emit(
            GraphNodeStart,
            {
                "node_id": node.id,
                "kind": node.kind,
                "attempt": node.attempt,
                "subgraph": True,
                "entered": True,
            },
            context.run_id,
        )
        raw = node.subgraph or node.payload.get("subgraph")
        if not isinstance(raw, dict):
            node.status = NodeStatus.FAILED
            node.error = "missing_subgraph"
            self._charge_node(node, None, context.budget, subgraph=True)
            self._emit(
                GraphNodeEnd,
                {
                    "node_id": node.id,
                    "kind": node.kind,
                    "status": node.status.value,
                    "error": node.error,
                },
                context.run_id,
            )
            return
        child = ExecutionGraph.resume(raw)
        child_run_id = f"{context.run_id}:{node.id}"
        if node.attempt > 1:
            child_run_id += f"@{node.attempt}"
        child.authorization_epoch = graph.authorization_epoch
        child.frame_path = [*graph.frame_path, child_run_id]
        try:
            child_bag = self._project_child_bag(node, context.bag)
        except (KeyError, ValueError, GraphExecutorError) as exc:
            node.status = NodeStatus.FAILED
            node.error = f"child_input_binding: {exc}"
            self._emit(GraphNodeEnd, {"node_id": node.id, "kind": node.kind,
                                     "status": node.status.value, "error": node.error},
                       context.run_id)
            return
        self._save_checkpoint(
            child,
            child_bag, budget=context.budget,
            run_id=child_run_id,
            boundary="dispatch",
            fingerprint=child.config_fingerprint,
        )
        node.payload = {
            **node.payload,
            "child_run_id": child_run_id,
            "child_graph_id": child.id,
            "entered": True,
        }

    def _return_child(
        self, node: GraphNode, context: GraphRunContext, child_result: GraphResult
    ) -> None:
        child_run_id = child_result.run_id
        node.payload.update(
            child_status=child_result.status,
            child_run_id=child_run_id,
            child_graph_id=child_result.graph.id,
            entered=False,
            budget_spent=context.budget.spent,
        )
        if child_result.status == "ok":
            node.status = NodeStatus.SUCCEEDED
            node.error = None
            try:
                self._merge_child_bag_outputs(node, context.bag, child_result.graph)
            except (KeyError, ValueError, GraphExecutorError) as exc:
                node.status = NodeStatus.FAILED
                node.error = f"child_output_binding: {exc}"
        elif child_result.status == "soft_exhausted":
            # Parent soft wind-down already reflected on shared budget.
            node.status = NodeStatus.SUCCEEDED
            node.error = None
        else:
            node.status = NodeStatus.FAILED
            node.error = child_result.error or f"subgraph_{child_result.status}"
        self._emit(
            GraphNodeEnd,
            {
                "node_id": node.id,
                "kind": node.kind,
                "status": node.status.value,
                "attempt": node.attempt,
                "error": node.error,
                "child_run_id": child_run_id,
                "budget_spent": context.budget.spent,
            },
            context.run_id,
        )

    async def _run_node(
        self,
        graph: ExecutionGraph,
        node: GraphNode,
        context: GraphRunContext,
    ) -> None:
        if node.executes_subgraph:
            raise GraphExecutorError("subgraph must execute through its call frame")
        runner = self.runners.get(node.kind)
        if runner is None:
            node.status = NodeStatus.FAILED
            node.error = f"no_runner:{node.kind}"
            node.attempt += 1
            self._charge_node(node, None, context.budget)
            self._emit(
                GraphNodeEnd,
                {
                    "node_id": node.id,
                    "kind": node.kind,
                    "status": node.status.value,
                    "error": node.error,
                },
                context.run_id,
            )
            return

        grants = list(runner.required_grants())
        if grants and not self._allows(
            grants,
            tool_name=f"graph_node:{node.kind}",
            run_id=context.run_id,
        ):
            node.status = NodeStatus.FAILED
            node.error = "permission_denied"
            node.attempt += 1
            self._charge_node(node, None, context.budget)
            self._emit(
                GraphNodeEnd,
                {
                    "node_id": node.id,
                    "kind": node.kind,
                    "status": node.status.value,
                    "error": node.error,
                },
                context.run_id,
            )
            return

        if node.payload.get("tool_phase", "execute") == "execute":
            # Authority may have lapsed since planning/approval/checkpoint (MH-DOTS-02).
            # When payload names a resource and the run carries a ledger, bind at
            # effect time (MH-REALM-01) before dispatch.
            # Prefer resource_operation — bare ``operation`` is reserved for linkage.
            resource_id = node.payload.get("resource_id")
            operation = node.payload.get("resource_operation") or node.payload.get("resource_op")
            resource_effect = None
            if resource_id and operation and context.resource_ledger:
                resource_effect = {
                    "resource_id": str(resource_id),
                    "operation": str(operation),
                }
            revalidation = revalidate_before_effect(
                envelope=context.envelope,
                now=self._datetime.now_utc(),
                required_grants=grants,
                live_authorization_epoch=(
                    self.live_authorization_epoch()
                    if self.live_authorization_epoch is not None
                    else None
                ),
                access_allows=lambda required: (
                    not required
                    or self._allows(
                        required,
                        tool_name=f"graph_node:{node.kind}",
                        run_id=context.run_id,
                    )
                ),
                resource_ledger=list(context.resource_ledger) or None,
                resource_effect=resource_effect,
                resource_authorization_epoch=context.resource_authorization_epoch,
                child_widens_resources=bool(node.payload.get("child_widens_resources", False)),
            )
            if not revalidation.ok:
                node.status = NodeStatus.FAILED
                node.error = f"revalidation_failed:{revalidation.reason}"
                node.attempt += 1
                node.max_attempts = node.attempt
                self._charge_node(node, None, context.budget)
                self._emit(
                    GraphNodeEnd,
                    {
                        "node_id": node.id,
                        "kind": node.kind,
                        "status": node.status.value,
                        "error": node.error,
                    },
                    context.run_id,
                )
                return

        if isinstance(runner, EffectfulGraphNodeRunner):
            await self._run_effectful_node(graph, node, context, runner)
            return

        node.attempt += 1
        node.status = NodeStatus.RUNNING
        self._emit(
            GraphNodeStart,
            {"node_id": node.id, "kind": node.kind, "attempt": node.attempt},
            context.run_id,
        )
        observe_only = frozenset({ObserveBefore, ObserveAfter})
        envelope = context.envelope
        before_ctx = LifecycleExtensionContext(
            boundary=BeforeGraphNode.key(),
            run_id=context.run_id,
            agent_id=self.agent_id,
            parent_agent_id=self.parent_agent_id,
            node_id=node.id,
            node_kind=node.kind,
            payload=dict(node.payload),
            envelope_grants=list(envelope.grants) if envelope is not None else [],
        )
        self.lifecycle_extensions.dispatch(
            BeforeGraphNode,
            before_ctx,
            event_log=self.event_log,
            envelope=envelope,
            allow_modes=observe_only,
        )
        try:
            outcome = await runner.run(node, context=context)
        except InjectedProcessCrash:
            raise
        except Exception as exc:  # noqa: BLE001 - surface runner failures into policy
            outcome = NodeOutcome(status=NodeStatus.FAILED, error=str(exc))

        after_ctx = LifecycleExtensionContext(
            boundary=AfterGraphNode.key(),
            run_id=context.run_id,
            agent_id=self.agent_id,
            parent_agent_id=self.parent_agent_id,
            node_id=node.id,
            node_kind=node.kind,
            payload={"status": outcome.status.value, "error": outcome.error},
            envelope_grants=list(envelope.grants) if envelope is not None else [],
        )
        self.lifecycle_extensions.dispatch(
            AfterGraphNode,
            after_ctx,
            event_log=self.event_log,
            envelope=envelope,
            allow_modes=observe_only,
        )

        self._apply_outcome(node, outcome)
        self._charge_node(node, outcome, context.budget)
        if node.status is NodeStatus.SUCCEEDED or (
            node.status is NodeStatus.CANCELLED and context.budget.status() is BudgetLevel.SOFT
        ):
            self._emit(
                GraphNodeEnd,
                {
                    "node_id": node.id,
                    "kind": node.kind,
                    "status": node.status.value,
                    "attempt": node.attempt,
                    "budget_spent": context.budget.spent,
                },
                context.run_id,
            )
            return

        if node.status != NodeStatus.FAILED:
            node.status = NodeStatus.FAILED
            node.error = node.error or "runner_non_success"

        action = self.failure_policy.decide(node, error=node.error)
        if action == GraphFailureAction.RETRY and node.attempt < node.max_attempts:
            node.status = NodeStatus.PENDING
            self._emit(
                GraphNodeEnd,
                {
                    "node_id": node.id,
                    "kind": node.kind,
                    "status": "retry",
                    "attempt": node.attempt,
                    "error": node.error,
                },
                context.run_id,
            )
            return

        if action == GraphFailureAction.FAIL:
            # Clamp attempt budget so ready_nodes will not re-queue this failure.
            node.max_attempts = node.attempt
            node.status = NodeStatus.FAILED
            self._emit(
                GraphNodeEnd,
                {
                    "node_id": node.id,
                    "kind": node.kind,
                    "status": node.status.value,
                    "attempt": node.attempt,
                    "error": node.error,
                },
                context.run_id,
            )
            return

        if action == GraphFailureAction.ESCALATE:
            if not self._allows(
                [GraphEscalate],
                tool_name="graph_escalate",
                run_id=context.run_id,
            ):
                node.status = NodeStatus.FAILED
                node.error = "escalation_denied"
            else:
                escalated = await self.escalation.handle(node, context=context)
                self._apply_outcome(node, escalated)
                if node.status == NodeStatus.SUCCEEDED:
                    self._emit(
                        GraphNodeEnd,
                        {
                            "node_id": node.id,
                            "kind": node.kind,
                            "status": "escalated_ok",
                            "attempt": node.attempt,
                        },
                        context.run_id,
                    )
                    return
                if node.status != NodeStatus.FAILED and node.attempt < node.max_attempts:
                    node.status = NodeStatus.PENDING
                    self._emit(
                        GraphNodeEnd,
                        {
                            "node_id": node.id,
                            "kind": node.kind,
                            "status": "escalated_retry",
                            "attempt": node.attempt,
                        },
                        context.run_id,
                    )
                    return
                node.status = NodeStatus.FAILED
                node.error = node.error or "escalation_failed"

        self._emit(
            GraphNodeEnd,
            {
                "node_id": node.id,
                "kind": node.kind,
                "status": node.status.value,
                "attempt": node.attempt,
                "error": node.error,
            },
            context.run_id,
        )

    async def _run_effectful_node(
        self,
        graph: ExecutionGraph,
        node: GraphNode,
        context: GraphRunContext,
        runner: EffectfulGraphNodeRunner,
    ) -> None:
        """Durable intent → uncertain → dispatch → accept → reduce (DR-03..07)."""
        del graph
        # Re-entry on resume: node may already be RUNNING from a prior crash.
        if node.attempt > 0 and node.status in {NodeStatus.RUNNING, NodeStatus.READY}:
            self._diagnostics["runner_reentered"] = True
        else:
            node.attempt += 1
        node.status = NodeStatus.RUNNING
        self._emit(
            GraphNodeStart,
            {
                "node_id": node.id,
                "kind": node.kind,
                "attempt": node.attempt,
                "effectful": True,
            },
            context.run_id,
        )

        effect = self.store.get_node_effect(
            run_id=context.run_id,
            node_id=node.id,
            node_attempt=node.attempt,
        )
        if effect is None and node.attempt > 1:
            # Fall back to any effect for this node (attempt bumped before crash).
            effect = self.store.get_node_effect(
                run_id=context.run_id,
                node_id=node.id,
            )

        # Terminal effects: reduce into the node without redispatch.
        if effect is not None and effect.state is EffectState.COMPLETED:
            outcome = NodeOutcome(
                status=NodeStatus.SUCCEEDED,
                payload=dict(effect.detail.get("outcome_payload") or {}),
                evidence=dict(effect.detail.get("outcome_evidence") or {}),
            )
            self._finish_effectful_node(node, outcome, context, effect)
            return
        if effect is not None and effect.state is EffectState.FAILED:
            outcome = NodeOutcome(
                status=NodeStatus.FAILED,
                error=str(effect.detail.get("error") or "effect_failed"),
                payload=dict(effect.detail.get("outcome_payload") or {}),
                evidence=dict(effect.detail.get("outcome_evidence") or {}),
            )
            self._finish_effectful_node(node, outcome, context, effect)
            return
        if effect is not None and effect.state is EffectState.NEEDS_ATTENTION:
            outcome = NodeOutcome(
                status=NodeStatus.FAILED,
                error=str(
                    effect.detail.get("error") or "effect_needs_attention"
                ),
                payload=dict(effect.detail.get("outcome_payload") or {}),
                evidence=dict(effect.detail.get("outcome_evidence") or {}),
            )
            self._finish_effectful_node(node, outcome, context, effect)
            return

        may_dispatch = effect is None or effect.state is EffectState.INTENDED
        if effect is not None and effect.state in {
            EffectState.UNCERTAIN,
            EffectState.ACCEPTED,
            EffectState.INTENDED,
        }:
            self._diagnostics["reconciliation_invoked"] = True
            reconciliation = await runner.reconcile(
                node, effect=effect, context=context
            )
            reconciled = await self._apply_reconciliation(
                node, context, runner, effect, reconciliation
            )
            if reconciled is not None:
                self._finish_effectful_node(node, reconciled, context, effect)
                return
            may_dispatch = reconciliation.action is EffectReconciliationAction.DISPATCH
            effect = self.store.get_effect(effect.effect_id) or effect

        if not may_dispatch:
            # Uncertain without a clear dispatch/observe path → escalate attention.
            if effect is not None:
                effect = self.store.save_effect(
                    effect.model_copy(
                        update={
                            "state": EffectState.NEEDS_ATTENTION,
                            "recovery_boundary": "post_effect_pre_record",
                        }
                    )
                )
            outcome = NodeOutcome(
                status=NodeStatus.FAILED,
                error="effect_needs_attention",
            )
            self._finish_effectful_node(node, outcome, context, effect)
            return

        self.crash_probe.maybe_crash(
            "before_intent",
            run_id=context.run_id,
            node_id=node.id,
        )
        if effect is None:
            effect = EffectRecord(
                effect_id=runner.effect_id_for(node, run_id=context.run_id),
                run_id=context.run_id,
                node_id=node.id,
                node_attempt=node.attempt,
                backend_id=runner.backend_id(),
                state=EffectState.INTENDED,
                recovery_boundary="planning",
            )
            effect = self.store.save_effect(effect)
            node.recovery_boundary = "planning"
            self.store.save(
                context.graph,
                run_id=context.run_id,
                boundary="planning",
                fingerprint=context.config_fingerprint,
            )

        self.crash_probe.maybe_crash(
            "after_intent_before_call",
            run_id=context.run_id,
            node_id=node.id,
            effect_id=effect.effect_id,
        )

        # Mark uncertain before the external call so a crash mid-call reconciles.
        effect = self.store.save_effect(
            effect.model_copy(
                update={
                    "state": EffectState.UNCERTAIN,
                    "recovery_boundary": "dispatch",
                }
            )
        )
        node.recovery_boundary = "dispatch"
        self.store.save(
            context.graph,
            run_id=context.run_id,
            boundary="dispatch",
            fingerprint=context.config_fingerprint,
        )

        self._diagnostics["effect_dispatches"] = (
            int(self._diagnostics.get("effect_dispatches") or 0) + 1
        )
        dispatched = await runner.dispatch(node, effect=effect, context=context)

        self.crash_probe.maybe_crash(
            "after_accept_before_record",
            run_id=context.run_id,
            node_id=node.id,
            effect_id=effect.effect_id,
            external_handle=dispatched.external_handle,
        )

        effect = self.store.save_effect(
            effect.model_copy(
                update={
                    "state": EffectState.ACCEPTED,
                    "external_handle": dispatched.external_handle,
                    "recovery_boundary": "post_effect_pre_record",
                    "detail": {**effect.detail, **dispatched.detail},
                }
            )
        )
        node.recovery_boundary = "post_effect_pre_record"
        self.store.save(
            context.graph,
            run_id=context.run_id,
            boundary="post_effect_pre_record",
            fingerprint=context.config_fingerprint,
        )
        self.crash_probe.maybe_crash(
            "after_accept_recorded",
            run_id=context.run_id,
            node_id=node.id,
            effect_id=effect.effect_id,
            external_handle=effect.external_handle,
        )

        observed = await runner.observe(node, effect=effect, context=context)
        reduced = await self._apply_reconciliation(
            node, context, runner, effect, observed
        )
        if reduced is None:
            reduced = NodeOutcome(
                status=NodeStatus.FAILED,
                error="effect_observe_incomplete",
            )
        self._finish_effectful_node(node, reduced, context, effect)
        # Crash after node reduce, before the loop's next graph checkpoint (DR-10).
        self.crash_probe.maybe_crash(
            "after_reduce_before_checkpoint",
            run_id=context.run_id,
            node_id=node.id,
            effect_id=effect.effect_id,
        )

    async def _apply_reconciliation(
        self,
        node: GraphNode,
        context: GraphRunContext,
        runner: EffectfulGraphNodeRunner,
        effect: EffectRecord,
        reconciliation: EffectReconciliation,
    ) -> NodeOutcome | None:
        """Apply a host reconciliation decision; return outcome if terminal."""
        if reconciliation.action is EffectReconciliationAction.DISPATCH:
            return None
        if reconciliation.action is EffectReconciliationAction.OBSERVE:
            if reconciliation.external_handle and not effect.external_handle:
                effect = self.store.save_effect(
                    effect.model_copy(
                        update={
                            "state": EffectState.ACCEPTED,
                            "external_handle": reconciliation.external_handle,
                            "recovery_boundary": "post_effect_pre_record",
                        }
                    )
                )
            observed = await runner.observe(node, effect=effect, context=context)
            return await self._apply_reconciliation(
                node, context, runner, effect, observed
            )
        if reconciliation.action is EffectReconciliationAction.COMPLETE:
            detail = {
                **effect.detail,
                "outcome_payload": reconciliation.outcome_payload,
                "outcome_evidence": reconciliation.outcome_evidence,
            }
            self.store.save_effect(
                effect.model_copy(
                    update={
                        "state": EffectState.COMPLETED,
                        "external_handle": reconciliation.external_handle
                        or effect.external_handle,
                        "recovery_boundary": "reduce",
                        "detail": detail,
                    }
                )
            )
            return NodeOutcome(
                status=NodeStatus.SUCCEEDED,
                payload=dict(reconciliation.outcome_payload),
                evidence=dict(reconciliation.outcome_evidence),
            )
        if reconciliation.action is EffectReconciliationAction.FAIL:
            self.store.save_effect(
                effect.model_copy(
                    update={
                        "state": EffectState.FAILED,
                        "recovery_boundary": "reduce",
                        "detail": {
                            **effect.detail,
                            "error": reconciliation.error or "effect_failed",
                            "outcome_payload": reconciliation.outcome_payload,
                            "outcome_evidence": reconciliation.outcome_evidence,
                        },
                    }
                )
            )
            return NodeOutcome(
                status=NodeStatus.FAILED,
                error=reconciliation.error or "effect_failed",
                payload=dict(reconciliation.outcome_payload),
                evidence=dict(reconciliation.outcome_evidence),
            )
        # needs_attention
        self.store.save_effect(
            effect.model_copy(
                update={
                    "state": EffectState.NEEDS_ATTENTION,
                    "recovery_boundary": "post_effect_pre_record",
                    "detail": {
                        **effect.detail,
                        **reconciliation.detail,
                        "error": reconciliation.error or "effect_needs_attention",
                    },
                }
            )
        )
        return NodeOutcome(
            status=NodeStatus.FAILED,
            error=reconciliation.error or "effect_needs_attention",
            payload=dict(reconciliation.outcome_payload),
            evidence=dict(reconciliation.outcome_evidence),
        )

    def _finish_effectful_node(
        self,
        node: GraphNode,
        outcome: NodeOutcome,
        context: GraphRunContext,
        effect: EffectRecord | None,
    ) -> None:
        self._apply_outcome(node, outcome)
        if effect is not None and outcome.status is NodeStatus.SUCCEEDED:
            node.recovery_boundary = "reduce"
        # Terminal effect outcomes must not be re-queued by ready_nodes.
        if outcome.status is NodeStatus.FAILED:
            node.max_attempts = node.attempt
        self._charge_node(node, outcome, context.budget)
        self._emit(
            GraphNodeEnd,
            {
                "node_id": node.id,
                "kind": node.kind,
                "status": node.status.value,
                "attempt": node.attempt,
                "error": node.error,
                "effect_id": effect.effect_id if effect else None,
                "effect_state": effect.state.value if effect else None,
                "budget_spent": context.budget.spent,
            },
            context.run_id,
        )


def registry_from_mapping(
    handlers: Mapping[str, NodeHandler],
    *,
    grants: Mapping[str, Sequence[object]] | None = None,
) -> GraphNodeRunnerRegistry:
    """Build a registry from kind → callable (convenience for hosts/tests)."""
    grant_map = grants or {}
    runners = [
        CallableGraphNodeRunner([kind], handler, grants=grant_map.get(kind))
        for kind, handler in handlers.items()
    ]
    return GraphNodeRunnerRegistry(runners)
