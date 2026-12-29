# 11 — OPT-2 Cutting Job Integration (Draft to Approved Cut Maps)

Milestone **OPT-2** integrates the OPT-1 optimization engine with `Cutting Job` so a planner can open a saved draft Cutting Job, select eligible physical sheets and remnants, run `PackingSolver` asynchronously under `CutType.Exact`, compare revisions, approve one revision, apply it atomically once, and print workshop Cut Map Packs and Piece Labels — all while keeping the job in **Draft** (`docstatus = 0`) with **zero stock or financial postings**.

## 1. Key Modules & DocTypes

| Component | Path | Purpose |
|---|---|---|
| Stock Selector | `glass_factory/glass_factory/optimization/stock_selector.py` | ERPNext v16 stock/batch eligibility, firm vs advisory conflict accounting, FIFO/expiry ordering, valuation vs area cost-basis resolution. |
| Provider (Default `CutType.Exact`) | `glass_factory/glass_factory/optimization/providers/packingsolver_provider.py` | Strict exact-stage guillotine solving, explicit trailing trim cuts, exact physical sheet identity & traceability preservation. |
| Strict Validator | `glass_factory/glass_factory/optimization/validator.py` | Zero-relaxation stage check under `CutType.Exact`, batch/warehouse/UID substitution detection, cut-instruction geometry check, multi-group blocking gate. |
| Async Runner | `glass_factory/glass_factory/optimization/runner.py` | `frappe.enqueue(..., enqueue_after_commit=True)` orchestration, deduplication, server-side timeout/size caps, concurrency semaphore, cancellation & late-result discard, stale-worker recovery. |
| Lifecycle Engine | `glass_factory/glass_factory/optimization/lifecycle.py` | Canonical demand fingerprinting, `applied_rows_digest`, immutable `plan_digest`, comparison, separate Approve & atomic idempotent Apply, Clear diff preserving human edits, Repack #1 contract gate, tamper & print guards. |
| Server API | `glass_factory/glass_factory/optimization/api.py` | Permission-checked whitelisted endpoints with `can_view_costs()` redaction. |
| Print Renderer | `glass_factory/glass_factory/optimization/print_renderer.py` | Permission-checked Cut Map Pack (A4 landscape, continuation pages) & Piece Labels (100x60 mm default, 1 label per piece, local Code 128B SVG barcode + optional local `PyQRCode` SVG, zero costs). |
| Desk Workflow JS | `glass_factory/public/js/gf_cutting_optimization.js` | Contextual `Optimization` action group, dirty-form save guard, non-destructive realtime handler + polling fallback, dialogs for source selection, comparison, apply preview, and clear diff. |
| New DocTypes | `Glass Cutting Optimization Run`, `Glass Cutting Plan`, `Glass Cutting Plan Allocation` | Run tracker, immutable versioned plan revisions (`permlevel=1` for cost/input JSON), and soft-allocation child rows. |
| Print Formats | `Cutting Job Cut Map Pack`, `Cutting Job Piece Labels` | Standard Frappe Print Formats delegating to the permission-checked renderer. |

## 2. Field Mapping on Existing DocTypes

### `Cutting Job` (`section_cutting_plan`, all `read_only: 1`, `no_copy: 1`)
- `optimization_provider` (`Select`: Manual / PackingSolver / COP)
- `current_optimization_run` (`Link` -> `Glass Cutting Optimization Run`)
- `active_cutting_plan` / `applied_cutting_plan` (`Link` -> `Glass Cutting Plan`)
- `applied_plan_revision` (`Int`)
- `cutting_plan_status` (`Select`: None, Queued, Running, Candidate, Approved, Applied, Stale, Failed, Infeasible, Cancelled)
- `cutting_plan_yield_pct`, `cutting_plan_utilization_pct` (`Percent`)
- `cutting_plan_fingerprint`, `applied_rows_digest` (`Data`, hidden)

