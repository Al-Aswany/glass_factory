"""Configuration loading and validation for Glass Factory optimization."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from glass_factory.glass_factory.optimization.exceptions import OptimizationConfigurationError
from glass_factory.glass_factory.optimization.models import CuttingConstraints, ProviderType

VALID_PROVIDERS = frozenset({p.value for p in ProviderType})
VALID_STAGES = frozenset({"2", "3", "4", "Unlimited"})
MAX_ALLOWED_TIME_LIMIT_SEC = 3600.0


def _to_bool(value: Any, default: bool = False) -> bool:
	if value is None or value == "":
		return default
	if isinstance(value, bool):
		return value
	if isinstance(value, (int, float)):
		return bool(value)
	if isinstance(value, str):
		return value.strip().lower() in ("1", "true", "yes", "on")
	return bool(value)


def _is_blank(value: Any) -> bool:
	return value is None or (isinstance(value, str) and not value.strip())


def _parse_non_negative_float(value: Any, label: str, *, default: float | None = None) -> tuple[float | None, str | None]:
	if _is_blank(value):
		return default, None
	if isinstance(value, bool):
		return None, f"{label} must be a finite number greater than or equal to zero."
	try:
		num = float(value)
	except (TypeError, ValueError):
		return None, f"{label} ({value!r}) must be a valid number greater than or equal to zero."
	if not math.isfinite(num) or num < 0:
		return None, f"{label} must be a finite number greater than or equal to zero."
	return num, None


def parse_guillotine_stages(value: Any, default: int | None = 3) -> int | None:
	"""Parse guillotine cutting stages setting into int (2, 3, 4) or None (Unlimited)."""
	if _is_blank(value):
		return default
	text = str(value).strip()
	if text.lower() == "unlimited":
		return None
	if text in ("2", "3", "4"):
		return int(text)
	raise OptimizationConfigurationError(
		f"Invalid guillotine_cutting_stages value {value!r}. Expected one of: 2, 3, 4, Unlimited."
	)


@dataclass(frozen=True)
class OptimizationSettings:
	"""Normalized optimization settings sourced from Glass Factory Settings."""

	enable_builtin_optimization: bool = False
	enable_cop: bool = False
	default_optimization_provider: str = ProviderType.MANUAL.value
	allow_provider_override: bool = False
	kerf_mm: float = 3.0
	default_edge_trim_mm: float = 0.0
	allow_piece_rotation: bool = True
	min_remnant_width_mm: float = 100.0
	min_remnant_height_mm: float = 100.0
	min_remnant_area_m2: float = 0.1
	optimization_time_limit_sec: float = 10.0
	prefer_existing_remnants: bool = True
	guillotine_cutting_stages: int | None = 3
	company: str = ""

	def to_constraints(
		self,
		*,
		kerf_mm: float | None = None,
		edge_trim_mm: float | None = None,
		guillotine_stages: int | str | None = "__default__",
		allow_rotation: bool | None = None,
		min_remnant_width_mm: float | None = None,
		min_remnant_height_mm: float | None = None,
		min_remnant_area_m2: float | None = None,
		time_limit_sec: float | None = None,
		prefer_existing_remnants: bool | None = None,
		first_cut_orientation: str = "any",
	) -> CuttingConstraints:
		resolved_stages = (
			self.guillotine_cutting_stages
			if guillotine_stages == "__default__"
			else parse_guillotine_stages(guillotine_stages, default=self.guillotine_cutting_stages)
		)
		return CuttingConstraints(
			kerf_mm=self.kerf_mm if kerf_mm is None else float(kerf_mm),
			edge_trim_mm=self.default_edge_trim_mm if edge_trim_mm is None else float(edge_trim_mm),
			guillotine_stages=resolved_stages,
			allow_rotation=self.allow_piece_rotation if allow_rotation is None else bool(allow_rotation),
			min_remnant_width_mm=(
				self.min_remnant_width_mm if min_remnant_width_mm is None else float(min_remnant_width_mm)
			),
			min_remnant_height_mm=(
				self.min_remnant_height_mm if min_remnant_height_mm is None else float(min_remnant_height_mm)
			),
			min_remnant_area_m2=(
				self.min_remnant_area_m2 if min_remnant_area_m2 is None else float(min_remnant_area_m2)
			),
			time_limit_sec=(
				self.optimization_time_limit_sec if time_limit_sec is None else float(time_limit_sec)
			),
			prefer_existing_remnants=(
				self.prefer_existing_remnants
				if prefer_existing_remnants is None
				else bool(prefer_existing_remnants)
			),
			first_cut_orientation=first_cut_orientation,
		)


@dataclass(frozen=True)
class ServerOptimizationConfig:
	"""Trusted server-side infrastructure limits (never stored in Frappe DocTypes)."""

	max_time_limit_sec: float = 300.0
	memory_limit_mb: int | None = None
	allowed_cli_executable: str | None = None
	max_concurrent_runs: int = 2
	max_pieces_per_job: int = 1000
	max_sheets_per_job: int = 200
	worker_timeout_headroom_sec: float = 60.0
	stale_run_timeout_sec: float = 600.0

	@classmethod
	def from_mapping(cls, data: Mapping[str, Any] | None) -> ServerOptimizationConfig:
		if not data:
			return cls()
		raw_max = data.get("optimization_max_time_limit_sec", data.get("max_time_limit_sec", 300.0))
		max_time, err = _parse_non_negative_float(raw_max, "optimization_max_time_limit_sec", default=300.0)
		if err or not max_time or max_time <= 0:
			raise OptimizationConfigurationError(err or "optimization_max_time_limit_sec must be > 0.")

		raw_mem = data.get("optimization_memory_limit_mb", data.get("memory_limit_mb"))
		mem_limit: int | None = None
		if not _is_blank(raw_mem):
			if isinstance(raw_mem, bool):
				raise OptimizationConfigurationError("optimization_memory_limit_mb must be a positive integer.")
			try:
				mem_limit = int(raw_mem)
			except (TypeError, ValueError) as exc:
				raise OptimizationConfigurationError(
					f"optimization_memory_limit_mb ({raw_mem!r}) must be a positive integer."
				) from exc
			if mem_limit <= 0:
				raise OptimizationConfigurationError("optimization_memory_limit_mb must be > 0.")

		raw_cli = data.get("optimization_allowed_cli_executable", data.get("allowed_cli_executable"))
		cli_path = str(raw_cli).strip() if isinstance(raw_cli, str) and raw_cli.strip() else None

		def _pos_int(key: str, default: int) -> int:
			raw = data.get(key)
			if _is_blank(raw):
				return default
			if isinstance(raw, bool):
				raise OptimizationConfigurationError(f"{key} must be a positive integer.")
			try:
				val = int(raw)
			except (TypeError, ValueError) as exc:
				raise OptimizationConfigurationError(f"{key} ({raw!r}) must be a positive integer.") from exc
			if val <= 0:
				raise OptimizationConfigurationError(f"{key} must be > 0.")
			return val

		raw_headroom = data.get("optimization_worker_timeout_headroom_sec", 60.0)
		headroom, h_err = _parse_non_negative_float(raw_headroom, "optimization_worker_timeout_headroom_sec", default=60.0)
		if h_err or headroom is None or headroom < 10.0:
			headroom = max(10.0, float(headroom or 60.0))

		raw_stale = data.get("optimization_stale_run_timeout_sec", 600.0)
		stale, s_err = _parse_non_negative_float(raw_stale, "optimization_stale_run_timeout_sec", default=600.0)
		if s_err or stale is None or stale <= 0:
			stale = 600.0

		return cls(
			max_time_limit_sec=min(float(max_time), MAX_ALLOWED_TIME_LIMIT_SEC),
			memory_limit_mb=mem_limit,
			allowed_cli_executable=cli_path,
			max_concurrent_runs=_pos_int("optimization_max_concurrent_runs", 2),
			max_pieces_per_job=_pos_int("optimization_max_pieces_per_job", 1000),
			max_sheets_per_job=_pos_int("optimization_max_sheets_per_job", 200),
			worker_timeout_headroom_sec=float(headroom),
			stale_run_timeout_sec=float(stale),
		)

	@classmethod
	def from_frappe_conf(cls) -> ServerOptimizationConfig:
		try:
			import frappe  # type: ignore[import-not-found]
		except ImportError:
			return cls()
		conf = getattr(frappe, "conf", None)
		if not conf:
			return cls()
		return cls.from_mapping(conf)


def _get_field(source: Any, key: str, default: Any = None) -> Any:
	if isinstance(source, Mapping):
		return source.get(key, default)
	if hasattr(source, "get") and callable(source.get):
		val = source.get(key)
		return default if val is None else val
	return getattr(source, key, default)


def validate_optimization_settings_values(settings: Any) -> list[str]:
	"""Validate Glass Factory Settings optimization fields.

	Preserves explicit zero values for kerf, trim, and remnant thresholds.
	Safe for existing unconfigured installations where built-in optimization is disabled.
	"""
	errors: list[str] = []

	enable_builtin = _to_bool(_get_field(settings, "enable_builtin_optimization", 0))
	enable_cop = _to_bool(_get_field(settings, "enable_cop", 0))

	raw_provider = _get_field(settings, "default_optimization_provider", None)
	provider = ProviderType.MANUAL.value if _is_blank(raw_provider) else str(raw_provider).strip()

	if provider not in VALID_PROVIDERS:
		errors.append(
			f"Default Optimization Provider ({raw_provider!r}) must be one of: "
			+ ", ".join(sorted(VALID_PROVIDERS))
			+ "."
		)
	elif provider == ProviderType.PACKINGSOLVER.value and not enable_builtin:
		errors.append(
			"Default Optimization Provider cannot be <b>PackingSolver</b> while "
			"<b>Enable Built-in Optimization</b> is disabled."
		)
	elif provider == ProviderType.COP.value and not enable_cop:
		errors.append(
			"Default Optimization Provider cannot be <b>COP</b> while "
			"<b>Enable COP / Optimizer Integration</b> is disabled."
		)

	for fieldname, label in (
		("kerf_mm", "Kerf / Cutting Loss (mm)"),
		("default_edge_trim_mm", "Default Edge Trim (mm)"),
		("min_remnant_area_m2", "Minimum Remnant Area (m²)"),
		("min_remnant_side_mm", "Minimum Remnant Side (mm)"),
	):
		_, err = _parse_non_negative_float(_get_field(settings, fieldname, None), label, default=0.0)
		if err:
			errors.append(err)

	raw_time = _get_field(settings, "optimization_time_limit_sec", None)
	if _is_blank(raw_time):
		if enable_builtin:
			errors.append(
				"Optimization Time Limit (seconds) must be greater than zero when "
				"Enable Built-in Optimization is enabled."
			)
	else:
		time_limit, err = _parse_non_negative_float(raw_time, "Optimization Time Limit (seconds)")
		if err:
			errors.append(err)
		elif time_limit is not None:
			if time_limit > MAX_ALLOWED_TIME_LIMIT_SEC:
				errors.append(
					f"Optimization Time Limit (seconds) must not exceed {int(MAX_ALLOWED_TIME_LIMIT_SEC)} seconds."
				)
			elif enable_builtin and time_limit <= 0:
				errors.append(
					"Optimization Time Limit (seconds) must be greater than zero when "
					"Enable Built-in Optimization is enabled."
				)

	raw_stages = _get_field(settings, "guillotine_cutting_stages", None)
	if not _is_blank(raw_stages) and str(raw_stages).strip() not in VALID_STAGES:
		errors.append(
			f"Guillotine Cutting Stages ({raw_stages!r}) must be one of: 2, 3, 4, Unlimited."
		)

	return errors


def load_optimization_settings(
	settings_source: Any = None,
	*,
	company: str | None = None,
) -> OptimizationSettings:
	"""Load OptimizationSettings from an explicit source or Glass Factory Settings singleton."""
	if settings_source is None:
		try:
			import frappe  # type: ignore[import-not-found]
		except ImportError:
			return OptimizationSettings(company=company or "")
		if not getattr(frappe, "db", None) or not frappe.db.exists("DocType", "Glass Factory Settings"):
			return OptimizationSettings(company=company or "")
		settings_source = frappe.get_single("Glass Factory Settings")

	configured_company = str(_get_field(settings_source, "company", "") or "").strip()
	if company and configured_company and company != configured_company:
		raise OptimizationConfigurationError(
			f"Requested company {company!r} does not match Glass Factory Settings "
			f"operating company {configured_company!r}."
		)

	errors = validate_optimization_settings_values(settings_source)
	if errors:
		raise OptimizationConfigurationError(" ".join(errors))

	# Preserve explicit 0.0 values for kerf, trim, and remnant thresholds.
	raw_kerf = _get_field(settings_source, "kerf_mm", None)
	kerf_mm = 3.0 if _is_blank(raw_kerf) else float(raw_kerf)

	raw_trim = _get_field(settings_source, "default_edge_trim_mm", None)
	trim_mm = 0.0 if _is_blank(raw_trim) else float(raw_trim)

	raw_rem_area = _get_field(settings_source, "min_remnant_area_m2", None)
	rem_area = 0.1 if _is_blank(raw_rem_area) else float(raw_rem_area)

	raw_rem_side = _get_field(settings_source, "min_remnant_side_mm", None)
	rem_side = 100.0 if _is_blank(raw_rem_side) else float(raw_rem_side)

	raw_time = _get_field(settings_source, "optimization_time_limit_sec", None)
	time_limit = 10.0 if _is_blank(raw_time) else float(raw_time)
	if time_limit == 0.0 and not _to_bool(_get_field(settings_source, "enable_builtin_optimization", 0)):
		time_limit = 10.0

	raw_provider = _get_field(settings_source, "default_optimization_provider", None)
	default_provider = ProviderType.MANUAL.value if _is_blank(raw_provider) else str(raw_provider).strip()

	return OptimizationSettings(
		enable_builtin_optimization=_to_bool(_get_field(settings_source, "enable_builtin_optimization", 0)),
		enable_cop=_to_bool(_get_field(settings_source, "enable_cop", 0)),
		default_optimization_provider=default_provider,
		allow_provider_override=_to_bool(_get_field(settings_source, "allow_provider_override", 0)),
		kerf_mm=kerf_mm,
		default_edge_trim_mm=trim_mm,
		allow_piece_rotation=_to_bool(_get_field(settings_source, "allow_piece_rotation", 1), default=True),
		min_remnant_width_mm=rem_side,
		min_remnant_height_mm=rem_side,
		min_remnant_area_m2=rem_area,
		optimization_time_limit_sec=time_limit,
		prefer_existing_remnants=_to_bool(
			_get_field(settings_source, "prefer_existing_remnants", 1), default=True
		),
		guillotine_cutting_stages=parse_guillotine_stages(
			_get_field(settings_source, "guillotine_cutting_stages", "3"), default=3
		),
		company=configured_company or (company or ""),
	)


def resolve_provider_name(
	settings: OptimizationSettings,
	requested_provider: str | None = None,
) -> str:
	"""Resolve effective optimization provider name while enforcing policy flags."""
	default_name = settings.default_optimization_provider or ProviderType.MANUAL.value
	if _is_blank(requested_provider):
		chosen = default_name
	else:
		candidate = str(requested_provider).strip()
		if candidate != default_name and not settings.allow_provider_override:
			raise OptimizationConfigurationError(
				f"Provider override to {candidate!r} is not allowed. "
				f"Default provider is {default_name!r} and Allow Provider Override is disabled."
			)
		chosen = candidate

	if chosen not in VALID_PROVIDERS:
		raise OptimizationConfigurationError(
			f"Unsupported optimization provider {chosen!r}. "
			f"Valid providers: {', '.join(sorted(VALID_PROVIDERS))}."
		)
	if chosen == ProviderType.PACKINGSOLVER.value and not settings.enable_builtin_optimization:
		raise OptimizationConfigurationError(
			"Built-in PackingSolver optimization is disabled in Glass Factory Settings."
		)
	if chosen == ProviderType.COP.value and not settings.enable_cop:
		raise OptimizationConfigurationError(
			"COP / Optimizer integration is disabled in Glass Factory Settings."
		)
	return chosen
