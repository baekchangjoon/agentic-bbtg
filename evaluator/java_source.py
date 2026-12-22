"""Reads a Java source file with tree-sitter into the facts the rules look at."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import tree_sitter_java
from tree_sitter import Language, Node, Parser

JUPITER = "org.junit.jupiter.api"
TEST_MARKERS = frozenset({f"{JUPITER}.Test", f"{JUPITER}.RepeatedTest", f"{JUPITER}.TestFactory",
                          f"{JUPITER}.TestTemplate", "org.junit.jupiter.params.ParameterizedTest"})
TAG = f"{JUPITER}.Tag"
TAGS = f"{JUPITER}.Tags"
NESTED = f"{JUPITER}.Nested"
TYPE_DECLARATIONS = frozenset({"class_declaration", "interface_declaration", "enum_declaration",
                               "record_declaration", "annotation_type_declaration"})
ANNOTATIONS = frozenset({"annotation", "marker_annotation"})
COMMENTS = frozenset({"line_comment", "block_comment"})
LITERALS = frozenset({"string_literal", "character_literal"})
"""Text blocks are string literals in tree-sitter-java."""
IDENTIFIERS = frozenset({"identifier", "type_identifier"})
QUALIFIED_NAMES = frozenset({"scoped_type_identifier", "scoped_identifier", "field_access"})
OUTSIDE_CODE = frozenset({"package_declaration", "import_declaration"})
NOT_LINE_BREAK = re.compile(rb"[^\r\n]")
UNICODE_ESCAPE = re.compile(rb"(?<!\\)(?:\\\\)*\\u+([0-9A-Fa-f]{4})")
"""An escape Java translates: its backslash is preceded by an even number of backslashes (JLS 3.3)."""
STRUCTURAL_CHARACTERS = frozenset("\n\r\"'\\*/")
"""Characters that, written as an escape inside a literal or comment, end it or start another in Java."""
WHITESPACE = re.compile(r"\s+")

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
    is_test: bool
    """Carries a JUnit 5 test marker (`@Test`, `@ParameterizedTest`, ...) that resolves to JUnit's class."""
    tags: list[str]
    """Values of JUnit's `@Tag`, including those inside `@Tags`; only a single string literal is a value."""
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
    nested: bool
    """Annotated with JUnit's `@Nested`: it inherits the tags of the class around it."""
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
    qualified_names: dict[str, int]
    """Each dotted name in code outside the package and import declarations, written without whitespace
    and comments, mapped to its first line."""
    line_comments: dict[int, str]
    """Line number of each `//` comment mapped to its text."""
    identifiers: dict[str, int]
    """Each simple name used in code outside the package and import declarations, mapped to its first line."""
    unread_reason: str | None
    """Why the file was not read completely (the rules judged what could be recovered); None when it was."""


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
    for child in program.named_children:
        if child.type == "package_declaration" and child.named_children:
            package = _text(child.named_children[0])
        elif child.type == "import_declaration":
            imports.extend(_import(child))
    resolver = _Resolver(imports, {_text(name) for declaration in _descendants(program, TYPE_DECLARATIONS)
                                   if (name := declaration.child_by_field_name("name")) is not None})
    types: list[TypeDecl] = []
    for child in program.named_children:
        if child.type in TYPE_DECLARATIONS:
            _collect_types(child, package, None, types, code_bytes, resolver)
    return JavaFile(
        path=resolved.relative_to(root.resolve()).as_posix(),
        package=package,
        imports=imports,
        types=types,
        is_test=any(method.is_test for declaration in types for method in declaration.methods),
        text=text,
        code=code_bytes.decode("utf-8", errors="replace"),
        line_comments={_line(comment): _text(comment) for comment in comments if comment.type == "line_comment"},
        identifiers=_first_lines(program, IDENTIFIERS, lambda node: _text(node)),
        qualified_names=_first_lines(program, QUALIFIED_NAMES, lambda node: WHITESPACE.sub(
            "", code_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace"))),
        unread_reason=_unread_reason(program, source),
    )


def _unread_reason(program: Node, source: bytes) -> str | None:
    """Java translates unicode escapes before reading the source (JLS 3.3) and tree-sitter does not,
    so an escape in code, or one inside a literal or comment that ends it in Java, makes tree-sitter
    read something other than Java does."""
    if program.has_error:
        return "구문 오류가 있어 tree-sitter가 일부만 읽었다"
    inside = _descendants(program, LITERALS | COMMENTS)
    if UNICODE_ESCAPE.search(_blank(source, inside)):
        return "문자열과 주석 밖에 유니코드 이스케이프(\\uXXXX)가 있어 tree-sitter가 Java와 다르게 읽는다"
    for node in inside:
        for match in UNICODE_ESCAPE.finditer(source[node.start_byte:node.end_byte]):
            if chr(int(match.group(1), 16)) in STRUCTURAL_CHARACTERS:
                return (f"{_line(node)}번째 줄의 문자열이나 주석 안에 그것을 끝낼 수 있는 유니코드 이스케이프가 있어 "
                        "tree-sitter가 Java와 다르게 읽는다")
    return None


class _Resolver:
    """Tells whether an annotation names a given class, from the file's imports and declared types."""

    def __init__(self, imports: list[Import], declared: set[str]) -> None:
        self.single = {item.name.rsplit(".", 1)[-1]: item.name
                       for item in imports if not item.is_static and not item.is_wildcard}
        self.wildcards = {item.name for item in imports if not item.is_static and item.is_wildcard}
        self.declared = declared

    def names(self, annotation: Node, qualified_name: str) -> bool:
        written = _annotation_text(annotation)
        if "." in written:
            return written == qualified_name
        package, _, simple = qualified_name.rpartition(".")
        if written != simple:
            return False
        if simple in self.single:
            return self.single[simple] == qualified_name
        return package in self.wildcards and simple not in self.declared


def _blank(source: bytes, nodes: list[Node]) -> bytes:
    """The source with the bytes of the nodes replaced by spaces, except line breaks."""
    blanked = bytearray(source)
    for node in nodes:
        blanked[node.start_byte:node.end_byte] = NOT_LINE_BREAK.sub(b" ", source[node.start_byte:node.end_byte])
    return bytes(blanked)


def _first_lines(program: Node, node_types: frozenset[str], name_of) -> dict[str, int]:
    """The name of each node of the types outside the package and import declarations, mapped to its first line."""
    first_lines: dict[str, int] = {}
    for child in program.named_children:
        if child.type in OUTSIDE_CODE:
            continue
        for node in [child, *_descendants(child, node_types)]:
            if node.type in node_types:
                first_lines.setdefault(name_of(node), _line(node))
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


def _collect_types(node: Node, package: str, outer: str | None, types: list[TypeDecl], code: bytes,
                   resolver: _Resolver) -> None:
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
        tags=_tags(annotations, resolver),
        nested=any(resolver.names(annotation, NESTED) for annotation in annotations),
        methods=[_method(member, code, resolver) for member in members
                 if member.type == "method_declaration" and member.child_by_field_name("name") is not None],
    ))
    for member in members:
        if member.type in TYPE_DECLARATIONS:
            _collect_types(member, package, binary_name, types, code, resolver)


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


