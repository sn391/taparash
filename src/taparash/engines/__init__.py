"""Local ML engines for Taparash (100% offline)."""

try:
    from .embeddings import LocalEmbedder, SemanticDeduplicator

    EMBEDDINGS_AVAILABLE = True
except ImportError:
    EMBEDDINGS_AVAILABLE = False

try:
    from .nli import CoherenceValidator, ContradictionDetector, LocalNLI

    NLI_AVAILABLE = True
except ImportError:
    NLI_AVAILABLE = False

__all__ = [
    "LocalEmbedder",
    "SemanticDeduplicator",
    "LocalNLI",
    "ContradictionDetector",
    "CoherenceValidator",
]
