# OPT-2.5.2 — Final Live UAT Remediation: Breakage Persistence, Dependency-Ordered Cancellation, Scrap Reporting & Processing Eligibility

**Milestone:** OPT-2.5.2
**Branch:** `feat/opt-2-5-actual-cutting-execution` (starting from `c413108`)
**Framework:** Frappe 16.55.2 · ERPNext 16.54.0 · MariaDB · PackingSolver 0.1.1492
**Status:** All automated unit, solver, Node UI, and real Frappe/MariaDB integration checks passed; live Desk browser UAT to be executed by Sol post-deployment on `preprod-eagel-glass.stratos-solutions.tech`.

---

## 1. Scope & Defects Remediated

| ID | Severity | Defect / Gap | Remediation Summary |
| --- | --- | --- | --- |
| `OPT251-LIVE-003` | P1 | Breakage Reason disappeared from `Cutting Job Piece` child row on blur/collapse/reopen, blocking save with `"Piece row 1: breakage reason is required when broken quantity is greater than zero."` | Removed destructive `frm.refresh_field("pieces")` on qty change; added synchronous DOM-to-model commit & flush guards on input/paste/change/blur/collapse/save; added dynamic mandatory indicators and row-focus validation UX. |
| `OPT251-LIVE-004` | P1 | Standard Desk Cancel on Repack #2 (`MAT-STE-2026-00022`) or Repack #1 (`MAT-STE-2026-00021`) showed `"Cancel All Documents"` spanning upstream `Sales Order`, `Cutting Job`, `Glass Processing Job`, and `Stock Entry` records. | Added scoped `override_whitelisted_methods` wrappers, scoped client `ignore_doctypes_on_cancel_all`, narrow server `ignore_linked_doctypes` in `on_cancel`, ERPNext v16 `Serial and Batch Bundle` consumption guards, wrong-order rejections, atomic `"Cancel with Reason"` workflow, and timeline audit logging. |
| `OPT251-LIVE-005` | P2 | `posted_scrap_area_m2` and `area_reconciliation_diff_m2` were populated prematurely while Repack #1 was still Draft and were not reset on Repack #1 cancellation. | Added `sync_cutting_job_posted_scrap()` (keeping `stock_posting.py` unchanged), reset posted scrap & diff when unposted/draft/cancelled, exposed `projected_scrap_m2` and `scrap_posting_status` in UI and Yield & Waste Report. |
| Processing Eligibility | Hardening | Empty linked `Glass Processing Job` drafts (e.g., `GF-PROC-2026-00006`) could be saved against a `Cutting Job` before Repack #1 was submitted. | Hardened `_validate_inputs_outputs()` for linked Processing Jobs (require submitted CJ, submitted Repack #1, positive eligible & remaining Cut WIP, non-empty inputs), preserved standalone manual processing (`cutting_job = None`), and added authorized legacy draft resolution without auto-deletion. |

**Protected files kept 0 lines changed:** `glass_optimizer.py`, `cop_parser.py`, `test_preproduction_source_contract.py`, `stock_posting.py`, `stock_valuation.py`, `samples/`, and `docs/optimization/samples/`.

---

## 2. OPT251-LIVE-003 — Breakage & Remnant Reason Persistence

### Verified Root Causes

1. **Destructive grid refresh:** `gf_cutting_execution.js` `refreshLocalExecutionTotals()` invoked `frm.refresh_field("pieces")` whenever `qty_cut` or `qty_broken` changed. In Frappe v16, `Grid.refresh()` triggers `GridRow.refresh()` → `GridRowForm.layout.refresh(doc)` → `BaseInput.refresh_input()`, overwriting active `<textarea>` DOM values from `locals[cdt][cdn]`.
2. **Frappe v16 skips `input` sync inside grids:** `ControlData.bind_change_event()` (`data.js:183`) checks `if (this.constructor.trigger_change_on_input_event && !this.in_grid())`, so text typed in `ControlSmallText` remains DOM-only until `change` fires AND async `frappe.run_serially` (`base_control.js:234` → `model.js:569`) completes.
3. **Unflushed close/save race:** `frappe.ui.form.close_grid_form()` (`grid.js:44`, invoked by `frm.save()` at `form.js:838`) calls `open_form.hide_form()` without firing `blur()`, immediately calling `layout.refresh(doc)` and wiping uncommitted text back to `""`. Even `toggle_view(false)` runs `hide_form()` synchronously before a `blur()` microtask commits to `locals`.

