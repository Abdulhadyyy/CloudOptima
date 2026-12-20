"""Greedy Best-First Search for expanded, Prolog-enriched CloudOptima workloads."""

import heapq
import math
from itertools import count
from time import perf_counter

from csp_solver.constraints import (
    compatible_options,
    compute_assignment_cost,
    forward_check,
    validate_complete_assignment,
)
from search_engine.astar import (
    MAX_EXPANDED_NODES,
    MAX_FRONTIER_SIZE,
    SEARCH_TIMEOUT_SECONDS,
    heuristic,
)


class _Cutoff(Exception):
    """Signal an interrupted search without claiming infeasibility."""


def run_greedy(
    services,
    catalog,
    budget_cap,
    *,
    deadline=None,
    max_expansions=50000,
) -> dict:
    """Find a feasible flat assignment using Greedy Best-First Search.

    Greedy orders states by remaining cost h, using paid cost g only for ties.
    A* orders by g + h. Greedy can prefer an expensive active server with zero
    remaining cost over a cheaper overall plan, so a popped goal establishes
    feasibility without guaranteeing optimality.

    The budget is in integer cents. Any supplied deadline is an absolute
    perf_counter timestamp.
    """
    start = perf_counter()
    stop = start + SEARCH_TIMEOUT_SECONDS

    if deadline is not None:
        if type(deadline) not in (int, float) or math.isnan(deadline):
            raise ValueError(
                "deadline must be an absolute perf_counter timestamp."
            )

        stop = min(stop, deadline)

    if type(max_expansions) is not int or max_expansions < 0:
        raise ValueError("max_expansions must be a nonnegative integer.")

    limit = min(max_expansions, MAX_EXPANDED_NODES)

    frontier = []
    sequence = count()
    seen = set()
    domains = {}

    nodes = 0
    best_goal = None
    best_cost = None

    def check_time():
        if perf_counter() >= stop:
            raise _Cutoff("time_limit")

    def validate_goal(plan):
        """Independently validate a complete assignment."""
        errors = validate_complete_assignment(
            plan,
            services,
            catalog,
            budget_cap,
        )

        if errors:
            raise RuntimeError(
                "Invalid Greedy goal: " + " | ".join(errors)
            )

        return len(errors)

    def finish(status, reason, plan=None):
        """Construct the exact public search result schema."""
        violations = 0
        total_cost = None

        if plan is not None:
            violations = validate_goal(plan)
            total_cost = compute_assignment_cost(plan, catalog) / 100

        return {
            "algorithm": "Greedy Best-First",
            "status": status,
            "termination_reason": reason,
            "solution_source": "greedy" if plan is not None else "none",
            "assignment": plan,
            "total_cost": total_cost,
            "execution_time_ms": (perf_counter() - start) * 1000,
            "nodes_explored": nodes,
            "violations": violations,
        }

    def enqueue(plan):
        """Insert a unique feasible state using h as the primary priority."""
        nonlocal best_goal, best_cost

        check_time()

        key = tuple(sorted(plan.items()))

        if key in seen:
            return

        g = compute_assignment_cost(plan, catalog)

        if len(plan) == len(domains):
            # Preserve a validated goal even if insertion hits a cutoff.
            # Goal generation alone does not terminate the search.
            validate_goal(plan)

            if best_cost is None or g < best_cost:
                best_goal = plan.copy()
                best_cost = g

            h = 0

        else:
            check_time()

            h = heuristic(
                plan,
                services,
                catalog,
                budget_cap,
            )

        check_time()

        # The admissible bound is used for budget pruning only.
        # Exact budget equality remains feasible.
        if h == math.inf or g > budget_cap or g + h > budget_cap:
            return

        if len(frontier) >= MAX_FRONTIER_SIZE:
            raise _Cutoff("frontier_limit")

        # A flat assignment fixes its active rentals and remaining domains.
        # Deduplicating at insertion prevents stale entries and duplicate pops.
        seen.add(key)

        heapq.heappush(
            frontier,
            (h, g, next(sequence), plan),
        )

    try:
        check_time()

        if limit == 0:
            raise _Cutoff("node_limit")

        # Build complete static domains without imposing tier preferences.
        for service in services:
            check_time()

            domains[service["service_name"]] = compatible_options(
                service,
                catalog,
            )

        enqueue({})

        while frontier:
            check_time()

            if nodes >= limit:
                raise _Cutoff("node_limit")

            _, _, _, plan = heapq.heappop(frontier)
            nodes += 1

            # Normal termination requires a popped, independently valid goal.
            if len(plan) == len(domains):
                return finish("FEASIBLE", "goal_popped", plan)

            legal = forward_check(
                plan,
                domains,
                services,
                catalog,
                budget_cap,
            )

            check_time()

            if legal is None:
                continue

            # Dynamic MRV with deterministic variable-name tie-breaking.
            name = min(
                legal,
                key=lambda n: (len(legal[n]), n),
            )

            # Generate every legal successor as an independent assignment.
            # Global frontier ordering determines which state expands next.
            for sid in sorted(legal[name]):
                check_time()

                enqueue({**plan, name: sid})

        check_time()

        return finish("INFEASIBLE", "exhausted")

    except _Cutoff as cutoff:
        if best_goal is not None:
            return finish("FEASIBLE", str(cutoff), best_goal)

        return finish("TIMEOUT", str(cutoff))


