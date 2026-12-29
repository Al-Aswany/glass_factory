# 13 — OPT-2.5 Actual Cutting Execution, Breakage, Remnant Recovery & Inventory Integrity

Milestone **OPT-2.5** establishes the minimum reliable **Planned vs. Actual Cutting Execution** workflow required before Eagle Glass go-live, while keeping the approved Glass Cutting Plan strictly immutable and preserving Manual, COP, and historical submitted records.

> **OPT-2.5.1 Hotfix Note:** For the confirmed Desk submission datetime guard fix (`OPT25-LIVE-001`), Progress Report & Processing Job posted Cut WIP separation (`OPT25-LIVE-002`), Clear Plan area refresh/restoration, Sales Order duplication hygiene, and targeted post-deployment UAT gates, see [14_opt2_5_1_hotfix_and_uat_readiness.md](14_opt2_5_1_hotfix_and_uat_readiness.md).

## 1. Execution Lifecycle

```text
Sales Order
  → Cutting Job (Draft)
  → Source Selection & Optimization
  → Approve Plan → Apply Plan (Immutable Planning Snapshot)
  → Initialize Actual Execution (In Progress — Inventory Neutral)
  → Record Actual Results (Accepted, Broken, Remnant Recovery, Per-Sheet Breakdown when spanning)
  → Confirm Cutting Execution (Confirmed + SHA-256 execution_fingerprint — Inventory Neutral)
  → Submit Cutting Job
  → Submit Repack #1 (Consumes Confirmed Actuals Only)
  → Actual Cut WIP
  → Glass Processing Job (Accepts Only Posted/Accepted Cut WIP)
```

Key neutrality rules:
- Optimization generation, approval, and application remain **inventory-neutral**.
- Initializing and confirming actual execution remain **inventory-neutral**.
- Only Repack #1 submission changes inventory and accounting.

## 2. Distinction of Quantities (Explicit Zero Semantics)

All numeric zero values are preserved using `is_missing_qty()` (never `qty_cut or qty_planned` or `qty_cut or qty_assigned`).

| Field | Authoritative Meaning |
|---|---|
| `qty_required` | Original applicable customer demand reference |
| `qty_assigned` | Quantity allocated from the Sales Order line to this Cutting Job |
| `qty_planned` | Read-only snapshot of planned pieces from the applied plan (or assigned qty for Manual/COP) |
| `qty_cut` (label: **Actual Accepted Qty**) | Actual physically accepted pieces (DB fieldname preserved for compatibility) |
| `qty_broken` | Pieces attempted/cut but rejected due to breakage or cutting failure (requires `broken_reason` when `> 0`) |
| `qty_remaining` | Outstanding job demand: `max(0, qty_assigned - qty_cut)` |
| `qty_unaccounted` | Execution completeness check: `qty_planned - qty_cut - qty_broken` (must be `0` to confirm) |

Physical piece quantities must be whole non-negative integers; fractional physical piece counts are rejected.

`build_cutting_piece_from_so_item()` initializes `qty_cut = 0`, `qty_broken = 0`, `qty_planned = remaining`, `qty_remaining = remaining`, and `qty_unaccounted = remaining` — never silently pre-accepting unverified planned output.

## 3. Immutable Plan vs. Execution Fingerprinting

- Planning fields (`plan_payload_json`, `plan_digest`, `normalized_input_json`, `cost_valuation_json`, `optimization_used_sheets`, `optimization_placed_pieces`, `optimization_remnants`, cutting geometry, and sequences) are **never** mutated by execution workflows.
- Planning integrity (`input_fingerprint`, `applied_rows_digest`) is completely separated from execution integrity (`execution_fingerprint`).
- `execution_fingerprint` covers cutting job identity, applied plan reference, normalized `source_sheets`, piece actuals (`qty_planned`, `qty_cut`, `qty_broken`), `actual_remnants`, `piece_sheet_allocations`, and `total_irrecoverable_waste_m2`.
- Any post-confirmation tampering invalidates `execution_fingerprint` and blocks Cutting Job submission and Repack #1 posting.

## 4. Source-Sheet Allocation & Single-Sheet Ergonomics

- New lightweight child table: `Cutting Job Piece Execution Allocation` (`piece_sheet_allocations`).
- **Single-sheet & non-spanning jobs:** Sheet attribution is derived automatically; operators never fill out a redundant third table (`piece_sheet_allocations` stays empty and hidden).
- **Multi-sheet spanning piece rows:** When a single business piece row spans two or more physical sheet instances, per-sheet `qty_cut` and `qty_broken` breakdown is strictly required so breakage is never guessed across sheets.

