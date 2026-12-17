"""Explicit production publisher adapters.

Importing this package does not perform network or database work. Django calls
:func:`register_adapters` once during application initialization; tests can pass
an isolated registry instead.
"""

from ..collector import AdapterRegistry, adapter_registry


def register_adapters(registry: AdapterRegistry = adapter_registry) -> None:
    from .abs import register_adapters as register_abs
    from .ai_group import register_adapters as register_ai_group
    from .anz import register_adapters as register_anz
    from .cotality import register_adapters as register_cotality
    from .nab import register_adapters as register_nab
    from .rba import register_adapters as register_rba
    from .westpac import register_adapters as register_westpac

    register_abs(registry)
    register_rba(registry)
    register_westpac(registry)
    register_anz(registry)
    register_ai_group(registry)
    register_nab(registry)
    register_cotality(registry)
