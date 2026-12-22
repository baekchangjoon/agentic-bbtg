"""`parallel-on`: JUnit runs the tests of every module in parallel.

Settings come, later ones winning, from the module's `junit-platform.properties`, then the build
files from the topmost folder down to the module, then `-D` options of `--command` (never run).
XML documents with a DOCTYPE are refused, so no entity is ever expanded.
"""
from __future__ import annotations

import os
import re
import shlex
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from typing import TYPE_CHECKING

from evaluator.errors import ToolError
from evaluator.findings import Finding
from evaluator.java_source import JavaFile
from evaluator.repo_files import UnsafePath, read_bounded
from evaluator.selection import Selection
from evaluator.structure.common import file_finding

if TYPE_CHECKING:
    from evaluator.config import RuleConfig

RULE = "parallel-on"
BUILD_FILES = ("pom.xml", "build.gradle", "build.gradle.kts")
PROPERTIES_FILE = Path("src/test/resources/junit-platform.properties")
ENABLED = "junit.jupiter.execution.parallel.enabled"
MODE = "junit.jupiter.execution.parallel.mode.default"
CLASSES_MODE = "junit.jupiter.execution.parallel.mode.classes.default"
KEYS = (ENABLED, MODE, CLASSES_MODE)
PROPERTY_LINE = re.compile(r"([^=:\s]+)\s*[=:\s]\s*(.*)")
DOCTYPE = re.compile(rb"<!DOCTYPE", re.IGNORECASE)
GRADLE_TOKENS = re.compile(r"""("(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')|//[^\n]*|/\*.*?\*/""", re.DOTALL)
"""A string literal (kept) or a comment (dropped)."""
GRADLE_SYSTEM_PROPERTY = re.compile(
    r"""\bsystemProperty\s*\(?\s*(["'])(.+?)\1\s*,\s*(?:(["'])(.*?)\3|([\w.]+))""")


def check(selection: Selection, cwd: Path, config: RuleConfig, command: str | None) -> list[Finding]:
    root = cwd.resolve()
    from_command = command_settings(command)
    first_test_of: dict[Path, JavaFile] = {}
    for java in sorted(selection.tests, key=lambda java: java.path):
        first_test_of.setdefault(module_of(root, java.path), java)
    findings = []
    for module, first_test in first_test_of.items():
        settings = {**module_settings(root, module), **from_command}
        if not is_on(settings):
            shown = ", ".join(f"{key.rsplit('parallel.', 1)[1]}={settings.get(key, '없음')}" for key in KEYS)
            label = module.relative_to(root).as_posix() or "."
            findings.append(file_finding(
                RULE, first_test,
                f"모듈 {label}에서 JUnit의 병렬 실행이 켜져 있지 않다 ({shown}). "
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


def module_settings(root: Path, module: Path) -> dict[str, str]:
    settings: dict[str, str] = {}
    if os.path.lexists(module / PROPERTIES_FILE):
        settings.update(properties(_read(root, module / PROPERTIES_FILE).decode("utf-8", errors="replace")))
    folders = [module, *module.parents]
    for folder in reversed(folders[:folders.index(root) + 1]):
        for name in BUILD_FILES:
            if os.path.lexists(folder / name):
                content = _read(root, folder / name)
                label = (folder / name).relative_to(root).as_posix()
                settings.update(pom_settings(content, label) if name == "pom.xml"
                                else gradle_settings(content.decode("utf-8", errors="replace")))
    return settings


def _read(root: Path, path: Path) -> bytes:
    try:
        return read_bounded(root, path.relative_to(root))
    except UnsafePath as error:
        raise ToolError(f"병렬 실행 설정을 읽지 못했다: {error}") from error


def properties(text: str) -> dict[str, str]:
    """`key = value` lines (also `key: value` and `key value`) of the JUnit keys; `#` and `!` start comments."""
    settings = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "!")):
            continue
        match = PROPERTY_LINE.fullmatch(line)
        if match and match.group(1) in KEYS:
            settings[match.group(1)] = match.group(2).strip()
    return settings


def pom_settings(content: bytes, label: str) -> dict[str, str]:
    """`configurationParameters` lines and `systemPropertyVariables` elements anywhere in the POM."""
    if DOCTYPE.search(content):
        raise ToolError(f"DOCTYPE이 있는 XML은 읽지 않는다: {label}")
    try:
        document = ElementTree.fromstring(content)
    except ElementTree.ParseError as error:
        raise ToolError(f"XML로 읽을 수 없다: {label}: {error}") from error
    settings = {}
    for element in document.iter():
        name = _local_name(element.tag)
        if name == "configurationParameters":
            settings.update(properties(element.text or ""))
        elif name == "systemPropertyVariables":
            for variable in element:
                key = _local_name(variable.tag)
                if key in KEYS:
                    settings[key] = (variable.text or "").strip()
    return settings


def _local_name(tag: object) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def gradle_settings(text: str) -> dict[str, str]:
    """`systemProperty` calls outside comments."""
    code = GRADLE_TOKENS.sub(lambda match: match.group(1) or " ", text)
    settings = {}
    for match in GRADLE_SYSTEM_PROPERTY.finditer(code):
        key = match.group(2)
        if key in KEYS:
            settings[key] = match.group(4) if match.group(3) else match.group(5)
    return settings


def command_settings(command: str | None) -> dict[str, str]:
    """`-Dkey=value` words of the command; the command is only read."""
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
