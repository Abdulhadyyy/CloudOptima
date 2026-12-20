"""A* for expanded CloudOptima workloads. Search costs and bounds use cents."""

import heapq
import math
from itertools import count
from time import perf_counter

from csp_solver.constraints import (
    compatible_options,
    compute_assignment_cost,
    forward_check,
    usd_to_cents,
    validate_complete_assignment,
)


MAX_EXPANDED_NODES = 50000
SEARCH_TIMEOUT_SECONDS = 5.0
MAX_FRONTIER_SIZE = 100000


class _Cutoff(Exception):
    """Stop without certifying any outstanding search bounds."""


def _check_time(deadline):
    if deadline is not None and perf_counter() >= deadline:
        raise _Cutoff("time_limit")


def _prepare(services, catalog, deadline=None):
    """Build static domains once, retaining every compatible server."""
    domains = {}

    for service in services:
        _check_time(deadline)
        domains[service["service_name"]] = compatible_options(service, catalog)

    rents = {}

    for server in catalog:
        _check_time(deadline)
        rents[server["server_id"]] = usd_to_cents(server["monthly_cost_usd"])

    return domains, rents


def _lower_bound(assignment, domains, rents, deadline=None):
    """Relax interactions between remaining workloads.

    A completion must pay at least each variable's cheapest legal incremental
    rental. Taking the maximum avoids counting a shared rental more than once.
    Active servers cost zero to reuse, so the admissible bound can be zero.
    """
    if domains is None:
        return math.inf

    active = set(assignment.values())
    bound = 0

    for options in domains.values():
        minimum = math.inf

        for sid in options:
            _check_time(deadline)

            if sid in active:
                minimum = 0
                break

            minimum = min(minimum, rents[sid])

        if minimum == math.inf:
            return math.inf

        bound = max(bound, minimum)

    return bound


def heuristic(assignment, services, catalog, budget_cap) -> int | float:
    """Return the remaining cost bound in cents, or infinity for a dead end."""
    static, rents = _prepare(services, catalog)

    legal = forward_check(
        assignment,
        static,
        services,
        catalog,
        budget_cap,
    )

    return _lower_bound(assignment, legal, rents)


