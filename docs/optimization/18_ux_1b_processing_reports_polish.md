# 18 — UX-1B: Processing Workspace, Reviewed R2 Output, Reports, Remnant Batches & Planner Handoff

## 1. Status & Verdict

- **Branch:** `feat/ux-1b-processing-reports-polish`
- **Isolated worktree:** `/home/frappe/glass-factory-ux1b/glass_factory`
- **Base commit:** `b75c0fa2842b03d108734aeb257355fdc5a2761c` (`feat/ux-1-operational-simplification` — UX-1A.1 handover)
- **Stable release ancestor:** `dc6228797b200e2fb0a81f2e9266f423769221e5` (`opt-2.5.3-preprod-go`)
- **Active pre-prod checkout preserved:** `/home/frappe/frappe-preprod-bench/apps/glass_factory` remains untouched on `feat/ux-1-operational-simplification` @ `b75c0fa2842b03d108734aeb257355fdc5a2761c`
- **Shared assets manifest preserved:** `/home/frappe/frappe-preprod-bench/sites/assets/assets.json` SHA-256 `09f5771d99bcca5b95366ac0d490fb8ec64ce2c70cedb0ce76dc8eb4a5da3b5a`
- **Engineering verdict:** **`awaiting browser proof`** — all backend, unit, UI-contract, isolated esbuild/VM smoke, MariaDB integration, and genuine 2-connection concurrency tests pass; no local browser binary (Chromium/Chrome/Firefox/Playwright) is installed on this host, so rendered Desk screenshots and physical touch verification remain pending for Sol UAT.

> [!IMPORTANT]
> UX-1B ends at local handover on `feat/ux-1b-processing-reports-polish`. No push, merge, rebase, migration, shared build, deployment, service restart, live-site write, or role/permission change was performed. Keep UX-1B off the active UAT site until UX-1A.1 is accepted and integrated.

---

## 2. Deliverables Summary (B1–B5)

| Deliverable | Priority | Summary of Changes |
|---|---|---|
| **B1 — Glass Processing Job Workspace** | P1 | Added `processing_ux.py` and `gf_processing_ux.js` (registered in `glass_factory.bundle.js` and invoked by `glass_processing_job.js`). Displays job ID, cutting job, source movements, order line, deduplicated customer, size, thickness, Nos/m², source-specific remaining WIP & blockers, 3 separate states (Document / Operations / Finished Stock), completed/required op count & % (with empty state for zero required ops), server-ordered operations with stable row IDs, single recommended action without hiding valid parallel work, `Hole × 2` on 4 pcs shown as `4 Nos` (never 8 stock pieces), one-action permitted design drawings without leaking private filenames, `frm.dashboard.parent` mount with visible-ancestor fallback when inside a hidden tab, post-mount suppression of redundant read-only customer fields, dirty-form guard, duplicate-click guard, and Retry error card. |
| **B2 — Review Finished Goods Output & Repack #2** | P1 | Implemented strictly read-only `get_processing_output_review(processing_job)` (zero DB writes, no draft/batch creation) with separate **Create Draft Finished Goods Movement**, **Open Stock Entry**, and **Submit Finished Goods Movement** actions. Implemented `submit_reviewed_processing_stock_movement(processing_job, stock_entry, confirmed, expected_job_modified, expected_stock_entry_modified)` with no permissive defaults, strict `confirmed` check, row locks, exact linked draft identity, company/flow/belonging checks, both reviewed timestamps, operation completion & source-WIP revalidation, zero auto-create fallback, and savepoint rollback. Uses explicit non-cost allowlist + recursive cost stripping unless `can_view_costs()` is `True`. Extended `get_cancellation_blockers` (in shared `cutting_ux.py` / `gf_cutting_execution.js`) for `Glass Processing Job` and verified Glass Processing Repack `Stock Entry` records while returning `applicable: False` for ordinary Stock Entries. |
| **B3 — Operational Reports & Remnant Batches** | P2 | Polished `glass_production_progress_report`, `glass_cutting_yield_and_waste_report`, and `glass_stock_traceability_report` with priority leading columns, filtered deduplicated summary cards (`sales_order_item` for demand deduplication; 5-tuple Frappe report return), unconfirmed Planned/Projected vs Posted note, and explicit historical-receipt semantics banner/tooltip on `processing_eligible` (unchanged formula). Preserved all existing fieldnames, filters, export column contracts, and print support. Updated `remnant_inventory` with a single bounded commitment query (`qty_committed`, `qty_available`, `availability_status`), `exact_area_m2`, permission-masked origin links, and **View Batches** dialog with scaled proportions, commitment-derived availability, origin links, filtered Stock Ledger link, and cost redaction. |
| **B4 — Source Selection & Planner Handoff** | P2 | Extended `optimization/api.py` (`suggest_sources` read-only `own_committed_qty`; `get_optimization_status` area totals + `remnant_recovery_percent`) and `gf_cutting_optimization.js` (`openSourceSelector` splits **Reusable Remnants** vs **Full Sheets (Raw Sheets)** with Physical / Held / Available / Use columns, own-job hold, and explicit unsuitable/partial/unavailable labels; added candidate plans summary dialog with sheet count + Planned Finished Yield %, Reusable Recovery %, and Irrecoverable Waste % plus **View Layout** before approval; added `reusable_recovery_percent` to compare dialog). Preserved UX-1A.1 **Clear Plan** behavior intact. |
| **B5 — Responsive Behavior & Seven-Role Verification** | P1/P2 | Scoped CSS (`.gf-gp`, `.gf-gp-review`) with `44 × 44` CSS px controls, `:focus-visible` outlines, and breakpoints (`1024px`, `768px`, `510px`) supporting `1920×1080`, `1366×768`, `1363×936`, `1024×768`, and `768×1024` without horizontal overflow masking. Verified all 7 personas plus elevated non-Glass user and wrong-company user against actual installed permissions without modifying roles/DocPerms. |

### Out-of-Scope & Preserved Boundaries

- Zero DocType JSON schema changes vs `b75c0fa` (`DOCTYPE_JSON_DIFF_b75c0fa=0`).
- Zero manual `frappe.db.commit()` calls in production files (only inside `TestUX1BGenuineConcurrency` for the real 2-connection MariaDB race harness).
- Zero new permission bypasses; legacy controllers (`glass_processing_job.py`, `stock_movements.py`) left unmodified so older callers remain 100% compatible.
- All 7 protected paths are byte-identical to both `dc62287` and `b75c0fa`:
  - `glass_factory/glass_factory/glass_optimizer.py`
  - `glass_factory/glass_factory/cop_parser.py`
  - `glass_factory/glass_factory/stock_posting.py`
  - `glass_factory/glass_factory/stock_valuation.py`
  - `glass_factory/glass_factory/tests/test_preproduction_source_contract.py`
  - `samples/`
  - `docs/optimization/samples/`

---

## 3. Architecture & File Inventory

### Shared UX-1A Files (isolated in Commit 1)
- `glass_factory/glass_factory/cutting_ux.py` — extended `get_cancellation_blockers` for `Glass Processing Job` and verified Glass Processing Repack `Stock Entry` (`gf_created_by_glass_factory == 1` and flow in `Raw to Cut WIP` / `Cut WIP to Final`).
- `glass_factory/public/js/gf_cutting_execution.js` — `openCancelWithReasonDialog` fetches and renders `get_cancellation_blockers` only for `Cutting Job`, `Glass Processing Job`, or verified Glass Repack `Stock Entry`.
- `glass_factory/glass_factory/tests/test_ux1a_db_integration.py` — checkout path guard updated for `glass-factory-ux1b` (still rejecting `/apps/glass_factory/`); 6 report-tuple unpacks updated to `*_` for the Frappe-standard 5-tuple return.

### New / Modified UX-1B Files
- **Processing Workspace & R2 (Commit 2):**
  - `glass_factory/glass_factory/processing_ux.py` (new)
  - `glass_factory/public/js/gf_processing_ux.js` (new)
  - `glass_factory/public/js/glass_factory.bundle.js`
  - `glass_factory/glass_factory/doctype/glass_processing_job/glass_processing_job.js`
- **Reports & Remnants (Commit 3):**
  - `glass_factory/glass_factory/report/glass_production_progress_report/glass_production_progress_report.{py,js}`
  - `glass_factory/glass_factory/report/glass_cutting_yield_and_waste_report/glass_cutting_yield_and_waste_report.{py,js}`
  - `glass_factory/glass_factory/report/glass_stock_traceability_report/glass_stock_traceability_report.{py,js}`
  - `glass_factory/glass_factory/report/remnant_inventory/remnant_inventory.{py,js}`
- **Source Selection & Planner Handoff (Commit 4):**
  - `glass_factory/glass_factory/optimization/api.py`
  - `glass_factory/public/js/gf_cutting_optimization.js`
- **Tests & Docs (Commit 5):**
  - `glass_factory/glass_factory/tests/js/test_ux1b_processing_reports_ui.mjs` (new)
  - `glass_factory/glass_factory/tests/test_ux1b_unit.py` (new)
  - `glass_factory/glass_factory/tests/test_ux1b_db_integration.py` (new)
  - `docs/optimization/18_ux_1b_processing_reports_polish.md` (new)
  - `docs/optimization/README.md`

---

## 4. Concurrency Root-Cause Fix in `submit_reviewed_processing_stock_movement`

During genuine 2-connection MariaDB race testing (`TestUX1BGenuineConcurrency`), the initial implementation returned `[('ok', se), ('ok', se)]` even though `tabVersion` recorded only one `0 -> 1` submit (`9iuh79k97i` at `02:36:30.254697`).

**Root cause:** `submit_reviewed_processing_stock_movement` acquired `lock_job("Glass Processing Job", pj_name)` and `frappe.get_doc("Stock Entry", se_name, for_update=True)` and opened savepoint `sp_name` while `frappe.db.transaction_writes == 0`, then delegated to `locked.submit_repack_stock_entry()`. Inside `GlassProcessingJob.submit_repack_stock_entry()` (line 162 of `glass_processing_job.py`), `lock_job(self.doctype, self.name)` ran with default `allow_snapshot_reset=True`; seeing `transaction_writes == 0`, it executed `frappe.db.rollback()`, which dropped both row locks and destroyed the savepoint. Both threads passed revision and `docstatus == 0` checks; Thread 1 submitted `se`, and Thread 2 re-entered `submit_repack_stock_entry()`, observed `se.docstatus == 1`, skipped `se.submit()`, and returned `ok`.

**Fix:** `submit_reviewed_processing_stock_movement` now imports `guard_linked_movement` and `mark_posted_after_submit`, invokes `guard_linked_movement(locked, flow=PROCESSING_FLOW)` after strict linked-ID and revision checks, and submits `se` directly under the already-held `FOR UPDATE` row locks inside the savepoint (`se.submit()` → `se.reload()` → `docstatus == 1` check → SO item link update → `mark_posted_after_submit`). `glass_processing_job.py` and `stock_movements.py` were not modified. Re-test passed **1/1** (`ok_count == 1`, `err_count == 1`, single submitted Repack #2, `UNBALANCED_ACTIVE_GL: ()`).

---

## 5. Endpoint & Authorization Matrix

### New / Extended Whitelisted Endpoints

| Endpoint | Write? | Required Checks | Cost Gating |
|---|---|---|---|
| `glass_factory.glass_factory.processing_ux.get_processing_job_workspace_context(processing_job)` | No (read-only) | `require_doc_permission(job, "read")`, linked-doc & `File.is_downloadable()` checks | Always cost-free (`omit_cost_fields`) |
| `glass_factory.glass_factory.processing_ux.run_processing_workspace_action(processing_job, action, expected_modified)` | Yes (op status / recovery) | `require_doc_permission(job, "write")`, row lock, strict `expected_modified`, `require_stock_movement_authority` for recovery; rejects Repack #2 actions | Always cost-free (`omit_cost_fields`) |
| `glass_factory.glass_factory.processing_ux.get_processing_output_review(processing_job)` | No (read-only; zero drafts/batches) | `require_doc_permission(job, "read")`, company & linked-doc permission checks | Explicit allowlist + `omit_cost_fields` unless `can_view_costs()` is `True` |
| `glass_factory.glass_factory.processing_ux.submit_reviewed_processing_stock_movement(processing_job, stock_entry, confirmed, expected_job_modified, expected_stock_entry_modified)` | Yes (submit existing R2 draft only) | Strict `confirmed`, `require_doc_permission(job, "read")`, `require_stock_movement_authority(job, PROCESSING_FLOW)`, row locks on PJ & SE, linked ID match, `guard_linked_movement`, both revision checks, company/flow match, operation & source-WIP revalidation, savepoint rollback, zero auto-create | Always cost-free (`omit_cost_fields`) |
| `glass_factory.glass_factory.cutting_ux.get_cancellation_blockers(doctype, docname)` | No (read-only) | Extended for `Glass Processing Job` and verified Glass Repack `Stock Entry`; returns `applicable: False` for ordinary `Stock Entry` | Masked restricted IDs/URLs |

### Installed Role Sets (`glass_factory/glass_factory/authorization.py`)
- `COST_VIEW_ROLES`: `Glass Manager`, `Glass Production Planner`, `System Manager`
- `CUTTING_STOCK_ROLES`: `Glass Cutting Operator`, `Glass Manager`, `Glass Stock User`, `System Manager`
- `PROCESSING_STOCK_ROLES`: `Glass Manager`, `Glass Processing Operator`, `Glass Stock User`, `System Manager`
- `OPTIMIZATION_PLANNER_ROLES`: `Glass Manager`, `Glass Production Planner`, `System Manager`
- `GLASS_APP_ROLES`: `Glass Cutting Operator`, `Glass Manager`, `Glass Processing Operator`, `Glass Production Planner`, `Glass Sales User`, `Glass Stock User`

### Installed DocPerms Observed on `glass-factory-validation.local`

| DocType (Custom rows) | Role | R | W | C | S | X | D | Notes |
|---|---|---:|---:|---:|---:|---:|---:|---|
| `Sales Order` (Custom=3) | `Accounts User` | 1 | 0 | 0 | 0 | 0 | 0 | Read-only |
| `Sales Order` (Custom=3) | `Glass Manager` | 1 | 1 | 1 | 1 | 1 | 0 | Full lifecycle except delete |
| `Sales Order` (Custom=3) | `Glass Sales User` | 1 | 1 | 1 | 1 | 0 | 0 | Create/submit SO; no cancel |
| `Cutting Job` (Custom=4) | `Glass Cutting Operator` | 1 | 1 | 0 | 0 | 0 | 0 | Read/write |
| `Cutting Job` (Custom=4) | `Glass Manager` | 1 | 1 | 1 | 1 | 1 | 1 | Full |
| `Cutting Job` (Custom=4) | `Glass Production Planner` | 1 | 1 | 1 | 0 | 0 | 0 | Create/plan; no submit |
| `Cutting Job` (Custom=4) | `Glass Stock User` | 1 | 0 | 0 | 0 | 0 | 0 | Read-only |
| `Glass Processing Job` (Custom=0) | `Glass Manager` | 1 | 1 | 1 | 1 | 1 | 1 | Full |
| `Glass Processing Job` (Custom=0) | `Glass Processing Operator` | 1 | 1 | 0 | 0 | 0 | 0 | Read/write (Frappe v16 allows write on submitted PJ) |
| `Glass Processing Job` (Custom=0) | `Glass Production Planner` | 1 | 1 | 1 | 0 | 0 | 0 | Create/write; no submit |
| `Stock Entry` (Custom=2) | `Glass Manager` | 1 | 1 | 1 | 1 | 1 | 0 | Full lifecycle except delete |
| `Stock Entry` (Custom=2) | `Glass Stock User` | 1 | 1 | 1 | 1 | 1 | 0 | Full lifecycle except delete |
| `Serial and Batch Bundle` (Custom=0) | `Accounts User` | 0 | 0 | 0 | 0 | 0 | 0 | None of the 6 Glass roles hold `create=1` |
| `Delivery Note` (Custom=3) | `Accounts User` | 1 | 0 | 0 | 0 | 0 | 0 | Read-only |
| `Delivery Note` (Custom=3) | `Glass Manager` | 1 | 1 | 1 | 1 | 1 | 0 | Full lifecycle except delete |
| `Delivery Note` (Custom=3) | `Glass Sales User` | 1 | 1 | 1 | 1 | 0 | 0 | Create/submit; no cancel |

### Seven-Role & Edge-Identity Observed Outcomes

| Persona / Identity | Expected | Observed on `glass-factory-validation.local` |
|---|---|---|
| `Glass Sales User` | Order details allowed; processing/R2 submit denied | **PASS** — `PermissionError` on `submit_reviewed_processing_stock_movement` |
| `Glass Production Planner` | Cost review allowed; R2 submit denied | **PASS** — `can_view_costs=True`, `can_submit_movement=False`, `PermissionError` on R2 submit |
| `Glass Cutting Operator` | Cost-redacted reports & cutting scope; processing R2 denied | **PASS** — `PermissionError` on R2 submit; `Remnant Inventory` omits `valuation_rate`, `total_value`, `valuation_basis` |
| `Glass Processing Operator` | Workspace & ops allowed; cost redacted; R2 authority | **PASS** — `_find_cost_keys(rev_op) == []`, `can_submit_movement=True` (see SABB gap below for non-Admin `se.submit()`) |
| `Glass Stock User` | Stock authority on `Stock Entry` | **PASS (gap noted)** — holds full `Stock Entry` perms and is in `PROCESSING_STOCK_ROLES`, but has **no DocPerm row on `Glass Processing Job`** so direct `submit_reviewed_processing_stock_movement` denies via `require_doc_permission` unless granted read/write on `Glass Processing Job` |
| `Glass Manager` | Approval, review, reversal & cost viewing | **PASS (gap noted)** — authorized in `Glass Processing Job`, `Stock Entry`, `COST_VIEW_ROLES`, and `PROCESSING_STOCK_ROLES` (see SABB gap below) |
| `Accounts User` | Read-only accounting; shop-floor mutations denied | **PASS** — `PermissionError` on R2 submit; not in `COST_VIEW_ROLES` by default unless combined with Manager/Planner/System Manager |
| Elevated general user (`Stock Manager`, `Accounts Manager`, no Glass roles) | Denied Glass-specific R2 submit | **PASS** — `PermissionError` |
| Wrong-company `Glass Manager` | Denied cross-company R2 submit | **PASS** — `PermissionError` |

> [!WARNING]
> **Installed ERPNext v16 permission gap documented (no bypass added):** On `glass-factory-validation.local`, none of the 6 Glass roles hold `create=1` on `Serial and Batch Bundle`. When a non-Administrator user (e.g., `Glass Manager`, `Glass Processing Operator`, or `Glass Stock User`) executes `se.submit()` on a batch-tracked Repack #2, ERPNext's `on_submit` calls `SerialBatchCreation.make_serial_and_batch_bundle()` → `doc.save()`, raising `frappe.PermissionError`. The savepoint wrapper in `submit_reviewed_processing_stock_movement` rolls back cleanly so zero partial `docstatus=1` state leaks. Granting `Serial and Batch Bundle` create permission (and `Glass Processing Job` read/write for `Glass Stock User` if they should invoke the PJ review directly) is a separate role/configuration decision outside UX-1B scope.

---

## 6. Verification Evidence

### Automated Suites

| Suite | Runtime / Scope | Result |
|---|---|---|
| All 7 Node UI suites (`glass_factory/glass_factory/tests/js/*.mjs`) | Node test runner | **75/75 PASS** (`1364.91 ms`), including 11 new `test_ux1b_processing_reports_ui.mjs` tests |
| Isolated esbuild bundle | `/tmp/ux1b_isolated_build/glass_factory.bundle.js` (`258.5 kb`) | **PASS** — SHA-256 `7ffe0d4e3241d8d2532bd33b52e6895fc73fe70f924d6b2c89b4ea9e169258cb`, VM smoke mounted CJ + PJ on `dashboard.parent` without `.wrapper` |
| Python 3.14 isolated pytest (`/tmp/glass_opt1_venv`) | OPT-1 + PackingSolver + unit + contract + `test_ux1b_unit.py` | **210 passed, 2 skipped** (`85.42 s`) |
| Python 3.12 isolated pytest (`/tmp/glass_opt1_venv_py312`) | Same selection on Python 3.12 | **210 passed, 2 skipped** (`85.54 s`) |
| Existing MariaDB suites (savepoint-scoped FY `2027`, `FINAL_DELTA={}`) | `cold_test_glass_reports` (20/20), `test_glass_reports` warm (20/20), `test_ux1a_db_integration` (9/9), `test_opt2_5_3_db_integration` non-concurrency (5/5), `test_opt2_5_staged_cancellation` (7/7), `test_opt2_5_2_remediation_integration` (4/4), `test_opt2_5_1_frappe_integration` (5/5), `test_processing_job_actions` (6/6), `test_manual_mvp_contract` (7/7) | **83/83 OK** |
| `TestUX1BDBIntegration` (savepoint) | 4/0 baseline + drawings + staged reversal; 3/1 partial breakage + cap + 3-pc valuation; 0/2 remnants-only + total loss; R2 integrity/failure modes; 7-role + edge matrix; remnant transfer/reservation/multi-source WIP | **6/6 OK** (`19.456 s`), `SAVEPOINT_DELTA: {}` |
| `TestUX1BGenuineConcurrency` (real 2-connection MariaDB race) | Two threads submitting reviewed R2 simultaneously after `barrier.wait()` | **1/1 OK** (`6.254 s`), `ok_count == 1`, `err_count == 1`, single submitted R2, clean reverse-order cancellation, `UNBALANCED_ACTIVE_GL: ()` |

**Isolated pytest skip reasons (both Python 3.12 & 3.14):**
1. `glass_factory/glass_factory/optimization/tests/test_opt2_1_uat_hotfixes.py:270` — `could not import 'erpnext': No module named 'erpnext'`
2. `glass_factory/glass_factory/tests/test_opt2_5_actual_cutting_execution.py:1191` — `BLOCKED: requires migrated isolated ERPNext DB (bench migrate forbidden in this session)`

**Test-count parity explanation (202/2 vs 185/2 vs 210/2):**
- Prior OPT-2.5.3 handover: `202 passed, 2 skipped` (before UX-1A's 11 unit tests and UX-1B's 6 unit tests).
- UX-1A.1 handover (`185 passed, 2 skipped`): omitted the 19 contract tests in `test_preproduction_source_contract.py` (13) + `test_workflow_client_contract.py` (6). Including them gives `204 passed, 2 skipped` prior to UX-1B.
- UX-1B full selection adds `test_ux1b_unit.py` (6 tests) → **212 collected → 210 passed, 2 skipped**.

### Static, Schema & Isolation Checks
- `ruff check --select F,E9,B,C4` on all 10 new/modified `.py` files: **All checks passed**
- `node --check` on all 10 new/modified `.js`/`.mjs` files: **JS_SYNTAX_OK**
- JSON validation across worktree: **41/41 valid**
- `git diff --check`: **clean**
- Protected paths diff vs `dc62287` and `b75c0fa`: **0 / 0**
- DocType JSON diff vs `b75c0fa`: **0**
- `frappe.db.commit(` in modified/new production `.py` files: **0**
- Active checkout (`apps/glass_factory`): `feat/ux-1-operational-simplification` @ `b75c0fa2842b03d108734aeb257355fdc5a2761c` (unchanged)
- `sites/assets/assets.json` SHA-256: `09f5771d99bcca5b95366ac0d490fb8ec64ce2c70cedb0ce76dc8eb4a5da3b5a` (unchanged)

---

## 7. Validation-Site Baseline & Concurrency Side-Effect Reconciliation

`glass-factory-validation.local` operating company is `Other Glass Co` (`TZS`); site `today()` was `2027-01-01` while baseline `Fiscal Year` was `['2026']`. All savepoint suites left `DELTA = {}`. The two real committed `TestUX1BGenuineConcurrency` runs (one initial failing run demonstrating the nested `lock_job()` bug and one final passing run after the fix) cleanly cancelled every voucher in strict reverse dependency order and retained cancelled history + Fiscal Year `2027` (referenced by 8 cancelled GL rows; **not deleted**):

| Table / Metric | PRE Baseline | POST Final | Delta |
|---|---:|---:|---:|
| `Sales Order` | 299 | 301 | +2 (cancelled) |
| `Cutting Job` | 273 | 275 | +2 (cancelled) |
| `Glass Processing Job` | 238 | 240 | +2 (cancelled) |
| `Glass Cutting Plan` | 0 | 2 | +2 |
| `Glass Cutting Plan Allocation` | 0 | 2 | +2 |
| `Stock Entry` | 745 | 751 | +6 (cancelled) |
| `Stock Ledger Entry` | 1960 | 1992 | +32 (cancelled pairs) |
| `GL Entry` | 2639 | 2647 | +8 (cancelled) |
| `Batch` | 939 | 949 | +10 |
| `Bin` | 32 | 35 | +3 |
| `Serial and Batch Bundle` | 1676 | 1690 | +14 |
| `Fiscal Year` | `['2026']` | `['2026', '2027']` | +`2027` (retained for 8 cancelled GL rows) |
| `User` | 7 | 7 | 0 |
| `UNBALANCED_ACTIVE_GL` | `()` | `()` | 0 |

---

## 8. Focused Sol UAT Checklist

1. **Seven roles (UI + direct API):** `Glass Sales User`, `Glass Production Planner`, `Glass Cutting Operator`, `Glass Processing Operator`, `Glass Stock User`, `Glass Manager`, `Accounts User` — verify button visibility, cost redaction, drawing privacy, R2 submission (including confirming decision on `Serial and Batch Bundle` create perm & `Glass Stock User` PJ read/write perm), wrong-company denial, and elevated non-Glass user denial.
2. **Five viewports (rendered Desk):** `1920×1080`, `1366×768`, `1363×936`, `1024×768`, `768×1024` — verify workspace mounts visibly without `.wrapper` assumption, no clipped cards or horizontal overflow in routine dialogs, `44 × 44` CSS px controls, `:focus-visible` outlines, and physical touch ergonomics.
3. **Positive, partial, remnant-only & total-loss WIP:**
   - **4/0 baseline:** Polish, Hole × 2 (4 Nos, 8 total ops), Temper → reviewed R1 & R2 → final receipt, balanced GL, traceability, staged reversal.
   - **3/1 partial breakage:** source capped at 3 WIP / 6 hole ops, 4th piece rejected, 1 piece remains outstanding after R2, 3-piece valuation only.
   - **0/2 recovered off-cuts:** zero WIP blocks processing action, remnant-only stage preserved, 4 pcs demand preserved.
   - **Total loss:** stays Awaiting Finance with no implicit posting/write-off.
4. **R2 review & conflicts:** open/dismiss/refresh causes zero writes; missing ack blocked; stale job/SE revision blocked; identical-quantity replacement draft blocked; double-click and timeout refresh resolve linked movement; cost breakdown hidden for non-cost roles.
5. **Reports & remnant batches:** Production Progress priority columns & deduplicated filtered demand; Yield & Waste planned/projected vs posted scrap note; Traceability `processing_eligible` historical-receipt tooltip; Remnant Inventory **View Batches** scaled proportions, transfer origin retention, partial reservation status, Stock Ledger link, export & print parity.
6. **Planner handoff & UX-1A.1 continuity:** Reusable Remnants vs Full Sheets split, Physical/Held/Available/Use columns, 3 candidate plan area percentages + **View Layout** before approval, UX-1A.1 Clear Plan retaining assignment for re-optimization.

---

## 9. Remaining Limitations

- **No local browser binary:** Rendered Desk screenshots (active op cards, drawing modal, R2 review permitted/restricted, planner comparison, remnant batch detail) and physical touch verification could not be executed in this environment.
- **Role/DocPerm decisions intentionally deferred:** `Serial and Batch Bundle` create permission for Glass roles and `Glass Processing Job` DocPerm for `Glass Stock User` were observed and documented without modifying site permissions.
- **Historical validation-site FY `2027` & cancelled concurrency rows:** Retained honestly to preserve audit/GL referential integrity.

---

## 10. Review-Only Deployment & Rollback Steps (DO NOT RUN NOW)

After Sol accepts UX-1A.1 and any intervening UX-1A.1 fixes are integrated onto `feat/ux-1b-processing-reports-polish` and re-tested:

```bash
# 1. Confirm clean target checkout & record current HEAD + assets.json checksum
git -C /home/frappe/frappe-preprod-bench/apps/glass_factory rev-parse HEAD
sha256sum /home/frappe/frappe-preprod-bench/sites/assets/assets.json

# 2. Fast-forward/merge the reviewed UX-1B tip into the target pre-prod branch (no schema migration required)
cd /home/frappe/frappe-preprod-bench
bench build --app glass_factory
bench --site preprod-eagel-glass.stratos-solutions.tech clear-cache
bench --site preprod-eagel-glass.stratos-solutions.tech clear-website-cache
# Restart bench web/worker processes per pre-prod runbook (and restore 701 / a+rX public permissions if touched)
```

**Rollback (no DocType JSON changes exist):**
```bash
cd /home/frappe/frappe-preprod-bench/apps/glass_factory
git checkout <recorded-pre-ux1b-sha>   # or revert the UX-1B merge commit
cd /home/frappe/frappe-preprod-bench
bench build --app glass_factory
bench --site preprod-eagel-glass.stratos-solutions.tech clear-cache
bench --site preprod-eagel-glass.stratos-solutions.tech clear-website-cache
# Restart bench web/worker processes per pre-prod runbook
```

---

## 11. UX-1B.1 Pre-UAT Hardening Addendum

**Engineering verdict:** **`READY FOR PREPROD DEPLOY & COMBINED TRANSACTIONAL UAT`** (pending `bench migrate`, asset rebuild, permissions check, and live browser Transactional UAT on `preprod-eagel-glass.stratos-solutions.tech`).

### 11.1 P1 Fixes Closed (Base `52f5a33` → UX-1B.1)

1. **Fix 1 — Repack #1 Concurrency Parity & Savepoint Safety (`cutting_ux.py`, `authorization.py`, `processing_ux.py`):**
   - Refactored `submit_reviewed_cutting_stock_movement()` to preserve its exact signature while removing the re-entrant `locked.submit_repack_stock_entry()` call (which triggered `lock_job(..., allow_snapshot_reset=True)` → `frappe.db.rollback()` while `transaction_writes == 0`, dropping row locks).
   - Added `guard_linked_movement(locked, flow=CUTTING_FLOW)`, company match, `submitted_movements()` duplicate check, direct `se.submit()` + SO link update + `mark_posted_after_submit()` inside a named savepoint (`frappe.db.savepoint` / `rollback(save_point=...)`), with zero auto-create fallback.
   - Moved `check_expected_modified(se.modified, expected_stock_entry_modified)` **before** the `already_submitted` branch so concurrent losers with pre-submit timestamps fail closed (`ok_count == 1`, `err_count == 1`) while post-submit reloaded retries retain `already_submitted=True`.
   - Added `has_stock_movement_authority(job, flow)` in `authorization.py` supporting both write-authorized operators/managers and read-only `Glass Stock User` holding real company-scoped `Stock Entry` `create`/`submit` permissions.
   - **Scoped operator `Stock Entry` submit note (cost isolation preserved):** Because ERPNext `Stock Entry` / `Stock Entry Detail` cost fields (`basic_rate`, `valuation_rate`, `amount`, `additional_costs`) are `permlevel=0`, `Glass Cutting Operator` and `Glass Processing Operator` intentionally do NOT hold `Stock Entry` DocPerms. Both reviewed submission wrappers apply `se.flags.ignore_permissions = True` strictly on `se` **only** when `not frappe.has_permission("Stock Entry", "submit", doc=se)` **after** `require_stock_movement_authority`, `assert_movement_belongs`, and company match pass. `Glass Manager` and `Glass Stock User` run with `ignore_permissions=False`, and `Serial and Batch Bundle` / `Batch` always enforce real DocPerms.
   - `cutting_job.py`, `glass_processing_job.py`, and `stock_movements.py` remain unmodified.

2. **Fix 2 — `Serial and Batch Bundle` + Companion `Batch` Permissions (`install.py` + Patch):**
   - Added idempotent `sync_ux1b1_stock_posting_permissions()` in `glass_factory/install.py` and registered post-model-sync patch `glass_factory.patches.v0_0.setup_ux1b1_stock_posting_permissions` in `glass_factory/patches.txt` (zero `frappe.db.commit()` inside helper or patch).
   - **Companion permission discovered via live non-Admin R1 probe:** `erpnext.stock.doctype.batch.batch.get_batch_qty()` requires `Batch` `select` permission during Cutting Job `create_repack_stock_entry()` → `_validate_source_sheet_batches()`. Added strictly least-privilege `select=1` (`read=0, write=0, create=0, delete=0`), matching ERPNext's standard `Manufacturing User` / `Delivery User` / `Sales User` posture (`Batch` carries zero cost/rate/valuation fields).
   - **Exact permissions granted (before → after on `glass-factory-validation.local`):**

| DocType | Roles Granted | Before | After | Non-Glass / Restricted Roles |
|---|---|---|---|---|
| `Serial and Batch Bundle` (`permlevel=0`) | `Glass Manager`, `Glass Stock User`, `Glass Cutting Operator`, `Glass Processing Operator` | `Custom=0`, Std=16 (no Glass roles) | `Custom=20` (all 16 Std rows preserved + 4 Glass roles: `read=1, write=1, create=1, submit=1, cancel=1, delete=0`) | `Glass Sales User`, `Glass Production Planner`, `Accounts User` receive **no** write/create/submit/cancel; `Stock User` & `System Manager` preserved (`delete=1`) |
| `Batch` (`permlevel=0`) | `Glass Manager`, `Glass Stock User`, `Glass Cutting Operator`, `Glass Processing Operator` | `Custom=0`, Std=14 (no Glass roles) | `Custom=18` (all 14 Std rows preserved + 4 Glass roles: `select=1, read=0, write=0, create=0, delete=0`) | `Item Manager` preserved (`read/write/create/delete=1`); no cost/rate exposure |
| `Glass Processing Job` (`permlevel=0`) | `Glass Stock User` | No DocPerm row (`Custom=0`, Std=4) | Standard DocPerm reloaded (`Custom=0`, Std=5): `read=1, report=1, write=0, create=0, submit=0, cancel=0, delete=0` | `Glass Processing Job` DocType JSON updated (`glass_processing_job.json`); `sync_glass_report_permissions()` updated |

   - **Idempotency verified:** Patch executed **twice** on `glass-factory-validation.local` → `SABB Custom: 20 → 20`, `Batch Custom: 18 → 18`, `PJ Custom: 0 → 0`, `DUPLICATES: ()`.

3. **Fix 3 — `Glass Stock User` Read Access on `Glass Processing Job`:**
   - **DocType JSON change confirmed:** Added `{"read": 1, "report": 1, "role": "Glass Stock User"}` to `glass_factory/glass_factory/doctype/glass_processing_job/glass_processing_job.json` (matching `cutting_job.json`). `bench migrate` is required during deployment for both the JSON reload and the patch.
   - Verified in MariaDB (`test_05`, `test_07`) that a real non-Admin `Glass Stock User` (no `System Manager` / `Stock User`) CAN read `Glass Processing Job`, open workspace/review (cost-free), create Draft R1/R2, and submit reviewed R1/R2 with balanced SLE/GL, while receiving `PermissionError` on `start_operation`, field edits (`pj.save()`), and `complete_job()`.

### 11.2 UX-1B.1 Verification Results

| Suite / Check | Result |
|---|---|
| Node UI (all 7 `.mjs` files) | **75/75 PASS** (`621.90 ms`) |
| Isolated `esbuild` & VM smoke (`/tmp/ux1b1_isolated_build`, deleted afterwards) | **PASS** (`258.5 kb`, SHA-256 `7ffe0d4e3241d8d2532bd33b52e6895fc73fe70f924d6b2c89b4ea9e169258cb`) |
| Python 3.14 isolated pytest (`/tmp/glass_opt1_venv`) | **210 passed, 2 skipped** (`85.73 s`) |
| Python 3.12 isolated pytest (`/tmp/glass_opt1_venv_py312`) | **210 passed, 2 skipped** (`85.82 s`) |
| Existing MariaDB regression suites (cold + warm) | **83/83 OK** (`cold_test_glass_reports` 20/20, `test_glass_reports_warm` 20/20, `test_ux1a_db_integration` 9/9, `test_opt2_5_3_db_integration` non-concurrency 5/5, `test_opt2_5_staged_cancellation` 7/7, `test_opt2_5_2_remediation_integration` 4/4, `test_opt2_5_1_frappe_integration` 5/5, `test_processing_job_actions` 6/6, `test_manual_mvp_contract` 7/7) |
| `TestUX1BDBIntegration` (savepoint, incl. non-Admin matrix `test_07`, R1/R2 savepoint rollback `test_08`, R1/R2 cancel→recover→replace + full reverse `test_09`) | **9/9 OK** (`33.927 s`, `SAVEPOINT_DELTA: {}`) |
| `TestUX1BGenuineConcurrency` (real 2-connection MariaDB races for **both R1 and R2**) | **2/2 OK** (`6.712 s`, each `ok_count == 1, err_count == 1`, zero double deduction, `UNBALANCED_ACTIVE_GL: ()`) |
| Live non-Admin R1 & R2 probe (no `Administrator` / `System Manager` / `Stock User`) | **6/6 OK** (`R1 cutter/stock/manager` cost_keys=`[]`; `R2 processor/stock` cost_keys=`[]` & no `valuation`; `R2 manager` `valuation` visible) |
| Static & contract checks | Ruff (`F,E9,B,C4`) clean, JS syntax OK, **41/41** JSON valid, `git diff --check` clean, **0** new `frappe.db.commit(` in prod code, **0** diff lines across all 7 protected paths vs `dc62287` |

**Validation-site final state after UX-1B.1 R1+R2 committed concurrency runs** (all vouchers cleanly cancelled in reverse order, `UNBALANCED_ACTIVE_GL: ()`, `FINAL_FYS: ['2026', '2027']`, `FINAL_USERS: 7`):
- `CONC_DELTA` (this run): `Sales Order +2`, `Cutting Job +2`, `Glass Processing Job +1`, `Glass Cutting Plan +2`, `Glass Cutting Plan Allocation +2`, `Stock Entry +5`, `Stock Ledger Entry +28`, `GL Entry +8`, `Batch +9`, `Serial and Batch Bundle +12`.
- `FINAL_COUNTS`: `Sales Order 303`, `Cutting Job 277`, `Glass Processing Job 241`, `Glass Cutting Plan 4`, `Glass Cutting Plan Allocation 4`, `Stock Entry 756`, `Stock Ledger Entry 2020`, `GL Entry 2655`, `Batch 958`, `Bin 35`, `Serial and Batch Bundle 1702`.

**External active-checkout observation (left completely untouched by UX-1B.1):**
- Read-only reflog/mtime check confirmed `/home/frappe/frappe-preprod-bench/apps/glass_factory` was already externally checked out to `feat/ux-1b-processing-reports-polish` @ `52f5a3378daa1109c09547667e83cbd6d3e9a1ff` at `2026-12-31 21:31:11 +0000` (prior to UX-1B.1 start at `21:46:55Z`) with `sites/assets/assets.json` SHA-256 `b012e631011e4c34e19731a4e4d394c0a4ec722cc7b4416e0ae458c7106c9d36` (`21:31:13Z`). UX-1B.1 did not modify it.

### 11.3 Updated Pre-Production Deployment & Rollback Commands (REVIEW ONLY — DO NOT RUN HERE)

```bash
# 1. Backup pre-production DB & record current HEAD + assets.json checksum
cd /home/frappe/frappe-preprod-bench
git -C apps/glass_factory rev-parse HEAD
sha256sum sites/assets/assets.json
bench --site preprod-eagel-glass.stratos-solutions.tech backup --with-files

# 2. Update apps/glass_factory to the reviewed UX-1B.1 commit (from feat/ux-1b-processing-reports-polish)
git -C apps/glass_factory merge --ff-only <ux1b1-head-sha>

# 3. Migrate (REQUIRED for glass_processing_job.json + setup_ux1b1_stock_posting_permissions patch)
bench --site preprod-eagel-glass.stratos-solutions.tech migrate

# 4. Rebuild app assets, enforce least-privilege nginx permissions, clear caches, and restart
bench build --app glass_factory
chmod 701 apps/glass_factory apps/glass_factory/glass_factory
chmod -R a+rX apps/glass_factory/glass_factory/public
bench --site preprod-eagel-glass.stratos-solutions.tech clear-cache
bench --site preprod-eagel-glass.stratos-solutions.tech clear-website-cache
bench restart
```

**Rollback:**
```bash
cd /home/frappe/frappe-preprod-bench
git -C apps/glass_factory checkout 52f5a33   # or restore DB backup taken in step 1 to undo Custom DocPerm rows
bench --site preprod-eagel-glass.stratos-solutions.tech migrate
bench build --app glass_factory
chmod 701 apps/glass_factory apps/glass_factory/glass_factory
chmod -R a+rX apps/glass_factory/glass_factory/public
bench --site preprod-eagel-glass.stratos-solutions.tech clear-cache
bench --site preprod-eagel-glass.stratos-solutions.tech clear-website-cache
bench restart
```


---

## 12. UX-1B.2 Targeted UAT Polish (`UAT-02`, `UAT-03`, `UAT-04`)

**Base commit:** `f58b622` (`feat/ux-1b-processing-reports-polish`)  
**Schema impact:** **0 DocType JSON changes** vs `f58b622` — **no `bench migrate` required** (asset rebuild + cache clear + restart only).

### 12.1 Summary of Fixes

1. **`UAT-02` (P2) — Explicit Stock/GL Acknowledgement Gate on `Review Cutting Output` (R1):**
   - `glass_factory/glass_factory/cutting_ux.py`: Added `_assert_strict_confirmed(confirmed)` matching R2 (`True`, `int == 1`, or stripped case-insensitive `"1"` / `"true"` / `"yes"`). `submit_reviewed_cutting_stock_movement(..., confirmed=None)` now enforces `_assert_strict_confirmed(confirmed)` unconditionally as its first check — **strictly required, zero server-side bypass**.
   - `glass_factory/public/js/gf_cutting_ux.js`: Extracted/exported `buildCuttingOutputReviewHtml(rev, { ackChecked })`. Draft-ready state now displays a plain-language **Inventory & Ledger Impact** warning, renders an unchecked touch-friendly confirmation checkbox (`data-gf-rev-ack="1"`), keeps **Submit Cutting Stock Movement** (`data-gf-rev-submit="1"`) disabled until checked (and during in-flight requests), passes `confirmed: 1`, resets acknowledgement on refresh/create/recover/stale conflict, re-enables cleanly on non-stale error, and keeps the view strictly cost-free for non-cost roles.
2. **`UAT-03` (P2) — Resolved Warehouses & Provisional Valuation on `Review Finished Goods Output` (R2):**
   - `glass_factory/glass_factory/processing_ux.py`: Added strictly read-only, non-cost warehouse resolution (`_default_processing_warehouses`, `_resolve_readonly_warehouses_from_stock_entry`, `_pick_warehouse`) used by both `get_processing_job_workspace_context` and `get_processing_output_review` (real SE rows on Draft/Submitted → job row → R1 receipt warehouse → `Glass Factory Settings` defaults), safe for non-cost roles without `Stock Entry` DocPerms. Added `_lookup_readonly_cut_wip_rate` (supporting ERPNext v16 SABB-backed receipts via empty-batch `posted_cut_wip_material_rate` and `Bin` fallback) and updated `_compute_read_only_processing_valuation` to return `consumed_wip_value`, `processing_cost_value`, `finished_goods_value`, `finished_goods_unit_rate`, and `total_output_qty` both **before Draft** (`Provisional Estimate`) and **after Draft** (`Provisional — Draft Voucher`), transitioning to `Posted Voucher` after submit. Non-cost callers (`not can_view_costs()`) still receive zero cost/rate/valuation/amount keys (`_find_cost_keys(...) == []`).
   - `glass_factory/public/js/gf_processing_ux.js`: Valuation Summary now explicitly labels **Provisional** vs **Posted** cards and displays Consumed WIP Value, Capitalized Processing Cost, Finished Goods Total, and Rate / Piece (`<value> / Nos`) strictly when `can_view_costs === true && rev.valuation`.
3. **`UAT-04` (P3) — Actionable Guidance Instead of Silent No-Op on `Re-optimize`:**
   - `glass_factory/public/js/gf_cutting_optimization.js`: Added/exported `checkOptimizationPrerequisites` and `runOptimization`. Checks dirty/unsaved state (`Save Required`), empty pieces (`Fetch Glass Pieces`), zero assignable pieces (`No Assignable Glass Pieces`), and missing/incomplete source sheets (`Select Glass Sheets` alert + initial guidance banner inside the source selector dialog). Guards against duplicate in-flight solver submissions and clears cached `frm._gf_selected_sources` after `Clear Plan` without changing `Clear Plan` semantics.
   - `glass_factory/public/js/gf_cutting_ux.js`: Added explicit fallback `frappe.msgprint` guidance in `executePrimaryAction` for `optimize_cutting` / `resolve_stale_plan` / `retry_optimization` and `fetch_pieces`.

### 12.2 UX-1B.2 Verification Results

| Suite / Check | Result |
|---|---|
| Node UI (all 7 `.mjs` suites) | **76/76 PASS** (`533.20 ms`) |
| Isolated `esbuild` & VM smoke (temp dir deleted) | **PASS** (`266.8 kb`, `VM_SMOKE_OK 273195`) |
| Python 3.14 isolated pytest (`/tmp/glass_opt1_venv`) | **212 passed, 2 skipped** (`85.55 s`) |
| Python 3.12 isolated pytest (`/tmp/glass_opt1_venv_py312`) | **212 passed, 2 skipped** (`85.76 s`) |
| `TestUX1BDBIntegration` (savepoint, `glass-factory-validation.local`) | **9/9 OK** (`53.731 s`) — includes pre- & post-Draft R2 warehouse + provisional valuation checks, operator zero-cost checks, and R1 `confirmed` guard |
| `TestUX1BGenuineConcurrency` (real 2-connection R1 + R2 races) | **2/2 OK** (`5.726 s`), `UNBALANCED_ACTIVE_GL: ()` |
| `TestUX1ADBIntegration` (savepoint) | **9/9 OK** (`33.989 s`) — updated to pass `confirmed=1` + negative missing/`0` confirmation checks |
| `test_glass_reports` | **20/20 OK** (`0.763 s`) |
| Ruff (`F,E9,B,C4`), JS syntax, JSON validation, `git diff --check` | **All passed** (41/41 JSON valid, `git diff --check` clean) |
| DocType JSON diff vs `f58b622` | **0** |
| Protected paths diff vs `dc62287` (all 7 paths) | **0** |
| `frappe.db.commit(` calls in production code (`cutting_ux.py`, `processing_ux.py`) | **0** (1 docstring mention only) |

### 12.3 Pre-Production Asset-Rebuild Deploy Commands (No Migration Needed)

```bash
cd /home/frappe/frappe-preprod-bench
git -C apps/glass_factory merge --ff-only <ux1b2-head-sha>
bench build --app glass_factory
chmod 701 apps/glass_factory apps/glass_factory/glass_factory
chmod -R a+rX apps/glass_factory/glass_factory/public
bench --site preprod-eagel-glass.stratos-solutions.tech clear-cache
bench --site preprod-eagel-glass.stratos-solutions.tech clear-website-cache
bench restart
```
