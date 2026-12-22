"""Parsing XML that the evaluated repository wrote: no document type declaration, so no entity is ever expanded."""
from __future__ import annotations

import xml.etree.ElementTree as ElementTree
import xml.parsers.expat

from evaluator.errors import ToolError


def parse(content: bytes, label: str) -> ElementTree.Element:
    """The document's root element; ToolError naming `label` when it has a DOCTYPE or is not well-formed."""
    refuse_doctype(content, label)
    try:
        return ElementTree.fromstring(content)
    except ElementTree.ParseError as error:
        raise ToolError(f"XML로 읽을 수 없다: {label}: {error}") from error


def refuse_doctype(content: bytes, label: str) -> None:
    """Refuses a document type declaration whatever the encoding, so no entity is ever expanded."""

    def refuse(*_arguments) -> None:
        raise ToolError(f"DOCTYPE이 있는 XML은 읽지 않는다: {label}")

    parser = xml.parsers.expat.ParserCreate()
    parser.StartDoctypeDeclHandler = refuse
    parser.EntityDeclHandler = refuse
    try:
        parser.Parse(content, True)
    except xml.parsers.expat.ExpatError as error:
        raise ToolError(f"XML로 읽을 수 없다: {label}: {error}") from error


def local_name(tag: object) -> str:
    """The tag without its namespace; "" for comments and processing instructions."""
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""
