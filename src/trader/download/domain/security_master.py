"""Listed A-share identities used by reference, price and industry inputs."""

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Literal

from trader.infra.serialization.canonical_codec import CanonicalDigest

ListingBoard = Literal["main", "chinext", "star"]
LISTING_BOARDS: tuple[ListingBoard, ...] = ("main", "chinext", "star")
CHINEXT_PREFIXES = ("300", "301", "302")
_CODE = re.compile(r"^[0-9]{6}$")


@dataclass(frozen=True)
class ListedSecurity:
    code: str
    name: str
    board: ListingBoard
    listed_on: date
    delisted_on: date | None
    source_version: str
    content_hash: str = field(init=False)

    def __post_init__(self) -> None:
        if _CODE.fullmatch(self.code) is None or not self.name.strip() or self.board not in LISTING_BOARDS:
            raise ValueError("listed security identity is invalid")
        if self.delisted_on is not None and self.delisted_on <= self.listed_on:
            raise ValueError("security delisting date is invalid")
        if not self.source_version.strip():
            raise ValueError("security source version is required")
        object.__setattr__(self, "name", self.name.strip())
        object.__setattr__(self, "source_version", self.source_version.strip())
        object.__setattr__(self, "content_hash", CanonicalDigest(self))

    @property
    def exchange(self) -> Literal["SSE", "SZSE"]:
        return "SSE" if self.board == "star" or self.code.startswith("6") else "SZSE"


__all__ = ["CHINEXT_PREFIXES", "LISTING_BOARDS", "ListedSecurity", "ListingBoard"]
