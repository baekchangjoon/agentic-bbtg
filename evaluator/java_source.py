"""Reads a Java source file with tree-sitter into the facts the rules look at."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

import tree_sitter_java
from tree_sitter import Language, Node, Parser

JUPITER = "org.junit.jupiter.api"
TEST_MARKERS = frozenset({f"{JUPITER}.Test", f"{JUPITER}.RepeatedTest", f"{JUPITER}.TestFactory",
                          f"{JUPITER}.TestTemplate", "org.junit.jupiter.params.ParameterizedTest"})
MARKER_NAMES = frozenset(name.rsplit(".", 1)[1] for name in TEST_MARKERS)
TAG = f"{JUPITER}.Tag"
TAGS = f"{JUPITER}.Tags"
NESTED = f"{JUPITER}.Nested"
STRICT_NAMES = ("Tag", "Tags", "Nested")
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
UNICODE_ESCAPE = re.compile(rb"(?<!\\)(?:\\\\)*+\\u++([0-9A-Fa-f]{4})")
"""An escape Java translates: its backslash is preceded by an even number of backslashes (JLS 3.3)."""
STRUCTURAL_CHARACTERS = frozenset("\n\r\"'\\*/")
"""Characters that, written as an escape inside a literal or comment, end it or start another in Java."""
LONE_CARRIAGE_RETURN = re.compile(rb"\r(?!\n)")
SAME_PACKAGE_SUFFIXES = (".java", ".kt")

MAX_SOURCE_BYTES = 2 * 1024 * 1024
MAX_TYPE_NESTING = 64
"""Types inside types deeper than this are not read: each one stores the `$`-joined names of all enclosing types."""
MAX_TYPE_NAME_BYTES_TOTAL = 4 * 1024 * 1024
"""Total length of all `binary_name` strings of one file: a long outer or package name is copied into each type."""
MAX_TYPES_PER_FILE = 20_000
MAX_BINARY_NAME_CHARS = 1024
MAX_METHOD_NAME_CHARS = 1024
MAX_METHODS_PER_FILE = 50_000
"""With these, every `<binary name>#<method>` key built from a file is at most ~2 KB, and the keys of one
file total at most about 50 000 x 2 KB = 100 MB in the very worst case (real code is far below this; the
JVM itself allows names up to 65 535 bytes)."""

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
    kind: str
    """The tree-sitter node type: class_declaration, interface_declaration, enum_declaration, ..."""
    is_abstract: bool
    """Declared with the `abstract` modifier."""
    interfaces: list[str]
    """Names after `implements` (an interface: after `extends`) as written, type arguments dropped."""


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
    """Each longest dotted name in code outside the package and import declarations, spelled from its
    identifiers (no whitespace, comments or type annotations), mapped to its first line."""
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
        with resolved.open("rb") as handle:
            source = handle.read(MAX_SOURCE_BYTES + 1)
    except OSError as error:
        raise SourceError(f"파일을 읽을 수 없다: {path}: {error.strerror}") from error
    if len(source) > MAX_SOURCE_BYTES:
        raise SourceError(f"{MAX_SOURCE_BYTES // (1024 * 1024)}MB보다 커서 읽지 않는다: {path}")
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
    declared = {_text(name) for declaration in _descendants(program, TYPE_DECLARATIONS)
                if (name := declaration.child_by_field_name("name")) is not None}
    same_package = {name for name in STRICT_NAMES
                    if any(os.path.lexists(resolved.parent / f"{name}{suffix}") for suffix in SAME_PACKAGE_SUFFIXES)}
    resolver = _Resolver(imports, declared | same_package)
    types: list[TypeDecl] = []
    names_length = methods_count = 0
    for child in program.named_children:
        if child.type in TYPE_DECLARATIONS:
            names_length, methods_count = _collect_types(child, package, types, code_bytes, resolver, path,
                                                         names_length, methods_count)
    return JavaFile(
        path=resolved.relative_to(root.resolve()).as_posix(),
        package=package,
        imports=imports,
        types=types,
        is_test=any(method.is_test for declaration in types for method in declaration.methods),
        text=text,
        code=code_bytes.decode("utf-8", errors="replace"),
        line_comments={_line(comment): _text(comment) for comment in comments if comment.type == "line_comment"},
        identifiers=_first_lines(program, IDENTIFIERS, _text),
        qualified_names=_qualified_names(program),
        unread_reason=_unread_reason(program, source),
    )


def _unread_reason(program: Node, source: bytes) -> str | None:
    """Java translates unicode escapes before reading the source (JLS 3.3) and tree-sitter does not,
    so an escape in code, or one inside a literal or comment that ends it in Java, makes tree-sitter
    read something other than Java does."""
    if program.has_error:
        return "구문 오류가 있어 tree-sitter가 일부만 읽었다"
    if LONE_CARRIAGE_RETURN.search(source):
        return "줄바꿈 없이 홀로 쓰인 \\r가 있다(Java는 줄의 끝으로 읽고 tree-sitter는 그렇지 않다)"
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
    """Tells what an annotation names, from the file's imports and the type names it may also mean.

    Test markers count unless they are certainly another class; tags and `@Nested` count only when
    they are certainly JUnit's.
    """

    def __init__(self, imports: list[Import], shadowing: set[str]) -> None:
        self.single = {item.name.rsplit(".", 1)[-1]: item.name
                       for item in imports if not item.is_static and not item.is_wildcard}
        self.wildcards = {item.name for item in imports if not item.is_static and item.is_wildcard}
        self.shadowing = shadowing
        """Type names declared anywhere in the file, and those of STRICT_NAMES with a file in the same folder.
        A same-package `Tag`, `Tags` or `Nested` under another source root or module is not seen."""

    def is_test_marker(self, annotation: Node) -> bool:
        written = _annotation_text(annotation)
        simple = written.rsplit(".", 1)[-1]
        if simple not in MARKER_NAMES:
            return False
        if "." in written:
            return written in TEST_MARKERS
        return simple not in self.single or self.single[simple] in TEST_MARKERS

    def is_junit(self, annotation: Node, qualified_name: str) -> bool:
        written = _annotation_text(annotation)
        if "." in written:
            return written == qualified_name
        package, _, simple = qualified_name.rpartition(".")
        if written != simple:
            return False
        if simple in self.single:
            return self.single[simple] == qualified_name
        return package in self.wildcards and simple not in self.shadowing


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
            if node.type in node_types and (name := name_of(node)) is not None:
                first_lines.setdefault(name, _line(node))
    return first_lines


def _dotted(node: Node) -> str | None:
    """The dotted name the node spells from its identifiers, skipping annotations and comments;
    None when a part is something else (`this`, a call). Walks down the chain without recursion."""
    names = _chain_names(node)
    return names[0][1] if names and names[0][0] == node.id else None


def _chain_names(top: Node) -> list[tuple[int, str]]:
    """The dotted names in one chain of qualified nodes, as (id of the highest node it spans, name).

    Walking down from `top`, a level whose last part is not an identifier (`a.b.this`) ends the names
    above it; the name below it starts afresh. A bottom that is not an identifier (a call) spells nothing.
    """
    names: list[tuple[int, str]] = []
    parts: list[str] = []
    highest = top
    node = top
    while node.type in QUALIFIED_NAMES:
        children = [child for child in node.named_children
                    if child.type not in ANNOTATIONS and child.type not in COMMENTS]
        if len(children) != 2:
            return names
        prefix, last = children
        if last.type in IDENTIFIERS:
            if not parts:
                highest = node
            parts.append(_text(last))
        else:
            parts = []
        node = prefix
    if node.type in IDENTIFIERS:
        parts.append(_text(node))
        names.append((highest.id if len(parts) > 1 else node.id, ".".join(reversed(parts))))
    return names


def _qualified_names(program: Node) -> dict[str, int]:
    """Walks each chain of qualified nodes once from its top (no `Node.parent`, which is not O(1))."""
    first_lines: dict[str, int] = {}
    pending = [child for child in program.named_children if child.type not in OUTSIDE_CODE]
    while pending:
        node = pending.pop()
        if node.type not in QUALIFIED_NAMES:
            pending.extend(node.named_children)
            continue
        for _highest, name in _chain_names(node):
            if "." in name:
                line = _line(node)
                first_lines[name] = min(line, first_lines.get(name, line))
        while node.type in QUALIFIED_NAMES:
            children = node.named_children
            prefix = next((child for child in children
                           if child.type not in ANNOTATIONS and child.type not in COMMENTS), None)
            pending.extend(child for child in children if child is not prefix and child.type not in IDENTIFIERS)
            if prefix is None:
                break
            node = prefix
        if node.type not in QUALIFIED_NAMES and node.type not in IDENTIFIERS:
            pending.append(node)
    return first_lines


def _text(node: Node) -> str:
    return node.text.decode("utf-8", errors="replace")


def _line(node: Node) -> int:
    return node.start_point[0] + 1


def _import(node: Node) -> list[Import]:
    """The import, or nothing when tree-sitter could not recover its name."""
    child_types = [child.type for child in node.children]
    names = [name for child in node.named_children if (name := _dotted(child)) is not None]
    if not names:
        return []
    return [Import(name=names[0], is_static="static" in child_types,
                   is_wildcard="asterisk" in child_types, line=_line(node))]


def _collect_types(top: Node, package: str, types: list[TypeDecl], code: bytes, resolver: _Resolver,
                   path: Path, names_length: int, methods_count: int) -> tuple[int, int]:
    """The type and the types nested in it, in source order, without recursion.

    `names_length` is the total length of the binary names built so far for the file and `methods_count`
    the number of methods collected so far; returns both updated. Stops with `SourceError` as soon as
    types nest deeper than MAX_TYPE_NESTING, the file holds more than MAX_TYPES_PER_FILE types or more
    than MAX_METHODS_PER_FILE methods, a binary name is longer than MAX_BINARY_NAME_CHARS or a method
    name longer than MAX_METHOD_NAME_CHARS, or the binary names would total more than
    MAX_TYPE_NAME_BYTES_TOTAL.
    """
    pending: list[tuple[Node, str | None, int]] = [(top, None, 1)]
    while pending:
        node, outer, depth = pending.pop()
        if depth > MAX_TYPE_NESTING:
            raise SourceError(f"타입이 {MAX_TYPE_NESTING}겹보다 깊게 중첩돼 있어 읽지 않는다: {path}")
        name_node = node.child_by_field_name("name")
        if name_node is None:
            continue
        if len(types) >= MAX_TYPES_PER_FILE:
            raise SourceError(f"타입이 {MAX_TYPES_PER_FILE}개보다 많아 읽지 않는다: {path}")
        name = _text(name_node)
        if outer is not None:
            prefix_length, separator = len(outer), "$"
        else:
            prefix_length, separator = len(package), "." if package else ""
        name_length = prefix_length + len(separator) + len(name)
        if name_length > MAX_BINARY_NAME_CHARS:
            raise SourceError(f"타입 이름이 {MAX_BINARY_NAME_CHARS}자보다 길어 읽지 않는다: {path}")
        names_length += name_length
        if names_length > MAX_TYPE_NAME_BYTES_TOTAL:
            raise SourceError(f"타입 이름의 길이가 모두 합쳐 너무 길어 읽지 않는다: {path}")
        binary_name = f"{outer if outer is not None else package}{separator}{name}"
        annotations = _annotations(node)
        members = _members(node)
        method_nodes = [member for member in members
                        if member.type == "method_declaration" and member.child_by_field_name("name") is not None]
        methods_count += len(method_nodes)
        if methods_count > MAX_METHODS_PER_FILE:
            raise SourceError(f"메서드가 {MAX_METHODS_PER_FILE}개보다 많아 읽지 않는다: {path}")
        if any(len(_text(member.child_by_field_name("name"))) > MAX_METHOD_NAME_CHARS for member in method_nodes):
            raise SourceError(f"메서드 이름이 {MAX_METHOD_NAME_CHARS}자보다 길어 읽지 않는다: {path}")
        types.append(TypeDecl(
            name=name,
            binary_name=binary_name,
            line=_line(name_node),
            first_line=_line(node),
            superclass=_superclass(node),
            tags=_tags(annotations, resolver),
            nested=any(resolver.is_junit(annotation, NESTED) for annotation in annotations),
            methods=[_method(member, code, resolver) for member in method_nodes],
            kind=node.type,
            is_abstract=_has_modifier(node, "abstract"),
            interfaces=_interfaces(node),
        ))
        pending.extend((member, binary_name, depth + 1) for member in reversed(members) if member.type in TYPE_DECLARATIONS)
    return names_length, methods_count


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


def _interfaces(node: Node) -> list[str]:
    clause = next((child for child in node.children if child.type in ("super_interfaces", "extends_interfaces")),
                  None)
    type_list = next((child for child in clause.named_children if child.type == "type_list"), None) if clause else None
    if type_list is None:
        return []
    return [_type_name(item) for item in type_list.named_children]


def _type_name(node: Node) -> str:
    """The name of a written type without its type annotations and type arguments."""
    if node.type == "annotated_type" and node.named_children:
        return _type_name(node.named_children[-1])
    if node.type == "generic_type" and node.named_children:
        return _type_name(node.named_children[0])
    if node.type == "scoped_type_identifier":
        return _scoped_name(node)
    return _text(node)


def _scoped_name(node: Node) -> str:
    """`a.b.C` of a qualified type, annotations between the segments dropped (walked without recursion)."""
    segments = []
    while node.type == "scoped_type_identifier":
        parts = [part for part in node.named_children if part.type not in ("annotation", "marker_annotation")]
        if len(parts) < 2:
            break
        segments.append(_text(parts[-1]))
        node = parts[0]
    segments.append(_text(node))
    return ".".join(reversed(segments))


def _superclass(node: Node) -> str | None:
    clause = node.child_by_field_name("superclass")
    if clause is None or not clause.named_children:
        return None
    return _type_name(clause.named_children[0])


def _method(node: Node, code: bytes, resolver: _Resolver) -> Method:
    annotations = _annotations(node)
    body = node.child_by_field_name("body")
    return Method(
        name=_text(node.child_by_field_name("name")),
        line=_line(node.child_by_field_name("name")),
        first_line=_line(node),
        annotations=[_annotation_name(annotation) for annotation in annotations],
        is_test=any(resolver.is_test_marker(annotation) for annotation in annotations),
        tags=_tags(annotations, resolver),
        disabled_reason=_disabled_reason(annotations),
        body=code[body.start_byte:body.end_byte].decode("utf-8", errors="replace") if body is not None else "",
        calls=_calls(body) if body is not None else [],
    )


def _has_modifier(declaration: Node, keyword: str) -> bool:
    modifiers = next((child for child in declaration.children if child.type == "modifiers"), None)
    return modifiers is not None and any(child.type == keyword for child in modifiers.children)


def _annotations(declaration: Node) -> list[Node]:
    modifiers = next((child for child in declaration.children if child.type == "modifiers"), None)
    if modifiers is None:
        return []
    return [child for child in modifiers.named_children if child.type in ANNOTATIONS]


def _annotation_text(annotation: Node) -> str:
    name = annotation.child_by_field_name("name")
    return (_dotted(name) or "") if name is not None else ""


def _annotation_name(annotation: Node) -> str:
    return _annotation_text(annotation).rsplit(".", 1)[-1]


def _tags(annotations: list[Node], resolver: _Resolver) -> list[str]:
    tags = []
    for annotation in annotations:
        if resolver.is_junit(annotation, TAG):
            tags.append(_tag_value(annotation))
        elif resolver.is_junit(annotation, TAGS):
            tags.extend(_tag_value(inner) for inner in _descendants(annotation, ANNOTATIONS)
                        if resolver.is_junit(inner, TAG))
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
