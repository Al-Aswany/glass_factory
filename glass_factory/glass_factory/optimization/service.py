"""Orchestration service connecting InputBuilder, ProviderRegistry, and independent validation.

Strictly read-only with respect to ERPNext inventory, Stock Entries, accounting,
batches, and Cutting Job submission state.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from glass_factory.glass_factory.optimization.config import (
	OptimizationSettings,
	ServerOptimizationConfig,
	load_optimization_settings,
	resolve_provider_name,
)
from glass_factory.glass_factory.optimization.input_builder import build_inputs_from_cutting_job
from glass_factory.glass_factory.optimization.models import (
	CuttingConstraints,
	OptimizationInput,
	OptimizationResult,
	OptimizationStatus,
)
from glass_factory.glass_factory.optimization.registry import ProviderRegistry, get_default_registry
from glass_factory.glass_factory.optimization.validator import validate_optimization_result


class OptimizationService:
	"""High-level entry point for running optimization providers with independent validation."""

	def __init__(
		self,
		*,
		registry: ProviderRegistry | None = None,
		settings: OptimizationSettings | Mapping[str, Any] | None = None,
		server_config: ServerOptimizationConfig | None = None,
	) -> None:
		self._settings_override = settings
		self._server_config = server_config
		self._registry = registry

	def _effective_settings(self, *, company: str | None = None) -> OptimizationSettings:
		if isinstance(self._settings_override, OptimizationSettings):
			if company and self._settings_override.company and company != self._settings_override.company:
				from glass_factory.glass_factory.optimization.exceptions import (
					OptimizationConfigurationError,
				)

				raise OptimizationConfigurationError(
					f"Company {company!r} does not match configured company "
					f"{self._settings_override.company!r}."
				)
			return self._settings_override
		return load_optimization_settings(self._settings_override, company=company)

	def _effective_server_config(self) -> ServerOptimizationConfig:
		return self._server_config or ServerOptimizationConfig.from_frappe_conf()

	def _effective_registry(self, opt_settings: OptimizationSettings) -> ProviderRegistry:
		if self._registry is not None:
			return self._registry
		return get_default_registry(enable_cop=opt_settings.enable_cop)

	def _clamp_time_limit(self, opt_input: OptimizationInput) -> OptimizationInput:
		srv = self._effective_server_config()
		if opt_input.constraints.time_limit_sec <= srv.max_time_limit_sec:
			return opt_input
		clamped = CuttingConstraints(
			kerf_mm=opt_input.constraints.kerf_mm,
			edge_trim_mm=opt_input.constraints.edge_trim_mm,
			guillotine_stages=opt_input.constraints.guillotine_stages,
			allow_rotation=opt_input.constraints.allow_rotation,
			min_remnant_width_mm=opt_input.constraints.min_remnant_width_mm,
			min_remnant_height_mm=opt_input.constraints.min_remnant_height_mm,
			min_remnant_area_m2=opt_input.constraints.min_remnant_area_m2,
			time_limit_sec=srv.max_time_limit_sec,
			prefer_existing_remnants=opt_input.constraints.prefer_existing_remnants,
			first_cut_orientation=opt_input.constraints.first_cut_orientation,
		)
		return OptimizationInput(
			request_id=opt_input.request_id,
			job_reference=opt_input.job_reference,
			company=opt_input.company,
			provider=opt_input.provider,
			material=opt_input.material,
			sheets=opt_input.sheets,
			pieces=opt_input.pieces,
			constraints=clamped,
			input_fingerprint=opt_input.input_fingerprint,
			group_index=opt_input.group_index,
			metadata={
				**opt_input.metadata,
				"time_limit_clamped_from_sec": opt_input.constraints.time_limit_sec,
			},
		)

	def optimize_input(
		self,
		opt_input: OptimizationInput,
		*,
		provider_override: str | None = None,
	) -> OptimizationResult:
		"""Run a single material-grouped OptimizationInput through the resolved provider & validator."""
		opt_settings = self._effective_settings(company=opt_input.company or None)
		requested = provider_override if provider_override is not None else opt_input.provider
		provider_name = resolve_provider_name(opt_settings, requested)
		registry = self._effective_registry(opt_settings)
		provider = registry.get(provider_name)

		effective_input = self._clamp_time_limit(opt_input)
		result = provider.optimize(effective_input)
		# Hard invariant: optimization services never auto-approve results.
		result.approved = False
		report = validate_optimization_result(effective_input, result)
		result.validation_report = report

		if not report.is_valid and result.status not in (
			OptimizationStatus.PROVIDER_UNAVAILABLE,
			OptimizationStatus.EXECUTION_ERROR,
		):
			result.status = OptimizationStatus.INVALID_OUTPUT
		elif (
			result.status == OptimizationStatus.VALID_COMPLETE
			and report.recommended_status != OptimizationStatus.VALID_COMPLETE
		):
			result.status = report.recommended_status

		return result

	def optimize_cutting_job(
		self,
		cutting_job: Any,
		*,
		provider_override: str | None = None,
		constraints_override: CuttingConstraints | None = None,
	) -> list[OptimizationResult]:
		"""Build material-grouped inputs from a Cutting Job and optimize each group independently."""
		company = (
			cutting_job.get("company")
			if hasattr(cutting_job, "get")
			else getattr(cutting_job, "company", None)
		)
		opt_settings = self._effective_settings(company=company or None)
		inputs = build_inputs_from_cutting_job(
			cutting_job,
			settings=opt_settings,
			provider_override=provider_override,
			constraints_override=constraints_override,
		)
		return [self.optimize_input(opt_in, provider_override=opt_in.provider) for opt_in in inputs]

	def import_external_result(
		self,
		opt_input: OptimizationInput,
		raw_result: Any,
		*,
		provider_name: str = "COP",
		duration_sec: float = 0.0,
	) -> OptimizationResult:
		"""Normalize and independently validate an externally produced optimization result."""
		opt_settings = self._effective_settings(company=opt_input.company or None)
		registry = self._effective_registry(opt_settings)
		provider = registry.get(provider_name)
		result = provider.normalize_result(raw_result, opt_input, duration_sec=duration_sec)
		result.approved = False
		report = validate_optimization_result(opt_input, result)
		result.validation_report = report
		if not report.is_valid:
			result.status = OptimizationStatus.INVALID_OUTPUT
		return result
