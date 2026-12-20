"""Thread-safe, stateless SWI-Prolog integration for CloudOptima.

Run the self-test from the project root with:

    python -m expert_system.prolog_interface
"""

from __future__ import annotations

import json
import math
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


RULES_PATH = Path(__file__).resolve().parent / "rules.pl"

_VALID_TYPES = frozenset({"database", "api", "etl_batch", "frontend"})
_VALID_TRAFFIC = frozenset({"high", "medium", "low"})
_VALID_UPTIME = frozenset({"critical", "standard", "flexible"})

_VALID_TIERS = frozenset(
    {
        "general_purpose",
        "memory_optimized",
        "dedicated",
        "spot",
    }
)

_VALID_INPUT_ATOMS = _VALID_TYPES | _VALID_TRAFFIC | _VALID_UPTIME

_ENUM_ALLOWLISTS = {
    "type": _VALID_TYPES,
    "traffic": _VALID_TRAFFIC,
    "uptime": _VALID_UPTIME,
}

_NUMERIC_PATTERN = re.compile(
    r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
)

_INSTALLATION_GUIDANCE = (
    "Install SWI-Prolog and pyswip, ensure the SWI-Prolog bin directory "
    "is available on PATH, and verify that Python and SWI-Prolog use "
    "compatible architectures. Restart the application after updating PATH."
)


# All native Prolog operations belong to one dedicated worker thread.
# Thread-local storage prevents accidental singleton access from callers.
_worker_state = threading.local()


def _initialize_worker() -> None:
    """Mark the dedicated worker without importing or initializing pyswip."""
    _worker_state.is_prolog_worker = True
    _worker_state.prolog = None


_executor = ThreadPoolExecutor(
    max_workers=1,
    thread_name_prefix="cloudoptima-prolog",
    initializer=_initialize_worker,
)


def _require_worker() -> None:
    """Reject native Prolog access outside the dedicated worker."""
    if not getattr(_worker_state, "is_prolog_worker", False):
        raise RuntimeError(
            "SWI-Prolog operations must execute on the dedicated Prolog worker."
        )


def _get_prolog() -> Any:
    """Lazily initialize and return the worker-owned Prolog singleton."""
    _require_worker()

    if _worker_state.prolog is not None:
        return _worker_state.prolog

    if not RULES_PATH.is_file():
        raise RuntimeError(
            f"CloudOptima Prolog knowledge base was not found at "
            f"'{RULES_PATH}'. Ensure expert_system/rules.pl exists."
        )

    try:
        from pyswip import Prolog

        prolog = Prolog()
    except (Exception, SystemExit) as exc:
        raise RuntimeError(
            f"Unable to initialize the SWI-Prolog runtime. "
            f"{_INSTALLATION_GUIDANCE} Original error: {exc}"
        ) from exc

    try:
        consult_result = prolog.consult(RULES_PATH.as_posix())

        if consult_result is False:
            raise RuntimeError("SWI-Prolog returned an unsuccessful consultation.")
    except (Exception, SystemExit) as exc:
        raise RuntimeError(
            f"Unable to consult the Prolog knowledge base at '{RULES_PATH}'. "
            f"Check file permissions, Prolog syntax and predicate definitions. "
            f"{_INSTALLATION_GUIDANCE} Original error: {exc}"
        ) from exc

    # Publish the singleton only after successful initialization and consultation.
    _worker_state.prolog = prolog
    return prolog


def _to_atom(value: str) -> str:
    """Normalize and quote an explicitly permitted Prolog input atom."""
    if not isinstance(value, str):
        raise ValueError("Prolog enum inputs must be strings.")

    normalized = value.strip().lower()
    normalized = re.sub(r" +", "_", normalized)
    normalized = normalized.replace("-", "_")

    if normalized not in _VALID_INPUT_ATOMS:
        raise ValueError(f"Unsupported Prolog input atom: {value!r}.")

    # Every accepted atom originates from the fixed allowlist.
    return f"'{normalized}'"


def _validated_atom(value: str, field: str) -> str:
    """Validate an atom against its specific CSV field allowlist."""
    allowed = _ENUM_ALLOWLISTS[field]
    quoted_atom = _to_atom(value)

    if quoted_atom[1:-1] not in allowed:
        raise ValueError(
            f"Invalid {field} value {value!r}. "
            f"Expected one of {', '.join(sorted(allowed))}."
        )

    return quoted_atom


