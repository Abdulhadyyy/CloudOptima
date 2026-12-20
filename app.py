"""Local CloudOptima API for validated, static cloud catalog snapshots."""

import csv
import io
import json
import logging
import math
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from threading import Lock
from time import perf_counter

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from csp_solver.constraints import (
    compatible_options,
    compute_assignment_cost,
    compute_effective_costs,
    expand_services,
    forward_check,
    usd_to_cents,
    validate_complete_assignment,
)
from search_engine.benchmark import run_benchmark


BASE_DIR = Path(__file__).resolve().parent
CATALOG_PATH = BASE_DIR / "data/cloud_catalog.csv"
DEMO_SERVICES_PATH = BASE_DIR / "data/sample_services.csv"

MAX_BYTES = 1024 * 1024
MAX_VARIABLES = 10
PIPELINE_SECONDS = 25.0

SERVICE_FIELDS = (
    "service_name",
    "type",
    "required_cpu",
    "required_ram",
    "traffic",
    "uptime",
    "needs_backup",
    "avg_cpu_utilization",
    "idle_hours_per_day",
)

CATALOG_FIELDS = (
    "server_id",
    "provider",
    "tier",
    "region",
    "cpu_cores",
    "ram_gb",
    "monthly_cost_usd",
)


app = FastAPI(title="CloudOptima")

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=(
        r"https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?"
    ),
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)

templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

_pipeline_lock = Lock()
_log = logging.getLogger("uvicorn.error")


# ---------------------------------------------------------------------------
# CSV parsing and structural validation
# ---------------------------------------------------------------------------

def _fields(keys, expected, where):
    if not all(isinstance(k, str) for k in keys):
        raise ValueError(f"{where} requires text field names.")

    if len(keys) != len(set(keys)):
        raise ValueError(f"{where} contains duplicate fields.")

    missing = sorted(set(expected) - set(keys))
    extra = sorted(set(keys) - set(expected))

    if missing or extra:
        raise ValueError(
            f"{where} has missing fields {missing} "
            f"and unexpected fields {extra}."
        )


def _csv_rows(data, fields, limit):
    """Parse bounded UTF-8 CSV while preserving duplicate header detection."""
    if len(data) > MAX_BYTES:
        raise ValueError("CSV exceeds the 1 MiB limit.")

    text = data.decode("utf-8-sig")

    if "\x00" in text:
        raise ValueError("CSV contains a null character.")

    reader = csv.reader(
        io.StringIO(text, newline=""),
        strict=True,
    )

    try:
        header = [key.strip() for key in next(reader, [])]

        _fields(header, fields, "CSV header")

        rows = []

        for values in reader:
            if len(rows) >= limit:
                raise ValueError(f"CSV exceeds the {limit}-row limit.")

            if (
                len(values) != len(header)
                or any(not value.strip() for value in values)
            ):
                raise ValueError(
                    f"CSV line {reader.line_num} has empty "
                    "or missing/extra fields."
                )

            rows.append(dict(zip(header, values)))

    except csv.Error as exc:
        raise ValueError(
            f"Malformed CSV near line {reader.line_num}: {exc}"
        ) from exc

    if not rows:
        raise ValueError("CSV requires at least one data row.")

    return rows


def _read(path, fields, limit):
    """Read a bounded local CSV snapshot."""
    with path.open("rb") as stream:
        return _csv_rows(
            stream.read(MAX_BYTES + 1),
            fields,
            limit,
        )


# ---------------------------------------------------------------------------
# Primitive validation and normalization
# ---------------------------------------------------------------------------

def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be nonempty text.")

    value = value.strip()

    if "\x00" in value or re.search(r"[\ud800-\udfff]", value):
        raise ValueError(f"{field} contains invalid characters.")

    return value


def _enum(value, field, choices):
    """Normalize common separators and return the canonical enum value."""
    key = re.sub(
        r" +",
        "_",
        _text(value, field).lower(),
    ).replace("-", "_")

    for choice in choices:
        if key == choice.lower().replace("-", "_"):
            return choice

    raise ValueError(
        f"{field} must be one of {', '.join(choices)}."
    )