## 5. Actual Remnant Recovery

New child DocType: `Cutting Job Actual Remnant` (`actual_remnants`), leaving `optimization_remnants` untouched as the immutable planned snapshot.

Recovery statuses:
- `Pending` — blocks confirmation until dispositioned.
- `Recovered` — matches planned dimensions and quantity.
- `Modified` — physical dimensions differ; enforces integer-mm compatibility with `ensure_remnant_batch()`, sheet-fit (with 90° rotation), reusable remnant thresholds, and mandatory `variance_reason` for area differences.
- `Damaged / Lost` — contributes **zero** remnant inventory, preserves planned reference, explicitly records `lost_area_m2`, and requires `variance_reason`.
- `Additional Recovery` — valid unexpected offcut reducing available scrap without double counting; requires source identity, integer-mm dimensions, positive whole qty, threshold compliance, and explanation.

## 6. Material Reconciliation Equation (Per-Sheet & Job-Level)

Enforced independently for **every physical source sheet** (an over-allocation on Sheet 1 can never be masked by unused area on Sheet 2) and aggregated for the job:

- **A** = Gross material consumed
- **B** = Accepted Cut WIP area (`total_actual_cut_area_m2`)
- **C** = Actual reusable remnant area (`total_actual_remnant_area_m2`)
- **D** = Broken or rejected piece area (`total_broken_area_m2`)
- **E** = Normal kerf and edge trim loss (`total_kerf_trim_waste_m2`)
- **F** = Lost or damaged remnant area (`total_lost_remnant_area_m2`)
- **G** = Other explicitly classified physical scrap (`total_other_scrap_area_m2`)

`A = B + C + D + E + F + G`
`Total Irrecoverable Waste = D + E + F + G`

Posted scrap uses `round_stock_area_m2(..., scrap_precision)` (3 decimals in ERPNext stock) and keeps physical-vs-posted rounding differences separately via `stock_row_effective_qty()` (explicit `transfer_qty = 0` is preserved; fallback to `qty` occurs only when `transfer_qty` is `None` or blank).

## 7. Cross-Job Remaining Demand & Concurrency Protection

Authoritative implementation in `cutting_execution.py`:
- **Cancelled jobs:** consume `0` (release eligible demand once).
- **Execution Confirmed jobs:** consume explicit `qty_cut` (releasing broken shortfalls immediately upon durable confirmation).
- **Draft / In Progress / Not Started / Legacy jobs:** consume `qty_assigned` (preventing duplicate allocation).

Required example (SO = 20):
- Job A: Assigned = 20, Accepted = 18, Broken = 2 → Remaining = 2.
- Job B can allocate `2`; attempting `3` fails.
- Original Sales Order stays `20` (no automatic replacement order, no duplicate billing).
- After Job B accepts `2`: Total fulfilled = `20`, Breakage = `2`, Remaining = `0`.

Concurrency protection:
- `lock_sales_order_items()` executes deterministic sorted `SELECT ... FOR UPDATE` on `tabSales Order Item` before checking allocation limits, paired with current-read (`LOCK IN SHARE MODE`) on MariaDB.
- `reopen_cutting_execution()` locks the Cutting Job and Sales Order Items and blocks reopening if replacement demand has already been allocated by another job (never silently modifies Job B).

## 8. Repack #1, Scoped `stock_posting.py` Changes & Total-Loss Handling

Permitted narrowly scoped changes in `stock_posting.py`:
1. Call `assert_execution_confirmed_for_posting()` (blocks unconfirmed or tampered jobs; preserves `Legacy`).
2. Source Cut WIP strictly from explicit `qty_cut` on `Confirmed` jobs (never fall back to `qty_required` / `qty_assigned` / `qty_planned`).
3. New `_append_confirmed_execution_outputs()`: emit remnants exclusively from `actual_remnants` (`Recovered` / `Modified` / `Additional Recovery`, integer-mm, unique keys — empty table stays empty, never falls back to `optimization_remnants`) and scrap from `total_irrecoverable_waste_m2` rounded to stock precision.
4. Preserve explicit zero `transfer_qty` via `stock_row_effective_qty()` and avoid overwriting physical execution summary fields.
5. Explicit Scenario B block before `_allocate_cutting_repack_rates()` when zero Cut WIP and zero recovered remnants exist.

