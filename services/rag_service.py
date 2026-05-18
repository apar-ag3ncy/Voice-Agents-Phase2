"""
RAG Service — ChromaDB + sentence-transformers.
Supports live add/remove of document sources with persistent storage.
Isolates documents per agent using metadata filtering.
"""

import logging
import threading
from pathlib import Path

logger = logging.getLogger("rag_service")

KNOWLEDGE_DIR = Path(__file__).parent.parent / "knowledge"
KNOWLEDGE_DIR.mkdir(exist_ok=True)
CHROMA_DB_DIR = KNOWLEDGE_DIR / "chroma_db"

CHUNK_SIZE    = 400
CHUNK_OVERLAP = 80


def _chunk(text: str) -> list[str]:
    chunks, start = [], 0
    while start < len(text):
        end = start + CHUNK_SIZE
        chunks.append(text[start:end].strip())
        start += CHUNK_SIZE - CHUNK_OVERLAP
    return [c for c in chunks if len(c) > 40]


class RAGService:
    def __init__(self):
        self._collection = None
        self._model      = None
        self._ready      = False
        self._lock       = threading.Lock()
        
        # In-memory fast cache of sources per agent
        # mapping: agent_id -> set of source names
        self._sources: dict[str, set[str]] = {}
        self._load()

    # ── startup ──────────────────────────────────────────────────────────────

    def _load(self):
        try:
            import chromadb
            from sentence_transformers import SentenceTransformer

            self._model = SentenceTransformer("all-MiniLM-L6-v2")
            
            # Use Persistent Client so we don't lose data on restart!
            client = chromadb.PersistentClient(path=str(CHROMA_DB_DIR))
            self._collection = client.get_or_create_collection("knowledge")

            # Rebuild our sources cache from the database
            results = self._collection.get(include=["metadatas"])
            metadatas = results.get("metadatas", [])
            for m in metadatas:
                # Some old chunks might not have agent_id
                agent_id = m.get("agent_id", "default")
                source   = m.get("source", "unknown")
                if agent_id not in self._sources:
                    self._sources[agent_id] = set()
                self._sources[agent_id].add(source)

            self._ready = True
            logger.info(f"✓ Persistent RAG ready — {self._collection.count()} chunks indexed")

        except ImportError as e:
            logger.warning(f"RAG disabled (missing: {e})")
        except Exception as e:
            logger.error(f"RAG load error: {e}", exc_info=True)

    # ── internal ─────────────────────────────────────────────────────────────

    def _index_text(self, text: str, source: str, agent_id: str) -> int:
        """Chunk + embed + upsert. Returns number of chunks added."""
        chunks = _chunk(text)
        if not chunks:
            return 0

        # Unique chunk IDs per agent AND source
        ids        = [f"{agent_id}__{source}__chunk_{i}" for i in range(len(chunks))]
        embeddings = self._model.encode(chunks).tolist()

        self._collection.upsert(
            ids=ids,
            documents=chunks,
            embeddings=embeddings,
            metadatas=[{"source": source, "agent_id": agent_id}] * len(chunks),
        )
        
        if agent_id not in self._sources:
            self._sources[agent_id] = set()
        self._sources[agent_id].add(source)
        
        return len(chunks)

    # ── public API ────────────────────────────────────────────────────────────

    def add_from_text(self, text: str, source: str, agent_id: str) -> int:
        """
        Add (or replace) a document source for a specific agent. Thread-safe.
        Returns number of chunks indexed.
        """
        if not self._ready:
            return 0

        with self._lock:
            # Delete old chunks for this source BEFORE re-indexing
            self.remove_source(source, agent_id, _locked=True)
            n = self._index_text(text, source, agent_id)
            logger.info(f"RAG: upserted {n} chunks from '{source}' for agent '{agent_id}'")
            return n

    def remove_source(self, source: str, agent_id: str, _locked: bool = False) -> bool:
        """Delete all chunks belonging to a specific source and agent. Returns True if found."""
        if not self._ready or not self._collection:
            return False

        def _do():
            try:
                # Get all IDs matching both source and agent_id
                results = self._collection.get(where={"$and": [{"source": source}, {"agent_id": agent_id}]})
                ids = results.get("ids", [])
                if ids:
                    self._collection.delete(ids=ids)
                    
                if agent_id in self._sources and source in self._sources[agent_id]:
                    self._sources[agent_id].discard(source)
                    
                if ids:
                    logger.info(f"RAG: removed {len(ids)} chunks from '{source}' for agent '{agent_id}'")
                return len(ids) > 0
            except Exception as e:
                logger.warning(f"RAG remove_source error: {e}")
                return False

        if _locked:
            return _do()
        with self._lock:
            return _do()

    def query(self, text: str, agent_id: str, top_k: int = 3) -> str:
        if not self._ready or not self._collection:
            return ""
        try:
            # Only count if the agent actually has sources
            if agent_id not in self._sources or not self._sources[agent_id]:
                return ""
                
            emb     = self._model.encode([text]).tolist()
            
            # Restrict search only to this specific agent
            results = self._collection.query(
                query_embeddings=emb,
                where={"agent_id": agent_id},
                n_results=top_k,
            )
            chunks = results.get("documents", [[]])[0]
            if not chunks:
                return ""
            context = "\n\n---\n\n".join(chunks)
            logger.info(f"RAG: retrieved {len(chunks)} chunks for agent '{agent_id}'")
            return f"[Relevant Knowledge]\n{context}"
        except Exception as e:
            logger.warning(f"RAG query error: {e}")
            return ""

    def list_sources(self, agent_id: str) -> list[str]:
        if agent_id in self._sources:
            return sorted(self._sources[agent_id])
        return []

    def doc_count(self, agent_id: str) -> int:
        if not self._ready or not self._collection:
            return 0
        try:
            if agent_id not in self._sources or not self._sources[agent_id]:
                return 0
            # Count specifically for this agent
            results = self._collection.get(where={"agent_id": agent_id})
            return len(results.get("ids", []))
        except Exception:
            return 0

    @property
    def ready(self) -> bool:
        return self._ready


# Singleton
rag = RAGService()
