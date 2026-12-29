"""`parallel-on`: JUnit runs the tests of every module in parallel.

Each setting takes the first value found in JUnit's own order: for a Maven module (1) the
`configurationParameters` of the Surefire or Failsafe plugin, (2) `-D` options of `--command` (never
run), then their `systemPropertyVariables`, (3) the module's `junit-platform.properties`. For a Gradle
module: `systemProperty` calls of its build file, then the properties file (a `-D` on the Gradle
command line does not reach the test JVM). Anything not understood counts as not enabled. The
properties file is the one under `src/test/resources/`, else the one under `resources/` beside the build
file (tests with a build file of their own).

Maven inheritance: a POM inherits only when it has a `<parent>`. A `<relativePath>` with text names the parent's
POM, or the folder of its `pom.xml`, relative to the POM's own folder; an empty one means no parent here; without
the element the parent is the next `pom.xml` above. The climb stops when that POM is not a file inside the working
folder, has another `artifactId` than the `<parent>` says, or was climbed already. Maven merges parent into child
per section first, then puts pluginManagement under the plugin's own configuration. So the
candidates are every `build/plugins` entry, nearest POM first, then every
`build/pluginManagement` entry, nearest POM first. `configurationParameters` is one text parameter: the
first candidate that has the element gives the whole text (an empty element means nothing is set, so not
enabled). `systemPropertyVariables` merge key by key in the same order. An entry with
`<inherited>false</inherited>` in a parent POM is not inherited. `combine.self` or `combine.children`
attributes, or two `configurationParameters` elements in one configuration, make the POM settings unknown
(not enabled). Surefire always runs; Failsafe runs only when some POM lists it under `build/plugins`.
Each plugin that runs must be enabled on its own.

Read as "on" although they may not take effect: a `systemProperty` call inside a Groovy slashy string
(`/.../`, `$/.../$`), inside a branch that never runs, or on another test task. Also
`resources/junit-platform.properties` beside the build file, which is read without checking that the
build puts it on the test classpath. Not read at all: settings inside
`<executions><execution><configuration>`, `.mvn/maven.config`, `.mvn/jvm.config` and Surefire's
`argLine`.
"""
from __future__ import annotations

import os
import re
import shlex
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from evaluator.errors import ToolError
from evaluator.findings import Finding
from evaluator.java_source import JavaFile
from evaluator.repo_files import MAX_SETTINGS_BYTES, UnsafePath, contained, read_bounded
from evaluator.safe_xml import local_name as _local_name
from evaluator.safe_xml import parse as parse_xml
from evaluator.selection import Selection
from evaluator.structure.common import file_finding

if TYPE_CHECKING:
    from evaluator.config import RuleConfig

RULE = "parallel-on"
POM = "pom.xml"
GRADLE_FILES = ("build.gradle", "build.gradle.kts")
BUILD_FILES = (POM, *GRADLE_FILES)
PROPERTIES_FILES = (Path("src/test/resources/junit-platform.properties"),
                    Path("resources/junit-platform.properties"))
"""Only the first that exists is read."""
MAX_TEXT_SETTINGS_BYTES = 1024 * 1024
"""Gradle and properties files; POMs may be up to MAX_SETTINGS_BYTES."""
ENABLED = "junit.jupiter.execution.parallel.enabled"
MODE = "junit.jupiter.execution.parallel.mode.default"
CLASSES_MODE = "junit.jupiter.execution.parallel.mode.classes.default"
KEYS = (ENABLED, MODE, CLASSES_MODE)
UNKNOWN = "<알 수 없음>"
"""A value the rule cannot know (a `${...}` placeholder); never "true" or "concurrent"."""
SUREFIRE = "maven-surefire-plugin"
TEST_PLUGINS = (SUREFIRE, "maven-failsafe-plugin")
SECTIONS = ("plugins", "pluginManagement")
PLUGIN_PATHS = (("build", "plugins", "plugin"), ("build", "pluginManagement", "plugins", "plugin"))
"""The paths of SECTIONS; `profiles` are never read."""
GRADLE_TOKEN = re.compile(
    r'"""[\s\S]*?(?:"""|\Z)'
    r"|'''[\s\S]*?(?:'''|\Z)"
    r'|"(?:\\[^\n]?|[^"\\\n])*+(?:"|(?=\n)|\Z)'
    r"|'(?:\\[^\n]?|[^'\\\n])*+(?:'|(?=\n)|\Z)"
    r"|//[^\n]*"
    r"|/\*[\s\S]*?(?:\*/|\Z)")
