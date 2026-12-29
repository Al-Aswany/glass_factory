# 02 — Provider Architecture

## Design Goals

1. Support three independent modes behind one contract: `Manual`, `PackingSolver` (built-in), and `COP` (external file-based).
2. Keep optimization strictly **pure and side-effect-free** with respect to ERPNext inventory, batches, Stock Entries, accounting, and document submission.
3. Preserve existing Phase 0 manual workflow and GlassOptimizer Phase A / COP integration untouched.
4. Keep `packingsolver` strictly optional so `glass_factory` loads and runs normally when it is absent.
5. Make adding future providers (e.g., cloud API, vendor nesting engine, CLI solver) a single `ProviderRegistry.register(...)` call.

## Package Layout

```text
glass_factory/glass_factory/optimization/
├── __init__.py               # Public package exports
├── base.py                   # OptimizationProvider ABC
├── config.py                 # OptimizationSettings, ServerOptimizationConfig, validation
├── exceptions.py             # Typed exception hierarchy
├── input_builder.py          # Material grouping, decimal scaling, SHA-256 fingerprint
├── models.py                 # Provider-independent typed dataclasses & enums
├── registry.py               # Thread-safe ProviderRegistry & default registration
├── service.py                # OptimizationService (policy + provider + validator)
├── svg_renderer.py           # Development standalone SVG layout renderer
├── validator.py              # Independent geometry, kerf, tree & area validator
├── providers/
│   ├── __init__.py
│   ├── manual.py             # ManualProvider (ExecutionMode.MANUAL)
│   ├── packingsolver_provider.py  # PackingSolverProvider (ExecutionMode.SYNCHRONOUS)
│   └── cop_provider.py       # COPProvider (ExecutionMode.EXTERNAL_ASYNC)
├── poc/
│   ├── __init__.py
│   └── run_poc.py            # Repeatable Scenarios A–G runner
└── tests/                    # Pure-Python unit & real PackingSolver integration tests
```

## Workflow

```text
Cutting Job (or structured input)
    │
    ▼
Input Builder (input_builder.py)
    • Maps length_mm -> width_mm (X), width_mm -> height_mm (Y)
    • Validates dimensions, quantities, 0.1 mm precision ceiling
    • Groups strictly by MaterialSpec.material_key
    • Computes canonical SHA-256 input_fingerprint
    │
    ▼
OptimizationService (service.py)
    • Loads OptimizationSettings & ServerOptimizationConfig
    • Resolves provider (enforcing allow_provider_override & enable_* flags)
    • Clamps time_limit_sec to trusted server maximum
    │
    ▼
OptimizationProvider (Manual | PackingSolver | COP | future)
    • get_capabilities()
    • is_available()
    • validate_input()
    • optimize()
    • normalize_result()
    │
    ▼
Independent Validator (validator.py)
    • Verifies fingerprint, no auto-approval, sheet/qty limits
    • Verifies piece accounting, dimensions, rotation, business refs
    • Verifies boundaries, overlaps, kerf separation, remnant thresholds
    • Verifies guillotine cut tree edge-to-edge geometry & stages
    • Verifies exact 6-decimal area reconciliation per sheet & globally
    • Sets shop_floor_ready = is_valid and is_complete and has_guillotine_evidence
    │
    ▼
OptimizationResult (approved=False ALWAYS)
```

## Provider Execution Modes

| Provider | Execution Mode | Synchronous Solve | External Async / Files | Cut Tree | Optimality Proof |
|----------|----------------|-------------------|------------------------|----------|------------------|
| `Manual` | `manual` | No (`manual_required`) | No | No | No |
| `PackingSolver` | `synchronous` | Yes | No | Yes (DFS pre-order) | When solver proves it |
| `COP` | `external_async` | No (`awaiting_external_result`) | Yes (`job.json` / `result.json`) | No | No |

## Safety Invariants

Optimization providers and `OptimizationService` **never**:
- Submit Stock Entries or create Repack #1/#2 entries.
- Modify inventory balances, warehouses, or accounting entries.
- Submit or amend a `Cutting Job`.
- Consume batches or create stock remnant items.
- Set `result.approved = True`.
