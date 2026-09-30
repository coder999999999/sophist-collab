"""Local notes LookupSource.

Walks a configured markdown directory at startup, chunks each file by
paragraph, embeds with BAAI/bge-small-en-v1.5 on CUDA, holds the matrix
in memory. Query embeds the prompt and returns top-k by cosine
similarity with the source file path.

Phase 2 keeps the indexer dumb-simple: paragraph splitting on `\\n\\n`,
chunks bounded to 200-1200 chars. Obsidian-compatible since `.md` is the
filter and metadata (frontmatter, wikilinks) is left in the chunk body
as-is. A future Phase could add per-doc title prepending or markdown
heading anchors, but the bge model is robust enough that simple chunks
already match well.

Fails soft on every level: model load failure → source disabled at
startup; query failure → empty list; missing index → empty list.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import numpy as np
import structlog

from .base import LookupSource, Passage

logger = structlog.get_logger(__name__)

_MODEL_NAME = "BAAI/bge-small-en-v1.5"
_CHUNK_MIN = 200
_CHUNK_MAX = 1200


class NotesSource(LookupSource):
    name = "notes"

    def __init__(self, notes_path: Path) -> None:
        self._notes_path = Path(notes_path)
        self._model: object | None = None  # sentence_transformers.SentenceTransformer
        self._matrix: np.ndarray | None = None  # (N, D) float32 normalized
        self._chunks: list[tuple[str, str, Path]] = []  # (title, body, path)
        self._loaded: bool = False
        self._load_lock: asyncio.Lock = asyncio.Lock()
        # For Settings → Lookups: waiting (indexes on first look-up),
        # indexing, ready, empty (no .md text found), failed.
        self._state = "waiting"
        self._error: str | None = None
        self._files = 0

    @property
    def notes_path(self) -> Path:
        return self._notes_path

    def status(self) -> dict[str, object]:
        return {
            "state": self._state,
            "files": self._files,
            "passages": len(self._chunks),
            "error": self._error,
        }

    async def warm(self) -> None:
        """Index now instead of on the first look-up."""
        await self._load()

    def _fail(self, message: str) -> None:
        self._state = "failed"
        self._error = message

    async def query(self, text: str, k: int = 3) -> list[Passage]:
        if not text.strip():
            return []
        if not self._loaded:
            await self._load()
        if self._matrix is None or not self._chunks or self._model is None:
            return []
        # Embed the query, normalize, dot against the index.
        loop = asyncio.get_running_loop()
        try:
            q_vec = await loop.run_in_executor(None, self._embed, [text])
        except Exception:
            logger.exception("collab.notes.query_embed_failed")
            return []
        sims = self._matrix @ q_vec[0]
        if sims.size == 0:
            return []
        # Top-k indices by cosine — argpartition is cheap, then sort the slice.
        kk = min(k, sims.shape[0])
        top_idx = np.argpartition(-sims, kk - 1)[:kk]
        top_idx = top_idx[np.argsort(-sims[top_idx])]
        out: list[Passage] = []
        for i in top_idx:
            title, body, path = self._chunks[int(i)]
            out.append(
                Passage(
                    title=title,
                    body=body[:600],
                    url_or_path=str(path),
                    source=self.name,
                )
            )
        return out

    async def _load(self) -> None:
        async with self._load_lock:
            if self._loaded:
                return
            self._loaded = True  # latch even on failure — don't retry on every query
            self._state = "indexing"
            try:
                # Lazy import: keeps test environments without the GPU stack
                # from paying the load cost (and surfaces the missing dep
                # earlier than first-query time).
                from ..._torchcodec import guard_torchcodec

                guard_torchcodec()
                from sentence_transformers import SentenceTransformer
            except ImportError:
                logger.error(
                    "collab.notes.sentence_transformers_missing",
                    hint="pip install sentence-transformers",
                )
                self._fail("sentence-transformers isn't installed; run uv sync.")
                return
            try:
                model = await asyncio.get_running_loop().run_in_executor(
                    None,
                    lambda: SentenceTransformer(_MODEL_NAME, device="cuda"),
                )
            except Exception:
                logger.exception("collab.notes.model_load_failed", model=_MODEL_NAME)
                self._fail(f"Couldn't load the {_MODEL_NAME} embedding model; see the log.")
                return
            self._model = model

            chunks = self._collect_chunks()
            self._files = len({c[2] for c in chunks})
            if not chunks:
                logger.info("collab.notes.no_chunks", path=str(self._notes_path))
                if self._notes_path.is_dir():
                    self._state = "empty"
                else:
                    self._fail(f"{self._notes_path} isn't a folder Sophist can read.")
                return
            try:
                texts = [c[1] for c in chunks]
                matrix = await asyncio.get_running_loop().run_in_executor(
                    None, self._embed, texts
                )
            except Exception:
                logger.exception("collab.notes.index_embed_failed")
                self._fail("Indexing the notes failed; see the log.")
                return
            self._chunks = chunks
            self._matrix = matrix
            self._state = "ready"
            logger.info(
                "collab.notes.indexed",
                chunks=len(chunks),
                path=str(self._notes_path),
            )

    def _embed(self, texts: list[str]) -> np.ndarray:
        """Synchronous embed helper. Always returns L2-normalized float32."""
        assert self._model is not None
        # SentenceTransformer returns numpy by default. normalize=True yields
        # unit vectors so cosine reduces to dot-product (`matrix @ q`).
        vecs = self._model.encode(  # type: ignore[attr-defined]
            texts,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
        )
        return vecs.astype(np.float32)

    def _collect_chunks(self) -> list[tuple[str, str, Path]]:
        """Walk the notes_path tree, split each .md by paragraph, bound by
        chunk size. Returns (title, body, source_path) triples."""
        root = self._notes_path
        if not root.exists() or not root.is_dir():
            logger.warning(
                "collab.notes.path_unusable",
                path=str(root),
                exists=root.exists(),
            )
            return []
        out: list[tuple[str, str, Path]] = []
        for md in root.rglob("*.md"):
            try:
                text = md.read_text(encoding="utf-8", errors="replace")
            except OSError:
                logger.warning("collab.notes.read_failed", path=str(md))
                continue
            title = md.stem
            for chunk in _split_paragraphs(text):
                out.append((title, chunk, md))
        return out


def _split_paragraphs(text: str) -> list[str]:
    """Split markdown by blank lines, then coalesce until each chunk hits
    at least _CHUNK_MIN chars (so single-line paragraphs don't fragment
    the index). Hard cap at _CHUNK_MAX — runaway code blocks get split.
    """
    paras = [p.strip() for p in text.split("\n\n") if p.strip()]
    chunks: list[str] = []
    buf: list[str] = []
    buf_len = 0
    for p in paras:
        if buf_len + len(p) + 2 > _CHUNK_MAX and buf:
            chunks.append("\n\n".join(buf))
            buf = []
            buf_len = 0
        buf.append(p)
        buf_len += len(p) + 2
        if buf_len >= _CHUNK_MIN:
            chunks.append("\n\n".join(buf))
            buf = []
            buf_len = 0
    if buf:
        chunks.append("\n\n".join(buf))
    return chunks