Direct Stock Entry bypasses are blocked in `stock_entry_hooks.py` (`prepare_glass_stock_entry` and `before_submit_glass_stock_entry`, registered in `hooks.py`).

### Breakage & Total-Loss Valuation Boundaries
- **Partial breakage with usable output:** Preserves existing area-based allocation (`allocate_cutting_rates` in protected `stock_valuation.py`). Incoming raw sheet value is absorbed exactly by accepted Cut WIP + recovered remnants; scrap stays zero-valued. No duplicate loss GL entry is added.
- **Scenario A (0 accepted, ≥1 usable remnant):** Allowed. Zero Cut WIP emitted; recovered remnants absorb raw sheet material value. Processing Job creation is blocked (0 accepted pieces).
- **Scenario B (0 accepted, 0 usable remnants):** **Explicitly blocked** from standard Repack #1 posting because zero-valued Glass Scrap cannot absorb nonzero raw sheet valuation. Confirmed physical loss remains preserved on the Cutting Job.

### Finance Decisions Requiring Sign-Off Before Commercial Rollout
1. **Partial breakage valuation policy:** Confirm whether remaining good output + recovered remnants should continue absorbing broken piece material cost via area weighting, or whether abnormal breakage should be expensed to a dedicated Scrap/Breakage Variance account.
2. **Total material loss (Scenario B) accounting workflow:** Approve the official accounting mechanism (e.g., dedicated Material Issue / Scrap Write-Off Stock Entry debiting an approved Manufacturing Loss / Abnormal Scrap expense account).

## 9. Downstream Processing & Reports

- **`CuttingJob.make_processing_job()`:** Uses `eligible_processing_qty_for_piece()` (explicit `qty_cut` only for Confirmed jobs), subtracts already-allocated quantities across non-cancelled Processing Jobs, supports partial/multiple Processing Jobs without double-processing, and blocks creation when accepted qty is zero.
- **`GlassProcessingJob._validate_inputs_outputs()`:** Rejects fractional piece counts and caps inputs against Cutting Job accepted qty and submitted Repack #1 posted qty.
- **`Glass Cutting Yield and Waste Report`:** Adds `execution_status`, `metric_basis`, `qty_planned`, `qty_accepted`, `qty_broken`, `qty_remaining`, `broken_area_m2`, `kerf_trim_area_m2`, `lost_remnant_area_m2`, `other_scrap_area_m2`, and 3-way aggregate KPIs (`Finished Piece Yield %`, `Reusable Remnant Recovery %`, `Irrecoverable Waste %`). Excludes unconfirmed planning drafts from factory KPI summary cards. Legacy rows preserve `qty_broken = None` (never fabricated `0`).
- **`Glass Production Progress Report`:** Aggregates across all non-cancelled Cutting Jobs via `get_sales_order_item_demand_summary()`, preventing inflated progress from planned quantities or replacement jobs.

## 10. Permissions & Audit Trail

- Recording/confirming execution (`EXECUTION_OPERATOR_ROLES`): `System Manager`, `Glass Manager`, `Glass Production Planner`, `Glass Cutting Operator`.
- Reopening confirmed execution (`EXECUTION_REOPEN_ROLES`): `System Manager`, `Glass Manager`, `Glass Production Planner`.
- All execution summaries, child tables, dialogs, audit comments, and error messages are strictly **cost-free** (preserving M01 confidentiality).
- Cost-free audit comments recorded for: Execution Initialized, Execution Confirmed, Breakage Recorded, Remnant Variance, Execution Reopened, Execution Reset on Clear Plan, Repack #1 Created, Repack #1 Submitted, Repack #1 Cancelled, Repack #1 Recovered.

## 11. Historical Compatibility & Migration Patch

- Migration patch: `glass_factory/patches/v0_0/backfill_cutting_job_execution_status.py` (registered in `glass_factory/patches.txt`).
- Submitted (`docstatus=1`) and cancelled (`docstatus=2`) pre-OPT-2.5 jobs without confirmation evidence → `execution_status = "Legacy"` (`update_modified=False`).
- Blank drafts (`docstatus=0`) → `execution_status = "Not Started"` (`update_modified=False`).
- Optionally backfills `Cutting Job Piece.qty_planned` on Legacy records when NULL/0; leaves `qty_cut` and `qty_broken` untouched.
- Never fabricates operator identity, confirmation timestamp, or zero breakage; never modifies Stock Entries, SLEs, GL Entries, or Batches.
- Manual selection of `Legacy` is blocked server-side.
- Verified historical references:
  - `GF-CUT-2026-00005` (Manual, `MAT-STE-2026-00016`): posted scrap `0.412`, diff `-0.000397`.
  - `GF-CUT-2026-00006` (OPT-2 Rev 3, `MAT-STE-2026-00018`, remnants `1575×2403` & `3181×175`): posted scrap `0.144`, diff `+0.000401`.
  - Synthetic Test C fixture uses Rev 1 geometry (`2403×975`, `775×2581`, kerf+trim `0.142601`, accepted 3 / broken 1 / R1 `2403×900` / R2 lost → irrecoverable waste `3.283101`, posted scrap `3.283`, diff `+0.000101`).