def _method(node: Node, code: bytes, resolver: _Resolver) -> Method:
    annotations = _annotations(node)
    body = node.child_by_field_name("body")
    return Method(
        name=_text(node.child_by_field_name("name")),
        line=_line(node.child_by_field_name("name")),
        first_line=_line(node),
        annotations=[_annotation_name(annotation) for annotation in annotations],
        is_test=any(resolver.names(annotation, marker) for annotation in annotations for marker in TEST_MARKERS),
        tags=_tags(annotations, resolver),
        disabled_reason=_disabled_reason(annotations),
        body=code[body.start_byte:body.end_byte].decode("utf-8", errors="replace") if body is not None else "",
        calls=_calls(body) if body is not None else [],
    )


def _annotations(declaration: Node) -> list[Node]:
    modifiers = next((child for child in declaration.children if child.type == "modifiers"), None)
    if modifiers is None:
        return []
    return [child for child in modifiers.named_children if child.type in ANNOTATIONS]


def _annotation_text(annotation: Node) -> str:
    name = annotation.child_by_field_name("name")
    return WHITESPACE.sub("", _text(name)) if name is not None else ""


def _annotation_name(annotation: Node) -> str:
    return _annotation_text(annotation).rsplit(".", 1)[-1]


def _tags(annotations: list[Node], resolver: _Resolver) -> list[str]:
    tags = []
    for annotation in annotations:
        if resolver.names(annotation, TAG):
            tags.append(_tag_value(annotation))
        elif resolver.names(annotation, TAGS):
            tags.extend(_tag_value(inner) for inner in _descendants(annotation, ANNOTATIONS)
                        if resolver.names(inner, TAG))
    return [tag for tag in tags if tag is not None]


def _tag_value(annotation: Node) -> str | None:
    """The value when the only argument is one string literal (`"x"` or `value = "x"`); else None."""
    arguments = annotation.child_by_field_name("arguments")
    values = arguments.named_children if arguments is not None else []
    if len(values) == 1 and values[0].type == "element_value_pair":
        key = values[0].child_by_field_name("key")
        values = [values[0].child_by_field_name("value")] if key is not None and _text(key) == "value" else []
    if len(values) != 1 or values[0] is None or values[0].type != "string_literal":
        return None
    parts = values[0].named_children
    if any(part.type != "string_fragment" for part in parts):
        return None
    return "".join(_text(part) for part in parts)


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
