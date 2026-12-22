"""Reads a Java source file with tree-sitter into the facts the rules look at."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import tree_sitter_java
from tree_sitter import Language, Node, Parser

TEST_ANNOTATIONS = frozenset({"Test", "ParameterizedTest", "RepeatedTest", "TestFactory", "TestTemplate"})
TYPE_DECLARATIONS = frozenset({"class_declaration", "interface_declaration", "enum_declaration",
                               "record_declaration", "annotation_type_declaration"})
ANNOTATIONS = frozenset({"annotation", "marker_annotation"})
COMMENTS = frozenset({"line_comment", "block_comment"})
LITERALS = frozenset({"string_literal", "character_literal"})
"""Text blocks are string literals in tree-sitter-java."""
IDENTIFIERS = frozenset({"identifier", "type_identifier"})
NOT_LINE_BREAK = re.compile(rb"[^\r\n]")

_PARSER = Parser(Language(tree_sitter_java.language()))


class SourceError(ValueError):
    """The source file cannot be read, or lies outside the folder it must be read from."""


@dataclass(frozen=True)
class Import:
    name: str
    """The imported name; for a wildcard import, the package or type before `.*`."""
    is_static: bool
    is_wildcard: bool
    line: int


@dataclass(frozen=True)
class Method:
    name: str
    line: int
    """The line of the method's name."""
    first_line: int
    """The first line of the declaration, its first annotation included."""
    annotations: list[str]
    """Simple names, in source order."""
    tags: list[str]
    """Values of `@Tag`, including those inside `@Tags`."""
    disabled_reason: str | None
    """None when not `@Disabled`; "" when `@Disabled` gives no reason."""
    body: str
    """The body's source with comments blanked out (line breaks kept)."""
    calls: list[str]
    """Names of the methods invoked in the body, in source order."""


@dataclass(frozen=True)
class TypeDecl:
    name: str
    binary_name: str
    """Package-qualified, nested types written as `Outer$Inner`."""
    line: int
    first_line: int
    superclass: str | None
    tags: list[str]
    methods: list[Method]


@dataclass(frozen=True)
class JavaFile:
    path: str
    """Relative to the working folder, with `/` separators."""
    package: str
    imports: list[Import]
    types: list[TypeDecl]
    """Every type in the file, nested ones included, in source order."""
    is_test: bool
    text: str
    code: str
    """`text` with comments blanked out; line breaks are kept so line numbers stay."""
    bare_code: str
    """`text` with comments and string and character literals blanked out."""
    line_comments: dict[int, str]
    """Line number of each `//` comment mapped to its text."""
    identifiers: dict[str, int]
    """Each simple name used in code outside the package and import declarations, mapped to its first line."""


def parse_java(path: Path, root: Path) -> JavaFile:
    resolved = path.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise SourceError(f"평가할 폴더 밖의 파일이다: {path}")
    try:
        source = resolved.read_bytes()
    except OSError as error:
        raise SourceError(f"파일을 읽을 수 없다: {path}: {error.strerror}") from error
    try:
        text = source.decode("utf-8")
    except UnicodeDecodeError as error:
        raise SourceError(f"UTF-8로 읽을 수 없는 파일이다: {path}: {error.start}번째 바이트") from error
    program = _PARSER.parse(source).root_node
    comments = _descendants(program, COMMENTS)
    code_bytes = _blank(source, comments)
    package = ""
    imports = []
    types: list[TypeDecl] = []
    for child in program.named_children:
        if child.type == "package_declaration" and child.named_children:
            package = _text(child.named_children[0])
        elif child.type == "import_declaration":
            imports.extend(_import(child))
        elif child.type in TYPE_DECLARATIONS:
            _collect_types(child, package, None, types, code_bytes)
    is_test = any(TEST_ANNOTATIONS.intersection(method.annotations)
                  for declaration in types for method in declaration.methods)
    return JavaFile(
        path=resolved.relative_to(root.resolve()).as_posix(),
        package=package,
        imports=imports,
        types=types,
        is_test=is_test,
        text=text,
        code=code_bytes.decode("utf-8", errors="replace"),
        bare_code=_blank(code_bytes, _descendants(program, LITERALS)).decode("utf-8", errors="replace"),
        line_comments={_line(comment): _text(comment) for comment in comments if comment.type == "line_comment"},
        identifiers=_identifiers(program),
    )


def _blank(source: bytes, nodes: list[Node]) -> bytes:
    """The source with the bytes of the nodes replaced by spaces, except line breaks."""
    blanked = bytearray(source)
    for node in nodes:
        blanked[node.start_byte:node.end_byte] = NOT_LINE_BREAK.sub(b" ", source[node.start_byte:node.end_byte])
    return bytes(blanked)


