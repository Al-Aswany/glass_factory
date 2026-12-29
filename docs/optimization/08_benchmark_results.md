# 08 — PoC Benchmark Results (Scenarios A–G)

Measured using `packingsolver==0.1.1492` on Linux x86_64 (`Python 3.14.10`, isolated venv `/tmp/glass_opt1_venv`). Source data: `/tmp/glass_opt1_poc/benchmark_summary.json`.

Every feasible run achieved `validation_is_valid = True`, `validation_is_complete = True`, `has_guillotine_evidence = True`, `shop_floor_ready = True`, and exact `area_reconciliation_diff_m2 = 0.0`. Every infeasible run was cleanly flagged `infeasible` / `proven_infeasible` with `shop_floor_ready = False`.

| Scenario | Objective | Status | Opt. Status | Sheets | Pieces | Source (m²) | Yield % | Util % (w/ Rem) | Waste % | Remnants (m² / #) | Kerf (m²) | Trim (m²) | Time (s) | Valid | SF Ready |
|----------|-----------|--------|-------------|--------|--------|-------------|---------|-----------------|---------|-------------------|-----------|-----------|----------|-------|----------|
| `scenario_a_basic` | BPWL | `timeout_with_incumbent` | `feasible_incumbent` | 2 | 20/20 | 16.6400 | 70.19% | 94.41% | 5.59% | 4.0299 (2) | 0.0969 | 0.0000 | 5.058 | True | True |
| `scenario_b_mixed_vsbp` | VSBP | `timeout_with_incumbent` | `feasible_incumbent` | **2** | 18/18 | **14.3200** | **86.09%** | 92.79% | 7.21% | 0.9598 (2) | 0.1044 | 0.0000 | 5.007 | True | True |
| `scenario_b_mixed_vsbpwl` | VSBPWL | `timeout_with_incumbent` | `feasible_incumbent` | **2** | 18/18 | **14.3200** | **86.09%** | 92.66% | 7.34% | 0.9411 (2) | 0.1056 | 0.0000 | 5.009 | True | True |
| `scenario_b_mixed_bpwl` | BPWL | `timeout_with_incumbent` | `feasible_incumbent` | 4 | 18/18 | 19.3956 | 63.56% | 93.27% | 6.73% | 5.7636 (4) | 0.1052 | 0.0000 | 5.001 | True | True |
| `scenario_c_remnants_prefer` | VSBP | `timeout_with_incumbent` | `feasible_incumbent` | 2 (`REM+RAW`) | 13/13 | 10.3000 | 83.88% | 89.38% | 10.62% | 0.5658 (2) | 0.0760 | 0.0000 | 5.005 | True | True |
| `scenario_c_remnants_noprefer` | VSBP | `valid_complete` | `feasible_incumbent` | 2 (`RAW+REM`) | 13/13 | 10.3000 | 83.88% | 89.65% | 10.35% | 0.5940 (2) | 0.0778 | 0.0000 | 4.373 | True | True |
| `scenario_d_rotation_allowed` | BPWL | `timeout_with_incumbent` | `feasible_incumbent` | 2 | 4/4 | 4.8000 | 50.21% | 92.92% | 7.08% | 2.0501 (2) | 0.0201 | 0.0000 | 3.003 | True | True |
| `scenario_d_rotation_blocked` | precheck | `infeasible` | `proven_infeasible` | 0 | 0/1 | 0.0000 | — | — | — | — | — | — | 0.000 | True | False |
| `scenario_e1_kerf0_trim0` | BPWL | `timeout_with_incumbent` | `feasible_incumbent` | 1 | 12/12 | 8.3200 | 88.94% | **100.00%** | **0.00%** | 0.9200 (2) | 0.0000 | 0.0000 | 3.010 | True | True |
| `scenario_e2_kerf4_trim0` | BPWL | `timeout_with_incumbent` | `feasible_incumbent` | 1 | 12/12 | 8.3200 | 88.94% | 91.97% | 8.03% | 0.2520 (1) | 0.0828 | 0.0000 | 3.017 | True | True |
| `scenario_e3_kerf0_trim15` | BPWL | `timeout_with_incumbent` | `feasible_incumbent` | 1 | 12/12 | 8.3200 | 88.94% | 93.06% | 6.94% | 0.3430 (2) | 0.0000 | 0.1731 | 3.006 | True | True |
| `scenario_e4_kerf4_trim15` | BPWL | `timeout_with_incumbent` | `feasible_incumbent` | 1 | 12/12 | 8.3200 | 88.94% | 91.65% | 8.35% | 0.2250 (1) | 0.0826 | 0.1731 | 3.018 | True | True |
| `scenario_f1_oversized` | precheck | `infeasible` | `proven_infeasible` | 0 | 0/1 | 0.0000 | — | — | — | — | — | — | 0.000 | True | False |
| `scenario_f2_insufficient_stock` | precheck | `infeasible` | `proven_infeasible` | 0 | 0/5 | 0.0000 | — | — | — | — | — | — | 0.000 | True | False |
| `scenario_f3_incompatible_material` | precheck | `infeasible` | `proven_infeasible` | 0 | 0/2 | 0.0000 | — | — | — | — | — | — | 0.000 | True | False |
| `scenario_g1_perf_20` | BPWL | `timeout_with_incumbent` | `feasible_incumbent` | 2 | 20/20 | 16.6400 | 72.99% | 95.48% | 4.52% | 3.7429 (1) | 0.1054 | 0.2312 | 5.038 | True | True |
| `scenario_g2_perf_100` | BPWL | `timeout_with_incumbent` | `feasible_incumbent` | 6 | 100/100 | 49.9200 | 91.43% | 94.78% | 5.22% | 1.6754 (2) | 0.4769 | 0.6936 | 10.017 | True | True |
| `scenario_g3_perf_500` | BPWL | `timeout_with_incumbent` | `feasible_incumbent` | 34 | **500/500** | 282.8800 | **94.28%** | **95.24%** | **4.76%** | 2.7247 (3) | 2.3966 | 3.9304 | 15.008 | True | True |

## Key Observations

1. **Mixed sheet sizes (Scenario B):** `VariableSizedBinPacking` consumed **2 sheets (14.32 m², 86.09% yield)** vs `BinPackingWithLeftovers` which consumed **4 sheets (19.40 m², 63.56% yield)**.
2. **Existing remnants (Scenario C):** Both runs reused `REM-1800X1100` + 1 `RAW-3200X2600` (10.30 m² vs 16.64 m² for two full raw sheets), extracting reusable offcuts across **all** used sheets (2 remnants across 2 sheets).
3. **500-piece scaling (Scenario G3):** Found a complete, validated, shop-floor-ready guillotine incumbent placing all **500/500 pieces** in **34 sheets** with **94.28% production yield** and **95.24% material utilization** within the 15 s time cap.
4. **Time limit behavior:** Under `OptimizationMode.Anytime`, PackingSolver continues searching for optimality proof until the bounded time limit even after finding a strong incumbent; OPT-1 accurately distinguishes `timeout_with_incumbent` / `feasible_incumbent` from `proven_optimal`.
