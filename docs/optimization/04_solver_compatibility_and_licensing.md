# 04 — PackingSolver Compatibility and Licensing Findings

## Verified Package & Environment

| Item | Value |
|------|-------|
| Upstream repository | https://github.com/fontanf/packingsolver |
| Module | `packingsolver.rectangleguillotine` |
| Pinned version | `0.1.1492` |
| License (PyPI `license_expression`) | `MIT` (Copyright (c) 2020 Florian Fontan) |
| Verified OS / glibc | Linux x86_64, kernel `6.8.0-149-generic`, glibc `2.39` |
| Verified Python | CPython `3.14.10` (`cp312-abi3` stable-ABI wheel, no recompile needed) |
| Integration method selected | **Native Python bindings** (nanobind C++ extension, releases GIL during `optimize()`) |

Using the native Python bindings avoids temporary-file management, subprocess serialization overhead, shell invocation risk, and CLI binary packaging while exposing the full `SolutionNode` cutting tree, `OptimizeParameters`, `output.to_json()`, and `is_proven_optimal()` directly.

## Third-Party Solver & Library Dependencies (Bundled in Wheel)

From upstream `extern/CMakeLists.txt` and `pyproject.toml`:
- **HiGHS** (`v1.16.1`) — LP/MIP solver used internally by column generation (MIT License).
- **nanobind** — Python/C++ binding layer (BSD-3-Clause License).
- **fontanf companion solvers** (`optimizationtools`, `shape`, `mathoptsolverscmake`, `knapsacksolver`, `multiplechoicesubsetsumsolver`, `subsetsumsolver`, `treesearchsolver`, `localsearchsolver`, `columngenerationsolver`) — MIT License.
- **No GPL/AGPL copyleft dependencies** are bundled in the default Python wheel. (Optional commercial solvers CLP/CPLEX/Xpress/Knitro/SCIP are disabled in the wheel build.)

## Verified Objectives in `packingsolver==0.1.1492`

Exposed `psg.Objective` members verified at runtime:
- `BinPacking`
- `BinPackingWithLeftovers`
- `VariableSizedBinPacking`
- `VariableSizedBinPackingWithLeftovers`
- `BinPackingCuttingCost`, `VariableSizedBinPackingCuttingCost`
- `Knapsack`, `KnapsackWithLeftovers`
- `OpenDimensionX`, `OpenDimensionY`, `OpenDimensionXY`, `OpenDimensionZ`
- `Feasibility`, `SequentialOneDimensionalRectangleSubproblem`

### Key Experimental Finding: `BinPackingWithLeftovers` vs `VariableSizedBinPacking`

Tested directly on **Scenario B** (mixed sheet sizes: `2440×1830`, `3000×2000`, `3200×2600`; 18 pieces; 5.0 s limit):

| Objective | Sheets Used | Source Area (m²) | Production Yield % | Util % (w/ Remnants) | Waste % |
|-----------|-------------|------------------|--------------------|----------------------|---------|
| `BinPackingWithLeftovers` | **4** (`3×2440×1830 + 3000×2000`) | 19.3956 | **63.56%** | 93.27% | 6.73% |
| `VariableSizedBinPacking` | **2** (`3200×2600 + 3000×2000`) | **14.3200** | **86.09%** | 92.79% | 7.21% |
| `VariableSizedBinPackingWithLeftovers` | **2** (`3200×2600 + 3000×2000`) | **14.3200** | **86.09%** | 92.66% | 7.34% |

**Conclusion:** `PackingSolverProvider` uses:
- `BinPackingWithLeftovers` for single-size stock (no cost differentiation).
- `VariableSizedBinPacking` whenever multiple sheet sizes, existing remnants, or explicit `material_cost` values exist.

## Verified `SolutionNode` Structure Quirks (Handled in Provider & Validator)

1. **Zero trims:** `nodes[0]` is both root (`f=-1, d=0`) and parent of stage-1 cut children.
2. **Non-zero Hard trims:** `nodes[0]` has empty `children`; 8 trim border/corner nodes have `f=0, d=-1, item_type_id=-1`; the usable interior plate node has `f=0, d=0, item_type_id=-2` and holds the stage-1 children.
3. **Kerf trailing slice:** When `cut_thickness > 0`, consecutive sibling children are separated by exactly `cut_thickness`. If a single child leaves `<= cut_thickness` against its parent edge, no separate waste node is emitted; that exact strip is accounted for in `kerf_loss_area_m2 = usable_area - pieces - remnants - scrap`.
4. **Residual plate:** `item_type_id == -3` represents the trailing residual plate after the last 1-cut. Our provider classifies ALL remaining leaf rectangles (`item_type_id in (-1, -3)` with `d >= 1`) across **ALL used sheets**, not only the last sheet.
5. **NonExact stage depth:** With `CutType.NonExact`, PackingSolver can occasionally append a trailing trim cut reported at depth `number_of_stages + 1` (setting `cut_type_is_non_exact = True`).

## Supported vs Unsupported Capabilities

| Capability | Status in OPT-1 | Notes |
|------------|-----------------|-------|
| Rectangular guillotine cutting | Supported | Verified 2, 3, 4, and Unlimited stages |
| Piece rotation (global & per-piece) | Supported | Mapped to `ItemType.oriented` |
| Kerf (`cut_thickness`) | Supported | Exact integer mm or 0.1 mm via `×10` scaling |
| Edge trimming (all 4 sides) | Supported | Mapped to `TrimType.Hard` |
| Multiple sheet sizes & finite stock | Supported | `VariableSizedBinPacking` + `copies` |
| Existing remnants preference | Supported | Deterministic cost factor `0.85 × usable_area` when explicit costs absent |
| Reusable offcut extraction | Supported | Classified across all used sheets |
| Cut tree & true DFS cut sequence | Supported | Extracted directly from `SolutionBin.nodes` |
| Time limits & incumbent return | Supported | `OptimizeParameters.time_limit` |
| Optimality proofs | Supported | Only claimed when `output.is_proven_optimal()` is `True` |
| Defects / blemishes | Not wired in OPT-1 | API exists (`add_defect`); planned for future milestone |
| Explicit cutting cost / minimum waste length | Not wired in OPT-1 | API exists; planned for future tuning |
| Irregular / true-shape / DXF nesting | Out of scope | Requires different solver module |
| Exact multi-objective lexicographic tuning | Partial | Uses cost-weighted VSBP; no multi-stage pareto search |