def _identifiers(program: Node) -> dict[str, int]:
    first_lines: dict[str, int] = {}
    for child in program.named_children:
        if child.type in ("package_declaration", "import_declaration"):
            continue
        for node in [child, *_descendants(child, IDENTIFIERS)]:
            if node.type in IDENTIFIERS:
                first_lines.setdefault(_text(node), _line(node))
    return first_lines


def _text(node: Node) -> str:
    return node.text.decode("utf-8", errors="replace")


def _line(node: Node) -> int:
    return node.start_point[0] + 1


def _import(node: Node) -> list[Import]:
    """The import, or nothing when tree-sitter could not recover its name."""
    child_types = [child.type for child in node.children]
    names = [child for child in node.named_children if child.type in ("identifier", "scoped_identifier")]
    if not names:
        return []
    return [Import(name=_text(names[0]), is_static="static" in child_types,
                   is_wildcard="asterisk" in child_types, line=_line(node))]


def _collect_types(node: Node, package: str, outer: str | None, types: list[TypeDecl], code: bytes) -> None:
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return
    name = _text(name_node)
    if outer is not None:
        binary_name = f"{outer}${name}"
    else:
        binary_name = f"{package}.{name}" if package else name
    annotations = _annotations(node)
    members = _members(node)
    types.append(TypeDecl(
        name=name,
        binary_name=binary_name,
        line=_line(name_node),
        first_line=_line(node),
        superclass=_superclass(node),
        tags=_tags(annotations),
        methods=[_method(member, code) for member in members
                 if member.type == "method_declaration" and member.child_by_field_name("name") is not None],
    ))
    for member in members:
        if member.type in TYPE_DECLARATIONS:
            _collect_types(member, package, binary_name, types, code)


def _members(node: Node) -> list[Node]:
    body = node.child_by_field_name("body")
    if body is None:
        return []
    members = []
    for child in body.named_children:
        if child.type == "enum_body_declarations":
            members.extend(child.named_children)
        else:
            members.append(child)
    return members


def _superclass(node: Node) -> str | None:
    clause = node.child_by_field_name("superclass")
    if clause is None or not clause.named_children:
        return None
    type_node = clause.named_children[0]
    if type_node.type == "generic_type":
        type_node = type_node.named_children[0]
    return _text(type_node)


def _method(node: Node, code: bytes) -> Method:
    annotations = _annotations(node)
    body = node.child_by_field_name("body")
    return Method(
        name=_text(node.child_by_field_name("name")),
        line=_line(node.child_by_field_name("name")),
        first_line=_line(node),
        annotations=[_annotation_name(annotation) for annotation in annotations],
        tags=_tags(annotations),
        disabled_reason=_disabled_reason(annotations),
        body=code[body.start_byte:body.end_byte].decode("utf-8", errors="replace") if body is not None else "",
        calls=_calls(body) if body is not None else [],
    )


def _annotations(declaration: Node) -> list[Node]:
    modifiers = next((child for child in declaration.children if child.type == "modifiers"), None)
    if modifiers is None:
        return []
    return [child for child in modifiers.named_children if child.type in ANNOTATIONS]


def _annotation_name(annotation: Node) -> str:
    name = annotation.child_by_field_name("name")
    return _text(name).rsplit(".", 1)[-1] if name is not None else ""


def _tags(annotations: list[Node]) -> list[str]:
    tags = []
    for annotation in annotations:
        name = _annotation_name(annotation)
        if name == "Tag":
            tags.append(_first_string(annotation))
        elif name == "Tags":
            tags.extend(_first_string(inner) for inner in _descendants(annotation, ANNOTATIONS)
                        if _annotation_name(inner) == "Tag")
    return tags


def _disabled_reason(annotations: list[Node]) -> str | None:
    for annotation in annotations:
        if _annotation_name(annotation) == "Disabled":
            return _first_string(annotation)
    return None


def _first_string(annotation: Node) -> str:
    """The first string literal among the annotation's arguments, without quotes; "" if none."""
    arguments = annotation.child_by_field_name("arguments")
    if arguments is None:
        return ""
    for literal in _descendants(arguments, {"string_literal"}):
        return "".join(_text(part) for part in literal.named_children)
    return ""


def _calls(body: Node) -> list[str]:
    invocations = _descendants(body, {"method_invocation"})
    names = [name for invocation in invocations if (name := invocation.child_by_field_name("name")) is not None]
    return [_text(name) for name in sorted(names, key=lambda name: name.start_byte)]


def _descendants(node: Node, node_types: set[str] | frozenset[str]) -> list[Node]:
    found = []
    pending = list(reversed(node.named_children))
    while pending:
        current = pending.pop()
        if current.type in node_types:
            found.append(current)
        pending.extend(reversed(current.named_children))
    return found
