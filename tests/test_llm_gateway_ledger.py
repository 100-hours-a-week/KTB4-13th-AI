"""게이트웨이(app/gateway/llm.py)를 지난 LLM 호출이 원장에 남는지(#755)."""

import pytest

from app.gateway import ledger, llm


@pytest.mark.parametrize(
    ("base_url", "expected"), [(None, False), ("http://gpu.local:8000/v1", True)]
)
def test_get_chat_model은_자체_서빙인지_표시해_둔다(base_url, expected) -> None:
    model = llm.get_chat_model(base_url=base_url)

    assert model.metadata[ledger.SELF_HOSTED_KEY] is expected
