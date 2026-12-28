"""Typed exceptions for the Glass Factory optimization subsystem."""

from __future__ import annotations


class OptimizationError(Exception):
	"""Base exception for all glass cutting optimization errors."""


class OptimizationConfigurationError(OptimizationError):
	"""Raised when optimization settings or provider policies are invalid."""


class OptimizationInputError(OptimizationError):
	"""Raised when optimization inputs are incomplete, invalid, or unrepresentable."""


class ProviderNotFoundError(OptimizationError):
	"""Raised when a requested optimization provider is not registered."""


class ProviderUnavailableError(OptimizationError):
	"""Raised when a registered provider cannot run in the current environment."""


class ProviderExecutionError(OptimizationError):
	"""Raised when a provider encounters an unexpected execution failure."""


class OptimizationValidationError(OptimizationError):
	"""Raised when an optimization result violates geometric or business invariants."""
