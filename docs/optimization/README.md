# Glass Factory — Cutting Optimization Documentation (Milestone OPT-1)

This directory documents Milestone **OPT-1**: the configurable optimization provider architecture, independent geometric/accounting validation layer, and built-in rectangular guillotine optimization engine backed by `packingsolver==0.1.1492` (`rectangleguillotine`).

## Document Index

1. [01_existing_architecture_audit.md](./01_existing_architecture_audit.md) — Audit of existing `Cutting Job`, `Glass Product Specification`, `Glass Factory Settings`, area balance, Repack #1, reports, GlassOptimizer Phase A, and legacy COP scaffolding.
2. [02_provider_architecture.md](./02_provider_architecture.md) — Layered architecture, separation from ERPNext inventory/accounting, provider interface, and extensibility.
3. [03_packingsolver_installation_guide.md](./03_packingsolver_installation_guide.md) — Optional dependency installation in isolated environments and future bench rollout guidance.
4. [04_solver_compatibility_and_licensing.md](./04_solver_compatibility_and_licensing.md) — Verified `packingsolver==0.1.1492` API, Python/Linux compatibility, MIT & third-party licenses, and objective comparison.
5. [05_input_output_contracts.md](./05_input_output_contracts.md) — Typed input/output schemas, axis mapping, fractional-mm scaling, and area reconciliation formulas.
6. [06_validation_rules.md](./06_validation_rules.md) — Independent validation checklist, guillotine cut-tree verification, `shop_floor_ready` gating, and status taxonomy.
7. [07_configuration_reference.md](./07_configuration_reference.md) — Reused and newly added `Glass Factory Settings` fields, defaults, validation rules, and trusted server-side keys.
8. [08_benchmark_results.md](./08_benchmark_results.md) — Actual measured PoC benchmark results across Scenarios A–G.
9. [09_sample_cutting_layouts.md](./09_sample_cutting_layouts.md) — Guide to generated sample SVG cutting layouts in `samples/`.
10. [10_known_limitations_and_next_milestone.md](./10_known_limitations_and_next_milestone.md) — Unsupported capabilities, residual risks, and recommended OPT-2 roadmap.
11. [11_opt2_cutting_job_integration.md](./11_opt2_cutting_job_integration.md) — OPT-2 end-to-end draft Cutting Job workflow, ERPNext v16 stock selection, `CutType.Exact`, DocTypes, async execution, lifecycle guards, workshop print templates, and pending isolated UAT checks.
12. [12_opt2_3_reconciliation_print_and_ux_hotfixes.md](./12_opt2_3_reconciliation_print_and_ux_hotfixes.md) — OPT-2.3 Apply Plan manual source reconciliation, demand-only drafts & explicit zeros, Clear restoration, Print Format sync & stale-preview guard, Layout Visualizer zoom/cut clarity, remnant suitability, `I02`/`B09` findings, and targeted browser retest plan.
13. [13_opt2_5_actual_cutting_execution.md](./13_opt2_5_actual_cutting_execution.md) — OPT-2.5 Actual Cutting Execution, breakage, remnant recovery, per-sheet material reconciliation, cross-job demand release with concurrency locking, Repack #1 confirmed execution gate, Scenario A/B total-loss handling, legacy migration, and UAT checklist.
14. [14_opt2_5_1_hotfix_and_uat_readiness.md](./14_opt2_5_1_hotfix_and_uat_readiness.md) — OPT-2.5.1 final hotfix root causes, fixes, verification & targeted Sol UAT checklist (`OPT25-LIVE-001`, `OPT25-LIVE-002`, Clear Plan area refresh/restoration, Sales Order duplication hygiene).
15. [15_opt2_5_2_live_uat_remediation.md](./15_opt2_5_2_live_uat_remediation.md) — OPT-2.5.2 breakage/remnant reason persistence (`OPT251-LIVE-003`), dependency-ordered cancellation & real Frappe link graph (`OPT251-LIVE-004`), draft vs posted scrap accuracy (`OPT251-LIVE-005`), processing eligibility hardening, breakage/replacement reconciliation, feature-branch deployment & Sol post-deployment UAT checklist.
16. [16_opt2_5_3_final_remediation.md](./16_opt2_5_3_final_remediation.md) — OPT-2.5.3 shared manufacturing outcomes (`OPT252-LIVE-001`/`002`), physical batch-level remnant provenance (`OPT252-LIVE-003`), consumed soft-allocation lifecycle & true concurrent locking (`OPT252-OBS-001`), A1.4 cancellation reliability, `OPT252-OBS-002` finding, verification matrix, deployment runbook, and combined UAT-A/UAT-B checklist.
17. [17_ux_1a_operational_simplification.md](./17_ux_1a_operational_simplification.md) — UX-1A operational simplification: Defects 2A/2B fixes, guided Cutting Job workspace, **Record Cutting Results** dialog, **Review Cutting Output** read-only preview & reviewed submission, display-only Sales Order Glass hint, endpoint/permission boundaries, full verification matrix, 11-table reconciliation, limitations, and browser UAT checklist.
18. [18_ux_1b_processing_reports_polish.md](./18_ux_1b_processing_reports_polish.md) — UX-1B Glass Processing Job workspace, read-only & lock-guarded reviewed Repack #2 output (with nested `lock_job()` TOCTOU fix), operational report & Remnant Inventory **View Batches** polish, source selection & planner candidate handoff, seven-role authorization matrix & SABB gap documentation, verification evidence, concurrency side-effect reconciliation, Sol UAT checklist, and review-only deployment/rollback steps.

## Reproduce the Environment, Tests, and Proof of Concept

Create an isolated Python environment **outside** the Frappe bench environment:

```bash
uv venv /tmp/glass_opt1_venv --python /home/frappe/.local/bin/python3.14
uv pip install --python /tmp/glass_opt1_venv/bin/python packingsolver==0.1.1492 pytest ruff
```

Run the OPT-1 unit and real PackingSolver integration tests (no ERPNext database required):

```bash
cd /home/frappe/frappe-preprod-bench/apps/glass_factory
PYTHONPATH=. /tmp/glass_opt1_venv/bin/pytest -v glass_factory/glass_factory/optimization/tests/
```

Run the existing source-contract regression suite (no database required):

```bash
PYTHONPATH=. /tmp/glass_opt1_venv/bin/pytest -v glass_factory/glass_factory/tests/test_preproduction_source_contract.py
```

Run Ruff lint checks on the optimization package and settings validator:

```bash
/tmp/glass_opt1_venv/bin/ruff check glass_factory/glass_factory/optimization glass_factory/glass_factory/settings_validation.py
```

Reproduce the full standalone Proof of Concept (Scenarios A–G, generating JSON contracts, validation reports, summaries, and SVGs):

```bash
PYTHONPATH=. /tmp/glass_opt1_venv/bin/python \
  -m glass_factory.glass_factory.optimization.poc.run_poc \
  --output-dir /tmp/glass_opt1_poc
```
