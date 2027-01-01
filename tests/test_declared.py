"""The lookup among models declared with ``direct=``, apart from any broker."""

import pytest

from llmbroker.broker.declared import find_declared
from llmbroker.exceptions import PoolModelError
from llmbroker.models import LLMConfig


def test_direct_by_name_searches_the_declared_models_only():
    """`check_overlay` refuses this collision at provision, so it is unreachable
    through a broker — but the lookup itself must still mean the declared model."""
    managed = LLMConfig(name="dup", base_url="https://pool/v1", model="m", api_key_ref="K")
    mine = LLMConfig(name="dup", base_url="https://paid/v1", model="big", api_key_ref="K")
    assert find_declared([managed], [mine], {}, None, "dup") is mine
    with pytest.raises(PoolModelError):
        find_declared([managed], [], {}, None, "dup")
