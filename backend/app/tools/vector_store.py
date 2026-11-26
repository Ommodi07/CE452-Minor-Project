"""Chroma-backed vector store for SourceDoc snippets and retrieval."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import re
from functools import lru_cache

import chromadb

from app.core.config import settings
from app.services.gemini_api import GeminiAPIClient

logger = logging.getLogger(__name__)


def _chunk_text(text: str, chunk_size: int = 1200, overlap: int = 200) -> list[str]:
    """Split source text into bounded, overlapping chunks for retrieval."""
    normalized = re.sub(r"\s+", " ", text).strip()
    if not normalized:
        return []
    if len(normalized) <= chunk_size:
        return [normalized]

    chunks: list[str] = []
    start = 0
    while start < len(normalized):
        end = min(start + chunk_size, len(normalized))
        if end < len(normalized):
            boundary = normalized.rfind(" ", start + chunk_size // 2, end)
            if boundary > start:
                end = boundary
        chunks.append(normalized[start:end].strip())
        if end >= len(normalized):
            break
        start = max(end - overlap, start + 1)
    return chunks


class _HashEmbeddingFallback:
    def __init__(self, dimension: int = 256):
        self.dimension = dimension

    def embed(self, text: str) -> list[float]:
        vector = [0.0] * self.dimension
        tokens = re.findall(r"[A-Za-z0-9]+", text.lower())
        for token in tokens:
            digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
            index = int(digest, 16) % self.dimension
            vector[index] += 1.0

        norm = math.sqrt(sum(value * value for value in vector)) or 1.0
        return [value / norm for value in vector]


class VectorStore:
    async def upsert(self, doc_id: str, text: str, metadata: dict | None = None) -> None:
        raise NotImplementedError

    async def query(self, text: str, top_k: int = 5) -> list[str]:
        raise NotImplementedError


class ChromaVectorStore(VectorStore):
    def __init__(self):
        if not settings.chroma_path:
            raise RuntimeError("CHROMA_PATH is not configured.")
        self._client = chromadb.PersistentClient(path=settings.chroma_path)
        self._collection = self._client.get_or_create_collection(name=settings.chroma_collection)
        self._fallback = _HashEmbeddingFallback()
        self._gemini = GeminiAPIClient()
        self._embedding_cache: dict[str, list[float]] = {}

    async def _embed(self, text: str) -> list[float]:
        cached = self._embedding_cache.get(text)
        if cached is not None:
            return cached
        if self._gemini.is_configured:
            try:
                embedding = await self._gemini.embed_text(text)
                self._embedding_cache[text] = embedding
                return embedding
            except Exception as exc:  # noqa: BLE001
                logger.warning("Gemini embedding failed, using local fallback: %s", exc)
        embedding = self._fallback.embed(text)
        self._embedding_cache[text] = embedding
        return embedding

    async def upsert(self, doc_id: str, text: str, metadata: dict | None = None) -> None:
        chunks = _chunk_text(text)
        if not chunks:
            return
        embeddings = [await self._embed(chunk) for chunk in chunks]
        chunk_ids = [doc_id if len(chunks) == 1 else f"{doc_id}:chunk-{index}" for index in range(len(chunks))]
        chunk_metadata = [
            {**(metadata or {}), "chunk_index": index, "chunk_count": len(chunks)}
            for index in range(len(chunks))
        ]
        await asyncio.to_thread(
            self._collection.upsert,
            ids=chunk_ids,
            documents=chunks,
            metadatas=chunk_metadata,
            embeddings=embeddings,
        )

    async def query(self, text: str, top_k: int = 5) -> list[str]:
        embedding = await self._embed(text)
        results = await asyncio.to_thread(
            self._collection.query,
            query_embeddings=[embedding],
            n_results=top_k,
        )
        return list((results.get("ids") or [[]])[0])


@lru_cache(maxsize=1)
def get_vector_store() -> ChromaVectorStore | None:
    if not settings.chroma_path:
        return None
    return ChromaVectorStore()