"""A string or a comment. Every alternative matches once it starts, so scanning is linear."""
STRING_MARK = "\0{}\0"
GRADLE_SYSTEM_PROPERTY = re.compile(
    r"\bsystemProperty\s*+(?:\(\s*+)?\0(\d+)\0\s*+,\s*+(?:\0(\d+)\0|([\w.]+))")
"""Possessive whitespace and an optional parenthesis that brings its own: no run of spaces can be split two ways."""


def check(selection: Selection, cwd: Path, config: RuleConfig, command: str | None) -> list[Finding]:
    root = cwd.resolve()
    first_test_of: dict[Path, JavaFile] = {}
    for java in sorted(selection.tests, key=lambda java: java.path):
        first_test_of.setdefault(module_of(root, java.path), java)
    findings = []
    for module, first_test in first_test_of.items():
        off = [(runner, settings) for runner, settings in effective_settings(root, module, command)
               if not is_on(settings)]
        if off:
            runner, settings = off[0]
            shown = ", ".join(f"{key.rsplit('parallel.', 1)[1]}={settings.get(key, '없음')}" for key in KEYS)
            label = module.relative_to(root).as_posix() or "."
            where = f"{label}의 {runner}" if runner else label
            findings.append(file_finding(
                RULE, first_test,
                f"모듈 {where}에서 JUnit의 병렬 실행이 켜져 있지 않다 ({shown}). "
                f"{ENABLED}=true와 함께 {MODE}나 {CLASSES_MODE}를 concurrent로 둔다."))
    return findings


def is_on(settings: dict[str, str]) -> bool:
    enabled = settings.get(ENABLED, "").strip().lower() == "true"
    modes = {settings.get(MODE, "").strip().lower(), settings.get(CLASSES_MODE, "").strip().lower()}
    return enabled and "concurrent" in modes


def module_of(root: Path, test_path: str) -> Path:
    """The nearest folder above the test file that holds a build file; the working folder if none does."""
    folder = (root / test_path).parent
    while folder != root and folder.is_relative_to(root):
        if any(os.path.lexists(folder / name) for name in BUILD_FILES):
            return folder
        folder = folder.parent
    return root


def effective_settings(root: Path, module: Path, command: str | None) -> list[tuple[str, dict[str, str]]]:
    """For each test runner of the module (a Maven test plugin, or "" for one runner), each key's first
    value in JUnit's order of sources. The module is on only when every runner is."""
    properties: dict[str, str] = {}
    found = next((module / name for name in PROPERTIES_FILES if os.path.lexists(module / name)), None)
    if found is not None:
        properties = java_properties(_read(root, found, MAX_TEXT_SETTINGS_BYTES).decode("utf-8", errors="replace"))
    if os.path.lexists(module / POM):
        poms = [_pom_plugins(root, pom) for pom in _pom_chain(root, module)]
        runners = []
        for artifact in TEST_PLUGINS:
            candidates = [entry for section in SECTIONS for index, pom in enumerate(poms)
                          for entry in pom.get(artifact, [])
                          if entry.section == section and (index == 0 or entry.inherited)]
            if artifact != SUREFIRE and not any(entry.section == SECTIONS[0] for entry in candidates):
                continue
            runners.append((artifact, _first_of([_pom_level(candidates), command_settings(command),
                                                 _variables(candidates), properties])))
        return runners
    gradle = [gradle_settings(_read(root, module / name, MAX_TEXT_SETTINGS_BYTES).decode("utf-8", errors="replace"))
              for name in GRADLE_FILES if os.path.lexists(module / name)]
    return [("", _first_of([*gradle, properties]))]


def _pom_level(candidates: list[PluginEntry]) -> dict[str, str]:
    """The `configurationParameters` text of the first candidate that has one; every key UNKNOWN when a
    candidate holds something the rule does not follow."""
    if any(entry.doubtful for entry in candidates):
        return dict.fromkeys(KEYS, UNKNOWN)
    return _known(next((entry.parameters for entry in candidates if entry.parameters is not None), {}))


def _variables(candidates: list[PluginEntry]) -> dict[str, str]:
    variables: dict[str, str] = {}
    for entry in candidates:
        for key, value in entry.variables.items():
            variables.setdefault(key, value)
    return _known(variables)