def _number(value, field, maximum=None):
    """Parse finite decimal values while preserving exact RAM requirements."""
    if isinstance(value, bool) or not isinstance(
        value,
        (str, int, float, Decimal),
    ):
        raise ValueError(f"{field} must be numeric.")

    raw = str(value).strip()

    if not re.fullmatch(
        r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?",
        raw,
    ):
        raise ValueError(f"{field} requires a finite number.")

    try:
        number = Decimal(raw)
        converted = float(number)

    except (InvalidOperation, OverflowError, ValueError) as exc:
        raise ValueError(f"Invalid number for {field}.") from exc

    if (
        not number.is_finite()
        or not math.isfinite(converted)
        or (number and not converted)
    ):
        raise ValueError(
            f"{field} is outside the supported finite numeric range."
        )

    if maximum is None:
        if number <= 0:
            raise ValueError(f"{field} must be positive.")

    elif not 0 <= number <= maximum:
        raise ValueError(
            f"{field} must be between 0 and {maximum}."
        )

    # Reject precision loss that would change a Prolog threshold comparison.
    threshold = {
        "required_ram": 32,
        "avg_cpu_utilization": 25,
        "idle_hours_per_day": 12,
    }.get(field)

    if (
        threshold is not None
        and converted == threshold
        and number != threshold
    ):
        raise ValueError(
            f"{field} has unsupported precision near {threshold}."
        )

    return number


def _cpu(value, field):
    if isinstance(value, str) and re.fullmatch(
        r"[0-9]+",
        value.strip(),
    ):
        value = int(value.strip())

    if type(value) is not int or value <= 0:
        raise ValueError(f"{field} must be a positive integer.")

    return value


def _boolean(value):
    """Explicitly parse supported boolean representations."""
    if isinstance(value, bool):
        return value

    if type(value) is int and value in (0, 1):
        return value == 1

    if isinstance(value, str):
        key = value.strip().lower()

        if key in ("true", "yes", "1"):
            return True

        if key in ("false", "no", "0"):
            return False

    raise ValueError(
        "needs_backup must be true/false, yes/no or 1/0."
    )


def _rows(rows, fields):
    """Validate exact row keys and normalized unique identifiers."""
    if not isinstance(rows, list) or not rows:
        raise ValueError("Expected a nonempty list of rows.")

    seen = set()
    identifier = fields[0]

    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValueError(f"Row {index} must be an object.")

        _fields(row, fields, f"Row {index}")

        name = _text(row[identifier], identifier)

        if name in seen:
            raise ValueError(
                f"Duplicate {identifier} at row {index}: {name}."
            )

        seen.add(name)

        yield name, row


# ---------------------------------------------------------------------------
# Service and catalog validation
# ---------------------------------------------------------------------------

def _services(rows):
    """Validate original workloads before Prolog enrichment and expansion."""
    clean = []
    count = 0

    for name, row in _rows(rows, SERVICE_FIELDS):
        if name.endswith("_Backup"):
            raise ValueError(
                f"{name} uses the reserved _Backup suffix."
            )

        backup = _boolean(row["needs_backup"])
        count += 1 + int(backup)

        if count > MAX_VARIABLES:
            raise ValueError(
                "At most 10 services including backups are allowed."
            )

        clean.append(
            {
                "service_name": name,
                "type": _enum(
                    row["type"],
                    "type",
                    ("database", "api", "etl_batch", "frontend"),
                ),
                "required_cpu": _cpu(
                    row["required_cpu"],
                    "required_cpu",
                ),
                "required_ram": _number(
                    row["required_ram"],
                    "required_ram",
                ),
                "traffic": _enum(
                    row["traffic"],
                    "traffic",
                    ("high", "medium", "low"),
                ),
                "uptime": _enum(
                    row["uptime"],
                    "uptime",
                    ("critical", "standard", "flexible"),
                ),
                "needs_backup": backup,
                "avg_cpu_utilization": _number(
                    row["avg_cpu_utilization"],
                    "avg_cpu_utilization",
                    100,
                ),
                "idle_hours_per_day": _number(
                    row["idle_hours_per_day"],
                    "idle_hours_per_day",
                    24,
                ),
            }
        )

    return clean


