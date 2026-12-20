"""Best-improvement hill climbing over complete CloudOptima allocations."""

from itertools import combinations
from math import isfinite
from time import perf_counter

from csp_solver.constraints import (
    compatible_options,
    compute_assignment_cost,
    solve_csp_backtracking,
    validate_complete_assignment,
)
from search_engine.astar import SEARCH_TIMEOUT_SECONDS


class _TimeLimit(Exception):
    """Interrupt an unfinished neighborhood without committing a move."""


def _check_time(stop):
    if perf_counter() >= stop:
        raise _TimeLimit


def _neighbors(plan, domains, stop):
    """Yield independent complete relocations and atomic pairwise swaps."""
    names = sorted(plan)

    # Neighborhood 1: relocate one variable to another compatible server.
    for name in names:
        for sid in domains[name]:
            _check_time(stop)

            if sid != plan[name]:
                yield {**plan, name: sid}

    # Neighborhood 2: exchange two server assignments atomically.
    for left, right in combinations(names, 2):
        _check_time(stop)

        if plan[left] != plan[right]:
            yield {
                **plan,
                left: plan[right],
                right: plan[left],
            }


def run_hill_climbing(
    services,
    catalog,
    budget_cap,
    max_iterations=200,
    *,
    initial_assignment=None,
    deadline=None,
) -> dict:
    """Minimize integer-cent rentals by strict best improvement from a CSP seed.

    Every accepted move follows a complete neighborhood scan. A cutoff during
    a scan preserves the previous incumbent. A local optimum can still cost
    more than the global minimum.

    iterations counts accepted moves. nodes_explored counts evaluated neighbors,
    including invalid candidates, rather than frontier expansions. CSP preparation
    is timed separately. The optional deadline is an absolute perf_counter time.
    """
    if type(max_iterations) is not int or max_iterations < 0:
        raise ValueError("max_iterations must be a nonnegative integer.")

    if deadline is not None and (
        type(deadline) not in (int, float) or not isfinite(deadline)
    ):
        raise ValueError("deadline must be a finite absolute perf_counter time.")

    def bounded_deadline(start):
        stop = start + SEARCH_TIMEOUT_SECONDS
        return stop if deadline is None else min(stop, deadline)

    def validate_plan(plan):
        """Independently validate a complete incumbent."""
        errors = validate_complete_assignment(
            plan,
            services,
            catalog,
            budget_cap,
        )

        if errors:
            raise RuntimeError(
                "Invalid Hill Climbing allocation: " + " | ".join(errors)
            )

        return len(errors)

    preprocessing_ms = 0.0
    iterations = 0
    evaluated = 0
    current = None
    search_start = None

    def finish(status, reason):
        """Construct the shared result schema and Hill Climbing metrics."""
        source = "none"
        total_cost = None
        violations = 0

        if current is not None:
            violations = validate_plan(current)
            total_cost = compute_assignment_cost(current, catalog) / 100
            source = "hill_climbing" if iterations else "csp_seed"

        elapsed = (
            0.0
            if search_start is None
            else (perf_counter() - search_start) * 1000
        )

        return {
            "algorithm": "Hill Climbing",
            "status": status,
            "termination_reason": reason,
            "solution_source": source,
            "assignment": current,
            "total_cost": total_cost,
            "execution_time_ms": elapsed,
            "nodes_explored": evaluated,
            "violations": violations,
            "iterations": iterations,
            "evaluated_neighbors": evaluated,
            "csp_preprocessing_ms": preprocessing_ms,
        }

    # Prepare a complete CSP seed before starting the algorithm-only timer.
    seed = initial_assignment

    if seed is None:
        seed_start = perf_counter()

        csp = solve_csp_backtracking(
            services,
            catalog,
            budget_cap,
            deadline=bounded_deadline(seed_start),
        )

        seed = csp["assignment"]

        if seed is None:
            preprocessing_ms = (perf_counter() - seed_start) * 1000

            if csp["status"] not in ("INFEASIBLE", "TIMEOUT"):
                raise RuntimeError(
                    "CSP returned no allocation without a failure status."
                )

            reason = csp["termination_reason"]

            if reason == "deadline_exceeded":
                reason = "time_limit"

            return finish(csp["status"], reason)

    if not isinstance(seed, dict):
        raise RuntimeError(
            "Hill Climbing requires a flat CSP assignment dictionary."
        )

    # Copy the seed so the caller's assignment remains unchanged.
    current = seed.copy()
    validate_plan(current)

    if initial_assignment is None:
        preprocessing_ms = (perf_counter() - seed_start) * 1000

    # A supplied seed has zero local preprocessing time.
    # The benchmark owns any shared CSP preprocessing measurement.
    search_start = perf_counter()
    stop = bounded_deadline(search_start)

    try:
        _check_time(stop)

        if max_iterations == 0:
            return finish("FEASIBLE", "max_iterations")

        current_cost = compute_assignment_cost(current, catalog)

        # Static compatibility is independent of the current allocation.
        domains = {}

        for service in services:
            _check_time(stop)

            domains[service["service_name"]] = compatible_options(
                service,
                catalog,
            )

        while iterations < max_iterations:
            _check_time(stop)

            best_plan = None
            best_key = None

            # Evaluate the entire neighborhood before accepting any move.
            for candidate in _neighbors(current, domains, stop):
                errors = validate_complete_assignment(
                    candidate,
                    services,
                    catalog,
                    budget_cap,
                )

                evaluated += 1

                _check_time(stop)

                if errors:
                    continue

                # Recompute unique active-server rentals from the complete
                # candidate. Servers without workloads automatically deactivate.
                cost = compute_assignment_cost(candidate, catalog)

                # Strict improvement prevents equal-cost cycles.
                if cost >= current_cost:
                    continue

                # Steepest ascent on negative cost with canonical tie-breaking.
                key = (cost, tuple(sorted(candidate.items())))

                if best_key is None or key < best_key:
                    best_key = key
                    best_plan = candidate

            # Every swap preserves the active server set. Such moves are
            # evaluated but cannot pass the strict rental improvement test.
            _check_time(stop)

            if best_plan is None:
                return finish("FEASIBLE", "local_optimum")

            # Commit only after completing both neighborhood scans.
            current = best_plan
            current_cost = best_key[0]
            iterations += 1

        return finish("FEASIBLE", "max_iterations")

    except _TimeLimit:
        # Discard any unfinished neighborhood and retain the validated plan.
        return finish("FEASIBLE", "time_limit")


