# 14 — OPT-2.5.1 Final Hotfix & Post-Deployment UAT Readiness

Milestone **OPT-2.5.1** resolves the two confirmed defects and two secondary usability/hygiene observations reported during live browser UAT of OPT-2.5 on `preprod-eagel-glass.stratos-solutions.tech` on 29 December 2026, without changing protected solver, posting, or valuation modules (`glass_optimizer.py`, `cop_parser.py`, `stock_posting.py`, `stock_valuation.py`, `test_preproduction_source_contract.py`, `samples/`).

---

## 1. Root Causes & Exact Fixes

### P1 (`OPT25-LIVE-001`) — Confirmed Cutting Job Cannot Submit
- **Verified Root Cause:** `confirm_cutting_execution()` writes Python `datetime.datetime` (with 6-digit microseconds) into MariaDB `datetime(6)` column `execution_confirmed_on`. When Frappe Desk submits via `frappe.desk.form.save.savedocs(doc, action="Submit")`, `frappe.utils.response.json_handler` serializes `execution_confirmed_on` to a JSON string (`'YYYY-MM-DD HH:MM:SS.ffffff'`), and Desk's `ControlDatetime` / `frappe.datetime.get_datetime_as_string()` can strip microseconds to `'YYYY-MM-DD HH:MM:SS'`. `frappe.get_doc(json.loads(doc))` keeps it as a `str`, while `get_doc_before_save()` loads a `datetime.datetime` from MariaDB. The strict `!=` check in `guard_server_managed_execution_fields()` raised `PermissionError: Field 'execution_confirmed_on' is server-controlled and cannot be edited directly.`
- **Additional Audit Fixes:**
  - Normalized empty-equivalent comparisons (`None` vs `""`) on `execution_confirmed_by`, `execution_fingerprint`, and server-managed OPT-2 fields.
  - Changed the confirmed child-table immutability guard from `cint(_get(job, "docstatus")) == 0` to `cint(_get(before, "docstatus")) == 0` so edits bundled into a Draft → Submit request are also blocked.
  - Converted `Decimal` values in `_rows_signature()` to rounded `float` so MariaDB numeric types never cause false mismatches.
  - Hardened `gf_cutting_execution.js` to await `frm.reload_doc()` before hiding dialogs (preserving dirty local edits when the user modified unrelated fields) and prevent duplicate clicks while requests are in flight.
- **Preservation Guarantees:**
  - Exact full-precision matches and ONLY the exact proven Desk whole-second format (`YYYY-MM-DD HH:MM:SS` / `YYYY-MM-DDTHH:MM:SS` without fractional digits) are accepted.
  - The authoritative persisted `datetime(6)` value (including original microseconds) is **always** written back onto the document before save/submit.
  - No blanket whole-second tolerance exists: `+1s`, `+1µs`, explicit `.000000` mismatch, mutated Python `datetime` objects, bare dates, clearing (`None`/`""`), identity edits, status edits, and fingerprint edits are all rejected with `PermissionError`.