def _numeric_literal(
    value: Any,
    field: str,
    *,
    minimum: int,
    maximum: int | None = None,
    exclusive_minimum: bool = False,
) -> str:
    """Validate a finite numeric input and produce a safe Prolog literal."""
    if isinstance(value, bool) or not isinstance(
        value, (int, float, Decimal, str)
    ):
        raise ValueError(f"{field} must be a finite numeric value.")

    raw = str(value).strip()

    if not _NUMERIC_PATTERN.fullmatch(raw):
        raise ValueError(f"{field} must be a valid finite number.")

    try:
        number = Decimal(raw)
    except (InvalidOperation, ValueError, OverflowError) as exc:
        raise ValueError(f"{field} must be a valid finite number.") from exc

    if not number.is_finite():
        raise ValueError(f"{field} must be finite.")

    if exclusive_minimum:
        if number <= minimum:
            raise ValueError(f"{field} must be greater than {minimum}.")
    elif number < minimum:
        raise ValueError(f"{field} must be at least {minimum}.")

    if maximum is not None and number > maximum:
        raise ValueError(f"{field} must not exceed {maximum}.")

    if number.is_zero():
        return "0"

    try:
        float_value = float(number)
    except (ValueError, OverflowError) as exc:
        raise ValueError(
            f"{field} is outside the supported numeric range."
        ) from exc

    if not math.isfinite(float_value) or float_value == 0.0:
        raise ValueError(f"{field} is outside the supported numeric range.")

    # Preserve exact integer inputs and generate numeric syntax exclusively
    # from validated numbers. Never interpolate the original input text.
    if number == number.to_integral_value():
        return str(int(number))

    # Reject values whose conversion would change an eligibility or warning
    # threshold comparison in SWI-Prolog's floating-point arithmetic.
    thresholds = {
        "required_ram": (32,),
        "avg_cpu_utilization": (25,),
        "idle_hours_per_day": (12,),
    }

    for threshold in thresholds.get(field, ()):
        if (number < threshold) != (float_value < threshold) or (
            number > threshold
        ) != (float_value > threshold):
            raise ValueError(
                f"{field} has unsupported precision near {threshold}."
            )

    literal = repr(float_value)

    # Use an explicit decimal point in scientific notation for compatibility
    # with SWI-Prolog numeric literal parsing.
    if "e" in literal:
        mantissa, exponent = literal.split("e", 1)
        if "." not in mantissa:
            mantissa += ".0"
        literal = f"{mantissa}e{exponent}"

    return literal


def _decode_prolog_str(val) -> str:
    """Decode a ground Prolog atom, rejecting missing or unexpected values."""
    if val is None:
        raise RuntimeError("SWI-Prolog returned an unbound or missing value.")

    if not isinstance(val, (str, bytes)):
        _require_worker()

        try:
            from pyswip.easy import Atom
        except (Exception, SystemExit) as exc:
            raise RuntimeError(
                f"Unable to load the pyswip Atom type. "
                f"{_INSTALLATION_GUIDANCE} Original error: {exc}"
            ) from exc

        if not isinstance(val, Atom):
            raise RuntimeError(
                "SWI-Prolog returned an unexpected or unbound value "
                f"of type {type(val).__name__}."
            )

        try:
            val = val.value
        except Exception as exc:
            raise RuntimeError(
                "Unable to read the value of a SWI-Prolog atom."
            ) from exc

    if isinstance(val, bytes):
        try:
            val = val.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise RuntimeError(
                "SWI-Prolog returned an atom containing invalid UTF-8."
            ) from exc

    if not isinstance(val, str):
        raise RuntimeError("SWI-Prolog returned a non-text atom value.")

    if not val.strip():
        raise RuntimeError("SWI-Prolog returned an empty atom.")

    if re.fullmatch(r"_[A-Za-z0-9_]*", val):
        raise RuntimeError("SWI-Prolog returned an unbound variable.")

    return val


