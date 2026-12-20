"""Shared placement constraints for CloudOptima. All solver budgets are cents."""

from collections import defaultdict
from copy import deepcopy
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from math import isfinite
from time import perf_counter
from typing import NamedTuple


_REGIONS = frozenset({"us-east", "eu-west", "ap-south"})
_TIERS = frozenset({"general_purpose", "memory_optimized", "dedicated", "spot"})
_SUFFIX = "_Backup"
_LIMIT = 10


def _decimal(value, field):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field} must be numeric.") from exc

    if not number.is_finite():
        raise ValueError(f"{field} must be finite.")

    return number


def usd_to_cents(value) -> int:
    """Round nonnegative USD once. The API validates budget precision separately."""
    amount = _decimal(value, "USD amount")

    if amount < 0:
        raise ValueError("USD amount cannot be negative.")

    with localcontext() as ctx:
        ctx.prec = max(28, len(amount.as_tuple().digits))
        return int((amount * 100).to_integral_value(rounding=ROUND_HALF_UP))


def _cpu(value):
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)

    if type(value) is not int or value <= 0:
        raise ValueError("CPU counts must be positive integers.")

    return value


def _ram(value):
    ram = _decimal(value, "RAM")

    if ram <= 0:
        raise ValueError("RAM must be positive.")

    return ram


def _name(value, field):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"Invalid {field}: {value!r}.")

    return value


def _budget(budget_cap):
    if type(budget_cap) is not int or budget_cap <= 0:
        raise ValueError("budget_cap must be a positive integer in cents.")


def _service_rows(rows):
    result = {}

    for row in rows:
        if len(result) >= _LIMIT:
            raise ValueError("At most 10 variables are allowed.")

        if not isinstance(row, dict):
            raise ValueError("Expected service dictionaries.")

        key = _name(row.get("service_name"), "service_name")

        if key in result:
            raise ValueError(f"Duplicate service_name: {key}.")

        result[key] = row

    if not result:
        raise ValueError("At least one workload is required.")

    return result


def expand_services(services) -> list[dict]:
    """Copy original workloads and create at most one independent replica each."""
    originals = _service_rows(services)
    names = set(originals)

    for name, row in originals.items():
        if "replica_of" in row or name.endswith(_SUFFIX):
            raise ValueError(
                f"{name} is already expanded or uses a reserved suffix."
            )

        if type(row.get("needs_backup")) is not bool:
            raise ValueError(f"{name} requires a boolean needs_backup.")

        if row["needs_backup"]:
            backup = name + _SUFFIX

            if backup in names:
                raise ValueError(f"Replica name collision: {backup}.")

            names.add(backup)

    if len(names) > _LIMIT:
        raise ValueError("At most 10 expanded variables are allowed.")

    expanded = []

    for name, row in originals.items():
        primary = deepcopy(row)
        primary["required_cpu"] = _cpu(row.get("required_cpu"))
        primary["required_ram"] = _ram(row.get("required_ram"))
        primary["replica_of"] = None

        expanded.append(primary)

        if primary["needs_backup"]:
            replica = deepcopy(primary)

            replica.update(
                service_name=name + _SUFFIX,
                replica_of=name,
                needs_backup=False,
            )

            expanded.append(replica)

    return expanded


class _Need(NamedTuple):
    cpu: int
    ram: Decimal
    tiers: frozenset[str]
    parent: str | None


class _Server(NamedTuple):
    cpu: int
    ram: Decimal
    tier: str
    region: str
    cents: int


def _need(row):
    tiers = row.get("allowed_tiers")

    if not isinstance(tiers, list) or any(
        not isinstance(t, str) or t not in _TIERS for t in tiers
    ):
        raise ValueError("Expected a Prolog allowed_tiers list of known tiers.")

    return _Need(
        _cpu(row.get("required_cpu")),
        _ram(row.get("required_ram")),
        frozenset(tiers),
        row.get("replica_of"),
    )


def _variables(services):
    rows = _service_rows(services)
    needs = {}

    for name, row in rows.items():
        if "replica_of" not in row or type(row.get("needs_backup")) is not bool:
            raise ValueError(f"{name} must be an expanded workload.")

        needs[name] = _need(row)

    for name, need in needs.items():
        parent = need.parent

        if parent is None:
            if name.endswith(_SUFFIX):
                raise ValueError(f"Reserved primary name: {name}.")

            if rows[name]["needs_backup"] and name + _SUFFIX not in needs:
                raise ValueError(f"Missing replica for {name}.")

        elif (
            not isinstance(parent, str)
            or parent not in needs
            or name != parent + _SUFFIX
            or needs[parent].parent is not None
            or not rows[parent]["needs_backup"]
            or rows[name]["needs_backup"]
            or need._replace(parent=None) != needs[parent]
        ):
            raise ValueError(f"Invalid replica definition for {name}.")

    return needs


