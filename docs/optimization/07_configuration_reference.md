# 07 — Configuration Reference

Configuration lives in the existing **Glass Factory Settings** Single DocType (editable only by `System Manager` and `Glass Manager`). No migration was executed against pre-production in OPT-1.

## Reused Existing Fields (Not Duplicated)

| Fieldname | Fieldtype | Default | Role in Optimization |
|-----------|-----------|---------|----------------------|
| `kerf_mm` | Float | `3` | Default cutting kerf / blade thickness (mm). Explicit `0` supported. |
| `min_remnant_area_m2` | Float | `0.1` | Minimum area (m²) for reusable remnant classification. Explicit `0` supported. |
| `min_remnant_side_mm` | Int | `100` | Minimum width and height (mm) for reusable remnant classification. Explicit `0` supported. |
| `enable_cop` | Check | `0` | Enables external COP / GlassOptimizer Phase A provider. |

## Newly Added Fields (`optimization_section`)

| Fieldname | Fieldtype | Options | Default | Description |
|-----------|-----------|---------|---------|-------------|
| `enable_builtin_optimization` | Check | — | `0` | Disabled by default so existing installations stay unchanged. |
| `default_optimization_provider` | Select | `Manual\nPackingSolver\nCOP` | `Manual` | Default provider for optimization requests. |
| `allow_provider_override` | Check | — | `0` | Permits authorized planners to override the default provider per request. |
| `guillotine_cutting_stages` | Select | `2\n3\n4\nUnlimited` | `3` | Max guillotine cutting stages for built-in optimization. |
| `default_edge_trim_mm` | Float | — | `0` | Default trim (mm) applied to each outer edge of raw sheets. Explicit `0` supported. |
| `allow_piece_rotation` | Check | — | `1` | Global 90° rotation flag (overridable per piece). |
| `optimization_time_limit_sec` | Float | — | `10` | Solver time limit in seconds (`> 0` and `<= 3600` when built-in enabled). |
| `prefer_existing_remnants` | Check | — | `1` | Applies remnant preference weighting (`0.85 × usable_area`) when explicit costs absent. |

## Validation Rules (`settings_validation.py` → `config.py`)

- `default_optimization_provider` must be `Manual`, `PackingSolver`, or `COP`.
- Cannot set default to `PackingSolver` while `enable_builtin_optimization = 0`.
- Cannot set default to `COP` while `enable_cop = 0`.
- `kerf_mm`, `default_edge_trim_mm`, `min_remnant_area_m2`, and `min_remnant_side_mm` must be finite, non-boolean, and `>= 0` (explicit `0` preserved).
- `optimization_time_limit_sec` must be finite, non-boolean, `>= 0`, `<= 3600`, and strictly `> 0` when `enable_builtin_optimization = 1`.
- `guillotine_cutting_stages` must be `2`, `3`, `4`, or `Unlimited`.
- `company` mismatch against requested `Cutting Job.company` raises `OptimizationConfigurationError`.

## Trusted Server-Side Infrastructure Config (`frappe.conf`)

Executable paths and infrastructure caps are **never** stored in DocTypes. `ServerOptimizationConfig.from_frappe_conf()` reads only from trusted server-side site config:

- `optimization_max_time_limit_sec` (default `300.0`, hard cap `3600.0`)
- `optimization_memory_limit_mb` (optional positive integer)
- `optimization_allowed_cli_executable` (optional string path for future CLI adapters)