def _run_query(
    prolog: Any,
    query_text: str,
    output_fields: tuple[str, ...],
) -> list[dict[str, str]]:
    """Consume, decode and close one query before another query can start."""
    _require_worker()

    predicate = query_text.partition("(")[0]
    rows: list[dict[str, str]] = []

    try:
        query = prolog.query(query_text)

        try:
            for solution in query:
                if not isinstance(solution, dict):
                    raise RuntimeError(
                        f"{predicate} returned an unexpected solution format."
                    )

                row: dict[str, str] = {}

                for field in output_fields:
                    if field not in solution:
                        raise RuntimeError(
                            f"{predicate} did not bind the required "
                            f"output variable {field}."
                        )

                    decoded = _decode_prolog_str(solution[field])

                    if decoded == field:
                        raise RuntimeError(
                            f"{predicate} returned an unbound output "
                            f"variable {field}."
                        )

                    row[field] = decoded

                rows.append(row)
        finally:
            query.close()

    except (Exception, SystemExit) as exc:
        raise RuntimeError(
            f"SWI-Prolog query failed for predicate {predicate}. "
            f"Verify the knowledge base at '{RULES_PATH}' and its "
            f"predicate signatures. {_INSTALLATION_GUIDANCE} "
            f"Original error: {exc}"
        ) from exc

    # A successfully completed query with zero solutions is a valid result.
    return rows


def _evaluate_on_worker(
    service_name: str,
    type_atom: str,
    traffic_atom: str,
    uptime_atom: str,
    ram_literal: str,
    cpu_util_literal: str,
    idle_hours_literal: str,
) -> dict:
    """Execute both inference predicates exclusively on the Prolog worker."""
    _require_worker()
    prolog = _get_prolog()

    # Service names remain in Python and never enter a Prolog query.
    tier_query = (
        f"allowed_tier({type_atom}, {traffic_atom}, {uptime_atom}, "
        f"{ram_literal}, Tier, Reason)"
    )

    tier_rows = _run_query(
        prolog,
        tier_query,
        ("Tier", "Reason"),
    )

    allowed_tiers: list[str] = []
    reasons: list[str] = []
    warnings: list[str] = []

    seen_tiers: set[str] = set()
    seen_reasons: set[str] = set()
    seen_warnings: set[str] = set()

    for row in tier_rows:
        tier = row["Tier"]
        reason = row["Reason"]

        if tier not in _VALID_TIERS:
            raise RuntimeError(
                f"allowed_tier/6 returned an unsupported tier {tier!r}. "
                f"Check the knowledge base at '{RULES_PATH}'."
            )

        if tier not in seen_tiers:
            seen_tiers.add(tier)
            allowed_tiers.append(tier)

        if reason not in seen_reasons:
            seen_reasons.add(reason)
            reasons.append(reason)

    # The tier query has been completely consumed and closed at this point.
    warning_query = (
        f"efficiency_warning({uptime_atom}, {cpu_util_literal}, "
        f"{idle_hours_literal}, WarningMsg)"
    )

    warning_rows = _run_query(
        prolog,
        warning_query,
        ("WarningMsg",),
    )

    for row in warning_rows:
        warning = row["WarningMsg"]

        if warning not in seen_warnings:
            seen_warnings.add(warning)
            warnings.append(warning)

    return {
        "service_name": service_name,
        "allowed_tiers": allowed_tiers,
        "reasons": reasons,
        "warnings": warnings,
    }


def evaluate_service(service: dict) -> dict:
    """Evaluate one service without modifying its original fields.

    Eligibility reasons and efficiency warnings are returned independently.
    Server allocation and placement decisions belong to downstream modules.

    A successful inference may return an empty allowed_tiers list.
    Invalid inputs and integration failures raise RuntimeError.
    """
    if not isinstance(service, dict):
        raise RuntimeError("Service input must be a dictionary.")

    try:
        service_name = service["service_name"]

        if not isinstance(service_name, str) or not service_name.strip():
            raise ValueError("service_name must be a non-empty string.")

        type_atom = _validated_atom(service["type"], "type")
        traffic_atom = _validated_atom(service["traffic"], "traffic")
        uptime_atom = _validated_atom(service["uptime"], "uptime")

        ram_literal = _numeric_literal(
            service["required_ram"],
            "required_ram",
            minimum=0,
            exclusive_minimum=True,
        )

        cpu_util_literal = _numeric_literal(
            service["avg_cpu_utilization"],
            "avg_cpu_utilization",
            minimum=0,
            maximum=100,
        )

        idle_hours_literal = _numeric_literal(
            service["idle_hours_per_day"],
            "idle_hours_per_day",
            minimum=0,
            maximum=24,
        )

    except KeyError as exc:
        raise RuntimeError(
            f"Missing required service field: {exc.args[0]!r}."
        ) from exc
    except (ValueError, TypeError, OverflowError) as exc:
        raise RuntimeError(f"Invalid service input: {exc}") from exc

    arguments = (
        service_name,
        type_atom,
        traffic_atom,
        uptime_atom,
        ram_literal,
        cpu_util_literal,
        idle_hours_literal,
    )

    try:
        # Never submit recursively to the single-worker executor.
        if getattr(_worker_state, "is_prolog_worker", False):
            return _evaluate_on_worker(*arguments)

        future = _executor.submit(_evaluate_on_worker, *arguments)
        return future.result()

    except RuntimeError:
        raise
    except (Exception, SystemExit) as exc:
        raise RuntimeError(
            f"Prolog inference failed for service {service_name!r}. "
            f"{_INSTALLATION_GUIDANCE} Original error: {exc}"
        ) from exc