class _Cutoff(Exception):
    pass


def _check(deadline):
    if deadline is not None and perf_counter() >= deadline:
        raise _Cutoff("deadline_exceeded")


def _servers(catalog, deadline=None):
    servers = {}

    for row in catalog:
        _check(deadline)

        if not isinstance(row, dict):
            raise ValueError("Expected catalog dictionaries.")

        sid = _name(row.get("server_id"), "server_id")

        if sid in servers:
            raise ValueError(f"Duplicate server_id: {sid}.")

        tier = _name(row.get("tier"), "tier")
        region = _name(row.get("region"), "region")

        if tier not in _TIERS or region not in _REGIONS:
            raise ValueError(f"Invalid tier or region for {sid}.")

        cents = usd_to_cents(row.get("monthly_cost_usd"))

        if cents <= 0:
            raise ValueError(
                f"{sid} must cost at least one cent after rounding."
            )

        servers[sid] = _Server(
            _cpu(row.get("cpu_cores")),
            _ram(row.get("ram_gb")),
            tier,
            region,
            cents,
        )

    return servers


def _hosts(assignment, servers):
    if not isinstance(assignment, dict):
        raise ValueError("Expected a flat assignment dictionary.")

    hosts = defaultdict(list)

    for name, sid in assignment.items():
        _name(name, "service_name")

        if not isinstance(sid, str) or sid not in servers:
            raise ValueError(f"Unknown server ID for {name}: {sid!r}.")

        hosts[sid].append(name)

    return hosts


def _cost(hosts, servers):
    return sum(servers[sid].cents for sid in hosts)


def compute_assignment_cost(assignment, catalog) -> int:
    """Charge each distinct active server once."""
    servers = _servers(catalog)
    return _cost(_hosts(assignment, servers), servers)


def compute_effective_costs(assignment, catalog) -> dict[str, int]:
    """Split each rental for display, giving spare cents to sorted names."""
    servers = _servers(catalog)
    shares = {}

    for sid, names in _hosts(assignment, servers).items():
        base, extra = divmod(servers[sid].cents, len(names))

        for i, name in enumerate(sorted(names)):
            shares[name] = base + int(i < extra)

    return shares


def _options(need, servers, deadline=None):
    ids = []

    for sid, server in servers.items():
        _check(deadline)

        if (
            server.tier in need.tiers
            and need.cpu <= server.cpu
            and need.ram <= server.ram
        ):
            ids.append(sid)

    return sorted(ids)


def compatible_options(service, catalog) -> list[str]:
    """Return the static domain, independent of current placement or budget."""
    return _options(_need(service), _servers(catalog))


def _total_ram(names, needs):
    values = [needs[name].ram for name in names]

    # Align every decimal place and allow carry digits for up to ten workloads.
    with localcontext() as ctx:
        ctx.prec = max(v.adjusted() for v in values) - min(
            v.as_tuple().exponent for v in values
        ) + 3

        return sum(values, Decimal(0))


def _violations(assignment, needs, servers, cap, *, complete):
    """Rebuild usage and charges from the flat assignment on every check."""
    if not isinstance(assignment, dict):
        return ["Expected a flat assignment dictionary."]

    errors = []

    if complete:
        for name in sorted(needs.keys() - assignment.keys()):
            errors.append(f"Missing assignment for {name}.")

    hosts = defaultdict(list)

    for name, sid in assignment.items():
        if name not in needs:
            errors.append(f"Unknown variable {name!r}.")

        if not isinstance(sid, str) or sid not in servers:
            errors.append(f"Unknown server ID {sid!r} for {name}.")
            continue

        if name not in needs:
            continue

        hosts[sid].append(name)

        if servers[sid].tier not in needs[name].tiers:
            errors.append(
                f"{name} cannot use the {servers[sid].tier} tier on {sid}."
            )

    for sid, names in hosts.items():
        server = servers[sid]

        if server.tier == "dedicated" and len(names) > 1:
            errors.append(
                f"Dedicated server {sid} must host only one variable."
            )

        if sum(needs[n].cpu for n in names) > server.cpu:
            errors.append(f"CPU capacity exceeded on {sid}.")

        if _total_ram(names, needs) > server.ram:
            errors.append(f"RAM capacity exceeded on {sid}.")

    for name, need in needs.items():
        if need.parent is None:
            continue

        first = assignment.get(need.parent)
        second = assignment.get(name)

        if (
            isinstance(first, str)
            and first in servers
            and isinstance(second, str)
            and second in servers
            and servers[first].region == servers[second].region
        ):
            errors.append(
                f"{name} and {need.parent} must occupy different regions."
            )

    cost = _cost(hosts, servers)

    if cost > cap:
        errors.append(f"Budget exceeded: {cost} cents exceeds {cap} cents.")

    return errors