def _catalog(source):
    """Load and validate one independent static catalog snapshot."""
    try:
        rows = (
            _read(source, CATALOG_FIELDS, 15)
            if isinstance(source, Path)
            else source
        )

        clean = []

        for sid, row in _rows(rows, CATALOG_FIELDS):
            cents = usd_to_cents(
                _number(
                    row["monthly_cost_usd"],
                    "monthly_cost_usd",
                )
            )

            if cents <= 0:
                raise ValueError(
                    f"{sid} has a rental below one rounded cent."
                )

            clean.append(
                {
                    "server_id": sid,
                    "provider": _enum(
                        row["provider"],
                        "provider",
                        ("AWS", "GCP", "Azure"),
                    ),
                    "tier": _enum(
                        row["tier"],
                        "tier",
                        (
                            "dedicated",
                            "general_purpose",
                            "memory_optimized",
                            "spot",
                        ),
                    ),
                    "region": _enum(
                        row["region"],
                        "region",
                        ("us-east", "eu-west", "ap-south"),
                    ),
                    "cpu_cores": _cpu(
                        row["cpu_cores"],
                        "cpu_cores",
                    ),
                    "ram_gb": _number(
                        row["ram_gb"],
                        "ram_gb",
                    ),
                    "monthly_cost_usd": Decimal(
                        f"{cents // 100}.{cents % 100:02d}"
                    ),
                }
            )

        return clean

    except (OSError, ValueError, ArithmeticError) as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Static catalog unavailable: {exc}",
        ) from exc


def _wire_rows(rows):
    """Convert normalized Decimal fields to JSON-safe numeric values."""
    return [
        {
            key: float(value) if isinstance(value, Decimal) else value
            for key, value in row.items()
        }
        for row in rows
    ]


# ---------------------------------------------------------------------------
# Prolog integration
# ---------------------------------------------------------------------------

def _prolog(services=None):
    """Delegate all native Prolog operations to the existing bridge."""
    try:
        from expert_system.prolog_interface import (
            check_prolog,
            evaluate_all_services,
        )

        if services is None:
            if not check_prolog():
                raise RuntimeError(
                    "Critical database readiness check failed."
                )

            return True

        return evaluate_all_services(services)

    except (ImportError, OSError, RuntimeError) as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Prolog unavailable: {exc}",
        ) from exc


# ---------------------------------------------------------------------------
# Deterministic non-sharing baseline
# ---------------------------------------------------------------------------

def _baseline(services, catalog, deadline):
    """Find the first valid non-sharing allocation within the remaining time.

    Every expanded variable requires a distinct rentable server. The ceiling
    equals the sum of all catalog rentals, allowing this reference allocation
    to exceed the user budget while retaining shared placement constraints.

    A missing baseline or interrupted search returns None.
    """
    if len(services) > len(catalog) or perf_counter() >= deadline:
        return None

    ceiling = sum(
        usd_to_cents(row["monthly_cost_usd"])
        for row in catalog
    )

    domains = {}

    for service in services:
        if perf_counter() >= deadline:
            return None

        domains[service["service_name"]] = compatible_options(
            service,
            catalog,
        )

    nodes = 0

    def visit(plan, remaining):
        nonlocal nodes

        if perf_counter() >= deadline or nodes >= 50000:
            return None

        if len(plan) == len(services):
            errors = validate_complete_assignment(
                plan,
                services,
                catalog,
                ceiling,
            )

            if errors:
                raise RuntimeError(
                    "Invalid baseline: " + " | ".join(errors)
                )

            return compute_assignment_cost(plan, catalog)

        nodes += 1

        used = set(plan.values())

        # Non-sharing is the additional baseline restriction.
        unused = {
            name: [
                sid for sid in options
                if sid not in used
            ]
            for name, options in remaining.items()
            if name not in plan
        }

        legal = forward_check(
            plan,
            unused,
            services,
            catalog,
            ceiling,
        )

        if legal is None:
            return None

        name = min(
            legal,
            key=lambda key: (len(legal[key]), key),
        )

        for sid in sorted(legal[name]):
            if perf_counter() >= deadline or nodes >= 50000:
                break

            cost = visit(
                {**plan, name: sid},
                legal,
            )

            if cost is not None:
                return cost

        return None

    cost = visit({}, domains)

    return cost if perf_counter() < deadline else None


