import math
from dataclasses import dataclass
from typing import Literal

import httpx

from app.config import Settings


class ModelServiceError(RuntimeError):
    pass


@dataclass(frozen=True)
class ModelListResult:
    models: list[str]
    source: Literal["api", "documentation"]


ZHIPU_DOCUMENTED_MODELS = {
    "embedding": ["embedding-3", "embedding-3-pro"],
    "rerank": ["rerank", "rerank-pro"],
}


class EmbeddingClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        api_key = (
            settings.zhipu_api_key
            if settings.embedding_provider == "zhipu"
            else settings.dashscope_api_key
        )
        key = api_key.get_secret_value()
        if not key:
            raise ModelServiceError("尚未配置所选服务商的 API Key")
        headers = {"Authorization": f"Bearer {key}"}
        if settings.embedding_provider == "dashscope" and settings.dashscope_workspace_id:
            headers["X-DashScope-WorkSpace"] = settings.dashscope_workspace_id
        self.client = httpx.AsyncClient(
            base_url=settings.embedding_base_url,
            headers=headers,
            timeout=settings.llm_timeout_seconds,
        )

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self.settings.embedding_batch_size):
            batch = texts[start : start + self.settings.embedding_batch_size]
            payload = {
                "model": self.settings.embedding_model,
                "input": batch,
                "dimensions": self.settings.embedding_dimensions,
                "encoding_format": "float",
            }
            data = await self._post("/embeddings", payload)
            rows = sorted(data.get("data", []), key=lambda row: row.get("index", 0))
            if len(rows) != len(batch):
                raise ModelServiceError("嵌入服务返回数量不完整")
            for row in rows:
                vector = row.get("embedding", [])
                if len(vector) != self.settings.embedding_dimensions or not all(
                    math.isfinite(value) for value in vector
                ):
                    raise ModelServiceError("嵌入服务返回了无效向量")
                vectors.append(vector)
        return vectors

    async def list_models(self, model_type: str = "embedding") -> ModelListResult:
        data = await self._get("/models")
        rows = data.get("data")
        if not isinstance(rows, list):
            raise ModelServiceError("服务商返回的模型列表格式不正确")
        models = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            model_id = row.get("id") or row.get("model")
            if isinstance(model_id, str) and model_type in model_id.lower():
                models.add(model_id)
        if models:
            return ModelListResult(sorted(models, key=str.lower), "api")
        if self.settings.embedding_provider == "zhipu" and model_type in ZHIPU_DOCUMENTED_MODELS:
            return ModelListResult(ZHIPU_DOCUMENTED_MODELS[model_type], "documentation")
        raise ModelServiceError(f"服务商未返回可用的 {model_type} 模型")

    async def _get(self, path: str) -> dict:
        try:
            response = await self.client.get(path)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ModelServiceError("模型列表暂时无法获取，请检查密钥和服务配置") from exc

    async def _post(self, path: str, payload: dict) -> dict:
        try:
            response = await self.client.post(path, json=payload)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ModelServiceError("嵌入服务暂时不可用，请稍后重试") from exc

    async def close(self) -> None:
        await self.client.aclose()