def validate_complete_assignment(
    assignment,
    services,
    catalog,
    budget_cap,
) -> list[str]:
    """Check a complete plan independently of search domains and cached state."""
    _budget(budget_cap)

    return _violations(
        assignment,
        _variables(services),
        _servers(catalog),
        budget_cap,
        complete=True,
    )


def _consistent(assignment, name, sid, needs, servers, cap):
    if (
        not isinstance(assignment, dict)
        or not isinstance(name, str)
        or name not in needs
        or name in assignment
        or not isinstance(sid, str)
        or sid not in servers
    ):
        return False

    return not _violations(
        {**assignment, name: sid},
        needs,
        servers,
        cap,
        complete=False,
    )


def is_consistent(
    assignment,
    service_name,
    server_id,
    services,
    catalog,
    budget_cap,
) -> bool:
    _budget(budget_cap)

    return _consistent(
        assignment,
        service_name,
        server_id,
        _variables(services),
        _servers(catalog),
        budget_cap,
    )


def _forward(assignment, domains, needs, servers, cap, deadline=None):
    if _violations(assignment, needs, servers, cap, complete=False):
        return None

    remaining = {}

    for name in sorted(needs):
        _check(deadline)

        if name in assignment:
            continue

        legal = set()

        for sid in domains.get(name, ()):
            _check(deadline)

            if _consistent(assignment, name, sid, needs, servers, cap):
                legal.add(sid)

        if not legal:
            return None

        remaining[name] = sorted(legal)

    return remaining


def forward_check(
    assignment,
    domains,
    services,
    catalog,
    budget_cap,
) -> dict | None:
    """Return fresh domains for unassigned variables, or None on a dead end."""
    _budget(budget_cap)

    return _forward(
        assignment,
        domains,
        _variables(services),
        _servers(catalog),
        budget_cap,
    )


def solve_csp_backtracking(
    services,
    catalog,
    budget_cap,
    *,
    deadline=None,
    max_nodes=50000,
) -> dict:
    """Find the first feasible plan using dynamic MRV and forward checking."""
    start = perf_counter()

    if deadline is None:
        deadline = start + 5.0

    if (
        isinstance(deadline, bool)
        or not isinstance(deadline, (int, float))
        or not isfinite(deadline)
    ):
        raise ValueError("deadline must be a finite absolute perf_counter time.")

    if type(max_nodes) is not int or max_nodes < 0:
        raise ValueError("max_nodes must be a nonnegative integer.")

    _budget(budget_cap)
    nodes = 0

    def result(status, reason, plan=None):
        return {
            "assignment": plan,
            "status": status,
            "termination_reason": reason,
            "nodes_explored": nodes,
            "execution_time_ms": (perf_counter() - start) * 1000,
        }

    def visit(plan, domains):
        nonlocal nodes

        _check(deadline)

        if len(plan) == len(needs):
            if not _violations(
                plan,
                needs,
                servers,
                budget_cap,
                complete=True,
            ):
                return plan

            return None

        if nodes >= max_nodes:
            raise _Cutoff("node_limit")

        nodes += 1

        # Dynamic minimum remaining values with deterministic name tie-breaking.
        name = min(domains, key=lambda n: (len(domains[n]), n))

        for sid in domains[name]:
            _check(deadline)

            # Each branch owns its assignment and newly filtered domains.
            child = {**plan, name: sid}

            reduced = _forward(
                child,
                domains,
                needs,
                servers,
                budget_cap,
                deadline,
            )

            if reduced is not None:
                solution = visit(child, reduced)

                if solution is not None:
                    return solution

        _check(deadline)
        return None

    try:
        _check(deadline)

        needs = _variables(services)
        servers = _servers(catalog, deadline)

        initial = {}

        for name, need in needs.items():
            _check(deadline)
            initial[name] = _options(need, servers, deadline)

        domains = _forward(
            {},
            initial,
            needs,
            servers,
            budget_cap,
            deadline,
        )

        _check(deadline)

        if domains is None:
            return result("INFEASIBLE", "empty_domain")

        solution = visit({}, domains)

        if solution is not None:
            return result("FEASIBLE", "solution_found", solution)

        return result("INFEASIBLE", "search_exhausted")

    except _Cutoff as stop:
        return result("TIMEOUT", str(stop))


