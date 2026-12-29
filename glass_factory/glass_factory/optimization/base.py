"""Abstract base contract for all glass cutting optimization providers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from glass_factory.glass_factory.optimization.models import (
	OptimizationInput,
	OptimizationResult,
	ProviderCapabilities,
)


class OptimizationProvider(ABC):
	"""Common interface implemented by Manual, PackingSolver, COP, and future providers.

	Providers must remain strictly read-only with respect to ERPNext inventory,
	Stock Entries, accounting, batches, and Cutting Job submission state.
	"""

	name: str

	@abstractmethod
	def get_capabilities(self) -> ProviderCapabilities:
		"""Return declared capabilities of this provider."""

	@abstractmethod
	def is_available(self) -> tuple[bool, str]:
		"""Return (available, reason). Reason is non-empty when unavailable."""

	@abstractmethod
	def validate_input(self, opt_input: OptimizationInput) -> list[str]:
		"""Validate whether the given OptimizationInput is compatible with this provider."""

	@abstractmethod
	def optimize(self, opt_input: OptimizationInput) -> OptimizationResult:
		"""Execute optimization or return an explicit manual/external request result."""

	@abstractmethod
	def normalize_result(
		self,
		raw_output: Any,
		opt_input: OptimizationInput,
		*,
		duration_sec: float = 0.0,
	) -> OptimizationResult:
		"""Convert provider-specific raw output into a standardized OptimizationResult."""
