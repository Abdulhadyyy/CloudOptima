"""Benchmark CloudOptima searches on independent copies of the same problem."""

from copy import deepcopy
from math import inf, isfinite
from time import perf_counter

from csp_solver.constraints import (
    compute_assignment_cost,
    solve_csp_backtracking,
    validate_complete_assignment,
)
from search_engine.astar import SEARCH_TIMEOUT_SECONDS, run_astar
from search_engine.greedy import run_greedy
from search_engine.hill_climbing import run_hill_climbing


_OVERALL_SECONDS = 25.0
_CSP_LABEL = "CSP Fallback"


def _duration(value):
    """Reject invalid runtime measurements while preserving missing values."""
    if value is not None and (
        type(value) not in (int, float)
        or not isfinite(value)
        or value < 0
    ):
        raise RuntimeError(f"Invalid measured runtime: {value!r}")

    return value


def _checked_cost(result, services, catalog, budget_cap):
    """Validate the actual allocation before trusting any success claim."""
    plan = result["assignment"]
    status = result["status"]

    if plan is None:
        if status not in ("TIMEOUT", "INFEASIBLE"):
            raise RuntimeError(
                f"{status} result has no complete assignment."
            )

        return None

    errors = validate_complete_assignment(
        plan,
        services,
        catalog,
        budget_cap,
    )

    if errors:
        raise RuntimeError(
            "Invalid benchmark allocation: " + " | ".join(errors)
        )

    if status not in ("FEASIBLE", "OPTIMAL"):
        raise RuntimeError(
            f"{status} result contradicts its valid allocation."
        )

    if result.get("violations") not in (None, 0):
        raise RuntimeError(
            "Reported violations contradict independent validation."
        )

    # Recompute true integer cents from unique active server rentals.
    return compute_assignment_cost(plan, catalog)


def _row(
    name,
    status,
    reason,
    *,
    result=None,
    cents=None,
    csp_ms=None,
):
    """Project a result without exposing the assignment in the comparison."""
    metrics = {} if result is None else result

    feasible = cents is not None
    runtime = _duration(metrics.get("execution_time_ms"))
    neighbors = metrics.get("evaluated_neighbors")

    elapsed = (
        None
        if runtime is None or csp_ms is None
        else csp_ms + runtime
    )

    return {
        "algorithm": name,
        "status": status,
        "termination_reason": reason,
        "solution_source": (
            metrics["solution_source"] if feasible else "none"
        ),
        "total_cost": cents / 100 if feasible else None,
        "total_monthly_cost": cents,
        "execution_time_ms": runtime,
        "runtime_ms": runtime,
        "nodes_explored": metrics.get("nodes_explored"),
        "violations": 0 if feasible else None,
        "feasible": feasible,
        "iterations": metrics.get("iterations"),
        "evaluated_neighbors": neighbors,
        "neighbors_evaluated": neighbors,
        "csp_preprocessing_ms": csp_ms,
        "end_to_end_ms": elapsed,
    }


def _rank(plan):
    """Rank validated plans using cents, certification, runtime and name."""
    runtime = plan["execution_time_ms"]

    return (
        plan["total_monthly_cost"],
        plan["status"] != "OPTIMAL",
        inf if runtime is None else runtime,
        plan["algorithm"],
    )