if __name__ == "__main__":
    # Run from the project root with python -m csp_solver.constraints

    def workload(name, cpu=1, ram=1, backup=False, tier="general_purpose"):
        return {
            "service_name": name,
            "type": "database" if tier == "dedicated" else "api",
            "required_cpu": cpu,
            "required_ram": ram,
            "traffic": "medium",
            "uptime": "critical" if tier == "dedicated" else "standard",
            "needs_backup": backup,
            "avg_cpu_utilization": 50,
            "idle_hours_per_day": 2,
            "allowed_tiers": [tier],
            "reasons": ["Eligible for the selected tier."],
            "warnings": [],
        }

    def server(sid, cpu, region, tier="general_purpose"):
        return {
            "server_id": sid,
            "provider": "Example",
            "tier": tier,
            "region": region,
            "cpu_cores": cpu,
            "ram_gb": 4,
            "monthly_cost_usd": "100.01",
        }

    catalog = [
        server("s1", 2, "us-east"),
        server("s2", 3, "eu-west"),
        server("s3", 3, "us-east", "dedicated"),
    ]

    pair = expand_services([workload("a"), workload("b")])
    shared = {"b": "s1", "a": "s1"}

    # Integer-cent conversion and unique server activation.
    assert usd_to_cents("1.005") == 101
    assert compute_assignment_cost(shared, catalog) == 10001

    # Deterministic distribution of the remainder cent.
    assert compute_effective_costs(shared, catalog) == {
        "a": 5001,
        "b": 5000,
    }

    # Exact budget equality and one-cent-short infeasibility.
    assert validate_complete_assignment(shared, pair, catalog, 10001) == []

    assert (
        solve_csp_backtracking(pair, catalog, 10001)["status"]
        == "FEASIBLE"
    )

    assert (
        solve_csp_backtracking(pair, catalog, 10000)["status"]
        == "INFEASIBLE"
    )

    # CPU and RAM overflow are independently detectable.
    for field, second in (
        ("CPU", workload("b", cpu=2)),
        ("RAM", workload("b", ram=4)),
    ):
        rows = expand_services([workload("a"), second])

        errors = validate_complete_assignment(
            shared,
            rows,
            catalog,
            10001,
        )

        assert len(errors) == 1 and field in errors[0]

        assert not is_consistent(
            {"a": "s1"},
            "b",
            "s1",
            rows,
            catalog,
            10001,
        )

    # Replica separation must work in both assignment orders.
    replicas = expand_services([workload("db", backup=True)])
    regions = catalog + [server("s4", 2, "us-east")]

    for first, other in (
        ("db_Backup", "db"),
        ("db", "db_Backup"),
    ):
        assert not is_consistent(
            {first: "s1"},
            other,
            "s4",
            replicas,
            regions,
            20002,
        )

        assert is_consistent(
            {first: "s1"},
            other,
            "s2",
            replicas,
            regions,
            20002,
        )

    # Dedicated exclusivity must hold even when spare capacity exists.
    exclusive = expand_services(
        [workload(n, tier="dedicated") for n in ("a", "b")]
    )

    for first, other in (("a", "b"), ("b", "a")):
        assert not is_consistent(
            {first: "s3"},
            other,
            "s3",
            exclusive,
            catalog,
            20002,
        )

    assert (
        solve_csp_backtracking(exclusive, catalog, 20002)["status"]
        == "INFEASIBLE"
    )

    # Placing a on s1 forces both two-core jobs onto s2, which has three cores.
    # The next branch must recover s1 for b after that dead end.
    jobs = expand_services(
        [
            workload("a"),
            workload("b", 2),
            workload("c", 2),
        ]
    )

    domains = {
        row["service_name"]: compatible_options(row, catalog)
        for row in jobs
    }

    saved = deepcopy(domains)

    pruned = forward_check(
        {"a": "s1"},
        domains,
        jobs,
        catalog,
        20002,
    )

    assert pruned == {"b": ["s2"], "c": ["s2"]}

    assert (
        forward_check(
            {"a": "s1", "b": "s2"},
            pruned,
            jobs,
            catalog,
            20002,
        )
        is None
    )

    assert domains == saved

    solved = solve_csp_backtracking(jobs, catalog, 20002)

    assert solved["assignment"] == {
        "a": "s2",
        "b": "s1",
        "c": "s2",
    }

    assert not validate_complete_assignment(
        solved["assignment"],
        jobs,
        catalog,
        20002,
    )

    # Search cutoffs must remain distinct from proven infeasibility.
    assert (
        solve_csp_backtracking(
            jobs,
            catalog,
            20002,
            max_nodes=1,
        )["status"]
        == "TIMEOUT"
    )

    assert (
        solve_csp_backtracking(
            jobs,
            catalog,
            20002,
            deadline=0,
        )["status"]
        == "TIMEOUT"
    )