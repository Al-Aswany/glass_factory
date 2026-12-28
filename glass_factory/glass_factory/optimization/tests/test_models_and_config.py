"""Unit tests for Glass Factory optimization configuration, defaults, and settings schema."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from glass_factory.glass_factory.optimization.config import (
	OptimizationSettings,
	ServerOptimizationConfig,
	load_optimization_settings,
	resolve_provider_name,
	validate_optimization_settings_values,
)
from glass_factory.glass_factory.optimization.exceptions import OptimizationConfigurationError
from glass_factory.glass_factory.optimization.models import ProviderType

SETTINGS_JSON_PATH = (
	Path(__file__).resolve().parents[2]
	/ "doctype"
	/ "glass_factory_settings"
	/ "glass_factory_settings.json"
)


class TestSettingsJsonSchema:
	def test_reuses_existing_fields_without_duplicates(self):
		data = json.loads(SETTINGS_JSON_PATH.read_text(encoding="utf-8"))
		fieldnames = [f["fieldname"] for f in data["fields"]]
		assert len(fieldnames) == len(set(fieldnames)), "Duplicate fieldnames detected"
		# Reused fields
		for reused in ("kerf_mm", "min_remnant_area_m2", "min_remnant_side_mm", "enable_cop"):
			assert reused in fieldnames
		# No duplicate aliases created
		for forbidden in (
			"default_cutting_kerf_mm",
			"min_reusable_remnant_area_m2",
			"min_reusable_remnant_width_mm",
			"min_reusable_remnant_height_mm",
			"solver_executable_path",
		):
			assert forbidden not in fieldnames

	def test_new_optimization_fields_exist_with_safe_defaults(self):
		data = json.loads(SETTINGS_JSON_PATH.read_text(encoding="utf-8"))
		by_name = {f["fieldname"]: f for f in data["fields"]}

		assert by_name["enable_builtin_optimization"]["default"] == "0"
		assert by_name["default_optimization_provider"]["default"] == "Manual"
		assert by_name["default_optimization_provider"]["options"] == "Manual\nPackingSolver\nCOP"
		assert by_name["allow_provider_override"]["default"] == "0"
		assert by_name["default_edge_trim_mm"]["default"] == "0"
		assert by_name["allow_piece_rotation"]["default"] == "1"
		assert by_name["optimization_time_limit_sec"]["default"] == "10"
		assert by_name["prefer_existing_remnants"]["default"] == "1"
		assert by_name["guillotine_cutting_stages"]["options"] == "2\n3\n4\nUnlimited"
		assert by_name["guillotine_cutting_stages"]["default"] == "3"

		# Authorized roles only (System Manager, Glass Manager)
		roles = {p["role"] for p in data["permissions"]}
		assert roles == {"System Manager", "Glass Manager"}


class TestOptimizationConfigValidation:
	def test_defaults_preserve_existing_manual_behavior(self):
		cfg = load_optimization_settings({})
		assert cfg.enable_builtin_optimization is False
		assert cfg.enable_cop is False
		assert cfg.default_optimization_provider == ProviderType.MANUAL.value
		assert cfg.allow_provider_override is False
		assert cfg.kerf_mm == 3.0
		assert cfg.default_edge_trim_mm == 0.0
		assert cfg.min_remnant_area_m2 == 0.1
		assert cfg.min_remnant_width_mm == 100.0
		assert cfg.min_remnant_height_mm == 100.0
		assert cfg.guillotine_cutting_stages == 3

	def test_explicit_zero_kerf_trim_and_remnant_thresholds_are_preserved(self):
		cfg = load_optimization_settings({
			"kerf_mm": 0,
			"default_edge_trim_mm": 0.0,
			"min_remnant_area_m2": 0,
			"min_remnant_side_mm": 0,
			"optimization_time_limit_sec": 0,
			"enable_builtin_optimization": 0,
		})
		assert cfg.kerf_mm == 0.0
		assert cfg.default_edge_trim_mm == 0.0
		assert cfg.min_remnant_area_m2 == 0.0
		assert cfg.min_remnant_width_mm == 0.0
		assert cfg.min_remnant_height_mm == 0.0

	def test_rejects_packingsolver_default_when_disabled(self):
		errors = validate_optimization_settings_values({
			"enable_builtin_optimization": 0,
			"default_optimization_provider": "PackingSolver",
		})
		assert any("PackingSolver" in e for e in errors)

	def test_rejects_cop_default_when_disabled(self):
		errors = validate_optimization_settings_values({
			"enable_cop": 0,
			"default_optimization_provider": "COP",
		})
		assert any("COP" in e for e in errors)

	def test_rejects_negative_and_non_finite_numeric_values(self):
		errors = validate_optimization_settings_values({
			"kerf_mm": -1,
			"default_edge_trim_mm": -5,
			"min_remnant_area_m2": float("nan"),
			"min_remnant_side_mm": True,
			"optimization_time_limit_sec": -2,
			"guillotine_cutting_stages": "5",
		})
		assert len(errors) >= 6

	def test_requires_positive_time_limit_when_builtin_enabled(self):
		errors = validate_optimization_settings_values({
			"enable_builtin_optimization": 1,
			"default_optimization_provider": "PackingSolver",
			"optimization_time_limit_sec": 0,
		})
		assert any("Optimization Time Limit" in e for e in errors)

		ok = validate_optimization_settings_values({
			"enable_builtin_optimization": 1,
			"default_optimization_provider": "PackingSolver",
			"optimization_time_limit_sec": 5,
			"guillotine_cutting_stages": "Unlimited",
		})
		assert ok == []

	def test_company_mismatch_raises_config_error(self):
		with pytest.raises(OptimizationConfigurationError, match="does not match"):
			load_optimization_settings({"company": "Eagle Glass"}, company="Other Corp")

	def test_provider_override_policy(self):
		strict_cfg = OptimizationSettings(
			enable_builtin_optimization=True,
			default_optimization_provider="Manual",
			allow_provider_override=False,
		)
		assert resolve_provider_name(strict_cfg, None) == "Manual"
		assert resolve_provider_name(strict_cfg, "Manual") == "Manual"
		with pytest.raises(OptimizationConfigurationError, match="not allowed"):
			resolve_provider_name(strict_cfg, "PackingSolver")

		open_cfg = OptimizationSettings(
			enable_builtin_optimization=True,
			enable_cop=False,
			default_optimization_provider="Manual",
			allow_provider_override=True,
		)
		assert resolve_provider_name(open_cfg, "PackingSolver") == "PackingSolver"
		with pytest.raises(OptimizationConfigurationError, match="COP / Optimizer integration is disabled"):
			resolve_provider_name(open_cfg, "COP")

	def test_server_config_isolation(self):
		srv = ServerOptimizationConfig.from_mapping({
			"optimization_max_time_limit_sec": 60,
			"optimization_memory_limit_mb": 1024,
			"optimization_allowed_cli_executable": "/usr/local/bin/ps_cli",
		})
		assert srv.max_time_limit_sec == 60.0
		assert srv.memory_limit_mb == 1024
		assert srv.allowed_cli_executable == "/usr/local/bin/ps_cli"
		with pytest.raises(OptimizationConfigurationError):
			ServerOptimizationConfig.from_mapping({"optimization_max_time_limit_sec": -10})
