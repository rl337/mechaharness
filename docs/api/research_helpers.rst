Experimental research reports
=============================

Use these pure helpers to report caller-supplied observations in offline
experiments. They do not enforce permissions, validate source provenance,
evaluate task artifacts, inspect causal traces, or measure provider cache hits.
The host owns those checks. See :doc:`../reference/inspiration-primitives` for
stable integration surfaces and :doc:`../inspiration/trouble`
for the remaining Trouble acceptance gaps.

Claim and ledger review
-----------------------

.. automodule:: mechaharness.authority_admission
   :members:

Paired verdict reporting
------------------------

.. automodule:: mechaharness.layered_verdict
   :members:

Selected request-field comparison
----------------------------------

.. automodule:: mechaharness.request_prefix
   :members:

Paired memory replay
--------------------

``context_decision_memory`` executes isolated counterfactual histories through
compaction and JSON transfer/reload before scoring source-bound recall (L1)
and independent action choice (L2). Its default deterministic reader/policy
measure fixture behavior; custom callbacks can inspect the same label-free
``MemoryView``. Callbacks must be side-effect-free and keep no cross-member
state. The evaluator cannot sandbox arbitrary Python callbacks.

Both individual and paired rates include abstentions and execution errors in
their denominators. The full-history baseline bypasses compaction. An L2 pass
with failed L1 is reported separately and is not proof of memory use. Reports
test serialized replay, not durable graph recovery or permission to act.

.. automodule:: mechaharness.decision_memory
   :members:
