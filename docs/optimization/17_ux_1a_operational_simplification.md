# 17 — UX-1A Operational Simplification (Handover & Verification)

**Branch:** `feat/ux-1-operational-simplification` (isolated checkout `/home/frappe/frappe-preprod-bench/ux1a_checkout/glass_factory`)
**Base release:** `dc6228797b200e2fb0a81f2e9266f423769221e5` (`upstream/preprod`, tag `opt-2.5.3-preprod-go`, tree `344b558749466a07e2951a3330515153c798ef61`, equal to `f6a36e7^{tree}`, 0 intervening commits)
**Database migrations required:** **None** (0 DocType JSON schema changes)
**Protected 7 paths diff vs `dc62287`:** **0 lines** (byte-identical)

> [!IMPORTANT]
> Local commits only were created in the isolated checkout. No push, merge, tag change, deployment, migration, shared asset build, service restart, live settings/role/Finance policy change, or live UAT was executed.

---

## 1. Executive Summary

UX-1A simplifies day-to-day Cutting Job shop-floor and warehouse workflows using native Frappe Desk controls while preserving all DocType names, fieldnames, stored states, public API compatibility, authorization boundaries, and stock/GL invariants:

1. **Defect 2A fixed (no stale area totals):** Edits invalidate derived area displays immediately before blur (typing, paste, steppers, remnant changes, grid edits) across both the Cutting Job form and the **Record Cutting Results** dialog. Provisional previews never mutate persisted derived fields on `frm.doc`.
2. **Defect 2B fixed (live Start Processing eligibility):** A single shared server-side rule (`evaluate_processing_start_eligibility` / `get_processing_start_eligibility`) gates `Start Processing` on both **Cutting Job** and verified **Glass Cutting Repack Stock Entry** forms and rechecks eligibility at execution time.
3. **Guided Cutting Job workspace:** Displays order/customer links, dimensions/thickness, approved source/batch, deduplicated order-line remaining demand (never summed across jobs), compact 4-domain status badges (`Doc`, `Plan`, `Execution`, `Stock`), one prominent permitted workflow action, role handoff messages, and collapsed advanced sections.
4. **Record Cutting Results dialog:** Native responsive `frappe.ui.Dialog` with explicit initialization (`Start with All Pieces Good` vs blank), 44 px touch steppers, `All Good`/`All Broken` shortcuts, inline validation, explicit-zero preservation, blank-draft Save Progress, stable off-cut row keys reconciled after save, live balance strip, conflict retention, dirty-parent protection, and strict `Review & Confirm` separation.
5. **Review Cutting Output dialog:** Read-only preview with zero manufacturing writes, strict recursive cost omission when `not can_view_costs()`, provisional vs posted valuation basis for authorized cost roles, and separated **Create Draft Cutting Output Movement**, **Open Stock Entry** (read-only), and **Submit Cutting Stock Movement** (`submit_reviewed_cutting_stock_movement`).
6. **Display-only Sales Order Glass hint:** Summarizes reliable piece counts and m² for Glass rows without modifying commercial quantities, pricing, submitted documents, or ordinary items.

---

## 2. Before / After Evidence for the Two Observed Defects

### Defect 2A — Never Display Stale Area Totals as Current

| Aspect | Before (`dc62287`) | After (UX-1A) |
|---|---|---|
| 4-good → 4-broken edit before Save | Piece counts updated immediately while produced area (`3.840000 m²`) and calculated waste (`0.144401 m²`) stayed stale until Save. | Immediately replaces affected displays with `"Calculating…"` (or `"Save to recalculate areas"` for fractional/negative/unsupported input) on `input`, `change`, `paste`, stepper, remnant, and grid edits before blur. |
| Derived fields on `frm.doc` | Risk of displaying stale persisted figures as current. | Provisional preview never writes to persisted derived fields on `frm.doc`. |
| Out-of-order / closed-dialog responses | No shared debounced preview controller. | `createAreaPreviewController` debounces read-only calls to `preview_cutting_execution` and discards responses for earlier edit versions, switched jobs, or disposed dialogs. |
| Authoritative confirmation | Relied on clean form alone. | Requires successful save + refreshed authoritative revision (`expected_modified`), explicit confirmation checkbox, and zero `confirm_blocking_errors`; any further edit invalidates reviewed state. Conflicts retain user edits for comparison. |
| Draft vs posted scrap | Could conflate projected and posted values. | Distinguishes `Unsaved Preview`, `Saved Reconciliation`, `Projected Scrap (Unposted)` (3-decimal stock precision), and `Posted Scrap` (derived from actual submitted movement). |

### Defect 2B — Decide Whether Processing Can Start Now

Shared rule in `glass_factory/glass_factory/cutting_ux.py`: `classify_processing_eligibility` / `evaluate_processing_start_eligibility` / `get_processing_start_eligibility`, enforced on **Cutting Job** (`cutting_job.py`, `cutting_job.js`) and **Glass Cutting Repack Stock Entry** (`stock_entry_hooks.py`, `stock_entry_glass.js`).

| Historical Pattern | Stage | Posted WIP | Processed | Ready Now | Traceability `processing_eligible` | UX-1A UI Behavior |
|---|---|---:|---:|---:|---|---|
| `GF-CUT-2026-00005` | Delivered | 1 | 1 | 0 | `Yes` | `View History` (no `Start Processing`) |
| `GF-CUT-2026-00006` | Processed | 4 | 4 | 0 | `Yes` | `View Existing Work` (links readable Processing Job; no `Start Processing`) |
| `GF-CUT-2026-00014` | Remnants only | 0 | 0 | 0 | `No` | Explains 0 Cut WIP posted and 4 pieces still needed on the order; offers `Plan Replacement Cutting Job` only when authorized |

**Traceability Report `processing_eligible` semantics (preserved intact):**
In `glass_factory/glass_factory/report/glass_stock_traceability_report/glass_stock_traceability_report.py` (lines 371–378), `processing_eligible` is `"Yes"` iff `posted_wip > 0`, else `"No"`. It records the **historical cutting-event eligibility** (whether Repack #1 posted positive Cut WIP), **not** live remaining processable WIP right now. Report semantics were intentionally left unchanged; the live gating is performed exclusively by `get_processing_start_eligibility` and rechecked server-side in `CuttingJob.start_processing()` and `start_processing_from_stock_entry()`.

---

## 3. Action Map, Precedence, Dialogs & Display-Only Hint

### Primary Action Precedence (`resolve_cutting_job_primary_action`)

1. **Cancelled (`docstatus == 2`)** → `View History` (read-only)
2. **Total material loss (Scenario B)** → `Awaiting Finance` (disabled; blocks stock posting)
3. **Stale / failed / infeasible optimization plan (draft)** → `Re-optimize Cutting` / `Review & Re-run Optimization` (or `Planner Review Required` handoff)
4. **Active payment hold** → `Payment Hold` (disabled with handoff)
5. **Draft lifecycle:** no demand (`Fetch Glass Pieces`) → running/queued (`Optimization Running…`, prevents duplicates) → candidate (`Review & Approve Layout`) → approved (`Apply Approved Layout`) → no sources (`Select Sources & Optimize`) → confirmed (`Submit Cutting Job`) → in progress & valid (`Review & Confirm`) → incomplete (`Continue Cutting Results`) → source ready (`Optimize Cutting` / `Record Cutting Results`)
6. **Submitted lifecycle:** cancelled movement (`Recover Cancelled Movement`) → no movement (`Review Cutting Output`) → draft movement (`Review Draft Movement`) → submitted movement (deferred to `get_processing_start_eligibility`: `Start Processing`, `Plan Replacement Cutting Job` / `Zero Cut WIP Posted`, `View History`, or `View Existing Work`)

### Dialog & Touch Design
- **Record Cutting Results:** 1 click to open, 0 routine child-row editors, 44 px minimum touch controls (`min-height: 44px; min-width: 44px`), responsive `@media (max-width: 768px)` layout with `overflow-x: hidden`.
- Blank counts stay `None` (unaccounted) on Save Progress and are **never** classified as broken; explicit `"0"` is preserved as `0.0`.
- Untouched `execution_notes` and unfamiliar legacy `broken_reason` values are preserved verbatim.
- Unsaved `Additional Recovery` off-cuts use stable `client_row_key` values (e.g. `NEW-REM-1`) reconciled via `remnant_key_map` after save; persisted rows are always targeted by `name`.
- Unrelated dirty parent-form edits are disclosed inside the dialog and never silently saved or discarded on confirm.

---

## 4. Endpoints & Permission Boundaries

| Endpoint | Write? | Auth / Role Gate | Cost Visibility |
|---|---|---|---|
| `cutting_ux.preview_cutting_execution` | **No** (0 writes) | `Cutting Job` `read` (company isolated) | Always cost-free (`omit_cost_fields`) |
| `cutting_ux.save_cutting_execution_results` | Yes (single txn, locked) | `require_execution_access(job, "write")` + `expected_modified` + allowlisted fields + strict row-key validation | Always cost-free |
| `cutting_ux.get_processing_start_eligibility` | **No** (0 writes) | `read` on `Stock Entry` / `Cutting Job` | Always cost-free |
| `cutting_ux.get_cutting_job_workspace_context` | **No** (0 writes) | `Cutting Job` `read` | Always cost-free |
| `cutting_ux.get_cancellation_blockers` | **No** (0 writes) | `read` on target doc; unreadable blocker doc names masked as `Restricted <DocType>` (`name: null`) | Always cost-free |
| `cutting_ux.get_cutting_output_review` | **No** (0 writes) | `Cutting Job` `read` | `can_view_costs()` only; recursively omits all cost/rate/valuation/price/profit/currency/amount/margin keys (including `can_view_costs` itself when false) |
| `cutting_ux.submit_reviewed_cutting_stock_movement` | Yes (delegates to `submit_repack_stock_entry`) | `require_stock_movement_authority(job, CUTTING_FLOW)` + `expected_job_modified` + `expected_stock_entry_modified`; never auto-creates a draft | Always cost-free |
| `optimization.api.suggest_sources` (updated) | **No** | `require_optimization_planner_access(job, "write")` | Strips `valuation` and `cost_basis_by_material` when `not can_view_costs()` |

**Verified authority separation:** `gf-planner@validation.local` (`Glass Production Planner`) has `can_view_costs() == True` and can read valuation in `get_cutting_output_review`, yet receives `PermissionError` on both `create_repack_stock_entry()` and `submit_reviewed_cutting_stock_movement()`. `gf-operator@validation.local` (`Glass Cutting Operator`) has stock posting authority without cost visibility; all cost keys are stripped recursively. Cross-company `gf-other@validation.local` (`Glass Validation`) is denied on `Other Glass Co` documents.

---

## 5. Verification Results by Suite

### Non-Database & Static Suites

| Suite | Environment | Result |
|---|---|---|
| Node UI (all 6 `.mjs` files, incl. 12 new UX-1A tests) | Node (`node --test`) | **58 passed, 0 failed, 0 skipped** (`494.05 ms`) |
| Python 3.14 isolated + PackingSolver (`0.1.1492`) | `/tmp/glass_opt1_venv` | **202 passed, 2 skipped** (`85.68 s`) |
| Python 3.12 isolated + PackingSolver (`0.1.1492`) | `/tmp/glass_opt1_venv_py312` | **202 passed, 2 skipped** (`87.57 s`) |
| Ruff (`F,E9,B,C4`) on modified/new Python files | `/tmp/glass_opt1_venv/bin/ruff` | **All checks passed (0 errors)** |
| JS syntax (`node --check`) on 8 modified/new `.js`/`.mjs` files | Node | **8/8 OK** |
| JSON validation across repository | `python3` | **41 files valid, 0 errors** |
| Whitespace (`git diff --check`) | Git | **OK** |
| Protected 7 paths diff vs `dc62287` | Git | **0 diff lines (CLEAN)** |

### Sequential MariaDB Suites (`glass-factory-validation.local`)

Verified runtime before execution: `glass_factory.__file__` = `/home/frappe/frappe-preprod-bench/ux1a_checkout/glass_factory/glass_factory/__init__.py`, `frappe.get_app_path("glass_factory")` = `/home/frappe/frappe-preprod-bench/ux1a_checkout/glass_factory/glass_factory`, `site` = `glass-factory-validation.local`.

| # | Suite | Run | Pass | Fail | Err | Skip | 11-Table Delta |
|---|---|---:|---:|---:|---:|---:|---|
| 1 | `test_ux1a_db_integration` (rerun after 4 test-code fixes) | 6 | 6 | 0 | 0 | 0 | `{}` |
| 2 | `test_opt2_5_3_db_integration` (incl. genuine 2-connection allocation race) | 6 | 6 | 0 | 0 | 0 | `{}` |
| 3 | `test_opt2_5_staged_cancellation` | 7 | 7 | 0 | 0 | 0 | `{}` |
| 4 | `test_opt2_5_2_remediation_integration` | 4 | 4 | 0 | 0 | 0 | `{}` |
| 5 | `test_opt2_5_1_frappe_integration` | 5 | 5 | 0 | 0 | 0 | `{}` |
| 6 | `test_glass_reports` | 19 | 18 | 1* | 0 | 0 | `{}` |
| 7 | `test_processing_job_actions` | 6 | 6 | 0 | 0 | 0 | `{}` |
| 8 | `test_manual_mvp_contract` | 7 | 7 | 0 | 0 | 0 | `{}` |

*\*Pre-existing baseline failure confirmed identically on live `dc62287` (`apps/glass_factory`): `TestProductionProgressStageInReport.test_progress_report_derives_cut_wip_stage` (`AssertionError: 'Planned' != 'Cut WIP'`). Left untouched as out of scope for UX-1A.*

### Precision Fixture Verified in Both Isolated Unit (Py 3.12 / 3.14) and Real MariaDB

Sheet `3201 × 2601 mm` (`8.325801 m²`), 4 × `1200 × 800 mm` pieces (`3.840000 m²`), off-cuts `1575 × 2403 mm` + `3181 × 175 mm` (`4.341400 m²`), kerf/trim `0.144401 m²`:

| Case | Good m² | Broken m² | Measured Waste m² | Projected Scrap m² | Posted / Diff |
|---|---:|---:|---:|---:|---|
| 4 / 0 | 3.840000 | 0.000000 | 0.144401 | 0.144 | Unit & DB preview verified |
| 3 / 1 | 2.880000 | 0.960000 | 1.104401 | 1.104 | Unit & DB preview verified |
| 0 / 4 | 0.000000 | 3.840000 | 3.984401 | 3.984 | Draft `0.0` → Posted `3.984`, diff `+0.000401`, ready WIP `0`, remaining demand `4`, Traceability `No` |
| 4 / 0 resized `1500×2200` + lost `3181×175` | 3.840000 | 0.000000 | 1.185801 | 1.186 | Lost `1.041400 m²` independently verified |

---

## 6. Cleanup & 11-Table Reconciliation Evidence

All DB tests executed inside savepoints with zero manual audit deletion.

| Table | PRE Baseline | FINAL POST | Delta |
|---|---:|---:|---:|
| Sales Order | 299 | 299 | 0 |
| Cutting Job | 273 | 273 | 0 |
| Glass Processing Job | 238 | 238 | 0 |
| Glass Cutting Plan | 0 | 0 | 0 |
| Glass Cutting Plan Allocation | 0 | 0 | 0 |
| Stock Entry | 745 | 745 | 0 |
| Stock Ledger Entry | 1960 | 1960 | 0 |
| GL Entry | 2639 | 2639 | 0 |
| Batch | 939 | 939 | 0 |
| Bin | 32 | 32 | 0 |
| Serial and Batch Bundle | 1676 | 1676 | 0 |

Cross-job allocation & stock reconciliation verified from a **second Cutting Job** (`cj2`):
`3/3 (initial) → 3/2 (applied plan, submitted CJ1, draft Repack #1) → 2/2 (submitted Repack #1 + Cut WIP batch provenance + balanced GL + Bin delta -1/+4) → 3/2 (cancelled Repack #1) → 3/3 (cancelled CJ1, SO submitted, remaining demand 4, Bin restored)`.

---

## 7. Honest Limitations & Pending Verification

- **No headless browser / Chromium binary is installed** in this host environment, and building/restarting live pre-production assets was prohibited. Real browser checks at `1920×1080`, `1366×768`, `1024×768`, and `768×1024`, real tablet touch tests, and 7-role human operator acceptance tests remain **pending controlled UAT**.
- Historical UAT records remain read-only; no Finance write-off policy change was made (Scenario B remains `Awaiting Finance` pending Finance approval).
- `OPT252-OBS-002` (core Frappe grid behavior) was left untouched per scope.

---

## 8. Focused Browser UAT Steps (After Controlled Deployment)

1. Open a draft Cutting Job in **Applied** / **In Progress** state across `1920×1080`, `1366×768`, `1024×768`, and `768×1024`. Confirm 1-click access to **Record Cutting Results**, 0 routine child-row editors, 44 px touch controls, no horizontal scroll, stable focus, and visible inline errors.
2. Edit Good/Broken from `4/0` to `0/4` before blur (both in the dialog and existing grid) and confirm stale `3.840000` / `0.144401` immediately change to `Calculating…` / `Unsaved Preview`. Verify `Ctrl+S` flushes notes and closing a dirty dialog prompts confirmation.
3. Verify partial/incomplete blank Save Progress leaves pieces unaccounted (not broken) and keeps `Review & Confirm` disabled with visible blocking reasons.
4. Submit a job and verify **Review Cutting Output** under both a **cost-view** role (Planner — sees provisional valuation, cannot post stock) and a **non-cost** role (Cutting Operator — zero Valuation column or cost numbers, can create draft & explicitly submit).
5. Open historical patterns `GF-CUT-2026-00005`, `GF-CUT-2026-00006`, and `GF-CUT-2026-00014` read-only and verify none show `Start Processing`.
6. Open a Glass Sales Order and verify the display-only piece/m² hint appears without altering commercial quantities, rates, or ordinary items.

---

## 9. Deployment & Rollback Reference (Review Only — Do NOT Execute Yet)

No DocType JSON schema changed, so **no `bench migrate` is required**. An asset build, least-privilege permissions, cache clear, and restart are required because JS bundle files were added/modified.

**Deploy to pre-production (after push/review approval):**
```bash
# 1. Back up pre-production DB & site config first
cd /home/frappe/frappe-preprod-bench
bench --site preprod-eagel-glass.stratos-solutions.tech backup --with-files

# 2. Fast-forward preprod to approved commit via upstream
git -C apps/glass_factory fetch upstream
git -C apps/glass_factory status --short --branch
git -C apps/glass_factory merge --ff-only upstream/preprod

# 3. Rebuild glass_factory assets and preserve least-privilege nginx permissions
bench build --app glass_factory
chmod 701 apps/glass_factory apps/glass_factory/glass_factory
chmod -R a+rX apps/glass_factory/glass_factory/public

# 4. Clear cache and restart services (no migrate needed)
bench --site preprod-eagel-glass.stratos-solutions.tech clear-cache
bench restart
```

**Rollback to `opt-2.5.3-preprod-go` (`dc62287`):**
```bash
cd /home/frappe/frappe-preprod-bench
git -C apps/glass_factory checkout preprod
git -C apps/glass_factory reset --hard opt-2.5.3-preprod-go
bench build --app glass_factory
chmod 701 apps/glass_factory apps/glass_factory/glass_factory
chmod -R a+rX apps/glass_factory/glass_factory/public
bench --site preprod-eagel-glass.stratos-solutions.tech clear-cache
bench restart
```

> [!NOTE]
> Finance write-off policy for Scenario B total material loss and production release approval (`main` / `eagel-glass.stratos-solutions.tech`) remain separate decisions from readiness for controlled pre-production UAT.

---

## 10. UX-1A.1 Remediation Addendum (`UX1A-SOL-UAT-20261231-1412`)

**Verdict:** `awaiting browser proof` (all source, isolated bundle, Node VM, Python 3.12/3.14, and MariaDB regressions pass; no Chromium/Chrome/Firefox/Playwright browser binary exists on this host, so rendered Desk UI verification at `1363×936` and narrow viewports remains pending controlled browser testing).
**Base UX-1A commit:** `a89070741d1960eab3f0338b65c1e23472104cbd`
**Release anchor:** `dc6228797b200e2fb0a81f2e9266f423769221e5` (`opt-2.5.3-preprod-go`)
**Active pre-production checkout & assets:** untouched (`apps/glass_factory` at `a890707`, served bundle `glass_factory.bundle.ZIKM4OLH.js`)
**Protected 7 paths diff vs `dc62287`:** **0 lines** (byte-identical)

### 10.1 Confirmed Root Causes & Minimal Fixes

| Item | Confirmed Root Cause | Fix & Files |
|---|---|---|
| **P1 — Missing Guided Workspace & Inaccessible Collapsed Sections** (`GF-CUT-2026-00015`) | 1) `mountWorkspaceContainer(frm)` checked `frm.dashboard.wrapper`, which does not exist on Frappe v16 `FormDashboard` (`3d1284c5`: exposes `this.parent`, not `.wrapper`).<br>2) `render(frm)` ran `collapseAdvancedSections(frm, ctx)` before mounting and collapsed `section_pieces`, `section_source_sheets`, and `section_area_reconciliation`, which are **not** marked `collapsible: 1` in `cutting_job.json` (no `.collapsible` class, click/Enter handler, `tabindex`, or chevron), permanently hiding `.section-body`.<br>3) Node UI tests had mocked a non-existent `frm.dashboard.wrapper`.<br>4) `render(frm)` lacked an error/retry path, rendered a duplicate secondary `Record Cutting Results` button on Applied drafts, did not clear/placeholder `.gf-ux-workspace` across route switches, and left Frappe's top-right `Submit` button prominent on unconfirmed clean drafts. | `glass_factory/public/js/gf_cutting_ux.js`: mount on `frm.dashboard.parent` (calling `dashboard.show()` and removing `empty-section`/`hide`/`hidden`), never collapse `section_pieces`/`section_source_sheets`/`section_area_reconciliation`, collapse optional advanced sections only *after* successful mount when `df.collapsible` & `.collapsible` toggle exist and `!expanded_by_user`, add `syncSubmitButtonProminence(frm)` (clears premature `Submit` only on unconfirmed clean drafts; preserves `Save` and confirmed `Submit`), add error card + Retry, route-switch placeholder/cleanup, stale-response guard, and deduplicate secondary `Record Cutting Results`. |
| **P2 — Sales Order Glass Hint Missing & Single-Piece Area** (`SAL-ORD-2026-00007` / `h077f3re0c`) | 1) `renderSalesOrderGlassHint(frm)` also checked `!frm.dashboard.wrapper`.<br>2) On ERPNext v16 `Sales Order`, `connections_tab` has `show_dashboard: 1`, so `frm.dashboard.parent` renders inside the **Connections** tab, hidden from **Details**.<br>3) Live rows (`00007`/`00006`/`00005`/`00003`) store single-piece `gf_total_area_m2 = 0.96` while `qty = 3.84` (`Square Meter`), `stock_qty = 4.0` (`Nos`), and `gf_area_m2 = 0.96`; `computeSalesOrderGlassHint` checked `gf_total_area_m2` first, yielding `0.96 m²` instead of `3.84 m²`. | `glass_factory/public/js/gf_cutting_ux.js`, `glass_factory/public/js/sales_order_glass.js`: mount `.gf-ux-so-hint` above the `Items` grid on Details tab (`frm.fields_dict.items.$wrapper`), add display-only `.gf-ux-so-row-hint` pill (`4 Nos · 3.84 m²`) inside Glass rows only (draft and submitted read-only via `grid-row-render.gf_so_hint` + `Sales Order Item` events), prefer `unitArea × pieces` over `gf_total_area_m2`, and preserve `frm.doc` and ordinary rows untouched. |
| **P2 — Clear Plan & Zero-Assignment Edit** (`GF-CUT-2026-00015` / `GF-CPLAN-2026-00012`) | Retaining `qty_assigned = 4` on Clear Plan is intentional (releases physical soft reservation `3/2 → 3/3` while keeping the draft assignment for re-optimization). However, `apply_plan_to_job_object()` set read-only `qty_planned = 4` (and `build_cutting_piece_from_so_item()` pre-set `qty_planned = remaining`), and `clear_plan_from_job_object()` never reset `qty_planned`. When releasing unstarted demand (`source_sheets = []`, `qty_assigned = 0`), `CuttingJob._validate_pieces()` blocked save with `planned quantity cannot exceed assigned quantity` (`4 > 0`). | `glass_factory/glass_factory/optimization/lifecycle.py`: reset stale plan-derived `qty_planned = 0.0`, `qty_remaining = assigned`, `qty_unaccounted = 0.0` on unstarted rows (`qty_cut <= 0` and `qty_broken <= 0`) during Clear Plan while retaining `qty_assigned` (preserving explicit zero).<br>`glass_factory/glass_factory/spec_production.py`: initialize `qty_planned = 0.0`, `qty_unaccounted = 0.0` on `build_cutting_piece_from_so_item`.<br>`glass_factory/public/js/gf_cutting_optimization.js`: clarify both planner intents in Clear Plan dialog. All `CuttingJob._validate_pieces()` guards remain intact. |
| **Section 4 — 18/19 Report Discrepancy** (`TestProductionProgressStageInReport.test_progress_report_derives_cut_wip_stage`) | Confirmed identically on both `dc62287` and `a890707`: the test patched `frappe.db.get_value` unconditionally with `"Cut Stock Posted"`, which poisoned `frappe.db.exists("Sales Order Item", "SOITEM-P")` (calling `get_value`) and `frappe.get_meta()` when uncached. Cold-meta runs raised `AttributeError: 'str' object has no attribute 'get'` caught by fallback `ss=None` (coincidentally passing `19/19`); cached/warm-meta runs queried MariaDB for fake `"SOITEM-P"`, found 0 submitted Cut WIP, and returned `'Planned' != 'Cut WIP'` (`18/19`). | `glass_factory/glass_factory/tests/test_glass_reports.py`: scoped `get_value` mock, mocked `exists=False` for synthetic non-DB row, supplied verified submitted Cut WIP `stock_summary` (`Cut WIP`), and added `test_progress_report_planned_only_negative_vs_submitted_cut_wip_positive`. Also added real MariaDB test `test_ux1a1_progress_report_planned_vs_submitted_cut_wip_db`. Traceability's historical `processing_eligible` semantics (positive cutting receipt vs live `ready_to_process_qty`) remain unchanged. |

### 10.2 Read-Only Pre-Production Evidence Recorded

- **Active bench/branch:** `/home/frappe/frappe-preprod-bench/apps/glass_factory`, branch `feat/ux-1-operational-simplification`, HEAD `a89070741d1960eab3f0338b65c1e23472104cbd`, Frappe `3d1284c5fdb52207a516a49bbf2fd186cb43b3ab`.
- **Site timezone & logs:** `Africa/Dar_es_Salaam`; `logs/web.error.log` shows gunicorn restarted at `2026-12-31 13:32:35 UTC` (before the `14:21 UTC` / `17:21 EAT` Apply event) with zero Python tracebacks; `Error Log` table for `2026-12-31` is empty (client-side silent early return on `frm.dashboard.wrapper`).
- **Served bundle `sites/assets/glass_factory/dist/js/glass_factory.bundle.ZIKM4OLH.js`:** confirmed 6 occurrences of `dashboard.wrapper`, 0 of `dashboard.parent`, plus `section_pieces`, `section_source_sheets`, and `section_area_reconciliation`.
- **Retained fixtures untouched:** `SAL-ORD-2026-00007` (`h077f3re0c`: `qty=3.84`, `uom=Square Meter`, `stock_qty=4.0`, `stock_uom=Nos`, `gf_area_m2=0.96`, `gf_total_area_m2=0.96`), `GF-CUT-2026-00015` (draft, empty `pieces`/`source_sheets`, `cutting_plan_status=None`, owner roles contain `System Manager` and 41 general Desk roles with zero Glass roles), `GF-CPLAN-2026-00012` (`Cleared`), `GF-OPTRUN-2026-00012` (`Completed`), all 9 `Glass Cutting Plan Allocation` rows for `Glass-8mm00002` have `is_active=0`.
- **Running web revision:** not directly attested from HTTP runtime metadata; gunicorn PID `358242` started `2026-12-31 13:32:35 UTC` serving `glass_factory.bundle.ZIKM4OLH.js` (`assets.json` updated `13:32`).

### 10.3 UX-1A.1 Verification Results

| Suite | Result |
|---|---|
| Isolated `esbuild` bundle (`/tmp/ux1a1_isolated_build/glass_factory.bundle.js`, `206.6 kb`, SHA-256 `f4e4ec524040720313345a2d5cf5e10ec93bf920e226a96162704ad74dd39859`) | **OK** (`node --check` + Node VM smoke test against Frappe v16 `dashboard.parent` without `.wrapper`) |
| Node UI suite (all 6 `.mjs` files, incl. 6 new UX-1A.1 tests) | **64 passed, 0 failed, 0 skipped** (`480.49 ms`) |
| Python 3.14 isolated (`/tmp/glass_opt1_venv`, UX-1A + OPT-2.5 + optimization tests) | **185 passed, 2 skipped** (`85.21 s`) |
| Python 3.12 isolated (`/tmp/glass_opt1_venv_py312`, UX-1A + OPT-2.5 + optimization tests) | **185 passed, 2 skipped** (`85.60 s`) |
| Ruff (`F,E9,B,C4`), `node --check`, JSON (41 files), `git diff --check`, 7 protected paths vs `dc62287` | **All clean (0 errors, 0 protected diff lines)** |
| MariaDB `test_glass_reports` (alone warm & full warm on `glass-factory-validation.local`) | **1/1 OK** alone; **20/20 OK** full (`delta={}`) |
| MariaDB `test_ux1a_db_integration` (incl. 3 new UX-1A.1 tests) | **9/9 OK** (`delta={}`, `fy_delta=0`, `user_delta=0`) |
| MariaDB `test_opt2_5_3_db_integration` | **6/6 OK** (`delta={}`) |
| MariaDB `test_opt2_5_staged_cancellation` | **7/7 OK** (`delta={}`) |
| MariaDB `test_opt2_5_2_remediation_integration` | **4/4 OK** (`delta={}`) |
| MariaDB `test_opt2_5_1_frappe_integration` | **5/5 OK** (`delta={}`) |
| MariaDB `test_processing_job_actions` | **6/6 OK** (`delta={}`) |
| MariaDB `test_manual_mvp_contract` | **7/7 OK** (`delta={}`) |