# ---------------------------------------------------------------------------
# Allocation presentation and billing reconciliation
# ---------------------------------------------------------------------------

def _allocations(services, catalog, plan, total, logs):
    """Create flat allocation rows with deterministic effective cost shares."""
    servers = {
        row["server_id"]: row
        for row in catalog
    }

    shares = compute_effective_costs(plan, catalog)
    rows = []

    for service in services:
        name = service["service_name"]
        sid = plan[name]
        server = servers[sid]

        rows.append(
            {
                "service_name": name,
                "replica_of": service["replica_of"],
                "type": service["type"],
                "server_id": sid,
                "provider": server["provider"],
                "tier": server["tier"],
                "region": server["region"],
                "effective_cost": shares[name],
                "shared_with": sorted(
                    other_name
                    for other_name, host in plan.items()
                    if host == sid and other_name != name
                ),
            }
        )

        logs.append(
            f"{name} was assigned to {sid} "
            f"({server['tier']}, {server['region']})."
        )

    if sum(row["effective_cost"] for row in rows) != total:
        raise RuntimeError(
            "Allocation shares do not reconcile with active rentals."
        )

    return rows


# ---------------------------------------------------------------------------
# Shared optimization pipeline
# ---------------------------------------------------------------------------

def _solve(originals, catalog, cap, deadline):
    """Run inference, expansion, benchmarking, validation and billing."""
    logs = []
    warnings = []

    # UI mock/README unit contract:
    # budget_cap, total_cost and comparison.total_cost are USD.
    # total_monthly_cost, naive_baseline_cost, estimated_savings and
    # effective_cost are integer cents. Missing amounts remain JSON null.

    output = {
        "status": "TIMEOUT",
        "termination_reason": "time_limit",
        "solution_source": "none",
        "feasible": False,
        "budget_cap": cap / 100,
        "best_algorithm": "None",
        "algorithm": "None",
        "total_cost": None,
        "total_monthly_cost": None,
        "naive_baseline_cost": None,
        "estimated_savings": None,
        "violations": None,
        "allocations": [],
        "prolog_logs": logs,
        "warnings": warnings,
        "comparison": [],
    }

    if perf_counter() >= deadline:
        return output

    # Evaluate original workloads exactly once through the stateless bridge.
    enriched = _prolog(originals)

    if (
        [service["service_name"] for service in enriched]
        != [service["service_name"] for service in originals]
    ):
        raise RuntimeError("Prolog changed the workload list.")

    for row in enriched:
        name = row["service_name"]
        tiers = ", ".join(row["allowed_tiers"]) or "none"

        logs.append(
            f"{name} has the following eligible tiers: {tiers}."
        )

        logs.extend(
            f"{name}: {reason}"
            for reason in row["reasons"]
        )

        warnings.extend(
            f"{name}: {warning}"
            for warning in row["warnings"]
        )

    if perf_counter() >= deadline:
        return output

    # Replica expansion occurs exactly once before all solver invocations.
    expanded = expand_services(enriched)

    # The benchmark owns CSP preprocessing and all three search executions.
    # Passing the original deadline also handles expiration during expansion.
    report = run_benchmark(
        expanded,
        catalog,
        cap,
        deadline=deadline,
    )

    rows = report["comparison"]
    output["comparison"] = rows

    best = report["best_plan"]

    proof = next(
        (
            row
            for row in rows
            if row["status"] == "INFEASIBLE"
        ),
        None,
    )

    if best is None:
        if any(row["feasible"] for row in rows):
            raise RuntimeError(
                "Benchmark omitted a feasible plan."
            )

        if proof is not None:
            output.update(
                status="INFEASIBLE",
                termination_reason=proof["termination_reason"],
            )

        elif rows:
            output["termination_reason"] = rows[0]["termination_reason"]

        return output

    if proof is not None or best["status"] not in ("FEASIBLE", "OPTIMAL"):
        raise RuntimeError(
            "Inconsistent benchmark status for selected plan."
        )

    plan = best["assignment"]

    # Independently validate the selected complete assignment at the API edge.
    errors = validate_complete_assignment(
        plan,
        expanded,
        catalog,
        cap,
    )

    if errors:
        raise RuntimeError(
            "Invalid selected allocation: " + " | ".join(errors)
        )

    total = compute_assignment_cost(plan, catalog)

    if total != best["total_monthly_cost"]:
        raise RuntimeError(
            "Selected plan cost does not match active rentals."
        )

    # A CSP incumbent may be certified by A* through a valid bound proof.
    # Preserve its actual provenance and require the matching certificate.
    if best["status"] == "OPTIMAL" and not any(
        row["algorithm"] == "A* Search"
        and row["status"] == "OPTIMAL"
        and row["total_monthly_cost"] == total
        and row["solution_source"] == best["solution_source"]
        and row["termination_reason"] in ("goal_popped", "bound_proven")
        for row in rows
    ):
        raise RuntimeError(
            "Selected plan lacks its A* optimality certificate."
        )

    output.update(
        status=best["status"],
        termination_reason=best["termination_reason"],
        solution_source=best["solution_source"],
        feasible=True,
        best_algorithm=report["best_algorithm"],
        algorithm=report["best_algorithm"],
        total_cost=total / 100,
        total_monthly_cost=total,
        violations=len(errors),
        allocations=_allocations(
            expanded,
            catalog,
            plan,
            total,
            logs,
        ),
    )

    # The reference allocation is independent of the selected search result.
    baseline = (
        _baseline(expanded, catalog, deadline)
        if perf_counter() < deadline
        else None
    )

    if baseline is not None:
        output["naive_baseline_cost"] = baseline

        # Preserve negative savings when the deterministic baseline is cheaper.
        output["estimated_savings"] = baseline - total

        if baseline > cap:
            warnings.append(
                "The non-sharing baseline exceeds the user budget."
            )

    else:
        warnings.append(
            "No non-sharing baseline was available within the search limits."
        )

    return output


