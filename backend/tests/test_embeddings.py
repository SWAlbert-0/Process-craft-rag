import json

import httpx
import pytest

from app.api.settings import SettingsUpdate, validated_changes
from app.config import Settings
from app.errors import AppError
from app.services.embeddings import EmbeddingClient


def mock_embedding_client(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    handler,
) -> EmbeddingClient:
    async_client = httpx.AsyncClient

    def client_factory(**kwargs):
        return async_client(
            base_url=kwargs["base_url"],
            headers=kwargs["headers"],
            timeout=kwargs["timeout"],
            transport=httpx.MockTransport(handler),
        )

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    return EmbeddingClient(settings)


async def test_zhipu_embedding_uses_independent_key_and_endpoint(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={"data": [{"index": 0, "embedding": [0.25] * 256}]},
        )

    settings = Settings(
        data_dir=tmp_path,
        embedding_provider="zhipu",
        embedding_model="embedding-3",
        embedding_dimensions=256,
        zhipu_api_key="zhipu-test-only",
        dashscope_api_key="dashscope-test-only",
        dashscope_workspace_id="workspace-test-only",
    )
    client = mock_embedding_client(monkeypatch, settings, handler)
    try:
        vectors = await client.embed(["工艺知识检索"])
    finally:
        await client.close()

    assert vectors == [[0.25] * 256]
    assert len(requests) == 1
    request = requests[0]
    assert str(request.url) == "https://open.bigmodel.cn/api/paas/v4/embeddings"
    assert request.headers["Authorization"] == "Bearer zhipu-test-only"
    assert "X-DashScope-WorkSpace" not in request.headers
    assert json.loads(request.content) == {
        "model": "embedding-3",
        "input": ["工艺知识检索"],
        "dimensions": 256,
        "encoding_format": "float",
    }


async def test_model_list_returns_only_embedding_models(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "glm-5"},
                    {"id": "embedding-3"},
                    {"id": "Embedding-2"},
                    {"id": "text-embedding-v4"},
                ]
            },
        )

    settings = Settings(
        data_dir=tmp_path,
        embedding_provider="zhipu",
        zhipu_api_key="zhipu-test-only",
    )
    client = mock_embedding_client(monkeypatch, settings, handler)
    try:
        result = await client.list_models()
    finally:
        await client.close()

    assert result.models == ["Embedding-2", "embedding-3", "text-embedding-v4"]
    assert result.source == "api"
    assert requests[0].method == "GET"
    assert str(requests[0].url) == "https://open.bigmodel.cn/api/paas/v4/models"


async def test_model_list_returns_only_rerank_models(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "glm-5"},
                    {"id": "embedding-3"},
                    {"id": "rerank"},
                    {"id": "rerank-pro"},
                ]
            },
        )

    settings = Settings(
        data_dir=tmp_path,
        embedding_provider="zhipu",
        zhipu_api_key="zhipu-test-only",
    )
    client = mock_embedding_client(monkeypatch, settings, handler)
    try:
        result = await client.list_models("rerank")
    finally:
        await client.close()

    assert result.models == ["rerank", "rerank-pro"]
    assert result.source == "api"


@pytest.mark.parametrize(
    ("model_type", "expected"),
    [
        ("embedding", ["embedding-3", "embedding-3-pro"]),
        ("rerank", ["rerank", "rerank-pro"]),
    ],
)
async def test_zhipu_model_list_uses_documented_models_when_api_omits_capability(
    tmp_path, monkeypatch: pytest.MonkeyPatch, model_type: str, expected: list[str]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": "glm-5"}]})

    settings = Settings(
        data_dir=tmp_path,
        embedding_provider="zhipu",
        zhipu_api_key="zhipu-test-only",
    )
    client = mock_embedding_client(monkeypatch, settings, handler)
    try:
        result = await client.list_models(model_type)
    finally:
        await client.close()

    assert result.models == expected
    assert result.source == "documentation"


async def test_dashscope_embedding_keeps_workspace_header(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={"data": [{"index": 0, "embedding": [0.5] * 1024}]},
        )

    settings = Settings(
        data_dir=tmp_path,
        embedding_provider="dashscope",
        dashscope_api_key="dashscope-test-only",
        dashscope_workspace_id="workspace-test-only",
    )
    client = mock_embedding_client(monkeypatch, settings, handler)
    try:
        await client.embed(["Process Craft"])
    finally:
        await client.close()

    request = requests[0]
    assert str(request.url) == "https://dashscope.aliyuncs.com/compatible-mode/v1/embeddings"
    assert request.headers["Authorization"] == "Bearer dashscope-test-only"
    assert request.headers["X-DashScope-WorkSpace"] == "workspace-test-only"


def test_zhipu_embedding_rejects_unsupported_dimension(tmp_path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        embedding_provider="zhipu",
        embedding_dimensions=1024,
    )
    payload = SettingsUpdate(embedding_dimensions=300)
    with pytest.raises(AppError, match="维度仅支持"):
        validated_changes(settings, payload)
