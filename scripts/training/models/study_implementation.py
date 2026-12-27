"""Bind a development study to the training sources and its ordered comparison scripts."""

from hashlib import sha256
from pathlib import Path

from trader.training.domain.evaluation.research_identity import CanonicalResearchHash
from trader.training.infra.implementation_identity import TrainingImplementationIdentity


def StudyImplementationIdentity(entry_file: str, dependencies: tuple[str, ...]) -> str:
    """Reread the entry point, its metric sources and the product tree at each check."""
    entry = Path(entry_file)
    scripts = tuple(
        (name, sha256(entry.with_name(name).read_bytes()).hexdigest()) for name in (entry.name, *dependencies)
    )
    TrainingImplementationIdentity.cache_clear()
    return CanonicalResearchHash((TrainingImplementationIdentity(), scripts))
