"""Controlled structured booking contract with frozen candidate templates.

Independent experiment entry: not the tau Airline production publisher.
All current-state validation and patch application run under one row lock.
"""
from copy import deepcopy
from dataclasses import dataclass
import json
from branchlab.branch_queries import Branch, Delta, Query, canonical
from branchlab.evaluation_batches import EvaluationBatch
from branchlab.shared_computations import digest

SCHEMA = "branchlab_candidate_commit_v1"


@dataclass(frozen=True)
class BookingContract:
    templates: tuple[tuple[str, str], ...]
    budget: int
    departure_before: int
    min_baggage: int
    user: str
    confirmed_winner: str
    confirmed_price: int
    confirmation_version: int
    original_world_json: str
    original_comparison_json: str
    selection_scope: str = 'enumerated_candidates'
    authorization_mode: str = 'quote'


def compare(world, templates, budget=800, departure_before=12, min_baggage=20):
    """Keep infeasible templates in membership; only their scalar is null."""
    branches = []
    for bid, flight in templates:
        row = deepcopy(world[flight])
        row["eligible"] = (row["seats"] > 0 and row["price"] <= budget
                           and row["departure"] < departure_before and row["baggage"] >= min_baggage)
        branches.append(Branch(bid, (Delta.make("proposal", "proposal", "insert", row=row),)))
    batch = EvaluationBatch(world, branches, Query(keys=("proposal",),
        predicates=(("eligible", "eq", True),), aggregate="min", field="price"))
    results = batch.evaluate()
    comparison = batch.compare_min(results)
    comparison["world_digest"] = digest(world)
    comparison["templates"] = list(templates)
    return comparison, batch.bundle(results)


def make_contract(world, templates, selection_scope='enumerated_candidates', authorization_mode='quote'):
    if selection_scope not in {'enumerated_candidates', 'eligible_database_domain'}:
        raise ValueError('unknown selection scope')
    if authorization_mode not in {'quote', 'budget'}:
        raise ValueError('unknown authorization mode')
    if selection_scope == 'eligible_database_domain':
        templates = domain_templates(world, templates)
    comparison, _ = compare(world, templates)
    winner = comparison["winner"]
    if winner is None:
        raise ValueError("no feasible candidate")
    return BookingContract(tuple(templates), 800, 12, 20, "u1", winner,
                           comparison["values"][winner], world["order"]["confirmation_version"],
                           canonical(world), canonical(comparison), selection_scope, authorization_mode)


def domain_templates(world, templates):
    """Controlled fixture: world flight rows ARE the explicit public domain.

    Production route/date scoping must be supplied by its trusted tool adapter.
    """
    result = list(templates)
    known = {flight for _, flight in result}
    for key, row in sorted(world.items()):
        if key not in known and isinstance(row, dict) and {'price','seats','departure','baggage'} <= row.keys():
            if key in {bid for bid,_ in result}:
                raise ValueError('ambiguous branch identity')
            result.append((key,key))
    return tuple(result)


def setup(db):
    db.execute(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")
    db.execute(f"CREATE TABLE IF NOT EXISTS {SCHEMA}.world (id text PRIMARY KEY, version int NOT NULL, state jsonb NOT NULL)")
    db.execute(f"CREATE TABLE IF NOT EXISTS {SCHEMA}.publication (id text PRIMARY KEY, winner text NOT NULL, state jsonb NOT NULL)")
    db.commit()


def publish(db, case_id, initial_version, contract, mode, protected_state=None, before_patch=None):
    """2PL caller holds row lock from initial read; OCC locks at commit.

    Whole-world OCC is intentionally coarse and labelled in reports. All
    modes honor authorization and exact quote checks; only BranchLab may
    survive version changes after rechecking the frozen comparison.
    """
    if mode not in {"occ", "2pl", "branchlab"}:
        raise ValueError("unknown controller")
    version, world = protected_state or db.execute(
        f"SELECT version,state FROM {SCHEMA}.world WHERE id=%s FOR UPDATE", (case_id,)).fetchone()
    if db.execute(f"SELECT 1 FROM {SCHEMA}.publication WHERE id=%s", (case_id,)).fetchone():
        return {"published": False, "reason": "already_published"}
    # Authenticate the sealed original comparison by deterministic replay.
    # A self-consistent digest alone is not proof of a valid query result.
    original, _ = compare(json.loads(contract.original_world_json), contract.templates,
                          contract.budget, contract.departure_before, contract.min_baggage)
    if (canonical(original) != contract.original_comparison_json
            or original["winner"] != contract.confirmed_winner
            or original["values"].get(contract.confirmed_winner) != contract.confirmed_price):
        return {"published": False, "reason": "original_evidence_invalid"}
    if mode == "occ" and version != initial_version:
        return {"published": False, "reason": "version_conflict"}
    if contract.selection_scope not in {'enumerated_candidates','eligible_database_domain'} or contract.authorization_mode not in {'quote','budget'}:
        return {'published': False, 'reason': 'unsupported_contract'}
    templates = domain_templates(world, contract.templates) if contract.selection_scope == 'eligible_database_domain' else contract.templates
    latest, bundle = compare(world, templates, contract.budget,
                             contract.departure_before, contract.min_baggage)
    order = world["order"]
    if (order["owner"] != contract.user or order["status"] != "active"
            or not order["authorized"] or order["confirmation_version"] != contract.confirmation_version):
        return {"published": False, "reason": "authorization_or_order_invalid", "comparison": latest}
    if latest["winner"] != contract.confirmed_winner:
        return {"published": False, "reason": "ranking_or_feasibility_changed", "comparison": latest}
    if contract.authorization_mode == 'quote' and latest["values"][latest["winner"]] != contract.confirmed_price:
        return {"published": False, "reason": "quote_confirmation_invalid", "comparison": latest}
    if before_patch is not None:
        before_patch()  # Deterministic concurrency test hook, while lock is held.
    flight = dict(templates)[latest["winner"]]
    actual_price = latest['values'][latest['winner']]
    updated = deepcopy(world)
    updated[flight]["seats"] -= 1
    updated["order"].update(flight=flight, price=actual_price, status="booked")
    # Preserve latest note and every non-target field; transaction publishes
    # effect plus unique winner ledger together.
    db.execute(f"UPDATE {SCHEMA}.world SET version=%s,state=%s::jsonb WHERE id=%s",
               (version + 1, canonical(updated), case_id))
    db.execute(f"INSERT INTO {SCHEMA}.publication VALUES (%s,%s,%s::jsonb)",
               (case_id, latest["winner"], canonical(updated)))
    return {"published": True, "reason": "accepted", "winner": latest["winner"],
            "price": actual_price, "comparison": latest,
            "bundle_bytes": len(canonical(bundle).encode()), "new_version": version + 1}
