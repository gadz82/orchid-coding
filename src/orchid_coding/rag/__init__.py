"""Opt-in code RAG: symbol chunks over the public Orchid vector contract."""

from .chunker import (
    DEFAULT_CODE_RAG_NAMESPACE,
    CodeChunk,
    CodeRagIndex,
    build_code_rag,
    chunk_symbols,
)

__all__ = [
    "DEFAULT_CODE_RAG_NAMESPACE",
    "CodeChunk",
    "CodeRagIndex",
    "build_code_rag",
    "chunk_symbols",
]