### P2 (`OPT25-LIVE-002`) — Production Progress Report & Processing Eligibility
- **Verified Root Causes:**
  1. `glass_production_progress_report.py` overwrote `qty_cut` with unposted `total_accepted_qty` from `get_sales_order_item_demand_summary()`, falsely computing `Remaining Processing = 3` and stage `"Cut WIP"` when zero Cut WIP was posted.
  2. `get_sales_order_item_demand_summary()` counted unconfirmed `In Progress` draft `qty_cut` into `total_accepted_qty`.
  3. `_fetch_best_so_row()` used `.limit(1)`, hiding multiple Sales Order lines referencing the same specification.
  4. **Operational Eligibility Defect:** `GlassProcessingJob._validate_inputs_outputs()` guarded `if posted_map and so_item in posted_map:`, which bypassed the posted Cut WIP check when `posted_map` was empty (no submitted Repack #1).
- **Exact Fixes:**
  - Added separate, join-safe, non-duplicating `get_sales_order_item_stock_progress()` querying submitted Repack #1 (`Raw to Cut WIP`), submitted Repack #2 (`Cut WIP to Final`), and active non-cancelled `Glass Processing Job Input` rows without double-counting Repack #2 against its Processing Job input.
  - Separated report columns: `Accepted Qty`, `Awaiting Repack Qty`, `Posted Cut WIP Qty`, `Ready for Processing Qty`, `Broken Qty`, `Remaining Demand`, `Qty Processed`, `Remaining Processing`, `Qty Delivered`.
  - Retained `"qty_cut": qty_posted_cut_wip` in row dicts for backward compatibility with external callers.
  - Updated `get_sales_order_item_demand_summary()` so unconfirmed `Not Started`/`In Progress` drafts never inflate `total_accepted_qty`.
  - Fetched all non-cancelled `Sales Order Item` rows per specification (no `.limit(1)`), attributing quantities strictly by `sales_order_item`.
  - Closed the `GlassProcessingJob._validate_inputs_outputs()` and `CuttingJob.make_processing_job()` gaps so processing requires a submitted Cutting Job **and** posted Cut WIP from submitted Repack #1.

#### Manufacturing Quantity Definitions

| Column | Authoritative Meaning |
|---|---|
| `qty_ordered` | Original customer Sales Order line piece count (never inflated by breakage/replacement) |
| `qty_planned` | Sum of planned piece attempts across non-cancelled Cutting Jobs |
| `qty_accepted` | Confirmed physical acceptance (plus legacy submitted jobs); unconfirmed drafts excluded |
| `qty_awaiting_repack` | `max(0, qty_accepted - qty_posted_cut_wip)` |
| `qty_posted_cut_wip` | Cumulative Cut WIP received by submitted, uncancelled Repack #1 Stock Entries |
| `qty_ready_for_processing` | `max(0, qty_posted_cut_wip - consumed_wip_qty)` (net of active PJs and Repack #2 without double-counting) |
| `qty_broken` | Confirmed breakage count (`None` for legacy records with unknown breakage) |
| `qty_remaining_demand` | Outstanding cutting demand (`max(0, ordered - consumed)`) |
| `qty_processed` | Final pieces received by submitted Repack #2 Stock Entries |
| `qty_remaining_processing` | `max(0, qty_posted_cut_wip - qty_processed)` |
| `qty_delivered` | Piece count delivered via submitted Delivery Notes / stock-updating Sales Invoices |

#### Stage Transitions (Progress Report)

| Manufacturing State | Accepted | Awaiting Repack | Posted WIP | Ready for Processing | Stage |
|---|---:|---:|---:|---:|---|
| Planned (draft CJ) | 0 | 0 | 0 | 0 | `Planned` |
| Execution confirmed | 3 | 3 | 0 | 0 | `Execution Confirmed — Awaiting Repack` |
| Cutting Job submitted | 3 | 3 | 0 | 0 | `Cutting Submitted — Awaiting Repack` |
| Repack #1 draft | 3 | 3 | 0 | 0 | `Cutting Submitted — Awaiting Repack` |
| Repack #1 submitted | 3 | 0 | 3 | 3 | `Cut WIP` |
| Two pieces consumed (PJ active) | 3 | 0 | 3 | 1 | `Processing Pending` |
| Two pieces processed (Repack #2) | 3 | 0 | 3 | 1 | `Partially Processed` |
| All 3 pieces processed (SO=4) | 3 | 0 | 3 | 0 | `Partially Processed` |
| Full SO processed (SO=4, proc=4) | 4 | 0 | 4 | 0 | `Processed` |
| Repack #1 cancelled | 3 | 3 | 0 | 0 | `Cutting Submitted — Awaiting Repack` |
| Fully delivered | 4 | 0 | 4 | 0 | `Delivered` |

### P3.1 — Clear Plan Area Refresh & Replaced Manual Row Restoration
- **Verified Root Cause:** When Apply Plan replaced a manual source row (e.g., default blank-batch row), `gf_reconciled_sources_snapshot_json` stored its deleted DB `name`. On Clear Plan, `_restore_manual_row_from_snapshot()` preserved that stale `name`, causing Frappe's `update_child_table()` to issue a silent 0-row `UPDATE` while deleting the optimizer row — leaving `tabCutting Job Source Sheet` empty in MariaDB while `total_raw_area_m2` stayed at `8.325801` until a manual Save.
- **Exact Fix:** On real Frappe Documents, omit `name` when restoring a snapshot row whose `name` is not currently live so Frappe performs `db_insert()`. Immediately recalculate draft area totals via `_sync_cleared_job_area_totals()` inside `clear_plan_from_job_object()`, return `area_summary` from `clear_cutting_plan()`, and await `frm.reload_doc()` in `gf_cutting_optimization.js`.

### P3.2 — Sales Order Duplication Hygiene
- **Verified Root Cause:** All five operational `Sales Order Item` custom fields (`gf_cutting_job`, `gf_processing_job`, `gf_cut_qty`, `gf_processed_qty`, `gf_delivered_qty`) had `no_copy = 0`, allowing duplicated Sales Orders to retain prior production links and quantities even after saving.
- **Exact Fix:**
  - Set `no_copy: 1` on all five operational tracking fields via `_sales_order_item_production_tracking_fields()` and `sync_sales_order_item_production_field_hygiene()` in `install.py` (preserving commercial specification fields without `no_copy`).
  - Added idempotent post-model-sync patch `glass_factory.patches.v0_0.set_no_copy_on_so_item_production_fields` in `patches.txt`.
  - Added `before_insert` hook `reset_new_sales_order_production_fields` on `Sales Order` so even `ignore_no_copy=True` or programmatic copies always start with zero production progress.

---

## 2. Automated Verification Summary

| Suite / Check | Result |
|---|---:|
| Python 3.12 isolated suite (`optimization/tests/`, `test_preproduction_source_contract.py`, `test_opt2_5_actual_cutting_execution.py`, `test_opt2_5_1_hotfixes.py`) | **159 passed, 2 skipped** (baseline: 150 passed, 2 skipped; +9 new OPT-2.5.1 tests) |
| Python 3.14 isolated suite (same modules) | **159 passed, 2 skipped** |
| PackingSolver optional-dependency integration (`test_packingsolver_integration.py` with bench site-packages) | **8 passed** |
| Real Frappe MariaDB integration (`glass-factory-validation.local`, savepoint-rolled-back) | `test_opt2_5_1_frappe_integration`: **5/5 OK**; `test_glass_reports`: **2 integration + 17 unit OK**; `test_processing_job_actions`: **6/6 OK** (BEFORE == AFTER row counts: zero residue) |
| Node UI tests (`tests/js/*.mjs`) | **37 passed** (baseline: 34 passed; +3 new OPT-2.5.1 UI tests) |
| `node --check` (`gf_cutting_execution.js`, `gf_cutting_optimization.js`, `glass_production_progress_report.js`) | **OK** |
| Ruff (`--select F,E9,B,C4` on new test/patch files) | **All checks passed** |
| App JSON validation & `git diff --check` | **OK** |
| Protected files diff (`glass_optimizer.py`, `cop_parser.py`, `stock_posting.py`, `stock_valuation.py`, `test_preproduction_source_contract.py`, `samples/`, `docs/optimization/samples/`) | **0 lines changed** |

> **Pre-existing non-blocking skip/note:** The 2 skipped tests in the isolated Python suites remain the existing optional-dependency / live-DB-only tests (`test_real_erpnext_runtime_type_validator_accepts_snapshot_and_rejects_datetime_time` and `test_db_live_repack_sle_gl_and_concurrent_demand_locking`).

---

## 3. Targeted Post-Deployment Browser UAT Checklist (For Sol)

> [!IMPORTANT]
> Execute on `preprod-eagel-glass.stratos-solutions.tech` ONLY after deploying OPT-2.5.1, running `bench migrate`, rebuilding assets, re-applying least-privilege permissions, clearing cache, and restarting `frappe-preprod-bench`. Use fresh synthetic fixtures; never alter historical UAT records.

### Gate A — Submission
- [ ] Confirm execution → **immediate Submit** (without manual reload) succeeds (`docstatus = 1`).
- [ ] Confirm execution → **browser reload → Submit** succeeds (`docstatus = 1`).
- [ ] Partial breakage (4 planned → 3 accepted / 1 broken, modified + lost remnants) submits cleanly and retains `execution_confirmed_by`, `execution_confirmed_on`, and `execution_fingerprint`.
- [ ] Fully accepted execution (planned-as-actual, replacement demand 1) submits cleanly.
- [ ] Unconfirmed draft Cutting Job submission is still rejected.

### Gate B — Actual Repack #1
- [ ] Check current authoritative batch valuation rate for the synthetic raw sheet before comparison (prior UAT reference was TZS 83,258.01).
- [ ] Reproduce primary scenario (3201×2601 mm, 4× 1200×800 mm, 3 accepted / 1 broken, recovered remnant 2403×900 mm, lost remnant 775×2581 mm).
- [ ] Create and submit Repack #1 and verify:
  - 1 raw sheet consumed; no duplicate material consumption.
  - Exactly 3 accepted Cut WIP pieces received.
  - Exactly 1 recovered 2403×900 mm remnant batch created; **no** inventory created for lost 775×2581 mm remnant.
  - Scrap posted at `3.283 m²` (exact `3.283101 m²`, rounding diff `+0.000101 m²`).
  - Batch traceability and area-weighted output valuation match raw sheet value exactly.

### Gate C — Financial Integrity
- [ ] Stock Ledger Entry reconciliation matches physical movements per item/warehouse/batch.
- [ ] General Ledger Entry debits equal credits (balanced voucher).
- [ ] Stock and Account Value Comparison report shows zero unexplained variance.
- [ ] Warehouse valuations reflect raw consumption, Cut WIP, recovered remnant, and zero-valued scrap.
- [ ] Full cancellation & reversal restores original inventory and accounting baseline.

### Gate D — Manufacturing Progress Report
- [ ] Verify report columns and stage values at each step:
  - Planned (`0 / 0 / 0 / 0`, `Planned`).
  - Execution confirmed (`3 / 3 / 0 / 0`, `Execution Confirmed — Awaiting Repack`).
  - Cutting Job submitted (`3 / 3 / 0 / 0`, `Cutting Submitted — Awaiting Repack`).
  - Repack #1 draft (`3 / 3 / 0 / 0`, `Cutting Submitted — Awaiting Repack`).
  - Repack #1 submitted (`3 / 0 / 3 / 3`, `Cut WIP`).
  - Partial processing (`3 / 0 / 3 / 1`, `Processing Pending` / `Partially Processed`).
  - Repack #1 cancelled (`3 / 3 / 0 / 0`, `Cutting Submitted — Awaiting Repack`).
- [ ] Verify stage filter options and CSV/Excel exports work cleanly.

### Gate E — Replacement & Processing
- [ ] Processing Job allows at most 3 accepted, posted Cut WIP pieces (4th broken piece excluded).
- [ ] Replacement demand on original Sales Order is exactly `1` (original ordered qty remains `4`).
- [ ] Replacement Cutting Job + Repack #1 completes the 4-piece order (`Remaining Demand = 0`).

### Gate F — Edge Cases
- [ ] Zero accepted pieces with usable remnants (Scenario A) posts remnants only; Processing Job blocked.
- [ ] Total material loss (Scenario B) blocks normal Repack #1 until finance policy is approved.
- [ ] Multi-sheet execution with independent per-sheet reconciliation.
- [ ] Over-assignment protection, conflicting reopening protection, duplicate confirmation block, duplicate Repack #1 block, concurrent allocation, and stale browser session reload prompt.

### Gate G — Permissions (Non-Admin Identities)
- [ ] Verify `Glass Cutting Operator`: can record/confirm execution; cannot reopen confirmed execution; cannot view internal cost fields; cannot select `Legacy`.
- [ ] Verify `Glass Production Planner`: can optimize, apply, clear, initialize, confirm, and reopen eligible jobs.
- [ ] Verify `Glass Sales User`: commercial workflow intact; no unauthorized manufacturing/cost mutation.
- [ ] Verify `Glass Manager`: full authorized oversight and reporting.

### Gate H — Regression & Cleanup
- [ ] Manual cutting, COP compatibility, PackingSolver, Layout Visualizer, cut maps & piece labels.
- [ ] Clear Plan immediately updates `total_raw_area_m2` (0 for empty draft; restored manual sheet area when replaced row existed) with no extra manual Save.
- [ ] Sales Order duplication preserves commercial specification fields and clears `gf_cutting_job`, `gf_processing_job`, `gf_cut_qty`, `gf_processed_qty`, and `gf_delivered_qty` both before and after save.
- [ ] Historical compatibility (`GF-CUT-2026-00005`, `GF-CUT-2026-00006`) and reports remain unchanged.
- [ ] Clean up all synthetic UAT transactions via official cancel/delete workflows.

---

## 4. Deployment & Rollback Reference (Manual Execution Only)

> [!WARNING]
> Do **not** run migration, build, cache clear, or restart commands until the release is approved for pre-production deployment.

### Pre-Production Deployment Commands (using `upstream`)
```bash
cd /home/frappe/frappe-preprod-bench/apps/glass_factory
git fetch upstream
git checkout preprod
git merge --ff-only feat/opt-2-5-actual-cutting-execution  # after PR/review merge to preprod
# or push/deploy approved revision from upstream/preprod

cd /home/frappe/frappe-preprod-bench
bench --site preprod-eagel-glass.stratos-solutions.tech migrate
FRAPPE_DOCKER_BUILD=1 bench build --app glass_factory --force
chmod 701 /home/frappe/frappe-preprod-bench/apps/glass_factory
chmod 701 /home/frappe/frappe-preprod-bench/apps/glass_factory/glass_factory
chmod -R a+rX /home/frappe/frappe-preprod-bench/apps/glass_factory/glass_factory/public
bench --site preprod-eagel-glass.stratos-solutions.tech clear-cache
bench restart
```

- **Migration required:** **Yes** (applies `set_no_copy_on_so_item_production_fields` to set `no_copy=1` on the 5 `Sales Order Item` custom fields).
- **Asset build required:** **Yes** (`gf_cutting_execution.js`, `gf_cutting_optimization.js`, and `glass_production_progress_report.js` changed).
- **Cache clear & restart required:** **Yes** (`hooks.py` added `Sales Order.before_insert`, and Python controllers/reports changed).

### Rollback Procedure
- Revert the deployed `glass_factory` checkout to `b8dd3b48147dd314d16aa9afa402339cb2fb0740`, rebuild assets, re-apply `chmod 701`/`a+rX`, clear cache, and restart `frappe-preprod-bench`.
- `no_copy=1` on `Sales Order Item` operational tracking fields is non-destructive and safe to leave in place during code rollback (no existing Sales Order rows are altered).