def run_benchmark(
    services: list[dict],
    catalog: list[dict],
    budget_cap: int,
    *,
    deadline=None,
) -> dict:
    """Run CSP once and give each search its own bounded execution window.

    Inputs must already be expanded, Prolog-enriched and validated. The budget
    is expressed in integer cents. The optional deadline is an absolute
    perf_counter timestamp.

    Each executed row includes the same shared CSP time exactly once in its
    end-to-end duration. Hill Climbing counts evaluated neighbors as nodes.
    A skipped row has no measured times, counts or assessed violations.
    """
    overall = perf_counter() + _OVERALL_SECONDS

    if deadline is not None:
        if type(deadline) not in (int, float) or not isfinite(deadline):
            raise ValueError(
                "deadline must be a finite absolute perf_counter time."
            )

        overall = min(overall, deadline)

    # Private snapshots are reserved for validation and fresh input copies.
    services, catalog = deepcopy((services, catalog))

    methods = (
        ("A* Search", run_astar),
        ("Greedy Best-First", run_greedy),
        ("Hill Climbing", run_hill_climbing),
    )

    comparison = []
    candidates = []

    def response(best=None):
        return {
            "best_algorithm": (
                "None" if best is None else best["algorithm"]
            ),
            "best_plan": best,
            "comparison": comparison,
        }

    def skip_all(status, reason):
        comparison.extend(
            _row(name, status, reason)
            for name, _ in methods
        )

        return response()

    def execute(method, **kwargs):
        """Execute one solver on isolated inputs within both deadlines."""
        if perf_counter() >= overall:
            return None

        inputs = deepcopy((services, catalog))
        start = perf_counter()

        if start >= overall:
            return None

        stop = min(overall, start + SEARCH_TIMEOUT_SECONDS)

        result = method(
            *inputs,
            budget_cap,
            deadline=stop,
            **kwargs,
        )

        if not isinstance(result, dict):
            raise RuntimeError(
                "Executed solver returned no result dictionary."
            )

        return result

    # -----------------------------------------------------------------------
    # Shared CSP feasibility preprocessing
    # -----------------------------------------------------------------------

    csp = execute(solve_csp_backtracking)

    if csp is None:
        return skip_all("TIMEOUT", "skipped_overall_deadline")

    seed_cost = _checked_cost(
        csp,
        services,
        catalog,
        budget_cap,
    )

    csp_ms = _duration(csp["execution_time_ms"])
    seed = deepcopy(csp["assignment"])

    if csp["status"] == "INFEASIBLE":
        return skip_all("INFEASIBLE", "csp_proven_infeasible")

    # -----------------------------------------------------------------------
    # Independent search executions
    # -----------------------------------------------------------------------

    for name, method in methods:
        kwargs = {}

        # Hill Climbing requires a complete validated CSP allocation.
        # Prevent it from invoking CSP again after shared preprocessing.
        if name == "Hill Climbing" and seed is None:
            comparison.append(
                _row(name, "TIMEOUT", "skipped_no_csp_seed")
            )
            continue

        # A* receives an optional incumbent. Hill Climbing receives its seed.
        # Greedy always searches independently from the empty assignment.
        if name in ("A* Search", "Hill Climbing") and seed is not None:
            kwargs["initial_assignment"] = deepcopy(seed)

        result = execute(method, **kwargs)

        if result is None:
            comparison.append(
                _row(name, "TIMEOUT", "skipped_overall_deadline")
            )
            continue

        cents = _checked_cost(
            result,
            services,
            catalog,
            budget_cap,
        )

        row = _row(
            name,
            result["status"],
            result["termination_reason"],
            result=result,
            cents=cents,
            csp_ms=csp_ms,
        )

        comparison.append(row)

        if cents is not None:
            if row["solution_source"] in ("csp_fallback", "csp_seed"):
                if result["assignment"] != seed:
                    raise RuntimeError(
                        "Reported CSP provenance conflicts with the seed."
                    )

            # Keep the full validated allocation internally while exposing
            # only the assignment-free projection in comparison.
            candidates.append(
                {
                    **deepcopy(result),
                    **row,
                }
            )

    # -----------------------------------------------------------------------
    # Cross-algorithm consistency and winner selection
    # -----------------------------------------------------------------------

    proven_infeasible = any(
        row["status"] == "INFEASIBLE"
        for row in comparison
    )

    if proven_infeasible and (seed is not None or candidates):
        raise RuntimeError(
            "An infeasibility proof contradicts a validated plan."
        )

    best = min(candidates, key=_rank, default=None)

    # Preserve a verified CSP allocation when searches supply no usable plan
    # or only more expensive plans. No search runtime is attributed to CSP.
    if seed is not None and (
        best is None or seed_cost < best["total_monthly_cost"]
    ):
        fallback = _row(
            _CSP_LABEL,
            "FEASIBLE",
            "csp_fallback",
            result={
                "solution_source": "csp_fallback",
                "nodes_explored": csp["nodes_explored"],
            },
            cents=seed_cost,
            csp_ms=csp_ms,
        )

        fallback["assignment"] = seed
        fallback["end_to_end_ms"] = csp_ms

        return response(fallback)

    if best is not None:
        # A* can certify its CSP incumbent. Preserve that certification and
        # distinguish the origin of the allocation from the proving search.
        unchanged_cutoff = (
            best["solution_source"] == "csp_seed"
            and best["termination_reason"] in (
                "time_limit",
                "max_iterations",
            )
        )

        if best["solution_source"] == "csp_fallback" or unchanged_cutoff:
            best["algorithm"] = _CSP_LABEL
            best["solution_source"] = "csp_fallback"

    return response(best)