def evaluate_all_services(services: list[dict]) -> list[dict]:
    """Return new service dictionaries enriched with Prolog inference results.

    Input order and original fields are preserved. This function does not
    expand workloads, create replicas or mutate the supplied dictionaries.
    """
    if not isinstance(services, list):
        raise RuntimeError("Services must be provided as a list of dictionaries.")

    enriched_services: list[dict] = []

    for index, service in enumerate(services):
        try:
            inference = evaluate_service(service)
        except RuntimeError as exc:
            raise RuntimeError(
                f"Prolog evaluation failed at service index {index}: {exc}"
            ) from exc

        enriched_services.append(
            {
                **service,
                "allowed_tiers": inference["allowed_tiers"],
                "reasons": inference["reasons"],
                "warnings": inference["warnings"],
            }
        )

    return enriched_services


def check_prolog() -> bool:
    """Run a real critical-database inference and propagate bridge errors."""
    readiness_service = {
        "service_name": "PrologReadinessCheck",
        "type": "database",
        "required_cpu": 4,
        "required_ram": 64,
        "traffic": "high",
        "uptime": "critical",
        "needs_backup": False,
        "avg_cpu_utilization": 60,
        "idle_hours_per_day": 2,
    }

    result = evaluate_service(readiness_service)

    return (
        result["allowed_tiers"] == ["dedicated"]
        and bool(result["reasons"])
        and result["warnings"] == []
    )


if __name__ == "__main__":
    test_services = [
        {
            "service_name": "CriticalDatabase",
            "type": "database",
            "required_cpu": 8,
            "required_ram": 64,
            "traffic": "high",
            "uptime": "critical",
            "needs_backup": True,
            "avg_cpu_utilization": 70,
            "idle_hours_per_day": 2,
        },
        {
            "service_name": "FlexibleETL",
            "type": "etl_batch",
            "required_cpu": 4,
            "required_ram": 16,
            "traffic": "low",
            "uptime": "flexible",
            "needs_backup": False,
            "avg_cpu_utilization": 18,
            "idle_hours_per_day": 16,
        },
        {
            "service_name": "StandardAPI",
            "type": "api",
            "required_cpu": 2,
            "required_ram": 8,
            "traffic": "medium",
            "uptime": "standard",
            "needs_backup": False,
            "avg_cpu_utilization": 55,
            "idle_hours_per_day": 4,
        },
    ]

    original_services = [service.copy() for service in test_services]
    results = evaluate_all_services(test_services)

    print(json.dumps(results, indent=2, ensure_ascii=False))

    critical_db, flexible_etl, standard_api = results

    assert critical_db["allowed_tiers"] == ["dedicated"]
    assert critical_db["warnings"] == []
    assert len(critical_db["reasons"]) == 1

    assert set(flexible_etl["allowed_tiers"]) == {
        "spot",
        "general_purpose",
    }
    assert len(flexible_etl["allowed_tiers"]) == 2
    assert len(flexible_etl["reasons"]) == 2

    assert flexible_etl["warnings"] == [
        (
            "Potential over-provisioning (advisory): "
            "schedule verification required before shutdown."
        ),
        (
            "Conditional night-shutdown candidate (advisory): "
            "verify the workload schedule and dependencies before "
            "considering shutdown."
        ),
    ]

    assert standard_api["allowed_tiers"] == ["general_purpose"]
    assert standard_api["warnings"] == []
    assert len(standard_api["reasons"]) == 1

    assert test_services == original_services

    for original, enriched in zip(test_services, results):
        assert original is not enriched
        assert all(enriched[key] == value for key, value in original.items())

    # Repeat the first inference after evaluating unrelated workloads.
    repeated_result = evaluate_service(test_services[0])

    assert repeated_result == {
        "service_name": critical_db["service_name"],
        "allowed_tiers": critical_db["allowed_tiers"],
        "reasons": critical_db["reasons"],
        "warnings": critical_db["warnings"],
    }

    assert check_prolog() is True