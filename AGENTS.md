# EAGLE GLASS (`glass_factory`) — Permanent Engineering Rules

## Environment & Branching Policy
- **Authorized bench:** Always use the existing `/home/frappe/frappe-preprod-bench`.
- **Authorized site:** Always use `preprod-eagel-glass.stratos-solutions.tech`.
- **Working & deployment branch:** Always work directly on the `preprod` branch.
- **Authorized scope:** Pre-production (`preprod-eagel-glass.stratos-solutions.tech`) is authorized for development, testing, debugging, migrations, and UAT.
- **No isolated environments:** Do **not** create isolated benches, additional test sites, cloned databases, or temporary Git worktrees unless the user explicitly instructs you to do so.
- **Production protection:** Production (`/home/frappe/frappe-bench`, `eagel-glass.stratos-solutions.tech`, branch `main`) requires **separate explicit user authorization**. Never modify production, restart production services, or push/force-push to `main`.

## Deployment & Static Asset Permissions
- Maintain least-privilege permissions so nginx (`www-data`) can serve built static assets without making source code world-readable:
  - `chmod 701 /home/frappe/frappe-preprod-bench/apps/glass_factory`
  - `chmod 701 /home/frappe/frappe-preprod-bench/apps/glass_factory/glass_factory`
  - `chmod -R a+rX /home/frappe/frappe-preprod-bench/apps/glass_factory/glass_factory/public`
- After JavaScript changes, rebuild on the pre-production bench:
  - `FRAPPE_DOCKER_BUILD=1 bench build --app glass_factory --force`
  - Re-apply `chmod -R a+rX` to `glass_factory/public` only.
  - Verify `glass_factory.bundle.js` exists in `sites/assets/assets.json` and returns `HTTP 200 OK`.
- Run site-specific migrations and cache clears against `preprod-eagel-glass.stratos-solutions.tech` only.
- Restart only `frappe-preprod-bench` processes; never restart `frappe-bench` (production).

## Testing & Data Safety
- Inspect test setup for `frappe.db.commit()` or destructive resets before running any legacy test module on pre-production. Prefer savepoint-wrapped verification (`frappe.db.savepoint(...)` / `frappe.db.rollback(save_point=...)`) for live pre-production checks.
- Preserve historical UAT audit evidence (including draft `SAL-QTN-2026-00003`, which must never be submitted).
- Never import unapproved client master data or invent commercial prices.
- Never modify Frappe or ERPNext core files.
- Never claim a defect is browser-verified based solely on Python or Node automated tests.