if __name__ == "__main__":
    # Run from the project root with python -m search_engine.hill_climbing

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
            "cpu_cores": 2,
            "ram_gb": 2,
            "monthly_cost_usd": price,
        }
        for sid, price in (
            ("s1", "4.00"),
            ("s2", "6.00"),
        )
    ]

    seed = {"a": "s1", "b": "s2"}
    cap = 1000

    # Both relocations improve cost. The second closes the more expensive server.
    improved = run_hill_climbing(
        workloads,
        servers,
        cap,
        initial_assignment=seed,
    )

    assert seed == {"a": "s1", "b": "s2"}
    assert improved["assignment"] == {"a": "s1", "b": "s1"}
    assert improved["total_cost"] == 4.0
    assert improved["iterations"] == 1
    assert improved["solution_source"] == "hill_climbing"
    assert improved["termination_reason"] == "local_optimum"
    assert improved["nodes_explored"] == improved["evaluated_neighbors"] == 5
    assert improved["csp_preprocessing_ms"] == 0.0

    # Neither individual relocation fits, but the atomic swap is feasible.
    full = [
        dict(server, cpu_cores=1, ram_gb=1)
        for server in servers
    ]

    options = {
        service["service_name"]: compatible_options(service, full)
        for service in workloads
    }

    moves = list(
        _neighbors(
            seed,
            options,
            perf_counter() + SEARCH_TIMEOUT_SECONDS,
        )
    )

    assert len(moves) == 3

    assert all(
        validate_complete_assignment(move, workloads, full, cap)
        for move in moves[:2]
    )

    assert moves[2] == {"a": "s2", "b": "s1"}

    assert not validate_complete_assignment(
        moves[2],
        workloads,
        full,
        cap,
    )

    assert (
        compute_assignment_cost(moves[2], full)
        == compute_assignment_cost(seed, full)
    )

    # A valid equal-cost swap must never cause a cycle.
    unchanged = run_hill_climbing(
        workloads,
        full,
        cap,
        initial_assignment=seed,
    )

    assert unchanged["iterations"] == 0
    assert unchanged["evaluated_neighbors"] == 3
    assert unchanged["assignment"] == seed
    assert unchanged["assignment"] is not seed
    assert unchanged["solution_source"] == "csp_seed"
    assert unchanged["termination_reason"] == "local_optimum"

    # Increasing the iteration allowance cannot increase accepted rental cost.
    costs = []

    for limit in (0, 1, 2):
        result = run_hill_climbing(
            workloads,
            servers,
            cap,
            limit,
            initial_assignment=seed,
        )

        costs.append(
            compute_assignment_cost(result["assignment"], servers)
        )

    assert costs == [1000, 400, 400]

    # An expired deadline preserves a valid supplied incumbent.
    expired = run_hill_climbing(
        workloads,
        servers,
        cap,
        initial_assignment=seed,
        deadline=0,
    )

    assert expired["status"] == "FEASIBLE"
    assert expired["assignment"] == seed
    assert expired["termination_reason"] == "time_limit"

    # Distinguish proven CSP infeasibility from preprocessing timeout.
    assert (
        run_hill_climbing(workloads, full, cap - 1)["status"]
        == "INFEASIBLE"
    )

    assert (
        run_hill_climbing(workloads, full, cap, deadline=0)["status"]
        == "TIMEOUT"
    )