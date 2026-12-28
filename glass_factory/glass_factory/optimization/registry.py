"""Thread-safe provider registry for glass cutting optimization."""

from __future__ import annotations

import threading

from glass_factory.glass_factory.optimization.base import OptimizationProvider
from glass_factory.glass_factory.optimization.exceptions import ProviderNotFoundError
from glass_factory.glass_factory.optimization.models import ProviderCapabilities


class ProviderRegistry:
	"""Registry mapping provider names to OptimizationProvider instances."""

	def __init__(self) -> None:
		self._lock = threading.RLock()
		self._providers: dict[str, OptimizationProvider] = {}

	def register(self, provider: OptimizationProvider, *, replace: bool = False) -> None:
		name = (provider.name or "").strip()
		if not name:
			raise ValueError("OptimizationProvider must define a non-empty name.")
		with self._lock:
			if name in self._providers and not replace:
				raise ValueError(f"Optimization provider {name!r} is already registered.")
			self._providers[name] = provider

	def unregister(self, name: str) -> None:
		with self._lock:
			self._providers.pop(name, None)

	def get(self, name: str) -> OptimizationProvider:
		with self._lock:
			provider = self._providers.get(name)
		if provider is None:
			available = ", ".join(self.list_providers()) or "(none)"
			raise ProviderNotFoundError(
				f"Optimization provider {name!r} is not registered. Available providers: {available}."
			)
		return provider

	def is_registered(self, name: str) -> bool:
		with self._lock:
			return name in self._providers

	def list_providers(self) -> list[str]:
		with self._lock:
			return sorted(self._providers.keys())

	def list_capabilities(self) -> dict[str, ProviderCapabilities]:
		with self._lock:
			providers = dict(self._providers)
		return {name: provider.get_capabilities() for name, provider in sorted(providers.items())}


def get_default_registry(*, enable_cop: bool | None = None) -> ProviderRegistry:
	"""Create a registry pre-populated with Manual, PackingSolver, and COP providers."""
	from glass_factory.glass_factory.optimization.providers.cop_provider import COPProvider
	from glass_factory.glass_factory.optimization.providers.manual import ManualProvider
	from glass_factory.glass_factory.optimization.providers.packingsolver_provider import (
		PackingSolverProvider,
	)

	registry = ProviderRegistry()
	registry.register(ManualProvider())
	registry.register(PackingSolverProvider())
	registry.register(COPProvider(enable_cop=enable_cop))
	return registry