def execute_pipeline(services, catalog, budget):
    """Serialize validation, inference, optimization and baseline billing."""
    with _pipeline_lock:
        start = perf_counter()

        try:
            try:
                amount = _number(budget, "budget")

                if amount.as_tuple().exponent < -2:
                    raise ValueError(
                        "Budget must have at most two decimal places in USD."
                    )

                # Convert the user budget exactly once at the API boundary.
                cap = usd_to_cents(amount)

            except (ValueError, ArithmeticError) as exc:
                raise HTTPException(
                    status_code=422,
                    detail=str(exc),
                ) from exc

            demo = isinstance(services, Path)

            try:
                rows = (
                    _read(
                        services,
                        SERVICE_FIELDS,
                        MAX_VARIABLES,
                    )
                    if demo
                    else services
                )

                originals = _services(rows)

            except (OSError, ValueError) as exc:
                if demo:
                    raise HTTPException(
                        status_code=503,
                        detail=f"Demo data unavailable: {exc}",
                    ) from exc

                raise HTTPException(
                    status_code=422,
                    detail=str(exc),
                ) from exc

            snapshot = _catalog(catalog)

            result = _solve(
                originals,
                snapshot,
                cap,
                start + PIPELINE_SECONDS,
            )

            if demo:
                result["services"] = _wire_rows(originals)

            # Reject accidental Decimal, NaN, infinity or non-JSON structures.
            json.dumps(result, allow_nan=False)

            return result

        except HTTPException:
            raise

        except Exception as exc:
            _log.exception("CloudOptima optimization failed")

            raise HTTPException(
                status_code=500,
                detail="Internal optimization failure. Check server logs.",
            ) from exc

        finally:
            _log.info(
                "CloudOptima pipeline elapsed %.3f ms",
                (perf_counter() - start) * 1000,
            )


# ---------------------------------------------------------------------------
# Asynchronous request parsing
# ---------------------------------------------------------------------------

def _json_object(pairs):
    """Reject duplicate JSON object keys before dictionary construction."""
    obj = {}

    for key, value in pairs:
        if re.search(r"[\ud800-\udfff]", key):
            raise ValueError(
                "Invalid Unicode in a JSON field name."
            )

        if key in obj:
            raise ValueError(
                f"Duplicate JSON key: {key}."
            )

        obj[key] = value

    return obj


def _reject_constant(value):
    raise ValueError(
        f"Nonfinite JSON number {value} is not allowed."
    )


