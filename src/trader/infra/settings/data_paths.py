"""Immutable data layout resolved at the configuration boundary, without I/O."""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class DataPaths:
    root: Path

    @property
    def share(self) -> Path:
        return self.root / "share"

    @property
    def shared_models(self) -> Path:
        return self.share / "models"

    @property
    def recommendation_exclusions(self) -> Path:
        return self.root / "recommendation" / "exclusions.sqlite3"

    @property
    def history(self) -> Path:
        return self.root / "history"

    @property
    def reference(self) -> Path:
        return self.root / "metadata"

    @property
    def reference_database(self) -> Path:
        return self.reference / "company_st.sqlite3"

    @property
    def openai(self) -> Path:
        return self.reference / "openai.json"

    @property
    def company(self) -> Path:
        return self.root / "company/company_published.sqlite3"

    @property
    def company_sources(self) -> Path:
        return self.root / "company/company_sources.sqlite3"

    @property
    def company_raw(self) -> Path:
        return self.root / "company/raw"

    @property
    def company_documents(self) -> Path:
        return self.company_raw / "text"

    @property
    def company_sync(self) -> Path:
        return self.root / "company/company_sync.sqlite3"

    @property
    def models(self) -> Path:
        return self.root / "train"

    @property
    def samples(self) -> Path:
        return self.models / "samples"

    @property
    def training_maintenance(self) -> Path:
        return self.models / "maintenance.sqlite3"

    def recommendation(self, profile: str) -> Path:
        _validate_profile(profile)
        return self.root / "recommendation" / profile

    def research(self, profile: str) -> Path:
        _validate_profile(profile)
        return self.root / "research" / profile


def _validate_profile(profile: str) -> None:
    if profile not in ("v1", "v2", "v3", "v5"):
        raise ValueError("data_profile_invalid")


__all__ = ["DataPaths"]
