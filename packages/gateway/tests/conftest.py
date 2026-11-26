import pytest

from relay_gateway.pricing import ModelPrice, PriceCatalog

MTOK = 1_000_000


@pytest.fixture
def catalog() -> PriceCatalog:
    return PriceCatalog.model_validate(
        {
            "version": "test-1",
            "effective": "2026-11-25",
            "provider_endpoint": "https://provider.test",
            "models": [
                {
                    "model": "small",
                    "context_tokens": 1_000_000,
                    "max_output_tokens": 128_000,
                    "tiers": [
                        {
                            "max_prompt_tokens": 100_000,
                            "rates": {
                                "input": "0.10",
                                "output": "0.50",
                                "cache_write_5m": "0.125",
                                "cache_read": "0.01",
                            },
                        },
                        {
                            "rates": {
                                "input": "0.50",
                                "output": "2.50",
                                "cache_write_5m": "0.625",
                                "cache_read": "0.05",
                            }
                        },
                    ],
                },
                {
                    "model": "standard",
                    "context_tokens": 1_000_000,
                    "max_output_tokens": 128_000,
                    "tiers": [
                        {
                            "rates": {
                                "input": "2",
                                "output": "10",
                                "cache_write_5m": "2.50",
                                "cache_write_1h": "4",
                                "cache_read": "0.10",
                            }
                        }
                    ],
                },
            ],
        }
    )


@pytest.fixture
def small(catalog: PriceCatalog) -> ModelPrice:
    return catalog.price("small")


@pytest.fixture
def standard(catalog: PriceCatalog) -> ModelPrice:
    return catalog.price("standard")
