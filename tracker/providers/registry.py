"""Pick a provider by name (PRICE_PROVIDER in .env).

The default is licensed_api: without PRICE_API_KEY it refuses (ACCESS_DENIED) and a run stops,
so nothing is collected until a permitted data source is set up. The old direct Home Depot
client was removed: Home Depot's bot protection blocks it and this project does not get around that."""
from __future__ import annotations

import os

DEFAULT = "licensed_api"


def available() -> list[str]:
    return ["licensed_api", "sample", "mock"]


def get_provider(name: str | None = None):
    name = (name or os.getenv("PRICE_PROVIDER", DEFAULT)).strip().lower()
    if name == "sample":
        from .sample import SampleProvider
        return SampleProvider(os.getenv("SAMPLE_OBSERVATIONS") or None)
    if name == "mock":
        from .mock import MockProvider
        return MockProvider.from_file(os.getenv("MOCK_PROVIDER_FILE") or None)
    if name == "licensed_api":
        from .licensed_api import LicensedApiProvider
        return LicensedApiProvider()
    raise ValueError(f"unknown PRICE_PROVIDER {name!r}; choose one of {available()}")