### Fixes Applied

- **`glass_factory/public/js/gf_cutting_execution.js`**:
  - Replaced `frm.refresh_field("pieces")` with targeted `gridRow.refresh_field("qty_remaining")` / `gridRow.refresh_field("qty_unaccounted")` and header summary refreshes.
  - Added synchronous `commitControlValueToModel()`, `flushOpenExecutionInputs()`, `bindGridRowTextSync()`, and `bindFormPersistenceGuards()` listening on `input`, `paste`, `change`, `blur`, `mousedown` (collapse/Save), and `keydown` (`Escape` / `Ctrl+S`).
  - Added `syncRowDynamicMandatory()`, `openAndFocusRowField()`, and `validateExecutionReasonsBeforeSave()` preserving dirty state and strict server-side validation.
  - Added request-sequence guard preventing stale async `get_execution_summary` responses from overwriting newer edits.
  - Added `syncScrapPostingPresentation()` and projected-scrap display inside `buildSummaryHtml()`.
  - Added `openCancelWithReasonDialog()` with duplicate-click in-flight lock.
- **`glass_factory/glass_factory/doctype/cutting_job/cutting_job.js`**:
  - Added `before_save`/`validate` flush & reason checks, `form_render` bindings for `Cutting Job Piece`, `Cutting Job Actual Remnant`, and `Cutting Job Piece Execution Allocation`, and input flushes before remnant resize recalculations.
- **Child DocType JSON metadata** (`mandatory_depends_on`):
  - `cutting_job_piece.json` (`broken_reason`): dynamic mandatory when `qty_broken > 0`.
  - `cutting_job_actual_remnant.json` (`variance_reason`): dynamic mandatory on Modified/Damaged/Lost recovery variance.
  - `cutting_job_piece_execution_allocation.json` (`broken_reason`): dynamic mandatory when `qty_broken > 0`.

Server-side required-reason validation remains strictly enforced; no fake reasons are auto-generated.

---

## 3. OPT251-LIVE-004 — Dependency-Ordered Manufacturing Cancellation

### Real Frappe Linked-Document Dependency Graph

