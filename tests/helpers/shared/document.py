"""Inspect the six articles in the offline handbook, excluding its navigation."""

from __future__ import annotations

import re
from functools import cache
from html.parser import HTMLParser
from pathlib import Path

from tests.helpers.shared.python_source import ReadSourceText

_HANDBOOK = Path(__file__).resolve().parents[3] / "docs" / "index.html"
_Row = tuple[str, ...]
_Table = tuple[_Row, ...]


@cache
def ReadDocumentHtml(doc: str) -> str:
    source = ReadSourceText(_HANDBOOK)
    articles = (match[1] for match in re.finditer(r"<article\b[^>]*>(.*?)</article>", source, re.S))
    matches = [article for article in articles if re.search(rf'<h1\b[^>]*\bid="{re.escape(doc)}-', article)]
    assert len(matches) == 1, doc
    article = matches[0]
    return article[article.index("<h1"):].partition("<footer")[0]


class _ArticleParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.text: list[str] = []
        self.tables: list[_Table] = []
        self._rows: list[_Row] = []
        self._cells: list[str] = []
        self._cell_start = 0
        self._skip = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self._skip = True
        elif tag in ("th", "td"):
            self._cell_start = len(self.text)

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self._skip = False
        elif tag in ("th", "td"):
            self._cells.append("".join(self.text[self._cell_start:]).strip())
        elif tag == "tr":
            self._rows.append(tuple(self._cells))
            self._cells.clear()
        elif tag == "table":
            self.tables.append(tuple(self._rows))
            self._rows.clear()
        if tag in ("p", "td", "th", "li", "h1", "h2", "h3", "h4"):
            self.text.append("\n")


@cache
def _article(doc: str) -> tuple[str, tuple[_Table, ...]]:
    parser = _ArticleParser()
    parser.feed(ReadDocumentHtml(doc))
    parser.close()
    return "".join(parser.text), tuple(parser.tables)


def ReadDocumentText(doc: str) -> str:
    return _article(doc)[0]


def ReadDocumentTables(doc: str) -> tuple[_Table, ...]:
    return _article(doc)[1]
