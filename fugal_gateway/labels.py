"""Public names for who served a request: what the price feed and the buyer's usage
records show instead of supplier ids, route ids or miner hotkeys.

- A gateway-side supplier (or the pinned aggregator) is shown by its company name
  (``COMPANY_NAMES``, keyed by supplier id; the relay's provider ids are the same ids).
  A supplier missing from the map is shown by a plain description of its class
  (``CLASS_LABELS``), never by its id.
- A subnet miner is ``MINER_LABEL``; what it resells is the company of the relay provider
  it calls (``resold_from``), when the provider is in the map.

Nothing here is secret, and nothing here may ever name a hotkey, a worker or a route.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from fugal_gateway.contracts.types import SupplierClass

MINER_LABEL = "Independent operator (TEE)"

# Supplier id (gateway side) or relay provider id (behind a miner) -> company name. Add a
# row when a supplier or relay provider is added; until then it shows as its class.
COMPANY_NAMES: Mapping[str, str] = MappingProxyType(
    {
        "openai": "OpenAI",
        "anthropic": "Anthropic",
        "google": "Google",
        "deepseek": "DeepSeek",
        "mistral": "Mistral AI",
        "xai": "xAI",
        "zai": "Z.ai",
        "moonshot": "Moonshot AI",
        "minimax": "MiniMax",
        "bedrock": "Amazon Bedrock",
        "vertex": "Google Vertex AI",
        "vertex_anthropic": "Google Vertex AI",
        "azure": "Microsoft Azure",
        "deepinfra": "DeepInfra",
        "engy": "Engy",
        "chutes": "Chutes",
        "moonmath": "MoonMath",
        "redpill": "RedPill",
        "nearai": "NEAR AI",
        "tinfoil": "Tinfoil",
        "openrouter": "OpenRouter",
        # The opt-in zero-retention connection to OpenRouter (2026-12-15).
        "openrouter-zdr": "OpenRouter (zero retention)",
        "straitly": "Straitly",
        "cheaperinference": "Cheaper Inference",
        "saygm": "SayGM",
        "venice": "Venice",
    }
)

CLASS_LABELS: Mapping[SupplierClass, str] = MappingProxyType(
    {
        SupplierClass.MAKER: "Model maker",
        SupplierClass.CLOUD: "Cloud provider",
        SupplierClass.HOST: "Model host",
        SupplierClass.ATTESTED_HOST: "Attested host",
        SupplierClass.AGGREGATOR: "Aggregator",
        SupplierClass.RESELLER: "Reseller",
        SupplierClass.MARKETPLACE: "Marketplace",
        SupplierClass.MINER: MINER_LABEL,
    }
)


def supplier_label(supplier_id: str, cls: SupplierClass | str) -> str:
    """The public name of a route's supplier: ``MINER_LABEL`` for a miner, else the
    company name, else the class description."""
    c = SupplierClass(cls)
    if c is SupplierClass.MINER:
        return MINER_LABEL
    return COMPANY_NAMES.get(supplier_id) or CLASS_LABELS[c]


def company(provider_id: str | None) -> str | None:
    """A relay provider's company name, or None when it is not known."""
    return COMPANY_NAMES.get(provider_id) if provider_id else None


def miner_provider(route_id: str) -> str | None:
    """The relay provider id inside a miner route id (``registry.offers.route_id_for``:
    ``miner:<worker>:<provider>:<product>``), or None when the id has another shape. Used
    only for a display name, so a shape it cannot read just loses that name."""
    parts = route_id.split(":", 3)
    if len(parts) != 4 or parts[0] != "miner" or not parts[2]:
        return None
    return parts[2]


def served_by(supplier_id: str, cls: SupplierClass | str, route_id: str) -> str:
    """One line naming who served a request, for the buyer's usage records: the supplier's
    public name, and for a miner what it resells (``Independent operator (TEE) via
    OpenAI``) when the provider is known. Never a hotkey."""
    label = supplier_label(supplier_id, cls)
    if SupplierClass(cls) is SupplierClass.MINER:
        upstream = company(miner_provider(route_id))
        if upstream:
            return f"{label} via {upstream}"
    return label