def _decode_json(body):
    data = json.loads(
        body.decode("utf-8-sig"),
        parse_float=Decimal,
        parse_constant=_reject_constant,
        object_pairs_hook=_json_object,
    )

    if not isinstance(data, dict):
        raise ValueError(
            "Expected a JSON object containing budget and services."
        )

    _fields(
        data,
        ("budget", "services"),
        "JSON request",
    )

    if type(data["budget"]) not in (int, Decimal):
        raise ValueError(
            "JSON budget must be a USD number."
        )

    return data["services"], data["budget"]


async def _request_data(request: Request):
    """Dispatch JSON and multipart input through one bounded dependency."""
    media = (
        request.headers.get("content-type", "")
        .split(";", 1)[0]
        .strip()
        .lower()
    )

    if media not in ("application/json", "multipart/form-data"):
        raise HTTPException(
            status_code=400,
            detail="Use application/json or multipart/form-data.",
        )

    # Bound streamed requests too. Multipart framing has a separate allowance.
    remaining = MAX_BYTES + (
        65536 if media == "multipart/form-data" else 0
    )

    async def receive():
        nonlocal remaining

        message = await request.receive()
        remaining -= len(message.get("body", b""))

        if remaining < 0:
            raise HTTPException(
                status_code=400,
                detail="Request exceeds the 1 MiB payload limit.",
            )

        return message

    bounded = Request(
        request.scope,
        receive=receive,
    )

    try:
        if media == "application/json":
            body = await bounded.body()

            return await run_in_threadpool(
                _decode_json,
                body,
            )

        async with bounded.form(
            max_files=1,
            max_fields=1,
        ) as form:
            upload = form.get("file")
            budget = form.get("budget")

            if not isinstance(upload, UploadFile) or not upload.filename:
                raise HTTPException(
                    status_code=422,
                    detail="Provide a CSV upload in the file field.",
                )

            if not isinstance(budget, str) or not budget.strip():
                raise HTTPException(
                    status_code=422,
                    detail="Provide a USD budget field.",
                )

            content = await upload.read(MAX_BYTES + 1)

        rows = await run_in_threadpool(
            _csv_rows,
            content,
            SERVICE_FIELDS,
            MAX_VARIABLES,
        )

        return rows, budget

    except UnicodeDecodeError as exc:
        raise HTTPException(
            status_code=400,
            detail="Use UTF-8 encoded JSON or CSV.",
        ) from exc

    except (ValueError, InvalidOperation, RecursionError) as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid request body: {exc}",
        ) from exc


# ---------------------------------------------------------------------------
# Exact application routes
# ---------------------------------------------------------------------------

@app.get("/")
def index(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"request": request},
    )


@app.get("/health")
def health():
    """Check the static catalog and perform real Prolog inference."""
    catalog = _catalog(CATALOG_PATH)

    return {
        "status": "ok",
        "app": True,
        "prolog": _prolog(),
        "catalog": True,
        "catalog_rows": len(catalog),
    }


@app.get("/catalog")
def get_catalog():
    """Return validated static catalog rows with monthly rentals in USD."""
    return _wire_rows(_catalog(CATALOG_PATH))


@app.get("/demo")
def demo(budget: str = "500.0"):
    """Optimize the bundled workloads and include original rows for UI prefill."""
    return execute_pipeline(
        DEMO_SERVICES_PATH,
        CATALOG_PATH,
        budget,
    )


@app.post(
    "/optimize",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["budget", "services"],
                        "properties": {
                            "budget": {
                                "type": "number",
                                "description": "USD, at most two decimals",
                            },
                            "services": {
                                "type": "array",
                                "items": {"type": "object"},
                            },
                        },
                    },
                },
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["budget", "file"],
                        "properties": {
                            "budget": {
                                "type": "number",
                                "description": "USD, at most two decimals",
                            },
                            "file": {
                                "type": "string",
                                "format": "binary",
                            },
                        },
                    },
                },
            },
        },
    },
)
def optimize(payload=Depends(_request_data)):
    """Optimize JSON workloads or an uploaded CSV using the shared pipeline."""
    services, budget = payload

    return execute_pipeline(
        services,
        CATALOG_PATH,
        budget,
    )


# uvicorn app:app --reload
# http://127.0.0.1:8000/docs