### `Cutting Job Source Sheet` (hidden `read_only: 1`, `no_copy: 1`)
- `gf_generated_by_plan` (`Link` -> `Glass Cutting Plan`)
- `gf_plan_row_digest` (`Data`)

Existing `section_optimization`, `section_optimization_results`, `section_cop`, and legacy Manual/COP workflows remain unchanged.

## 3. Roles & Permissions

| Role | Manage OPT-2 (Run/Approve/Apply/Clear) | View Costs (`permlevel=1`) | Print Applied Operational Docs | Preview Unapproved Draft |
|---|---|---|---|---|
| `System Manager` | Yes | Yes | Yes | Yes (`DRAFT — DO NOT CUT`) |
| `Glass Manager` | Yes | Yes | Yes | Yes (`DRAFT — DO NOT CUT`) |
| `Glass Production Planner` | Yes | Yes | Yes | Yes (`DRAFT — DO NOT CUT`) |
| `Glass Cutting Operator` | No | **No** (redacted) | Yes | No |
| `Glass Stock User` | No | **No** (redacted) | Read only | No |

Workshop printouts and non-cost payloads never expose valuation rates or cost evidence. Inaccessible competing Cutting Job IDs are redacted to `"Restricted job"`.

## 4. State Transitions (Run vs Plan)

- **Run Status (`Glass Cutting Optimization Run`):** `Queued` -> `Running` -> `Completed` | `Timeout With Incumbent` (`"Feasible — time limit reached"`) | `Timeout No Solution` | `Infeasible` | `Partial` | `Failed` | `Cancelled` | `Provider Unavailable` | `Stale`.
- **Plan Status (`Glass Cutting Plan`):** `Candidate` -> `Approved` -> `Applied` (single active approved/applied revision per job; prior revisions transition to `Superseded`). Demand edits or generated-row tampering transition active plans to `Stale`, blocking submission, Repack #1 handoff, and operational printing. `Clear` marks plans `Cleared`, cancels pending runs, releases only this job's soft allocations, and removes only unchanged generated rows.

## 5. Configuration & Server-Side Limits

Server-side keys (never stored in DocTypes, never client-overridable):
- `optimization_max_time_limit_sec` (default `300.0`)
- `optimization_max_concurrent_runs` (default `2`)
- `optimization_max_pieces_per_job` (default `1000`)
- `optimization_max_sheets_per_job` (default `200`)
- `optimization_worker_timeout_headroom_sec` (default `60.0`)
- `optimization_stale_run_timeout_sec` (default `600.0`)

## 6. ERPNext v16 Stock, Valuation & Soft-Allocation Limits

- Verified ERPNext v16 APIs used: `erpnext.stock.doctype.batch.batch.get_batch_qty`, `erpnext.stock.serial_batch_bundle.get_batch_nos` / `get_auto_batch_nos`, `erpnext.stock.utils.get_incoming_rate`, `erpnext.stock.utils.get_stock_balance`.
- `batch_incoming_rate` is exact (`is_estimate=False`). `warehouse_bin_estimate` is flagged as an estimate (`is_estimate=True`). Buying price lists are never used as valuation. If any candidate in a material group lacks positive valuation in the same currency, the entire group falls back to the `area` objective (never mixing currency and area).
- Soft allocations (`Glass Cutting Plan Allocation`) do **not** create ERPNext `Stock Reservation Entry` documents and cannot block external Stock Entries posted outside Glass Factory. Live stock is rechecked inside locked transactions on Approve and Apply, and again by ERPNext on Repack #1 submission.

## 7. Protected Repack #1 Handoff Contract & Guards

Protected files left completely unchanged: `glass_optimizer.py`, `cop_parser.py`, `stock_posting.py`, `stock_valuation.py`, `test_preproduction_source_contract.py`, and `samples/`.

