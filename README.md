# CloudOptima
**AI-Driven Multi-Cloud FinOps & Resource Allocation Engine** — Air University Karachi, Introduction to AI Lab (CLO1, CLO2)

## Overview
CloudOptima assigns workloads (databases, APIs, ETL jobs, frontends) to cloud servers so that monthly cost is minimised while avoiding crashes and budget overruns.

Pipeline: `CSV + Budget -> FastAPI -> Prolog Expert System -> CSP Solver -> Search (A*, Greedy, Hill Climbing) -> Dashboard`

- **SWI-Prolog Expert System:** allowed tiers, Spot ban on critical databases, plain-English justifications, idle/night-shutdown warnings.
- **CSP Solver:** Backtracking + Forward Checking (CPU/RAM capacity, backup in different region, budget cap).
- **Search:** A* (admissible heuristic), Greedy Best-First, Hill Climbing, compared in `benchmark.py`.
- **Frontend:** FastAPI + Tailwind CSS + Chart.js dashboard.

## Repository Structure
```
data/            cloud_catalog.csv, sample_services.csv, live_pricing_source.md
expert_system/   rules.pl, prolog_interface.py
csp_solver/      constraints.py
search_engine/   astar.py, greedy.py, hill_climbing.py, benchmark.py
templates/       index.html
docs/            flowchart.png, screenshots
app.py           FastAPI backend
requirements.txt
```

## Setup
1. Install **SWI-Prolog** (https://www.swi-prolog.org/Download.html) and add it to PATH.
2. `git clone <repo-url> && cd CloudOptima`
3. `python -m venv .venv` and activate it
4. `pip install -r requirements.txt` (includes `pyswip`)
5. `uvicorn app:app --reload` then open http://127.0.0.1:8000 (API docs at `/docs`)

## Data
Prices = real AWS on-demand hourly rate x 730. See `data/live_pricing_source.md` for URLs and instance types.

## Team
| Member | Roll No | Role |
|---|---|---|
| Muhammad Ubaid Arif | 2540210 | Cloud pricing research, datasets & documentation |
| Abdul Hadi | 2540000 | Core AI engines, Prolog bridge & FastAPI backend |
| Umer Waseem | 2540203 | Frontend dashboard, visuals & final report |

## Canonical Data Contract (DRAFT - Abdul Hadi must confirm before coding)
- **Money:** `monthly_cost_usd` in CSV and in all API responses is **USD with 2 decimals** (e.g. `140.16`). Internally the backend may convert to **integer cents** (14016) to avoid float errors in A*/CSP, but must convert back to USD before returning JSON. Keys ending `_usd` are USD; keys ending `_cents` are integer cents. Never mix them.
- **Booleans:** `needs_backup` in `sample_services.csv` is strictly `true` / `false`.
- **Backup rows:** the backend derives `<service>_Backup` rows internally; CSV `service_name` must never end with `_Backup`. Variable cap: rows + rows with `needs_backup=true` must be <= 10 (demo data: 7 + 2 = 9).
- **`GET /demo`** returns the full optimisation result for the bundled CSVs with these top-level keys: `allocation`, `total_cost_usd`, `savings_usd`, `violations`, `best_algorithm`, `prolog_logs`, `comparison`.
- **`prolog_logs`:** list of human-readable strings (rule justifications and idle/night-shutdown warnings).
- **`comparison`:** object with `astar`, `greedy`, `hill_climbing`, each holding `cost_usd`, `runtime_ms`, `nodes_explored`, `violations`.
- **`allocation` item:** `service`, `server_id`, `provider`, `tier`, `region`, `effective_cost`, `shared_with` (billing note for bin-packed servers).

## 12-Case Verification Checklist
| # | Case | Expected |
|---|---|---|
| 1 | Load `cloud_catalog.csv` | 15 rows, exact header, unique `server_id` |
| 2 | Load `sample_services.csv` | 7 rows, `needs_backup` parsed as boolean |
| 3 | Variable cap | rows + backups = 9 <= 10 |
| 4 | Prolog: Spot ban | `payments_db` and `orders_db` never get a `spot` server |
| 5 | Prolog: warnings | `nightly_etl` and `report_batch` trigger idle/night-shutdown warnings |
| 6 | CSP: backup region | each critical DB's backup is in a different region than its primary |
| 7 | CSP: capacity | no server's CPU or RAM is exceeded |
| 8 | CSP: budget cap | an impossibly low budget returns a clear failure/violations, not a crash |
| 9 | A* optimality | A* cost <= Greedy cost and <= Hill Climbing cost |
| 10 | `GET /health` and `GET /catalog` | health OK; catalog returns 15 servers |
| 11 | `GET /demo` | JSON contains `prolog_logs` and `comparison` with all 3 algorithms |
| 12 | `POST /optimize` | CSV upload + budget returns same JSON shape; dashboard shows KPIs and charts |