Read-only verification on `preprod-eagel-glass.stratos-solutions.tech` showed `get_submitted_linked_docs` returning:
- `MAT-STE-2026-00022` (Repack #2) → `[MAT-STE-2026-00021, GF-CUT-2026-00009, SAL-ORD-2026-00007, GF-PROC-2026-00007]`
- `MAT-STE-2026-00021` (Repack #1) → `[MAT-STE-2026-00022, GF-PROC-2026-00007, SAL-ORD-2026-00007, GF-CUT-2026-00009]`
- `GF-PROC-2026-00007` and `GF-CUT-2026-00009` → 10 docs each (6 `Serial and Batch Bundle`s + upstream/downstream docs + `SAL-ORD-2026-00007`).

| From → To | Field / Mechanism | Classification | Cancel Behavior |
| --- | --- | --- | --- |
| `Stock Entry` (Repack #2) → `Glass Processing Job` | `gf_processing_job` | Parent manufacturing ref | Preserved (status reverts to `Processing In Progress`) |
| `Stock Entry` (Repack #2) → `Cutting Job` / `Sales Order` | `gf_cutting_job`, `gf_sales_order` | Upstream commercial/source ref | Excluded from Cancel All; SO stays `docstatus=1` |
| `Glass Processing Job` → `Stock Entry` (Repack #2) | `linked_stock_entry` | Genuine stock dependency | Server blocks PJ cancel while Repack #2 submitted |
| `Glass Processing Job` → `Cutting Job` | `cutting_job` | Upstream active allocation | Released on PJ cancel (`linked_processing_job` re-pointed/cleared) |
| `Stock Entry` (Repack #1) → `Glass Processing Job` | `gf_processing_job` | Reverse tracking backlink | Server blocks Repack #1 cancel while active PJ exists; cleared on PJ cancel |
| `Stock Entry` (Repack #1) → `Cutting Job` / `Sales Order` | `gf_cutting_job`, `gf_sales_order` | Upstream commercial/source ref | Excluded from Cancel All; SO stays `docstatus=1` |
| `Cutting Job` → `Stock Entry` (Repack #1) | `linked_stock_entry` | Genuine stock dependency | Server blocks CJ cancel while Repack #1 submitted |
| `Cutting Job` → `Glass Cutting Plan Allocation` | `parent` (`is_active=1`) | Active stock/plan allocation | Deactivated (`is_active=0`) on CJ cancel |
| `Sales Order Item` → `Cutting Job` / `Glass Processing Job` | `gf_cutting_job`, `gf_processing_job` | Active tracking backlink | Re-pointed to remaining submitted job or cleared on cancel |
| `Delivery Note Item` / `Sales Invoice Item` (`update_stock=1`) | `so_detail`, `gf_cutting_job`, `gf_processing_job`, SABB outward | Genuine downstream dependency | Strictly blocks Repack #2 / PJ / CJ cancellation |
| `Serial and Batch Bundle` → `Serial and Batch Entry` | `batch_no`, `qty < 0`, `type_of_transaction='Outward'` | ERPNext v16 stock movement ledger | Checked for consumed Remnant, Cut WIP, and Final batches |
| `Glass Processing Job` (empty legacy draft, e.g. `GF-PROC-2026-00006`) | `docstatus=0`, 0 inputs/outputs/ops, no `linked_stock_entry` | Historical empty draft | Excluded from deadlock checks; never auto-deleted |
| `Glass Payment Override` | `reference_doctype` / `reference_name` | Informational audit | Ignored on CJ cancel |

### Chosen Architecture & Justification

1. **Scoped `override_whitelisted_methods`** in `glass_factory/hooks.py` wrapping `frappe.desk.form.linked_with.get_submitted_linked_docs` and `cancel_all_linked_docs`:
   - 100% pass-through for all non-Glass ERPNext documents (ordinary `Stock Entry` transit transfers retain full standard Desk downstream link discovery).
   - Excludes upstream `Sales Order`, `Cutting Job`, `Glass Processing Job`, and `Serial and Batch Bundle` from Cancel All on Glass Factory vouchers.
   - Rejects direct bulk cancellation (`cancel_all_linked_docs`) naming protected upstream documents **or** any other Glass Factory `Raw to Cut WIP` / `Cut WIP to Final` `Stock Entry`.
2. **Scoped client `ignore_doctypes_on_cancel_all`** in `stock_entry_glass.js`, `cutting_job.js`, and `glass_processing_job.js` (untouched for non-Glass Stock Entries).
3. **Narrow server `ignore_linked_doctypes`** (no blanket `flags.ignore_links = True`):
   - `on_cancel_stock_entry` extends `ignore_linked_doctypes` with `("Cutting Job",)` for Repack #1 or `("Glass Processing Job",)` for Repack #2 after `StockEntry.on_cancel()` runs and before `Document.check_no_back_links_exist()`.
   - `CuttingJob.on_cancel` uses `("Glass Payment Override", "Stock Entry", "Glass Processing Job")` and `GlassProcessingJob.on_cancel` uses `("Cutting Job", "Stock Entry")` only after row-locked `assert_job_cancel_allowed()` passes.
4. **Controlled `"Cancel with Reason"` action** (`manufacturing_cancellation.cancel_glass_manufacturing_document`):
   - Enforces document & company cancel permissions, flow ownership checks, mandatory cancellation reason, row locks, duplicate/already-cancelled guards, standard `doc.cancel()` lifecycle (native ERPNext SLE/GL reversal & valuation), atomic rollback on any failure, and timeline `Comment` audit logging (actor, timestamp, reason) on both the cancelled document and its parent job.

### Before-and-After Manufacturing Lifecycle (4-Piece Reference Order, 2 Processed)

| Stage | Repack #2 | PJ | Repack #1 | CJ | SO | Accepted | Posted Cut WIP | Available / Ready | Stage Label |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Full Active | Submitted | Submitted | Submitted | Submitted | Submitted | 4 | 4 | 2 | `Partially Processed` |
| After Repack #2 Cancelled | **Cancelled** | Submitted (`Processing In Progress`) | Submitted | Submitted | Submitted | 4 | 4 | 2 (PJ alloc active) | `Processing Pending` |
| After PJ Cancelled | Cancelled | **Cancelled** | Submitted | Submitted (`Cut Stock Posted`) | Submitted | 4 | 4 | 4 | `Cut WIP` |
| After Repack #1 Cancelled | Cancelled | Cancelled | **Cancelled** | Submitted (`Ready for Cutting`) | Submitted | 4 (Awaiting 4) | 0 | 0 | `Cutting Submitted — Awaiting Repack` |
| After CJ Cancelled | Cancelled | Cancelled | Cancelled | **Cancelled** | **Submitted** | 0 (Rem. 4) | 0 | 0 | Demand restored to 4 |

---

## 4. OPT251-LIVE-005 — Draft vs Posted Scrap Accuracy

### Root Cause
`stock_posting.py:206-232` (`build_cutting_repack()`) wrote `posted_scrap_area_m2` and `area_reconciliation_diff_m2` during Draft Repack #1 creation, and `on_cancel_stock_entry()` never reset them.

### Fix (without modifying `stock_posting.py`)
- Added `sync_cutting_job_posted_scrap(cutting_job, exclude_stock_entry=None)` in `glass_factory/glass_factory/cutting_area.py`, called after `se.insert()` in `CuttingJob.create_repack_stock_entry()`, in `sync_parent_job_on_stock_entry_submit()`, and in `on_cancel_stock_entry()`.
- Added `projected_scrap_m2` and `scrap_posting_status` (`"Posted"`, `"Unposted (Draft Repack)"`, `"Unposted"`) in `glass_cutting_yield_and_waste_report.py`.
- Verified lifecycle for physical waste `0.144401 m²`:
  - Execution Confirmed (no Repack): posted `0.000`, diff `0.000000`, status `Unposted`.
  - Repack #1 Draft: posted `0.000`, diff `0.000000`, projected `0.144`, status `Unposted (Draft Repack)`.
  - Repack #1 Submitted: posted `0.144`, diff `+0.000401`, status `Posted`.
  - Repack #1 Cancelled: physical waste preserved (`0.144401`), posted reset to `0.000`, diff `0.000000`, status `Unposted`.

---

## 5. Processing Eligibility Hardening & Empty Legacy Drafts

- `GlassProcessingJob._validate_inputs_outputs()` now validates linked jobs (`cutting_job` set) even when `inputs` is empty:
  - Requires submitted `Cutting Job` (`docstatus = 1`).
  - Requires submitted Repack #1 (`Raw to Cut WIP`).
  - Rejects zero eligible posted Cut WIP (all-loss jobs).
  - Rejects zero remaining unallocated Cut WIP (fully allocated jobs).
  - Rejects empty linked drafts before Repack #1.
- `GlassProcessingJob.before_submit()` requires non-empty `inputs` and `outputs`.
- Standalone manual processing (`cutting_job = None`) remains preserved.
- Authorized legacy empty draft resolution: `resolve_empty_legacy_processing_draft(processing_job_name, action="unlink"|"delete", reason=None)` plus banner UI in `glass_processing_job.js`. Existing drafts (such as preprod `GF-PROC-2026-00006`) are never auto-deleted.

---

## 6. Breakage & Replacement Reconciliation

| Metric | Scenario A (2403×975 → 2403×900; lost 775×2581) | Scenario B (1575×2403 → 1575×2200; lost 3181×175) |
| --- | ---: | ---: |
| Raw input (3201×2601 mm) | `8.325801 m²` | `8.325801 m²` |
| Accepted output (3 × 1200×800 mm) | `2.880000 m²` | `2.880000 m²` |
| Recovered remnant | `2.162700 m²` | `3.465000 m²` |
| Broken glass (1 × 1200×800 mm) | `0.960000 m²` | `0.960000 m²` |
| Total lost remnant area | `2.180500 m²` | `0.876400 m²` |
| Kerf & trim | `0.142601 m²` | `0.144401 m²` |
| Irrecoverable waste | `3.283101 m²` | `1.980801 m²` |
| Balance difference | `0.000000 m²` | `0.000000 m²` |
| Posted scrap | `3.283 m²` | `1.981 m²` |
| Exact minus posted rounding | `+0.000101 m²` | `-0.000199 m²` |

All 20 end-to-end assertions (reasons persist across save/reload, confirm, submit, Repack #1 creates 3 Cut WIP / 1 recovered remnant / 0 lost remnant inventory, scrap rounding, SLE value net = `0.00`, GL balanced, remaining demand = `1`, replacement CJ creates `1`, total accepted = `4`, remaining = `0`, processing 4 before replacement rejected, processing 5 after replacement rejected, processing 2 on replacement CJ rejected, PJs attributed to source jobs) passed in `test_opt2_5_2_remediation_integration.py`.

---

## 7. Feature-Branch Deployment Commands (`upstream`, no merge into `preprod`)

> **Important:** Run these ONLY after explicit deployment approval. Never modify `main`, `preprod`, or production (`/home/frappe/frappe-bench`).

```bash
# 1. Backup pre-production database and files first
cd /home/frappe/frappe-preprod-bench
bench --site preprod-eagel-glass.stratos-solutions.tech backup --with-files

# 2. Fetch and check out feature branch from upstream
cd /home/frappe/frappe-preprod-bench/apps/glass_factory
git fetch upstream feat/opt-2-5-actual-cutting-execution
git checkout feat/opt-2-5-actual-cutting-execution
git pull --ff-only upstream feat/opt-2-5-actual-cutting-execution

# 3. Migrate DocType JSON updates (mandatory_depends_on), rebuild assets, enforce least-privilege nginx permissions
cd /home/frappe/frappe-preprod-bench
bench --site preprod-eagel-glass.stratos-solutions.tech migrate
bench build --app glass_factory
chmod 701 apps/glass_factory apps/glass_factory/glass_factory
chmod -R a+rX apps/glass_factory/glass_factory/public

# 4. Clear cache and restart services
bench --site preprod-eagel-glass.stratos-solutions.tech clear-cache
bench restart
```

### Rollback Procedure

```bash
# Revert code to prior revision c413108
cd /home/frappe/frappe-preprod-bench/apps/glass_factory
git checkout c413108

cd /home/frappe/frappe-preprod-bench
bench --site preprod-eagel-glass.stratos-solutions.tech migrate
bench build --app glass_factory
chmod 701 apps/glass_factory apps/glass_factory/glass_factory
chmod -R a+rX apps/glass_factory/glass_factory/public
bench --site preprod-eagel-glass.stratos-solutions.tech clear-cache
bench restart
# If DB rollback is required, restore the backup taken in step 1 via:
# bench --site preprod-eagel-glass.stratos-solutions.tech --force restore <backup.sql.gz>
```

---

## 8. Targeted Post-Deployment Sol UAT Checklist

1. **OPT251-LIVE-003 (Live Browser Grid Persistence):**
   - Create a fresh synthetic 4-piece order/CJ with approved & applied plan.
   - Initialize execution, expand piece row 1, change Accepted `4 → 3` and Broken `0 → 1`.
   - Type and paste a Broken Reason, tab out, blur, collapse row, reopen row, edit another field, resize remnant, add remnant variance reason, save, reload.
   - Confirm all reasons and quantities survive, dynamic mandatory markers appear, and confirm/submit succeeds.
2. **OPT251-LIVE-005 (Draft vs Posted Scrap):**
   - On a fresh draft Repack #1, verify UI and Yield & Waste Report show `Unposted (Draft Repack)`, projected scrap separately, posted scrap `0`, and diff `0`. Submit Repack #1 and verify posted scrap and rounding diff populate accurately.
3. **Processing Eligibility Hardening:**
   - Before submitting Repack #1 on a fresh CJ, confirm saving an **empty** linked Processing Job is rejected with an actionable message.
4. **OPT251-LIVE-004 (Controlled Reversal of Preserved Preprod Chain):**
   - Use preserved synthetic chain: `SAL-ORD-2026-00007` · `GF-CUT-2026-00009` · `GF-CPLAN-2026-00006` · `MAT-STE-2026-00021` · `GF-PROC-2026-00007` · `MAT-STE-2026-00022` · `GF-PROC-2026-00006`.
   - Verify standard Cancel on `MAT-STE-2026-00022` no longer offers Cancel All spanning upstream records.
   - Verify wrong-order cancels on `MAT-STE-2026-00021`, `GF-PROC-2026-00007`, and `GF-CUT-2026-00009` are rejected with actionable errors.
   - Cancel in reverse order with reasons:
     1. `MAT-STE-2026-00022` (Repack #2) → verify GL/SLE reversed (`-10,176.00 TZS` net inventory change), `GF-PROC-2026-00007` stays submitted, Production Progress shows `Processing Pending`.
     2. `GF-PROC-2026-00007` (PJ) → verify `Cut WIP` stage, available `4`.
     3. `MAT-STE-2026-00021` (Repack #1) → verify `GF-PROC-2026-00006` does **not** deadlock cancellation, posted scrap resets to `0`, stage `Cutting Submitted — Awaiting Repack`.
     4. `GF-CUT-2026-00009` (CJ) → verify `SAL-ORD-2026-00007` remains `docstatus=1`, remaining demand returns to `4`.
   - Resolve `GF-PROC-2026-00006` explicitly via the authorized empty-legacy-draft action (unlink or delete with audit note).