**Validation site cleanup (`glass-factory-validation.local`):** Note that `glass-factory-validation.local` has no explicit `time_zone` set (so `frappe.utils.today()` rolled over to `2027-01-01` while only Fiscal Year `2026` existed). A temporary `Fiscal Year 2027` created during `test_opt2_5_3_db_integration` (where the 2-connection concurrency test commits) was verified unused (`GL=0, SLE=0`) and removed. Final counts match baseline exactly: `Sales Order=299, Cutting Job=273, Glass Processing Job=238, Glass Cutting Plan=0, Glass Cutting Plan Allocation=0, Stock Entry=745, Stock Ledger Entry=1960, GL Entry=2639, Batch=939, Bin=32, Serial and Batch Bundle=1676`, `Fiscal Year=['2026']`.

### 10.4 Clear Plan Ownership & Future Transition Note

- **Owned by cleared plan (reset on Clear Plan when unstarted):** `source_sheets` generated rows, `optimization_used_sheets`, `optimization_placed_pieces`, `optimization_remnants`, `optimization_waste_area_m2`, `applied_cutting_plan`, `active_cutting_plan`, `applied_plan_revision`, `cutting_plan_status`, `cutting_plan_fingerprint`, `applied_rows_digest`, `piece.qty_planned`, `piece.qty_unaccounted`, and `Glass Cutting Plan Allocation.is_active`.
- **Owned by Cutting Job (retained across Clear Plan for re-optimization):** `piece.qty_assigned` (and `piece.qty_required`), manual `source_sheets` rows (restored from backup snapshots if adopted/replaced), and `piece.qty_remaining` (recomputed from `qty_assigned`).
- **Derived by reports:** `qty_remaining_demand` (`ordered - consumed`), `qty_posted_cut_wip`, `qty_ready_for_processing`, and `current_stage`.
- **Supported zero-assignment draft release path:** After Clear Plan removes generated source rows (and if no manual source rows remain and `execution_status == "Not Started"`), setting `piece.qty_assigned = 0` and saving releases demand back to the Sales Order cleanly. If a one-click server-side "Release Unstarted Assignment" action is desired later, design it separately with `OPTIMIZATION_PLANNER_ROLES` + `Cutting Job write`, `expected_modified`, `lock_job()`, `lock_sales_order_items()`, and an audit comment.

### 10.5 Remaining Risks & Independent Sol UAT Handoff

- **No local browser binary:** Real browser checks at `1363×936` and narrow/tablet viewports (rendered workspace badges, collapsible section toggle keyboard/pointer access, `Record Cutting Results` dialog, Sales Order `4 Nos · 3.84 m²` banner + row pill clipping/overflow) remain **pending controlled deployment & Sol UAT**.
- **Deployment prerequisite:** Rebuild `glass_factory` JS bundle (`bench build --app glass_factory`), re-apply least-privilege permissions (`701` on `apps/glass_factory` and `apps/glass_factory/glass_factory`, `a+rX` on `glass_factory/public`), clear cache, and restart web workers. **No `bench migrate` required** (0 DocType JSON schema changes).
- **Rollback:** Revert `apps/glass_factory` to `dc62287` (`opt-2.5.3-preprod-go`), rebuild `glass_factory` assets, re-apply `701`/`a+rX` permissions, clear cache, and restart.
