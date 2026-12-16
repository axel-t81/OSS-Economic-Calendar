"""Explicit production publisher adapters.

Importing this package does not perform network or database work. Django calls
:func:`register_adapters` once during application initialization; tests can pass
an isolated registry instead.
"""

from ..collector import AdapterRegistry, adapter_registry


def register_adapters(registry: AdapterRegistry = adapter_registry) -> None:
    from .abs import register_adapters as register_abs
    from .rba import register_adapters as register_rba

    register_abs(registry)
    register_rba(registry)