def run_astar(
    services,
    catalog,
    budget_cap,
    *,
    initial_assignment=None,
    deadline=None,
    max_expansions=50000,
) -> dict:
    """Minimize unique active-server rentals with bounded A* search.

    The optional deadline is an absolute perf_counter timestamp. A validated
    incumbent remains available if a time, node or frontier limit interrupts
    the search. Only a completed proof yields OPTIMAL.
    """
    start = perf_counter()

    if deadline is not None and (
        type(deadline) not in (int, float) or math.isnan(deadline)
    ):
        raise ValueError("deadline must be an absolute perf_counter timestamp.")

    stop = start + SEARCH_TIMEOUT_SECONDS

    if deadline is not None:
        stop = min(deadline, stop)

    if type(max_expansions) is not int or max_expansions < 0:
        raise ValueError("max_expansions must be a nonnegative integer.")

    limit = min(max_expansions, MAX_EXPANDED_NODES)

    frontier = []
    sequence = count()
    best_g = {}

    nodes = 0
    best_plan = None
    best_cost = None
    source = "none"

    def remember(plan, origin):
        """Validate a complete candidate before retaining it as an incumbent."""
        nonlocal best_plan, best_cost, source

        errors = validate_complete_assignment(
            plan,
            services,
            catalog,
            budget_cap,
        )

        if errors:
            return False

        cost = compute_assignment_cost(plan, catalog)

        if (
            best_cost is None
            or cost < best_cost
            or (cost == best_cost and origin == "astar")
        ):
            best_plan = plan.copy()
            best_cost = cost
            source = origin

        return True

    def finish(status, reason):
        """Construct the exact public result schema."""
        violations = 0

        if best_plan is not None:
            violations = len(
                validate_complete_assignment(
                    best_plan,
                    services,
                    catalog,
                    budget_cap,
                )
            )

            if violations:
                raise RuntimeError("A* incumbent failed final validation.")

        return {
            "algorithm": "A* Search",
            "status": status,
            "termination_reason": reason,
            "solution_source": source,
            "assignment": best_plan,
            "total_cost": None if best_cost is None else best_cost / 100,
            "execution_time_ms": (perf_counter() - start) * 1000,
            "nodes_explored": nodes,
            "violations": violations,
        }

    def enqueue(plan, g, h):
        """Insert a nondominated state while preserving safe search bounds."""
        if h == math.inf or g > budget_cap or g + h > budget_cap:
            return

        key = tuple(sorted(plan.items()))

        # A strictly cheaper route may reopen an existing state.
        if g >= best_g.get(key, math.inf):
            return

        # Interrupt the search instead of silently discarding frontier states.
        if len(frontier) >= MAX_FRONTIER_SIZE:
            raise _Cutoff("frontier_limit")

        best_g[key] = g

        heapq.heappush(
            frontier,
            (g + h, g, next(sequence), plan),
        )

    # An invalid seed supplies neither a fallback plan nor a pruning bound.
    if initial_assignment is not None:
        remember(initial_assignment, "csp_fallback")

    try:
        _check_time(stop)

        if limit == 0:
            raise _Cutoff("node_limit")

        static, rents = _prepare(services, catalog, stop)

        _check_time(stop)

        root = {}

        root_domains = forward_check(
            root,
            static,
            services,
            catalog,
            budget_cap,
        )

        _check_time(stop)

        enqueue(
            root,
            compute_assignment_cost(root, catalog),
            _lower_bound(root, root_domains, rents, stop),
        )

        while frontier:
            _check_time(stop)

            if nodes >= limit:
                raise _Cutoff("node_limit")

            f, g, _, plan = frontier[0]
            key = tuple(sorted(plan.items()))

            # Stale heap entries do not count as expanded states.
            if g != best_g[key]:
                heapq.heappop(frontier)
                continue

            # At a loop boundary all successors of the last expansion have
            # been considered. The heap minimum bounds every open branch.
            # A validated incumbent is optimal once no remaining branch
            # can produce a strictly cheaper complete assignment.
            if (
                best_cost is not None
                and f >= best_cost
                and len(plan) < len(static)
            ):
                return finish("OPTIMAL", "bound_proven")

            heapq.heappop(frontier)
            nodes += 1

            if len(plan) == len(static):
                if not remember(plan, "astar"):
                    raise RuntimeError("A queued A* goal failed validation.")

                return finish("OPTIMAL", "goal_popped")

            if not plan:
                legal = root_domains
            else:
                legal = forward_check(
                    plan,
                    static,
                    services,
                    catalog,
                    budget_cap,
                )

            _check_time(stop)

            if legal is None:
                continue

            # Dynamic MRV with deterministic variable-name tie-breaking.
            name = min(legal, key=lambda n: (len(legal[n]), n))

            # Every feasible server remains eligible for exploration.
            for sid in sorted(legal[name]):
                _check_time(stop)

                child = {**plan, name: sid}

                # Unique server activation is the sole optimization objective.
                # Reusing an active server adds zero incremental rental cost.
                child_g = compute_assignment_cost(child, catalog)

                if child_g > budget_cap:
                    continue

                if len(child) == len(static):
                    # Retain the feasible goal even if its heap insertion
                    # hits a limit. Generation alone never proves optimality.
                    if not remember(child, "astar"):
                        raise RuntimeError(
                            "A generated A* goal failed validation."
                        )

                    child_h = 0

                else:
                    _check_time(stop)

                    # Shared forward checking creates independent child domains.
                    reduced = forward_check(
                        child,
                        legal,
                        services,
                        catalog,
                        budget_cap,
                    )

                    _check_time(stop)

                    child_h = _lower_bound(
                        child,
                        reduced,
                        rents,
                        stop,
                    )

                _check_time(stop)

                enqueue(child, child_g, child_h)

        _check_time(stop)

        if best_plan is not None:
            return finish("OPTIMAL", "bound_proven")

        return finish("INFEASIBLE", "exhausted")

    except _Cutoff as cutoff:
        status = "FEASIBLE" if best_plan is not None else "TIMEOUT"
        return finish(status, str(cutoff))


