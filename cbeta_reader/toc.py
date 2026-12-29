"""Build table of contents from mulu entries across all juan files."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .parser import parse_xml


@dataclass
class TocEntry:
    level: int
    text: str
    type: str
    juan: int
    anchor: str = ""
    children: list[TocEntry] = field(default_factory=list)
    is_juan: bool = False
    inherited: bool = False


def build_toc(cbeta_path: Path, href: str) -> list[TocEntry]:
    """Build a full TOC for a text by scanning all its juan files.

    One top-level entry per juan, holding the mulu entries that start in that
    juan. An inherited entry — a section carried over from the previous juan,
    which CBETA repeats at the top of every juan file — is kept only as an
    unrendered wrapper so its children stay at their proper depth (卷二's 之二
    lines up with 卷一's 之一), and dropped when nothing sits under it.

    href should be like "XML/T/T01/T01n0001_001.xml".
    """
    xml_path = cbeta_path / href
    parent_dir = xml_path.parent
    stem = xml_path.stem
    match = re.match(r"(.+)_\d+$", stem)
    if not match:
        return []
    base = match.group(1)

    toc: list[TocEntry] = []
    for juan_file in sorted(parent_dir.glob(f"{base}_*.xml")):
        juan_no = _juan_number(juan_file)
        parsed = parse_xml(juan_file)
        flat: list[TocEntry] = []
        seen: set[tuple[int, str]] = set()
        for m in parsed.mulu:
            level = int(m["level"])
            text = m["text"]
            inherited = bool(m.get("inherited"))
            if not inherited:
                key = (level, text)
                if key in seen:
                    continue
                seen.add(key)
            flat.append(
                TocEntry(
                    level=level,
                    text=text,
                    type=m["type"],
                    juan=juan_no,
                    anchor="" if inherited else str(m.get("anchor") or f"mulu-{text}"),
                    inherited=inherited,
                )
            )
        toc.append(
            TocEntry(
                level=0,
                text=f"卷{juan_no}",
                type="卷",
                juan=juan_no,
                children=_prune_empty_inherited(_nest(flat)),
                is_juan=True,
            )
        )

    return toc


def _prune_empty_inherited(entries: list[TocEntry]) -> list[TocEntry]:
    """Drop inherited wrappers that end up wrapping nothing.

    An inherited entry is only there to keep its children at the right depth,
    so it goes away when it has no children of its own. That covers both a
    section that already ended in the previous juan (T09n0278 卷6 repeating
    6 菩薩明難品) and a juan that is a plain continuation (G104n2285 卷3).
    """
    kept: list[TocEntry] = []
    for entry in entries:
        entry.children = _prune_empty_inherited(entry.children)
        if entry.inherited and not entry.children:
            continue
        kept.append(entry)
    return kept


def _juan_number(juan_file: Path) -> int:
    """Juan number from a filename such as 'T01n0001_003.xml'."""
    match = re.search(r"_(\d+)$", juan_file.stem)
    return int(match.group(1)) if match else 1


def _nest(flat: list[TocEntry]) -> list[TocEntry]:
    """Convert flat list with levels into a nested tree."""
    root: list[TocEntry] = []
    stack: list[TocEntry] = []

    for entry in flat:
        while stack and stack[-1].level >= entry.level:
            stack.pop()
        if stack:
            stack[-1].children.append(entry)
        else:
            root.append(entry)
        stack.append(entry)

    return root
