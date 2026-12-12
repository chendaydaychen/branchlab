# Semantic Transaction Conflict Handling for Agents

This PostgreSQL prototype traces Agent workflows through SQL reads, model
decisions and staged writes. It uses semantic dependencies to narrow conflicts,
validate earlier decisions and repair affected steps before an atomic commit.
The experimental framework compares these mechanisms with strict relation-level
2PL and full-read OCC. See the [Agent workload and ablation report](docs/Task_13B_Agent_Workloads_and_Ablation.md).

The native PostgreSQL 16 **G0 physical dependency graph** is the foundation
of the semantic conflict-handling research line (G0 → C1 → C2 → C3).
See [native setup and API](native/README.md),
[implementation and real integration results](docs/BranchLab_01_Implementation_Report.md),
and [the original task](docs/BranchLab_01_Physical_Dependency_Graph_v1.1.md).
Extension 1.1 also implements task 02's shared data sets, sparse row/column
indexes and independent edge bitmaps; see the
[task 02 implementation and measurements](docs/BranchLab_02_Implementation_Report.md).
Task 03 adds an injectable model-rule adapter and a native C compiler for
atomic, table-scoped pruning of independent edge bitmaps; see the
[task 03 report](docs/BranchLab_03_Implementation_Report.md).
Extension 1.2 adds task 04's frozen G1 projection, effective read set and
mask-aware historical-data first-hop routing; see the
[task 04 report](docs/BranchLab_04_Implementation_Report.md).
Extension 1.3 adds task 05's immutable semantic validation nodes, exact historical
bindings and native typed Numeric evaluation; see the
[task 05 report](docs/BranchLab_05_Implementation_Report.md).
These evaluations do not rewrite paths or authorize transaction publication.
Extension 1.4 adds task 06's immutable sparse G2 overlay, reverse SVN lookup
and conjunctive path gates; see the
[task 06 report](docs/BranchLab_06_Implementation_Report.md).
G2 keeps residual and nonphysical dependencies and does not authorize commits.
Extension 1.5 adds task 07's real physical/logical conflict detection and
incremental native validation in one repeatable-read observation transaction;
see the [task 07 report](docs/BranchLab_07_Implementation_Report.md).
The read-only report preserves unresolved obligations and has no commit authority.
Extension 1.6 adds task 08's conditional execution-state propagation and
dependency repair frontier; see the
[task 08 report](docs/BranchLab_08_Implementation_Report.md).
Downstream uncertainty remains Pending; no business replay or commit is authorized.
Extension 1.7 adds task 09A's explicit staged graphs, protected private INSERT
intents and reads of their historical private view. Validation keeps private
provenance and independent key-collision obligations; see the
[task 09A report](docs/BranchLab_09A_Implementation_Report.md).
Legacy graphs still execute real INSERTs. Staged metadata COMMIT publishes no business rows.
Extension 1.8 adds task 09B's local model reexecution and parameterized reuse.
Repair refreshes controlled SQL in a separate staged graph within one RR
transaction and records the origin of each candidate output. See the
[task 09B report](docs/BranchLab_09B_Implementation_Report.md).
Extension 1.9 adds task 09C's managed transactions, candidate graph rebuilding
and atomic generation activation. See the [task 09C report](docs/BranchLab_09C_Implementation_Report.md).
Extension 1.10 certifies every raw read of the active staged generation and
atomically publishes its private INSERT intents with a commit receipt.
See the [task 10 report](docs/BranchLab_10_Implementation_Report.md).
Extension 1.11 adds opt-in semantic commit under a joint sufficiency contract
and exact observation comparison across repair and final certification.
See the [task 11 report](docs/BranchLab_11_Implementation_Report.md).
Extension 1.12 validates frozen history before requesting business relation
locks. See the [task 12A report](docs/BranchLab_12A_Implementation_Report.md).
Extension 1.13 uses a call-local native graph for raw read certification.
See the [task 12B report](docs/BranchLab_12B_Implementation_Report.md).
Extension 1.18 adds opt-in batched candidate graph materialization and validated
parent content migration, independently of SQL replay. The original row strategy
remains the default. See the [task 12C3B report](docs/BranchLab_12C3B_Implementation_Report.md).
The C/PGXS extension adds a controlled execution path; the Python prototype
below and its publication behavior are preserved.

BranchLab is a PostgreSQL research prototype for evaluating and publishing multiple speculative candidates for one data task. Candidates share a base snapshot and use private changes during evaluation. The runtime keeps evaluation evidence and checks the confirmed task contract before publishing a winner.