if __name__ == "__main__":
    # Run from the project root with python -m search_engine.benchmark

    import json
    from statistics import median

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
            ("s1", "us-east", 1, "2.00"),
            ("s2", "eu-west", 2, "3.00"),
            ("s3", "ap-south", 3, "9.01"),
        )
    ]

    budget = 1500

    fixture = {
        "services": workloads,
        "catalog": servers,
        "budget_cap": budget,
    }

    # Serialize the fixture once and reconstruct identical independent inputs
    # for every measured execution.
    inputs = json.dumps(
        fixture,
        sort_keys=True,
        allow_nan=False,
    )

    print("Identical inputs for warm-up and five measured runs (budget in cents)")
    print(inputs)

    def repeat():
        report = run_benchmark(**json.loads(inputs))

        # Reject non-JSON-safe benchmark results.
        json.dumps(report, allow_nan=False)

        return report["comparison"]

    def display(value, digits=None):
        if value is None:
            return "N/A"

        return str(value) if digits is None else f"{value:.{digits}f}"

    def median_ms(rows, key):
        times = [
            row[key]
            for row in rows
            if row[key] is not None
        ]

        return display(median(times), 4) if times else "N/A"

    # Exclude the warm-up execution from all reported measurements.
    repeat()

    runs = [repeat() for _ in range(5)]

    layout = (
        "{:>3}  {:<18} {:<10} {:>7} {:>11} "
        "{:>6} {:>5} {:>9} {:>5}  {:<14} {}"
    )

    print(
        layout.format(
            "Run",
            "Algorithm",
            "Status",
            "USD",
            "Runtime ms",
            "Nodes",
            "Iters",
            "Neighbors",
            "Viol",
            "Source",
            "Termination",
        )
    )

    for index, rows in enumerate(runs, 1):
        for row in rows:
            print(
                layout.format(
                    index,
                    row["algorithm"],
                    row["status"],
                    display(row["total_cost"], 2),
                    display(row["runtime_ms"], 4),
                    display(row["nodes_explored"]),
                    display(row["iterations"]),
                    display(row["evaluated_neighbors"]),
                    display(row["violations"]),
                    row["solution_source"],
                    row["termination_reason"],
                )
            )

    print("\nMedian measured times (ms), excluding skipped runs")

    summary = "{:<18} {:>12} {:>12} {:>12}"

    print(
        summary.format(
            "Algorithm",
            "CSP",
            "Search",
            "End-to-end",
        )
    )

    for group in zip(*runs):
        print(
            summary.format(
                group[0]["algorithm"],
                median_ms(group, "csp_preprocessing_ms"),
                median_ms(group, "execution_time_ms"),
                median_ms(group, "end_to_end_ms"),
            )
        )