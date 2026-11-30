import json

import httpx
import pytest

from app.config import Settings
from app.services.domain import Candidate, SearchHit
from app.services.embeddings import ModelServiceError
from app.services.rerank import RerankClient


def candidate(chunk_id: str, text: str) -> Candidate:
    return Candidate(
        hit=SearchHit(
            chunk_id=chunk_id,
            document_id="doc-1",
            document_name="process.pdf",
            text=text,
            page_start=1,
            page_end=1,
            section_path=[],
            score=0.0,
        )
    )


def mock_rerank_client(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    handler,
) -> RerankClient:
    async_client = httpx.AsyncClient

    def client_factory(**kwargs):
        return async_client(
            headers=kwargs["headers"],
            timeout=kwargs["timeout"],
            transport=httpx.MockTransport(handler),
        )

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    return RerankClient(settings)


async def test_zhipu_rerank_uses_independent_key_and_payload(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 1, "relevance_score": 0.9},
                    {"index": 0, "relevance_score": 0.2},
                ]
            },
        )

    settings = Settings(
        data_dir=tmp_path,
        rerank_provider="zhipu",
        rerank_model="rerank-pro",
        zhipu_api_key="zhipu-test-only",
        dashscope_api_key="dashscope-test-only",
        dashscope_workspace_id="workspace-test-only",
    )
    client = mock_rerank_client(monkeypatch, settings, handler)
    try:
        ranked = await client.rerank(
            "主轴校准",
            [candidate("a", "设备维护记录"), candidate("b", "主轴校准步骤")],
            2,
        )
    finally:
        await client.close()

    assert [item.hit.chunk_id for item in ranked] == ["b", "a"]
    assert [item.rerank_rank for item in ranked] == [1, 2]
    request = requests[0]
    assert str(request.url) == "https://open.bigmodel.cn/api/paas/v4/rerank"
    assert request.headers["Authorization"] == "Bearer zhipu-test-only"
    assert "X-DashScope-WorkSpace" not in request.headers
    assert json.loads(request.content) == {
        "model": "rerank-pro",
        "query": "主轴校准",
        "documents": ["设备维护记录", "主轴校准步骤"],
        "top_n": 2,
    }


async def test_zhipu_rerank_pro_maps_document_only_results_in_returned_order(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {"document": "重复文本", "relevance_score": 0.9},
                    {"document": "其他内容", "relevance_score": 0.8},
                    {"document": "重复文本", "relevance_score": 0.7},
                ]
            },
        )

    settings = Settings(
        data_dir=tmp_path,
        rerank_provider="zhipu",
        rerank_model="rerank-pro",
        zhipu_api_key="zhipu-test-only",
    )
    client = mock_rerank_client(monkeypatch, settings, handler)
    try:
        ranked = await client.rerank(
            "查询",
            [
                candidate("a", "重复文本"),
                candidate("b", "重复文本"),
                candidate("c", "其他内容"),
            ],
            3,
        )
    finally:
        await client.close()

    assert [item.hit.chunk_id for item in ranked] == ["a", "c", "b"]
    assert [item.rerank_rank for item in ranked] == [1, 2, 3]


async def test_zhipu_rerank_rejects_unknown_document(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"results": [{"document": "未发送的文本", "relevance_score": 0.9}]},
        )

    settings = Settings(
        data_dir=tmp_path,
        rerank_provider="zhipu",
        rerank_model="rerank-pro",
        zhipu_api_key="zhipu-test-only",
    )
    client = mock_rerank_client(monkeypatch, settings, handler)
    try:
        with pytest.raises(ModelServiceError, match="无效候选索引"):
            await client.rerank("查询", [candidate("a", "已发送文本")], 1)
    finally:
        await client.close()


async def test_dashscope_rerank_keeps_workspace_header_and_response_format(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={"output": {"results": [{"index": 0, "relevance_score": 0.8}]}},
        )

    settings = Settings(
        data_dir=tmp_path,
        rerank_provider="dashscope",
        rerank_model="qwen3-rerank",
        dashscope_api_key="dashscope-test-only",
        dashscope_workspace_id="workspace-test-only",
    )
    client = mock_rerank_client(monkeypatch, settings, handler)
    try:
        ranked = await client.rerank("主轴校准", [candidate("a", "主轴校准步骤")], 1)
    finally:
        await client.close()

    assert ranked[0].hit.chunk_id == "a"
    request = requests[0]
    assert str(request.url) == "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
    assert request.headers["Authorization"] == "Bearer dashscope-test-only"
    assert request.headers["X-DashScope-WorkSpace"] == "workspace-test-only"
    assert json.loads(request.content) == {
        "model": "qwen3-rerank",
        "input": {"query": "主轴校准", "documents": ["主轴校准步骤"]},
        "parameters": {"return_documents": False, "top_n": 1},
    }