## 12. Known Limitations

- Live ERPNext DB integration tests (SLE/GL posting, MariaDB `FOR UPDATE` locking races, migration patch execution on pre-prod, and browser UAT) were **not** executed against shared pre-prod because `bench migrate`, `bench build`, and service restarts are deferred to deployment.
- Partial stock posting across multiple execution sessions for a single Cutting Job is out of scope for OPT-2.5 (save `In Progress`, confirm once complete, then post Repack #1).
- Fractional-mm reusable remnants remain blocked for `ensure_remnant_batch()` integer-mm compatibility.
- Full operator tablet UI, barcode scanning, CNC integration, Glass Remake Request DocType, and automatic replacement Sales Orders remain out of scope.

## 13. Verification Commands

```bash
# Python 3.14 & 3.12 isolated suites
PYTHONPATH=. /tmp/opt2_preflight/venv_py314/bin/pytest -v \
  glass_factory/glass_factory/optimization/tests/ \
  glass_factory/glass_factory/tests/test_preproduction_source_contract.py \
  glass_factory/glass_factory/tests/test_opt2_5_actual_cutting_execution.py

PYTHONPATH=. /tmp/opt2_preflight/venv_py312/bin/pytest -v \
  glass_factory/glass_factory/optimization/tests/ \
  glass_factory/glass_factory/tests/test_preproduction_source_contract.py \
  glass_factory/glass_factory/tests/test_opt2_5_actual_cutting_execution.py

# Node UI tests
node --test glass_factory/glass_factory/tests/js/*.mjs

# Lint
/tmp/glass_opt1_venv/bin/ruff check glass_factory/glass_factory/cutting_execution.py \
  glass_factory/glass_factory/cutting_area.py \
  glass_factory/glass_factory/stock_posting.py \
  glass_factory/glass_factory/stock_entry_hooks.py \
  glass_factory/glass_factory/doctype/cutting_job/cutting_job.py \
  glass_factory/glass_factory/doctype/glass_processing_job/glass_processing_job.py \
  glass_factory/patches/v0_0/backfill_cutting_job_execution_status.py
```

## 14. Live UAT Checklist (Post-Deployment)

1. Confirm `GF-CUT-2026-00005` and `GF-CUT-2026-00006` are marked `Legacy` with no fabricated confirmation user/timestamp/breakage and unchanged historical scrap/diff values.
2. Run **Test A** (full success) on a new draft Cutting Job: optimize → approve → apply → Initialize (with "Use planned quantities as actual results") → Confirm → Submit → Repack #1 → verify SLE/GL balance.
3. Run **Test B** (partial breakage, e.g. 20 → 18 accepted / 2 broken, modified + lost remnants): verify `plan_digest` unchanged, Repack #1 produces 18 Cut WIP + recovered remnants only, Processing Job receives 18, follow-up job allocates 2 and rejects 3.
4. Run **Test D** (Scenario A: 0 accepted + usable remnant): confirm Repack #1 produces zero Cut WIP and recovered remnants absorb material value; Processing Job creation blocked.
5. Run **Test E** (Scenario B: 0 accepted + 0 remnants): confirm Repack #1 is explicitly blocked with finance-actionable message.
6. Verify **Clear Plan** is blocked while `Confirmed` and requires explicit reset while `In Progress`.
7. Verify **Reopen Execution** is blocked when a Repack, Processing Job, or conflicting replacement Cutting Job exists.
8. Verify **Yield & Waste Report** 3-way aggregate KPIs exclude unconfirmed drafts, and **Production Progress Report** shows 18 + 2 = 20 fulfilled, 2 broken, 0 remaining.
9. Verify **Operator role** cannot see internal cost fields, cannot manually select `Legacy`, and cannot reopen confirmed execution.