if __name__ == "__main__":
    # Run from the project root with python -m search_engine.greedy

    workloads = [
        {
            "service_name": name,
            "type": "api",
            "required_cpu": 1,
            "required_ram": 1,
            "traffic": "medium",
            "uptime": "standard",
            "needs_backup": False,
            "avg_cpu_utilization": 50,
            "idle_hours_per_day": 2,
            "allowed_tiers": ["general_purpose"],
            "reasons": [
                "Standard API eligible for general-purpose capacity."
            ],
            "warnings": [],
            "replica_of": None,
        }
        for name in ("a", "b")
    ]

    servers = [
        {
            "server_id": sid,
            "provider": "Example",
            "tier": "general_purpose",
            "region": "us-east",
            "cpu_cores": capacity,
            "ram_gb": capacity,
            "monthly_cost_usd": price,
        }
        for sid, capacity, price in (
            ("s1", 1, "2.00"),
            ("s2", 1, "3.00"),
            ("s3", 2, "9.00"),
        )
    ]

    # Reusing s3 gives h=0. Greedy prefers it despite the cheaper s1+s2 plan.
    # The first generated goal uses s3+s1. The cheaper s3-only goal pops first.
    result = run_greedy(workloads, servers, 1500)

    assert result["status"] == "FEASIBLE"
    assert result["termination_reason"] == "goal_popped"
    assert result["assignment"] == {"a": "s3", "b": "s3"}
    assert result["total_cost"] == 9.0
    assert result["nodes_explored"] == 3
    assert result["violations"] == 0

    # A tighter budget forces the two cheaper servers.
    exact = run_greedy(workloads, servers, 500)

    assert exact["status"] == "FEASIBLE"
    assert exact["total_cost"] == 5.0

    assert not validate_complete_assignment(
        exact["assignment"],
        workloads,
        servers,
        500,
    )

    # One cent below the minimum feasible rental cost.
    impossible = run_greedy(workloads, servers, 499)

    assert impossible["status"] == "INFEASIBLE"
    assert impossible["termination_reason"] == "exhausted"
    assert impossible["assignment"] is None
    assert impossible["total_cost"] is None

    # An expired deadline cannot return a partial allocation.
    expired = run_greedy(
        workloads,
        servers,
        1500,
        deadline=perf_counter() - 1,
    )

    assert expired["status"] == "TIMEOUT"
    assert expired["termination_reason"] == "time_limit"
    assert expired["solution_source"] == "none"
    assert expired["assignment"] is None

    # A cutoff before any complete goal is generated.
    partial = run_greedy(
        workloads,
        servers,
        1500,
        max_expansions=1,
    )

    assert partial["status"] == "TIMEOUT"
    assert partial["assignment"] is None

    # A cutoff after goal generation preserves the best validated Greedy plan.
    interrupted = run_greedy(
        workloads,
        servers,
        1500,
        max_expansions=2,
    )

    assert interrupted["status"] == "FEASIBLE"
    assert interrupted["termination_reason"] == "node_limit"
    assert interrupted["solution_source"] == "greedy"
    assert interrupted["assignment"] == result["assignment"]
    assert interrupted["nodes_explored"] == 2