if __name__ == "__main__":
    # Run from the project root with python -m search_engine.astar
    from itertools import product

    workloads = [
        {
            "service_name": name,
            "type": "api",
            "required_cpu": 1,
            "required_ram": 1,
            "traffic": "medium",
            "uptime": "standard",
            "needs_backup": False,
            "avg_cpu_utilization": 45,
            "idle_hours_per_day": 2,
            "allowed_tiers": ["general_purpose"],
            "reasons": ["Standard API eligible for general-purpose capacity."],
            "warnings": [],
            "replica_of": None,
        }
        for name in ("a", "b", "c")
    ]

    servers = [
        {
            "server_id": sid,
            "provider": "Example",
            "tier": "general_purpose",
            "region": region,
            "cpu_cores": capacity,
            "ram_gb": capacity,
            "monthly_cost_usd": price,
        }
        for sid, region, capacity, price in (
            ("s1", "us-east", 1, "4.00"),
            ("s2", "eu-west", 2, "6.00"),
            ("s3", "ap-south", 3, "9.01"),
        )
    ]

    names = [row["service_name"] for row in workloads]
    ids = [row["server_id"] for row in servers]
    cap = 2000

    # Independently enumerate all 3^3 possible flat assignments.
    feasible = []

    for placement in product(ids, repeat=len(names)):
        candidate = dict(zip(names, placement))

        if not validate_complete_assignment(
            candidate,
            workloads,
            servers,
            cap,
        ):
            feasible.append(compute_assignment_cost(candidate, servers))

    optimum = min(feasible)

    assert optimum == 901

    # The initial independent minimum is 400 cents.
    # An active server with sufficient spare capacity gives a zero bound.
    assert heuristic({}, workloads, servers, cap) == 400
    assert heuristic({"a": "s3"}, workloads, servers, cap) == 0

    # Verify optimality against exhaustive enumeration and exact-budget equality.
    for budget in (cap, optimum):
        answer = run_astar(workloads, servers, budget)

        assert answer["status"] == "OPTIMAL"
        assert answer["solution_source"] == "astar"

        assert not validate_complete_assignment(
            answer["assignment"],
            workloads,
            servers,
            budget,
        )

        assert (
            compute_assignment_cost(answer["assignment"], servers)
            == optimum
        )

        assert answer["total_cost"] == optimum / 100

    # A budget one cent below the exhaustive optimum is infeasible.
    assert (
        run_astar(workloads, servers, optimum - 1)["status"]
        == "INFEASIBLE"
    )

    # A valid CSP incumbent must survive an immediate node cutoff.
    seed = {"a": "s1", "b": "s2", "c": "s2"}

    interrupted = run_astar(
        workloads,
        servers,
        cap,
        initial_assignment=seed,
        max_expansions=0,
    )

    assert interrupted["status"] == "FEASIBLE"
    assert interrupted["solution_source"] == "csp_fallback"
    assert interrupted["assignment"] == seed
    assert interrupted["termination_reason"] == "node_limit"

    # A partial incumbent cannot become a fallback solution.
    invalid = run_astar(
        workloads,
        servers,
        cap,
        initial_assignment={"a": "s1"},
        max_expansions=0,
    )

    assert invalid["status"] == "TIMEOUT"
    assert invalid["solution_source"] == "none"
    assert invalid["assignment"] is None

    # An expired deadline without an incumbent must return a timeout.
    expired = run_astar(
        workloads,
        servers,
        cap,
        deadline=perf_counter() - 1,
    )

    assert expired["status"] == "TIMEOUT"
    assert expired["termination_reason"] == "time_limit"
    assert expired["assignment"] is None
    assert expired["total_cost"] is None

    # A generated goal that has not been popped remains uncertified on cutoff.
    generated = run_astar(
        workloads[:1],
        servers,
        cap,
        max_expansions=1,
    )

    assert generated["status"] == "FEASIBLE"
    assert generated["solution_source"] == "astar"
    assert generated["nodes_explored"] == 1
    assert generated["total_cost"] == 4.0