def _first_of(sources: list[dict[str, str]]) -> dict[str, str]:
    effective: dict[str, str] = {}
    for source in sources:
        for key in KEYS:
            if key in source:
                effective.setdefault(key, source[key])
    return effective


def _known(settings: dict[str, str]) -> dict[str, str]:
    """A POM value holding a `${...}` placeholder is not resolved: it is UNKNOWN."""
    return {key: UNKNOWN if "${" in value else value for key, value in settings.items()}


def _pom_chain(root: Path, module: Path) -> list[Path]:
    """This module's `pom.xml` and the POMs it inherits from, nearest first."""
    chain = [module / POM]
    seen = {chain[0].resolve()}
    while (parent := _child(_document(root, chain[-1]), "parent")) is not None:
        relative_path = _child(parent, "relativePath")
        if relative_path is None:
            pom = _pom_above(root, chain[-1].parent)
        else:
            pom = _pom_named(root, chain[-1].parent, (relative_path.text or "").strip())
        if pom is None or pom.resolve() in seen:
            break
        artifact = _child_text(parent, "artifactId")
        if not artifact or artifact != _child_text(_document(root, pom), "artifactId"):
            break
        chain.append(pom)
        seen.add(pom.resolve())
    return chain


def _pom_above(root: Path, folder: Path) -> Path | None:
    while folder != root:
        folder = folder.parent
        if os.path.lexists(folder / POM):
            return folder / POM
    return None


def _pom_named(root: Path, folder: Path, relative_path: str) -> Path | None:
    """The POM a `<relativePath>` names, links followed; None when it is empty or names no file inside the working
    folder. Maven reads a backslash as a separator."""
    if not relative_path:
        return None
    named = Path(os.path.normpath(folder / relative_path.replace("\\", "/")))
    for candidate in (named, named / POM):   # a folder stands for its pom.xml
        try:
            return contained(root, candidate)
        except (UnsafePath, OSError):   # OSError: a name the file system does not take
            continue
    return None


def _read(root: Path, path: Path, limit: int) -> bytes:
    try:
        return read_bounded(root, path.relative_to(root), limit)
    except UnsafePath as error:
        raise ToolError(f"병렬 실행 설정을 읽지 못했다: {error}") from error


@dataclass(frozen=True)
class PluginEntry:
    """One Surefire or Failsafe entry of a POM."""
    section: str
    """"plugins" or "pluginManagement"."""
    parameters: dict[str, str] | None
    """The JUnit keys of its `configurationParameters`; None when the entry has no such element."""
    variables: dict[str, str]
    inherited: bool
    """False when the entry says `<inherited>false</inherited>`."""
    doubtful: bool
    """Holds `combine.self`/`combine.children` or two `configurationParameters` elements."""


def _document(root: Path, path: Path) -> ElementTree.Element:
    return parse_xml(_read(root, path, MAX_SETTINGS_BYTES), path.relative_to(root).as_posix())


def _pom_plugins(root: Path, path: Path) -> dict[str, list[PluginEntry]]:
    label = path.relative_to(root).as_posix()
    return pom_settings(_read(root, path, MAX_SETTINGS_BYTES), label)


def pom_settings(content: bytes, label: str) -> dict[str, list[PluginEntry]]:
    """The Surefire and Failsafe entries of the POM's `build/plugins` and `build/pluginManagement`."""
    document = parse_xml(content, label)
    entries: dict[str, list[PluginEntry]] = {}
    for section, plugin_path in zip(SECTIONS, PLUGIN_PATHS):
        for plugin in _children_at(document, plugin_path):
            artifact = _child_text(plugin, "artifactId")
            if artifact in TEST_PLUGINS:
                entries.setdefault(artifact, []).append(_plugin_entry(section, plugin))
    return entries


def _plugin_entry(section: str, plugin: ElementTree.Element) -> PluginEntry:
    inherited = _child_text(plugin, "inherited").lower() != "false"
    configuration = _child(plugin, "configuration")
    if configuration is None:
        return PluginEntry(section, None, {}, inherited, doubtful=False)
    combined = any(attribute.startswith("combine.") for element in configuration.iter() for attribute in element.attrib)
    elements = _children_at(configuration, ("properties", "configurationParameters"))
    variables: dict[str, str] = {}
    for element in _children_at(configuration, ("systemPropertyVariables",)):
        for variable in element:
            if _local_name(variable.tag) in KEYS:
                variables.setdefault(_local_name(variable.tag), (variable.text or "").strip())
    return PluginEntry(section, java_properties(elements[0].text or "") if elements else None, variables, inherited,
                       doubtful=combined or len(elements) > 1)