| Area | Implementation |
| --- | --- |
| Branch state and joint evaluation | `branch_workspace.py`, `branch_queries.py`, `relational_batch.py`, `evaluation_batches.py` |
| Shared execution and plan selection | `shared_computations.py`, `registered_evaluation.py`, `execution_planner.py`, `repair_query.py` |
| Contracts, revalidation, and publication | `workflow_contracts.py`, `workflow_dependencies.py`, `repair_runtime.py`, `grouped_cleaning_runtime.py` |

The PostgreSQL runtime supports registered operations for grouped NULL imputation and customer repair. Publication checks rely on the scope locks and change tracking installed on the source relations. The grouped cleaning example supplies a confirmed structured contract directly. It requires no model service or external benchmark data.

## Run locally

Run from the repository root with Python 3.12 in WSL or Linux.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

For the example and the database test, set `BRANCHLAB_TASK_DSN` to a disposable PostgreSQL database that allows the current role to create schemas and triggers. The example creates its own tables and leaves its publication receipt in that database.

```bash
export BRANCHLAB_TASK_DSN='host=127.0.0.1 dbname=branchlab_demo user=branchlab'
python -m examples.grouped_cleaning
python -m pytest -q
```

The example compares two fills, updates an order note in a separate transaction, and publishes the winning fill while preserving the note. Its JSON output includes candidate metrics and the publication receipt.

Extension 1.14 adds optional ERS-directed conflict observation. In an explicit read-write repeatable-read transaction, call `PhysicalGraph.validate_conflicts_incremental()` or `PhysicalGraph.propagate_invalidations_incremental()` on a frozen staged graph. For managed repair, pass `observation_mode="incremental"` to `repair_until_observed_valid`. The default remains full observation. Refresh and final submission use full certification. See the [12C1 implementation report](docs/BranchLab_12C1_Implementation_Report.md) for reproduction commands and measurements.

Extension 1.15 adds backend-local reuse for managed frozen graphs. A committed incremental round can warm the static checks and semantic rules for another round and for final semantic certification. PostgreSQL transactions still read current business values and evaluate the guards. The [12C2 implementation report](docs/BranchLab_12C2_Implementation_Report.md) describes the upgrade, revision protection, and WSL measurements.

Extension 1.16 bounds the SQL joins for semantic context, sparse observations, and propagation. It also batches READ edges and synchronizes first revision publication with concurrent metadata updates. [12C2F implementation report](docs/BranchLab_12C2F_Implementation_Report.md)

Extension 1.17 supports `sql_replay="frame"` on managed repair rounds. It reuses a complete observation within the repair transaction and verifies eligibility for exact result reuse against the historical READ set. [12C3A implementation report](docs/BranchLab_12C3A_Implementation_Report.md)

### Validated semantic plans (1.19)

The default `plan_update="full"` and omitted `plan_protocol` preserve the legacy callback interface. For the versioned interface, start with a **sealed staged graph before initializing effective sets**. The following uses the order provider for the example order graph with execution IDs in `events`.

```python
from branchlab.semantic_plans import capture_initial_plans, protocol
from branchlab.graph_generations import LogicalTransaction
from branchlab.final_commit import repair_to_commit
from examples.pruning_rules import TASK
from examples.semantic_plans import order
from examples.local_reexecution import order_model

config = {k: protocol("order-stub/v1") for k in ("pruning", "svn", "reuse")}
options = dict(plan_protocol=config, pruning=order, svn=order, reuse=order, plan_origin="stub")
initial = capture_initial_plans(graph, task=TASK, internal_sql_ids=[events["Q1"], events["Q2"]], **options)
tx = LogicalTransaction.adopt(graph, task=TASK)
result = repair_to_commit(tx, order_model, plan_update="validated", observation_mode="incremental",
                          graph_materialization="batch", **options)
```

Each provider depends only on the server's semantic view, task and fixed configuration. Change the configuration ID for every provider, prompt or policy change. Execution and edge handles only identify current compiler inputs. The protocol excludes physical versions and run-specific identities. Return `{"scope": view["protocol"]["scope"], "groups": view["needed"], "plan": plan}`, including every requested target even for empty groups. Use `protocol(config_id, independent=True)` only when the provider guarantees semantic independence of disjoint branches and joint sufficiency. A global budget or shared choice requires the default whole-transaction scope. See [the implementation report](docs/BranchLab_12C3C_Implementation_Report.md).
