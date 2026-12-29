# 03 — PackingSolver Installation Guide

`packingsolver` is registered strictly as an **optional dependency** in `pyproject.toml`:

```toml
[project.optional-dependencies]
optimization = [
    "packingsolver==0.1.1492",
]
```

`glass_factory` imports and operates normally without `packingsolver` installed. When absent, `PackingSolverProvider.is_available()` returns `(False, ...)` and `OptimizationService` returns `OptimizationStatus.PROVIDER_UNAVAILABLE` without crashing.

## Option 1: Isolated Virtual Environment (OPT-1 Verification)

This leaves the Frappe bench environment completely untouched:

```bash
uv venv /tmp/glass_opt1_venv --python /home/frappe/.local/bin/python3.14
uv pip install --python /tmp/glass_opt1_venv/bin/python packingsolver==0.1.1492 pytest ruff
```

Verify installation:

```bash
/tmp/glass_opt1_venv/bin/python -c "import packingsolver, packingsolver.rectangleguillotine as psg; print(packingsolver.__version__, psg.Objective.VariableSizedBinPacking)"
```

Expected output:

```text
0.1.1492 Objective.VariableSizedBinPacking
```

## Option 2: Standard Python 3.12+ Environment (When Authorized Later)

> **Do NOT run this against pre-production or production benches during OPT-1.**

When an environment is explicitly authorized for built-in optimization rollout:

```bash
pip install 'packingsolver==0.1.1492'
# Or from inside the glass_factory app directory:
pip install -e '.[optimization]'
```

## Platform & Wheel Details

Verified on PyPI for `packingsolver==0.1.1492`:
- `requires-python`: `>=3.12`
- Prebuilt stable-ABI (`cp312-abi3`) wheels available for:
  - Linux x86_64 (`manylinux_2_27_x86_64.manylinux_2_28_x86_64`) — **verified on Ubuntu 24.04 / glibc 2.39 / Python 3.14.10**
  - Linux aarch64 (`manylinux_2_26_aarch64.manylinux_2_28_aarch64`)
  - macOS arm64 & x86_64 (`macosx_11_0_*`)
  - Windows amd64 & win32
- Source tarball also published (`packingsolver-0.1.1492.tar.gz`).
- No C++ compiler or system `apt` packages are required on Linux x86_64 when installing the prebuilt wheel.