Apply validates compatibility against `stock_posting.py` without creating a Stock Entry:
1. Positional `SHEET-001..NNN` alignment on `source_sheets` (unmapped/manual rows block Apply because `stock_posting.py` falls back to `source.qty_consumed` for unmapped rows).
2. `qty_cut` / `qty_required` alignment (since `stock_posting.py` reads `qty_cut or qty_required`).
3. Fractional-mm reusable remnants block Apply with an explicit gap message because protected `batch_utils.ensure_remnant_batch()` casts remnant Batch dimensions to `int`.
4. `cutting_area.py` accounts for `optimization_remnants` and `optimization_waste_area_m2` when `optimization_status == "Imported"`.
5. `CuttingJob.before_submit()`, `create_repack_stock_entry()`, `submit_repack_stock_entry()`, and `stock_entry_hooks.prepare_glass_stock_entry()` block stale/tampered OPT-2 plans while leaving purely Manual and COP jobs untouched.

## 8. Reproducing Tests & Evidence

```bash
# Python 3.14 & 3.12 isolated suites (with packingsolver==0.1.1492, pytest, ruff)
PYTHONPATH=. /tmp/opt2_preflight/venv_py314/bin/pytest -q glass_factory/glass_factory/optimization/tests/ glass_factory/glass_factory/tests/test_preproduction_source_contract.py
PYTHONPATH=. /tmp/opt2_preflight/venv_py312/bin/pytest -q glass_factory/glass_factory/optimization/tests/ glass_factory/glass_factory/tests/test_preproduction_source_contract.py

# Node UI tests
node --test glass_factory/glass_factory/tests/js/test_cutting_optimization_ui.mjs

# Ruff lint
/tmp/opt2_preflight/venv_py314/bin/ruff check glass_factory/glass_factory/optimization glass_factory/glass_factory/doctype/cutting_job glass_factory/glass_factory/doctype/glass_cutting_plan glass_factory/glass_factory/doctype/glass_cutting_optimization_run glass_factory/glass_factory/doctype/glass_cutting_plan_allocation glass_factory/glass_factory/report/layout_visualizer glass_factory/glass_factory/cutting_area.py glass_factory/glass_factory/authorization.py glass_factory/glass_factory/stock_entry_hooks.py
```

## 9. Future Web/Worker Rollout & Pending Isolated UAT Checks

1. Provision a **dedicated isolated Frappe/ERPNext v16 test site** (not pre-production live DB/queue) on `feat/glass-cutting-optimization`.
2. Install optional dependency `pip install 'packingsolver==0.1.1492'` in that isolated bench's Python env and system `libpango-1.0-0` (for WeasyPrint PDF rasterization).
3. Run `bench --site <isolated-site> migrate`, `bench build --app glass_factory --force`, restart isolated workers, and run:
   - Real DB transaction & concurrency test (two planners racing for one remnant batch),
   - Real RQ worker enqueue/cancel/retry/realtime progression test,
   - Real role/permission HTTP denial tests (`Glass Cutting Operator`, cross-company user, `permlevel=1` cost fields),
   - Browser verification of `Cutting Job` Optimization workflow + `Layout Visualizer` zoom/pan/highlight,
   - Printed PDF inspection (Cut Map Pack & Piece Labels) + physical barcode/QR scan check,
   - Posting boundary DB count check (`Stock Entry`, `Stock Ledger Entry`, `GL Entry`, `Batch` unchanged before/after OPT-2 actions).

> **OPT-2.3 Follow-Up:** Live UAT hotfixes covering demand-only drafts, explicit manual source reconciliation (`adopt_manual` / `replace_manual`), Clear restoration, Print Format sync & stale-preview guard, Layout Visualizer zoom/cut clarity, remnant suitability, `I02`, and `B09` are documented in [12_opt2_3_reconciliation_print_and_ux_hotfixes.md](./12_opt2_3_reconciliation_print_and_ux_hotfixes.md).