def _child(element: ElementTree.Element, name: str) -> ElementTree.Element | None:
    return next((child for child in element if _local_name(child.tag) == name), None)


def _child_text(element: ElementTree.Element, name: str) -> str:
    child = _child(element, name)
    return (child.text or "").strip() if child is not None else ""


def _children_at(element: ElementTree.Element, path: tuple[str, ...]) -> list[ElementTree.Element]:
    found = [element]
    for name in path:
        found = [child for parent in found for child in parent if _local_name(child.tag) == name]
    return found


def java_properties(text: str) -> dict[str, str]:
    """The JUnit keys of a `java.util.Properties` text: logical lines joined by a trailing odd number of
    backslashes, `#` and `!` comment lines, `=`, `:` or whitespace separators, escapes. The last one wins."""
    settings = {}
    for line in _logical_lines(text):
        key, value = _split_property(line)
        if key in KEYS:
            settings[key] = value
    return settings


def _logical_lines(text: str) -> list[str]:
    """As `java.util.Properties` reads them: the backslashes are counted on each physical line."""
    lines = []
    pending: list[str] | None = None
    for raw in re.split(r"\r\n|\r|\n", text):
        stripped = raw.lstrip(" \t\f")
        if pending is None and (not stripped or stripped[0] in "#!"):
            continue
        parts = [] if pending is None else pending
        if (len(stripped) - len(stripped.rstrip("\\"))) % 2 == 1:
            parts.append(stripped[:-1])
            pending = parts
            continue
        parts.append(stripped)
        pending = None
        lines.append("".join(parts))
    if pending is not None:
        lines.append("".join(pending))
    return lines


def _split_property(line: str) -> tuple[str, str]:
    index = 0
    while index < len(line) and line[index] not in "=: \t\f":
        index += 2 if line[index] == "\\" else 1
    key = line[:index]
    rest = line[index:].lstrip(" \t\f")
    if rest[:1] in ("=", ":"):
        rest = rest[1:].lstrip(" \t\f")
    return _unescape(key), _unescape(rest)


def _unescape(text: str) -> str:
    escapes = {"t": "\t", "n": "\n", "r": "\r", "f": "\f"}

    def replace(match: re.Match) -> str:
        escaped = match.group(1)
        if escaped.startswith("u") and len(escaped) == 5:
            return chr(int(escaped[1:], 16))
        return escapes.get(escaped[0], escaped[0])

    return re.sub(r"\\(u[0-9A-Fa-f]{4}|.)", replace, text, flags=re.DOTALL)


def gradle_settings(text: str) -> dict[str, str]:
    """`systemProperty` calls outside comments and strings, whose key and value are plain literals."""
    strings: list[str | None] = []

    def mark(match: re.Match) -> str:
        token = match.group(0)
        if token.startswith(("//", "/*")):
            return " "
        strings.append(_plain_string(token))
        return STRING_MARK.format(len(strings) - 1)

    code = GRADLE_TOKEN.sub(mark, text.replace("\0", " "))
    settings = {}
    for match in GRADLE_SYSTEM_PROPERTY.finditer(code):
        key = strings[int(match.group(1))]
        if key in KEYS:
            value = strings[int(match.group(2))] if match.group(2) is not None else match.group(3)
            settings[key] = UNKNOWN if value is None or "${" in value or "$" in value else value
    return settings


def _plain_string(token: str) -> str | None:
    """The content of a closed one-line string literal; None for other strings."""
    for quote in ('"""', "'''"):
        if token.startswith(quote):
            return None
    quote = token[0]
    if len(token) < 2 or not token.endswith(quote):
        return None
    return token[1:-1]


def command_settings(command: str | None) -> dict[str, str]:
    """`-Dkey=value` words of a Maven command; the command is only read."""
    if command is None:
        return {}
    try:
        words = shlex.split(command)
    except ValueError as error:
        raise ToolError(f"--command를 낱말로 나눌 수 없어 병렬 실행 옵션을 읽지 못했다: {error}") from error
    settings = {}
    for word in words:
        key, separator, value = word.removeprefix("-D").partition("=")
        if word.startswith("-D") and separator and key in KEYS:
            settings[key] = value
    return settings
