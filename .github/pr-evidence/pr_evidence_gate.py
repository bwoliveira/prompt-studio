#!/usr/bin/env python3
# pr-evidence gate VERSION: 0.1.3
# ruff: noqa
# fmt: off
"""pr-evidence core: everything the CI gate needs, Python stdlib only.

This module is also shipped, byte for byte, as gate/pr_evidence_gate.py and copied into
other repositories as .github/pr-evidence/pr_evidence_gate.py. Edit it only here, in
src/pr_evidence/core.py, then run scripts/build-gate.py. The two comments above the
docstring keep a target repository's linter and formatter off this vendored copy.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from functools import lru_cache
from typing import NoReturn

VERSION = "0.1.3"

EFFECTS = (
    "visual", "flow", "bugfix", "api", "data", "performance", "security", "infra",
    "deps", "architecture", "agent", "media", "docs", "config", "tests",
)

# Waiver code -> the only effect it is valid for. Effects absent here have no waiver.
WAIVER_CODES = {
    "zero-pixel-diff": "visual",
    "no-screen": "flow",
    "manual-repro": "bugfix",
    "empty-contract-diff": "api",
    "no-perf-claim": "performance",
    "same-rendered-config": "infra",
    "same-module-graph": "architecture",
    "no-runtime-change": "agent",
    "identical-frames": "media",
    "flag-off-equals-base": "config",
}

CANONICAL_NAMES = (
    "evidence-summary", "before-after", "visual-diff", "walkthrough",
    "performance", "architecture", "code-tour", "review-summary",
)
RESERVED_NAMES = ("OpenCodeReview",)
SUMMARY_NAME = "evidence-summary"

# Artifacts each effect requires beyond the summary, unless .github/evidence.yml overrides them.
DEFAULT_ARTIFACTS = {
    "visual": ("visual-diff",),
    "flow": ("walkthrough",),
    "bugfix": ("before-after",),
    "api": ("code-tour",),
    "data": ("code-tour", "before-after"),
    "performance": ("performance",),
    "security": ("code-tour",),
    "infra": ("before-after",),
    "deps": ("before-after",),
    "architecture": ("architecture", "code-tour"),
    "agent": ("before-after",),
    "media": ("walkthrough", "visual-diff"),
    "docs": (),
    "config": ("before-after",),
    "tests": ("before-after",),
}

CLAIM_STATUSES = ("proven", "partial", "not-verified", "blocked")
VERDICTS = ("proven", "partial", "blocked")

CONFIG_PATH = ".github/evidence.yml"
GATE_PATH = ".github/pr-evidence/pr_evidence_gate.py"
WORKFLOW_PATH = ".github/workflows/pr-evidence.yml"

EXIT_PASS, EXIT_FAIL, EXIT_USAGE, EXIT_API = 0, 1, 2, 3
MAX_PR_FILES = 3000
SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


class GateError(Exception):
    """An error that ends the run with a given exit code."""

    exit_code = EXIT_FAIL


class UsageError(GateError):
    exit_code = EXIT_USAGE


class ConfigError(UsageError):
    def __init__(self, message: str):
        self.message = message
        super().__init__(f"config error: {message}")


class ApiError(GateError):
    exit_code = EXIT_API


class NotFound(ApiError):
    pass


# ---------------------------------------------------------------- YAML
# .github/evidence.yml is read with PyYAML when it is importable and with the subset parser
# below otherwise. Both paths accept the same documents and refuse the same constructs, so a
# config never means one thing on a runner with PyYAML and another on a runner without it.

_NULLS = ("", "~", "null", "Null", "NULL")
_TRUES = ("yes", "Yes", "YES", "true", "True", "TRUE", "on", "On", "ON")
_FALSES = ("no", "No", "NO", "false", "False", "FALSE", "off", "Off", "OFF")
_DECIMAL_RE = re.compile(r"^[-+]?(?:0|[1-9][0-9_]*)$")
# Scalars PyYAML would turn into floats, dates, octal/hex/binary/sexagesimal ints, merge or
# value keys. Neither path accepts them unquoted. The two date lines are PyYAML's YAML 1.1
# timestamp pattern, so '2026-12-15-notes.md' stays a plain string as it does there.
_UNSUPPORTED_SCALAR_RE = re.compile(
    r"""^(?:[-+]?(?:[0-9][0-9_]*)\.[0-9_]*(?:[eE][-+][0-9]+)?
        |\.[0-9_]+(?:[eE][-+][0-9]+)?
        |[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+(?:\.[0-9_]*)?
        |[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN)
        |[-+]?0b[0-1_]+|[-+]?0[0-7_]+|[-+]?0x[0-9a-fA-F_]+
        |[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]
        |[0-9][0-9][0-9][0-9]-[0-9][0-9]?-[0-9][0-9]?(?:[Tt]|[\ \t]+)[0-9][0-9]?:[0-9][0-9]:[0-9][0-9]
         (?:\.[0-9]*)?(?:[\ \t]*(?:Z|[-+][0-9][0-9]?(?::[0-9][0-9])?))?
        |<<|=)$""",
    re.X,
)


def _resolve_plain(text: str, line: int):
    if text in _NULLS:
        return None
    if text in _TRUES:
        return True
    if text in _FALSES:
        return False
    if _DECIMAL_RE.match(text):
        return int(text.replace("_", ""))
    if _UNSUPPORTED_SCALAR_RE.match(text):
        raise ConfigError(f"line {line}: unsupported scalar {text!r}; quote it")
    return text


_DQ_ESCAPES = {"0": "\0", "a": "\a", "b": "\b", "t": "\t", "\t": "\t", "n": "\n", "v": "\v",
               "f": "\f", "r": "\r", "e": "\x1b", " ": " ", '"': '"', "/": "/", "\\": "\\",
               "N": "\x85", "_": "\xa0", "L": "\u2028", "P": "\u2029"}
_DQ_HEX = {"x": 2, "u": 4, "U": 8}


class _SubsetParser:
    """YAML subset: block mappings and sequences, flow [..] and {..}, plain, single- and
    double-quoted scalars, ints, booleans, null, comments. Everything else is an error."""

    def __init__(self, text: str):
        self.src = text.replace("\r\n", "\n").replace("\r", "\n")
        self.lines = self.src.split("\n")
        self.starts = []
        offset = 0
        for ln in self.lines:
            self.starts.append(offset)
            offset += len(ln) + 1
        self.row = 0  # index of the next unconsumed line
        self.in_body = False  # past the optional leading '---'

    # ---- helpers
    def fail(self, row: int, message: str) -> NoReturn:
        raise ConfigError(f"line {row + 1}: {message}")

    def line_of(self, pos: int) -> int:
        lo, hi = 0, len(self.starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.starts[mid] <= pos:
                lo = mid
            else:
                hi = mid - 1
        return lo

    def is_blank(self, row: int) -> bool:
        s = self.lines[row].strip(" ")
        return s == "" or s.startswith("#")

    def next_content(self):
        """Skip blank and comment lines; return (row, indent) of the next content line or None."""
        while self.row < len(self.lines):
            ln = self.lines[self.row]
            stripped = ln.lstrip(" ")
            if stripped.startswith("\t") or (stripped == "" and "\t" in ln and ln.strip() != ""):
                self.fail(self.row, "tab in indentation is not allowed")
            if self.is_blank(self.row) or ln.strip() == "":
                self.row += 1
                continue
            if self.in_body and re.match(r"^(?:---|\.\.\.)(?:[ \t]|$)", ln):
                self.fail(self.row, "multiple documents (or document markers) are not supported")
            return self.row, len(ln) - len(stripped)
        return None

    @staticmethod
    def seq_item(text: str, col: int) -> bool:
        return text[col] == "-" and (col + 1 == len(text) or text[col + 1] in " ")

    # ---- document
    def parse(self):
        started = False
        while True:
            nxt = self.next_content()
            if nxt is None:
                return None
            row, indent = nxt
            ln = self.lines[row]
            if indent == 0 and ln.startswith("%"):
                self.fail(row, "YAML directives are not supported")
            if indent == 0 and (ln == "---" or ln.startswith("--- ") or ln.startswith("---\t")):
                if started or ln[3:].strip() and not ln[3:].strip().startswith("#"):
                    self.fail(row, "multiple documents (or content after ---) are not supported")
                started = True
                self.row += 1
                continue
            break
        self.in_body = True
        value = self.block_node(indent, row)
        nxt = self.next_content()
        if nxt is not None:
            self.fail(nxt[0], "unexpected indentation (expected end of document)")
        return value

    def block_node(self, indent: int, row: int):
        text = self.lines[row]
        if self.seq_item(text, indent):
            return self.block_seq(indent)
        if text.startswith("? ", indent) or text[indent:] == "?":
            self.fail(row, "explicit (complex) mapping keys are not supported")
        if self.looks_like_key(row, indent):
            return self.block_map(indent)
        # a lone scalar or flow node
        value, end = self.inline_value(self.starts[row] + indent, flow=False)
        self.finish_line(end)
        return value

    def looks_like_key(self, row: int, col: int) -> bool:
        try:
            _, _, ok = self.scan_key(self.starts[row] + col)
        except ConfigError:
            return False
        return ok

    def finish_line(self, pos: int):
        """After a node ending at pos: only spaces or a comment may follow on that line."""
        row = self.line_of(pos)
        rest = self.src[pos:self.starts[row] + len(self.lines[row])]
        stripped = rest.lstrip(" ")
        comment = stripped.startswith("#") and (len(stripped) < len(rest) or self.src[pos - 1] in " \t")
        if stripped and not comment:
            self.fail(row, f"unexpected text after the value: {stripped!r}")
        self.row = row + 1

    def block_seq(self, indent: int):
        items = []
        while True:
            nxt = self.next_content()
            if nxt is None:
                return items
            row, ind = nxt
            text = self.lines[row]
            if ind < indent:
                return items
            if ind > indent:
                self.fail(row, "unexpected indentation (expected a '- ' sequence item or less indentation)")
            if not self.seq_item(text, ind):
                return items
            col = ind + 1
            while col < len(text) and text[col] == " ":
                col += 1
            if col >= len(text) or text[col] == "#":
                self.row = row + 1
                items.append(self.nested_value(row, indent, allow_same_indent_seq=False))
                continue
            if self.seq_item(text, col) or self.looks_like_key(row, col):
                # "- - a" or "- key: value": a block node whose indentation is the column of its text
                items.append(self.block_node_at(row, col))
            else:
                value, end = self.inline_value(self.starts[row] + col, flow=False)
                self.finish_line(end)
                items.append(value)

    def block_node_at(self, row: int, col: int):
        """Parse a block node that starts mid-line (after '- '), as if the line began at col."""
        saved = self.lines[row]
        self.lines[row] = " " * col + saved[col:]
        try:
            return self.block_node(col, row)
        finally:
            self.lines[row] = saved

    def nested_value(self, row: int, indent: int, allow_same_indent_seq: bool):
        """Value of 'key:' or '-' with nothing after it on its line."""
        nxt = self.next_content()
        if nxt is None:
            return None
        nrow, nind = nxt
        if nind > indent:
            return self.block_node(nind, nrow)
        if allow_same_indent_seq and nind == indent and self.seq_item(self.lines[nrow], nind):
            return self.block_seq(nind)
        return None

    def block_map(self, indent: int):
        result: dict = {}
        while True:
            nxt = self.next_content()
            if nxt is None:
                return result
            row, ind = nxt
            text = self.lines[row]
            if ind < indent:
                return result
            if ind > indent:
                self.fail(row, "unexpected indentation (expected a key at the mapping's indentation)")
            if self.seq_item(text, ind):
                if not result:
                    self.fail(row, "expected a mapping entry, found a sequence item")
                return result
            if text.startswith("? ", ind) or text[ind:] == "?":
                self.fail(row, "explicit (complex) mapping keys are not supported")
            key, pos, ok = self.scan_key(self.starts[row] + ind)
            if not ok:
                self.fail(row, "expected a 'key: value' mapping entry")
            if key in result:
                self.fail(row, f"duplicate key {key!r}")
            # pos is just after ':'
            line_end = self.starts[row] + len(text)
            rest = self.src[pos:line_end]
            stripped = rest.lstrip(" ")
            if stripped == "" or stripped.startswith("#"):
                self.row = row + 1
                result[key] = self.nested_value(row, indent, allow_same_indent_seq=True)
                continue
            value, end = self.inline_value(pos + (len(rest) - len(stripped)), flow=False)
            self.finish_line(end)
            result[key] = value

    # ---- keys and scalars
    def scan_key(self, pos: int):
        """Read a block mapping key at pos. Returns (key, position after ':', found)."""
        ch = self.src[pos] if pos < len(self.src) else ""
        if ch in ("'", '"'):
            key, end = self.quoted(pos)
            j = end
            while j < len(self.src) and self.src[j] == " ":
                j += 1
            if j < len(self.src) and self.src[j] == ":" and (j + 1 >= len(self.src) or self.src[j + 1] in " \n"):
                return key, j + 1, True
            return None, pos, False
        if ch in "[{":
            return None, pos, False
        end_of_line = self.src.find("\n", pos)
        end_of_line = len(self.src) if end_of_line < 0 else end_of_line
        j = pos
        while j < end_of_line:
            c = self.src[j]
            if c == "#" and j > pos and self.src[j - 1] in " \t":
                break
            if c == ":" and (j + 1 >= end_of_line or self.src[j + 1] == " "):
                raw = self.src[pos:j].rstrip(" ")
                if not raw:
                    return None, pos, False
                self.check_plain_start(raw, self.line_of(pos))
                return _resolve_plain(raw, self.line_of(pos) + 1), j + 1, True
            j += 1
        return None, pos, False

    def check_plain_start(self, raw: str, row: int):
        c = raw[0]
        if c == "&":
            self.fail(row, "anchors (&) are not supported")
        if c == "*":
            self.fail(row, "aliases (*) are not supported; quote values that start with '*'")
        if c == "!":
            self.fail(row, "tags (!) are not supported; quote values that start with '!'")
        if c in "|>":
            self.fail(row, "block scalars (| and >) are not supported")
        if c in "%@`":
            self.fail(row, f"a plain value cannot start with {c!r}; quote it")
        if c in "-?:" and (len(raw) == 1 or raw[1] == " "):
            self.fail(row, f"unexpected {c!r}; quote the value or fix the mapping")

    def quoted(self, pos: int):
        q = self.src[pos]
        row = self.line_of(pos)
        out = []
        j = pos + 1
        while True:
            if j >= len(self.src) or self.src[j] == "\n":
                self.fail(row, "unterminated quoted scalar (multi-line quotes are not supported)")
            c = self.src[j]
            if q == "'":
                if c == "'":
                    if j + 1 < len(self.src) and self.src[j + 1] == "'":
                        out.append("'")
                        j += 2
                        continue
                    return "".join(out), j + 1
                out.append(c)
                j += 1
                continue
            if c == '"':
                return "".join(out), j + 1
            if c == "\\":
                e = self.src[j + 1] if j + 1 < len(self.src) else ""
                if e in _DQ_ESCAPES:
                    out.append(_DQ_ESCAPES[e])
                    j += 2
                    continue
                if e in _DQ_HEX:
                    n = _DQ_HEX[e]
                    digits = self.src[j + 2:j + 2 + n]
                    if len(digits) != n or not re.fullmatch(r"[0-9a-fA-F]+", digits):
                        self.fail(row, f"bad escape \\{e}{digits} in a double-quoted scalar")
                    out.append(chr(int(digits, 16)))
                    j += 2 + n
                    continue
                self.fail(row, f"unknown escape \\{e} in a double-quoted scalar")
            out.append(c)
            j += 1

    def inline_value(self, pos: int, flow: bool):
        """Parse a scalar or a flow collection starting at pos. Returns (value, end position)."""
        row = self.line_of(pos)
        ch = self.src[pos]
        if ch == "[":
            return self.flow_seq(pos)
        if ch == "{":
            return self.flow_map(pos)
        if ch in ("'", '"'):
            return self.quoted(pos)
        stops = ",[]{}" if flow else ""
        line_end = self.src.find("\n", pos)
        line_end = len(self.src) if line_end < 0 else line_end
        j = pos
        while j < line_end:
            c = self.src[j]
            if c == "#" and self.src[j - 1] in " \t":
                break
            if c == ":" and (j + 1 >= line_end or self.src[j + 1] == " " or (flow and self.src[j + 1] in ",[]{}")):
                if flow:
                    break
                self.fail(row, "mapping values are not allowed here (quote values that contain ': ')")
            if c in stops:
                break
            j += 1
        raw = self.src[pos:j].rstrip(" \t")
        if raw:
            self.check_plain_start(raw, row)
        return _resolve_plain(raw, row + 1), pos + len(raw)

    def skip_ws(self, pos: int, opened_row: int, closer: str) -> int:
        while pos < len(self.src):
            c = self.src[pos]
            if c in " \t\n":
                pos += 1
            elif c == "#" and (pos == 0 or self.src[pos - 1] in " \t\n"):
                nl = self.src.find("\n", pos)
                pos = len(self.src) if nl < 0 else nl
            else:
                return pos
        self.fail(opened_row, f"unterminated flow collection (missing {closer!r})")

    def flow_seq(self, pos: int):
        row = self.line_of(pos)
        items = []
        pos = self.skip_ws(pos + 1, row, "]")
        while self.src[pos] != "]":
            if self.src[pos] == ",":
                self.fail(self.line_of(pos), "empty entry in a flow sequence")
            value, pos = self.inline_value(pos, flow=True)
            pos = self.skip_ws(pos, row, "]")
            if self.src[pos] == ":":
                self.fail(self.line_of(pos), "mappings inside flow sequences are not supported")
            items.append(value)
            if self.src[pos] == ",":
                pos = self.skip_ws(pos + 1, row, "]")
            elif self.src[pos] != "]":
                self.fail(self.line_of(pos), f"expected ',' or ']' in a flow sequence, found {self.src[pos]!r}")
        return items, pos + 1

    def flow_map(self, pos: int):
        row = self.line_of(pos)
        result: dict = {}
        pos = self.skip_ws(pos + 1, row, "}")
        while self.src[pos] != "}":
            if self.src[pos] == ",":
                self.fail(self.line_of(pos), "empty entry in a flow mapping")
            if self.src[pos] in "[{":
                self.fail(self.line_of(pos), "complex mapping keys are not supported")
            krow = self.line_of(pos)
            key, pos = self.inline_value(pos, flow=True)
            pos = self.skip_ws(pos, row, "}")
            value = None
            if self.src[pos] == ":":
                pos = self.skip_ws(pos + 1, row, "}")
                if self.src[pos] not in ",}":
                    value, pos = self.inline_value(pos, flow=True)
                    pos = self.skip_ws(pos, row, "}")
            if key in result:
                self.fail(krow, f"duplicate key {key!r}")
            result[key] = value
            if self.src[pos] == ",":
                pos = self.skip_ws(pos + 1, row, "}")
            elif self.src[pos] != "}":
                self.fail(self.line_of(pos), f"expected ',' or '}}' in a flow mapping, found {self.src[pos]!r}")
        return result, pos + 1


def _strip_bom(text: str) -> str:
    """A leading UTF-8 byte order mark is an encoding marker, not content, on both paths."""
    return text[1:] if text.startswith("\ufeff") else text


def parse_yaml_subset(text: str):
    """Parse evidence.yml with the built-in YAML subset parser."""
    return _SubsetParser(_strip_bom(text)).parse()


def parse_yaml_pyyaml(text: str):
    """Parse evidence.yml with PyYAML, refusing every construct the subset parser refuses."""
    import yaml

    text = _strip_bom(text)

    def where(mark) -> str:
        return f"line {mark.line + 1}"

    try:
        seen_content = False
        for tok in yaml.scan(text, Loader=yaml.SafeLoader):
            at = where(tok.start_mark)
            if isinstance(tok, yaml.AnchorToken):
                raise ConfigError(f"{at}: anchors (&) are not supported")
            if isinstance(tok, yaml.AliasToken):
                raise ConfigError(f"{at}: aliases (*) are not supported")
            if isinstance(tok, yaml.TagToken):
                raise ConfigError(f"{at}: tags (!) are not supported; quote values that start with '!'")
            if isinstance(tok, yaml.DirectiveToken):
                raise ConfigError(f"{at}: YAML directives are not supported")
            if isinstance(tok, yaml.DocumentEndToken):
                raise ConfigError(f"{at}: document end markers are not supported")
            if isinstance(tok, yaml.DocumentStartToken) and seen_content:
                raise ConfigError(f"{at}: multiple documents are not supported")
            if isinstance(tok, yaml.ScalarToken) and tok.style in ("|", ">"):
                raise ConfigError(f"{at}: block scalars (| and >) are not supported")
            if isinstance(tok, yaml.KeyToken) and text[tok.start_mark.index:tok.start_mark.index + 1] == "?":
                raise ConfigError(f"{at}: explicit (complex) mapping keys are not supported")
            if not isinstance(tok, (yaml.StreamStartToken, yaml.StreamEndToken, yaml.DocumentStartToken)):
                seen_content = True
        node = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.MarkedYAMLError as exc:
        marks = [m for m in (exc.context_mark, exc.problem_mark) if m is not None]
        detail = "; ".join(x for x in (exc.context, exc.problem) if x)
        raise ConfigError(", ".join(where(m) for m in marks) + f": {detail}") from None
    except yaml.YAMLError as exc:
        raise ConfigError(f"line ?: {exc}") from None
    if node is None:
        return None

    plain_ok = {"tag:yaml.org,2002:str", "tag:yaml.org,2002:null", "tag:yaml.org,2002:bool",
                "tag:yaml.org,2002:int"}
    loader = yaml.SafeLoader("")

    def check(n):
        if isinstance(n, yaml.ScalarNode):
            if n.start_mark.line != n.end_mark.line:
                raise ConfigError(f"{where(n.end_mark)}: unexpected indentation "
                                  "(multi-line scalars are not supported)")
            if n.style is None and (n.tag not in plain_ok or (
                    n.tag == "tag:yaml.org,2002:int" and not _DECIMAL_RE.match(n.value))):
                raise ConfigError(f"{where(n.start_mark)}: unsupported scalar {n.value!r}; quote it")
        elif isinstance(n, yaml.SequenceNode):
            for item in n.value:
                check(item)
        elif isinstance(n, yaml.MappingNode):
            keys = []
            for k, v in n.value:
                check(k)
                if not isinstance(k, yaml.ScalarNode):
                    raise ConfigError(f"{where(k.start_mark)}: complex mapping keys are not supported")
                key = loader.construct_object(k)
                if key in keys:
                    raise ConfigError(f"{where(k.start_mark)}: duplicate key {key!r}")
                keys.append(key)
                check(v)

    check(node)
    return yaml.safe_load(text)


def default_yaml_loader():
    """PyYAML when importable, the subset parser otherwise."""
    try:
        import yaml  # noqa: F401
    except ImportError:
        return parse_yaml_subset
    return parse_yaml_pyyaml


# ---------------------------------------------------------------- config
@dataclass(frozen=True)
class EffectRule:
    name: str
    paths: tuple
    artifacts: tuple | None  # None: DEFAULT_ARTIFACTS[name]
    only_if_alone: bool


@dataclass(frozen=True)
class Architecture:
    modules: tuple
    fallback_files: int = 20
    fallback_modules: int = 3


@dataclass(frozen=True)
class Config:
    creators: tuple
    base: tuple
    effects: tuple  # EffectRule, in EFFECTS order
    title_prefix: dict  # lower-cased prefix -> effect
    labels: dict  # lower-cased label -> effect
    architecture: Architecture | None

    def rule(self, effect: str) -> EffectRule | None:
        for r in self.effects:
            if r.name == effect:
                return r
        return None

    def artifacts_for(self, effect: str) -> tuple:
        r = self.rule(effect)
        if r is not None and r.artifacts is not None:
            return r.artifacts
        return DEFAULT_ARTIFACTS[effect]


_TOP_KEYS = ("version", "creators", "base", "effects", "title_prefix", "labels", "architecture", "capture")
_EFFECT_KEYS = ("paths", "artifacts", "only_if_alone")
_ARCH_KEYS = ("modules", "fallback_files", "fallback_modules")


def _need_map(value, where: str) -> dict:
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: must be a mapping")
    for k in value:
        if not isinstance(k, str):
            raise ConfigError(f"{where}: keys must be strings (got {k!r})")
    return value


def _str_list(value, where: str, non_empty: bool = False) -> tuple:
    if not isinstance(value, list):
        raise ConfigError(f"{where}: must be a list")
    if non_empty and not value:
        raise ConfigError(f"{where}: must be a non-empty list")
    for i, item in enumerate(value):
        if not isinstance(item, str):
            raise ConfigError(f"{where}[{i}]: must be a string (got {item!r})")
        if not item.strip():
            raise ConfigError(f"{where}[{i}]: must not be empty")
    return tuple(value)


def _artifact_names(value, where: str) -> tuple:
    names = _str_list(value, where)
    for i, name in enumerate(names):
        if name in RESERVED_NAMES:
            raise ConfigError(f"{where}[{i}]: {name!r} is reserved and can never be required")
        if name not in CANONICAL_NAMES:
            raise ConfigError(f"{where}[{i}]: {name!r} is not a canonical artifact name "
                              f"({', '.join(CANONICAL_NAMES)})")
    return names


def _effect_map(value, where: str) -> dict:
    out = {}
    for k, v in _need_map(value, where).items():
        if v not in EFFECTS:
            raise ConfigError(f"{where}.{k}: unknown effect {v!r} ({', '.join(EFFECTS)})")
        out[k.lower()] = v  # titles and labels are looked up lower-cased
    return out


def _positive_int(value, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ConfigError(f"{where}: must be a positive integer (got {value!r})")
    return value


def parse_config(text: str, loader=None) -> Config:
    """Parse and validate .github/evidence.yml v1. Raises ConfigError (exit 2) with the key path."""
    data = (loader or default_yaml_loader())(text)
    if not isinstance(data, dict):
        raise ConfigError("top level: must be a mapping with version, creators and effects")
    for k in data:
        if k not in _TOP_KEYS:
            raise ConfigError(f"{k}: unknown top-level key (allowed: {', '.join(_TOP_KEYS)})")
    if "version" not in data:
        raise ConfigError("version: required (version: 1)")
    if data["version"] != 1 or isinstance(data["version"], bool):
        raise ConfigError(f"version: must be 1 (got {data['version']!r})")
    if "creators" not in data:
        raise ConfigError("creators: required (the logins allowed to publish artifacts)")
    creators = _str_list(data["creators"], "creators", non_empty=True)
    base = _artifact_names(data.get("base") or [], "base") if "base" in data else ()
    if "effects" not in data:
        raise ConfigError("effects: required (a mapping of effect -> {paths, artifacts, only_if_alone})")
    effects_in = _need_map(data["effects"], "effects")
    rules = {}
    for name, body in effects_in.items():
        where = f"effects.{name}"
        if name not in EFFECTS:
            raise ConfigError(f"{where}: unknown effect (allowed: {', '.join(EFFECTS)})")
        body = _need_map(body if body is not None else {}, where)
        for k in body:
            if k not in _EFFECT_KEYS:
                raise ConfigError(f"{where}.{k}: unknown key (allowed: {', '.join(_EFFECT_KEYS)})")
        paths = _str_list(body.get("paths", []), f"{where}.paths")
        for i, p in enumerate(paths):
            if p == "!" or p.startswith("!") and p[1].isspace():
                raise ConfigError(f"{where}.paths[{i}]: '!' needs a pattern right after it (e.g. \"!*_test.go\")")
            try:
                glob_regex(p[1:] if p.startswith("!") else p)
            except re.error as exc:
                raise ConfigError(f"{where}.paths[{i}]: not a valid glob {p!r} ({exc})") from None
        if paths and paths[0].startswith("!"):
            raise ConfigError(f"{where}.paths[0]: an exclusion ('!') must follow the patterns it narrows")
        artifacts = _artifact_names(body["artifacts"], f"{where}.artifacts") if "artifacts" in body else None
        alone = body.get("only_if_alone", False)
        if not isinstance(alone, bool):
            raise ConfigError(f"{where}.only_if_alone: must be true or false (got {alone!r})")
        rules[name] = EffectRule(name, paths, artifacts, alone)
    title_prefix = _effect_map(data["title_prefix"], "title_prefix") if "title_prefix" in data else {}
    labels = _effect_map(data["labels"], "labels") if "labels" in data else {}
    arch = None
    if "architecture" in data:
        a = _need_map(data["architecture"], "architecture")
        for k in a:
            if k not in _ARCH_KEYS:
                raise ConfigError(f"architecture.{k}: unknown key (allowed: {', '.join(_ARCH_KEYS)})")
        if "modules" not in a:
            raise ConfigError("architecture.modules: required (e.g. [\"src/*\"])")
        modules = _str_list(a["modules"], "architecture.modules", non_empty=True)
        for i, m in enumerate(modules):
            if "**" in m:
                raise ConfigError(f"architecture.modules[{i}]: '**' is not allowed in a module pattern")
            try:
                for seg in m.strip("/").split("/"):
                    re.compile(_segment_regex(seg), re.S)  # as module_of compiles it
            except re.error as exc:
                raise ConfigError(f"architecture.modules[{i}]: not a valid glob {m!r} ({exc})") from None
        arch = Architecture(modules, _positive_int(a.get("fallback_files", 20), "architecture.fallback_files"),
                            _positive_int(a.get("fallback_modules", 3), "architecture.fallback_modules"))
    return Config(creators=creators, base=base, effects=tuple(rules[e] for e in EFFECTS if e in rules),
                  title_prefix=title_prefix, labels=labels, architecture=arch)


# ---------------------------------------------------------------- globs
def _segment_regex(seg: str) -> str:
    out, i = [], 0
    while i < len(seg):
        c = seg[i]
        if c == "*":
            while i < len(seg) and seg[i] == "*":
                i += 1
            out.append("[^/]*")
            continue
        if c == "?":
            out.append("[^/]")
        elif c == "[":
            j = i + 1
            if j < len(seg) and seg[j] in "!^":
                j += 1
            if j < len(seg) and seg[j] == "]":
                j += 1
            while j < len(seg) and seg[j] != "]":
                j += 1
            if j >= len(seg):
                out.append(re.escape(c))
            else:
                body = seg[i + 1:j]
                negate = body[:1] in ("!", "^")
                if negate:
                    body = body[1:]
                body = body.replace("\\", "\\\\")
                out.append(f"(?:(?!/)[{'^' if negate else ''}{body}])")
                i = j + 1
                continue
        else:
            out.append(re.escape(c))
        i += 1
    return "".join(out)


@lru_cache(maxsize=None)
def glob_regex(pattern: str):
    """Compile a repo glob: '**' spans whole directories, '*'/'?' never cross '/', '[...]' classes,
    a pattern with no '/' matches the basename at any depth, and a leading '/' anchors the
    pattern to the repo root ('/__init__.py' is only the root file). The '!' of an exclusion
    entry is handled by match_path, not here."""
    p = pattern
    if p.startswith("/"):
        p = p[1:]
    elif "/" not in p:
        p = "**/" + p
    if p.endswith("/"):
        p += "**"
    segs = p.split("/")
    out = []
    for i, seg in enumerate(segs):
        last = i == len(segs) - 1
        if seg == "**":
            out.append("(?:[^/]+/)*[^/]+" if last else "(?:[^/]+/)*")
        else:
            out.append(_segment_regex(seg) + ("" if last else "/"))
    return re.compile("".join(out), re.S)


def glob_match(pattern: str, path: str) -> bool:
    return glob_regex(pattern).fullmatch(path) is not None


def module_of(modules, path: str) -> str | None:
    """The module a path lives in: the prefix matched by a module pattern ('src/*' -> 'src/a')."""
    parts = path.split("/")
    for pattern in modules:
        segs = pattern.strip("/").split("/")
        if len(parts) <= len(segs):
            continue
        if all(re.fullmatch(_segment_regex(s), p, re.S) for s, p in zip(segs, parts)):
            return "/".join(parts[:len(segs)])
    return None


# ---------------------------------------------------------------- classify
BUILTIN_RULES = (
    ("agent", ("**/SKILL.md", "**/AGENTS.md", "**/CLAUDE.md", "**/GEMINI.md", "**/prompts/**",
               "**/*.prompt.md", "**/*.prompt")),
    ("visual", ("**/goldens/**", "**/__goldens__/**", "**/__snapshots__/**", "**/*.snap",
                "**/__screenshots__/**")),
)
_TITLE_RE = re.compile(r"^(\w+)(\([^)]*\))?(!)?:")


@dataclass(frozen=True)
class FileMatch:
    path: str
    matches: tuple  # ((effect, rule), ...)
    excluded: tuple = ()  # ((effect, "config glob !pattern"), ...): effects a '!' entry removed


def match_path(config: Config, path: str) -> FileMatch:
    """The effects one repo path belongs to.

    An effect's config entries apply in order, gitignore style: a pattern adds the path, a later
    '!pattern' removes it, and a still later pattern can add it back. A '!' entry only narrows its
    own effect. Built-in rules always apply; no '!' entry removes them."""
    matched, excluded = {}, {}
    for rule in config.effects:
        label = None
        for pattern in rule.paths:
            if pattern.startswith("!"):
                if label is not None and glob_match(pattern[1:], path):
                    label, excluded[rule.name] = None, f"config glob {pattern}"
            elif label is None and glob_match(pattern, path):
                label = f"config glob {pattern}"
        if label is not None:
            matched[rule.name] = label
            excluded.pop(rule.name, None)
    for eff, patterns in BUILTIN_RULES:
        hit = next((p for p in patterns if glob_match(p, path)), None)
        if hit is not None and eff not in matched:
            matched[eff] = f"builtin {eff} {hit}"
    return FileMatch(path, tuple(matched.items()), tuple(excluded.items()))


@dataclass(frozen=True)
class Classification:
    effects: tuple
    files: tuple  # FileMatch
    unknown: tuple
    signals: tuple  # ((effect, rule), ...) from title, labels, architecture fallback
    dropped: tuple  # only_if_alone effects that did not count
    required: tuple  # ((artifact, (reason, ...)), ...)
    reasons: dict = field(default_factory=dict)  # effect -> ("path: rule" | rule, ...)

    def required_names(self) -> tuple:
        return tuple(name for name, _ in self.required)

    def to_json(self) -> dict:
        return {
            "effects": list(self.effects),
            "dropped": list(self.dropped),
            "unknown": list(self.unknown),
            "required": [{"name": n, "required_by": list(by)} for n, by in self.required],
            "signals": [{"effect": e, "rule": r} for e, r in self.signals],
            "files": [{"path": f.path, "matches": [{"effect": e, "rule": r} for e, r in f.matches],
                       "excluded": [{"effect": e, "rule": r} for e, r in f.excluded]}
                      for f in self.files],
            "reasons": {e: list(self.reasons.get(e, ())) for e in self.effects},
        }


def _changed_paths(files) -> list:
    seen, out = set(), []
    for f in files:
        for key in ("filename", "previous_filename"):
            p = f.get(key)
            if isinstance(p, str) and p and p not in seen:
                seen.add(p)
                out.append(p)
    return out


def _canonical_order(name: str):
    return (CANONICAL_NAMES.index(name), "") if name in CANONICAL_NAMES else (len(CANONICAL_NAMES), name)


def classify(config: Config, files, title: str, labels) -> Classification:
    """Effects of a PR from its changed files (GET pulls/{n}/files items), title and label names."""
    paths = _changed_paths(files)
    file_matches, unknown = [], []
    found: dict = {}  # effect -> reasons
    for path in paths:
        fm = match_path(config, path)
        if not fm.matches:
            unknown.append(path)
        file_matches.append(fm)
        for eff, label in fm.matches:
            found.setdefault(eff, []).append(f"{path}: {label}")
    signals = []
    m = _TITLE_RE.match((title or "").strip())
    if m:
        kind = m.group(1)
        eff = config.title_prefix.get(kind.lower())
        if eff:
            signals.append((eff, f"title prefix {kind}"))
        if m.group(3):
            signals.append(("api", f"title prefix {kind}!"))
    for name in labels:
        eff = config.labels.get(str(name).lower())
        if eff:
            signals.append((eff, f"label {name}"))
    arch = config.architecture
    if arch is not None:
        # One changed-file record counts once (a rename has two paths); it is in a module when
        # either of its paths is.
        in_modules = 0
        mods: set = set()
        for f in files:
            rec = {module_of(arch.modules, p) for p in (f.get("filename"), f.get("previous_filename"))
                   if isinstance(p, str) and p} - {None}
            in_modules += bool(rec)
            mods |= rec
        if in_modules >= arch.fallback_files and len(mods) >= arch.fallback_modules:
            signals.append(("architecture", f"architecture fallback ({in_modules} files, {len(mods)} modules)"))
    for eff, rule in signals:
        found.setdefault(eff, []).append(rule)
    # only_if_alone applies to the final set, the architecture fallback included.
    alone = {r.name for r in config.effects if r.only_if_alone}
    candidates = set(found)
    others = candidates - alone
    dropped = candidates & alone if others else set()
    effects = others if others else candidates
    ordered = tuple(e for e in EFFECTS if e in effects)
    required: dict = {SUMMARY_NAME: ["always"]}
    for name in config.base:
        required.setdefault(name, []).append("base")
    for eff in ordered:
        for name in config.artifacts_for(eff):
            required.setdefault(name, []).append(eff)
    req = tuple((n, tuple(required[n])) for n in sorted(required, key=_canonical_order))
    return Classification(
        effects=ordered, files=tuple(file_matches), unknown=tuple(unknown), signals=tuple(signals),
        dropped=tuple(e for e in EFFECTS if e in dropped), required=req,
        reasons={e: tuple(v) for e, v in found.items()},
    )


# ---------------------------------------------------------------- source headers
@dataclass(frozen=True)
class Claim:
    number: int
    status: str
    text: str
    tail: str  # what follows ' => ': '<artifact>, <where>' or a reason

    @property
    def artifact(self) -> str | None:
        """Everything before the first ',' of the tail: any GitHub artifact name, spaces included."""
        return self.tail.split(",", 1)[0].strip() or None


@dataclass(frozen=True)
class Waiver:
    effect: str
    code: str
    proof: str


@dataclass(frozen=True)
class SourceHeader:
    kind: str | None
    version: int | None
    keys: dict
    effects: tuple
    claims: tuple
    waivers: tuple
    problems: tuple


_HDR_KIND_RE = re.compile(r"^([A-Z][A-Z0-9-]*) v(\d+)$")
_HDR_KEY_RE = re.compile(r"^([a-z][a-z0-9-]*):(.*)$")
_HDR_CLAIM_RE = re.compile(r"^\s+(\d+)\.\s+\[([^\]]*)\]\s*(.*)$")
_BOM_OR_SPACE_RE = re.compile(r"^(?:\ufeff|\s)+")


def normalise_html(body: str) -> str:
    """Strip a leading UTF-8 BOM and leading whitespace before an HTML prefix or header check."""
    return _BOM_OR_SPACE_RE.sub("", body, count=1)


def _split_claim(rest: str):
    """Split 'text => tail' at the first ' => ' whose artifact part (the tail up to its first ',')
    holds no further ' => '. Rendered headers escape '>', so there the only ' => ' is the cut."""
    cuts = [m.start() for m in re.finditer(" => ", rest)]
    if not cuts:
        return rest.strip(), ""
    c = next(c for c in cuts if " => " not in rest[c + 4:].split(",", 1)[0])
    return rest[:c].strip(), rest[c + 4:].strip()


def parse_source_header(body) -> SourceHeader | None:
    """Parse the comment block that opens every rendered HTML artifact; None when there is none."""
    if not isinstance(body, str):
        return None
    lines = normalise_html(body).replace("\r\n", "\n").split("\n")
    if len(lines) < 3 or lines[0].strip().lower() != "<!doctype html>" or lines[1].strip() != "<!--":
        return None
    try:
        end = next(i for i in range(2, len(lines)) if lines[i].rstrip() == "-->")
    except StopIteration:
        return None
    block = lines[2:end]
    problems, keys, claims, waivers = [], {}, [], []
    kind = version = None
    m = _HDR_KIND_RE.match(block[0].strip()) if block else None
    if m:
        kind, version = m.group(1), int(m.group(2))
    else:
        problems.append("first header line must be '<KIND> v1'")
    in_claims = False
    for offset, line in enumerate(block[1:] if m else block, start=4 if m else 3):
        if not line.strip():
            continue
        cm = _HDR_CLAIM_RE.match(line)
        if cm and in_claims:
            status = cm.group(2).strip()
            if status not in CLAIM_STATUSES:
                problems.append(f"unknown claim status {status!r} on header line {offset}")
                continue
            text, tail = _split_claim(cm.group(3))
            claims.append(Claim(int(cm.group(1)), status, text, tail))
            continue
        if line.startswith("waiver:"):
            in_claims = False
            parts = [p.strip() for p in line[len("waiver:"):].split("|", 2)]
            if len(parts) != 3:
                problems.append(f"waiver line must be 'waiver: <effect> | <code> | <proof>' (line {offset})")
            else:
                waivers.append(Waiver(*parts))
            continue
        km = _HDR_KEY_RE.match(line)
        if km:
            key, value = km.group(1), km.group(2).strip()
            in_claims = key == "claims"
            if key in keys:
                problems.append(f"duplicate key {key} on header line {offset}")
                continue
            keys[key] = value
            continue
        problems.append(f"unrecognised header line {offset}: {line.strip()[:80]!r}")
    effects = tuple(e.strip() for e in keys.get("effects", "").split(",") if e.strip())
    return SourceHeader(kind, version, keys, effects, tuple(claims), tuple(waivers), tuple(problems))


def computed_verdict(statuses) -> str:
    statuses = list(statuses)
    if "blocked" in statuses:
        return "blocked"
    if any(s != "proven" for s in statuses):
        return "partial"
    return "proven"


def _is_html(body) -> bool:
    return isinstance(body, str) and normalise_html(body)[:15].lower() == "<!doctype html>"


# ---------------------------------------------------------------- data sources
class DirSource:
    """Offline PR data: DIR/pr.json, DIR/files.json, DIR/artifacts.json, DIR/evidence.yml."""

    def __init__(self, directory: str):
        self.dir = directory

    def _json(self, name: str):
        path = os.path.join(self.dir, name)
        try:
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            raise UsageError(f"--from-dir: missing {path}") from None
        except ValueError as exc:
            raise UsageError(f"--from-dir: {path} is not valid JSON ({exc})") from None

    def pull(self):
        return self._json("pr.json")

    def files(self):
        return self._json("files.json")

    def artifacts(self, head: str):
        return self._json("artifacts.json")

    def config(self, ref: str):
        try:
            with open(os.path.join(self.dir, "evidence.yml"), encoding="utf-8") as fh:
                return fh.read()
        except FileNotFoundError:
            return None


class GitHubSource:
    """Live PR data through the GitHub REST API."""

    def __init__(self, client, repo: str, number: int):
        self.client, self.repo, self.number = client, repo, number
        self._pull = None

    def pull(self):
        if self._pull is None:
            self._pull = self.client.get_json(f"/repos/{self.repo}/pulls/{self.number}")
        return self._pull

    def files(self):
        return self.client.paginate(f"/repos/{self.repo}/pulls/{self.number}/files", {"per_page": "100"})

    def artifacts(self, head: str):
        return self.client.paginate(f"/repos/{self.repo}/pulls/{self.number}/artifacts",
                                    {"commit_oid": head, "per_page": "100"})

    def config(self, ref: str):
        try:
            return self.client.get_raw(f"/repos/{self.repo}/contents/{CONFIG_PATH}", {"ref": ref})
        except NotFound:
            return None


# ---------------------------------------------------------------- verify
@dataclass
class Report:
    repo: str | None
    pr: int | None
    head: str | None
    base: str | None
    effects: tuple = ()
    classification: Classification | None = None
    rows: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    notices: list = field(default_factory=list)
    config_error: bool = False

    @property
    def exit_code(self) -> int:
        if self.config_error:
            return EXIT_USAGE
        return EXIT_FAIL if self.errors else EXIT_PASS

    def to_json(self) -> dict:
        c = self.classification
        return {
            "tool": "pr-evidence", "version": VERSION, "command": "verify",
            "repo": self.repo, "pr": self.pr, "head": self.head, "base": self.base,
            "result": {EXIT_PASS: "pass", EXIT_FAIL: "fail"}.get(self.exit_code, "error"),
            "exit_code": self.exit_code, "effects": list(self.effects),
            "unknown": list(c.unknown) if c else [], "artifacts": self.rows,
            "errors": self.errors, "warnings": self.warnings, "notices": self.notices,
            "classification": c.to_json() if c else None,
        }


def _field(obj, *keys):
    """obj[k1][k2]... from an API response, as an API error (exit 3) when the shape is wrong."""
    cur = obj
    for k in keys:
        if not isinstance(cur, dict) or k not in cur:
            raise ApiError(f"unexpected API response: missing {'.'.join(keys)}")
        cur = cur[k]
    return cur


BOOTSTRAP_WARNING = "bootstrap: no evidence.yml on base, using the PR head's copy"


def _changes_config(files) -> bool:
    return any(CONFIG_PATH in (f.get("filename"), f.get("previous_filename")) for f in files)


def _is_config_only_repair(files) -> bool:
    """True only when the PR changes .github/evidence.yml and nothing else. A rename or a
    delete does not produce a replacement config, so it is not a repair."""
    if len(files) != 1:
        return False
    f = files[0]
    return (f.get("filename") == CONFIG_PATH and not f.get("previous_filename")
            and f.get("status") != "removed")


def _read_config(source, ref: str):
    """The Config at ref, None when the file is absent; ConfigError when it is unreadable or invalid."""
    try:
        text = source.config(ref)
        return None if text is None else parse_config(text)
    except ValueError as exc:  # bytes that are not UTF-8, or a scalar Python cannot convert
        raise ConfigError(f"cannot read it ({exc})") from None


def _judging_config(source, base: str, head: str, files):
    """The Config that judges the PR: the base copy, so a PR cannot weaken its own gate. The head
    copy is used, with a warning, only when the base has none (the PR that installs the gate) or
    when the base copy is invalid and this PR changes nothing but it (a repair PR). Returns
    (Config or None, warning or None); raises ConfigError when no copy may judge the PR."""
    try:
        config = _read_config(source, base)
    except ConfigError as exc:
        if not _is_config_only_repair(files):
            raise ConfigError(f"{exc.message} (in the base {CONFIG_PATH}; "
                              f"only a PR that changes nothing but {CONFIG_PATH} can repair it)") from None
        try:
            repaired = _read_config(source, head)
        except ConfigError:
            repaired = None
        if repaired is None:
            raise exc from None
        return repaired, f"base evidence.yml is invalid ({exc.message}); using the PR head's copy"
    if config is not None:
        return config, None
    config = _read_config(source, head)
    return config, (BOOTSTRAP_WARNING if config is not None else None)


def _pr_files(source, pr) -> list:
    files = source.files()
    if not isinstance(files, list) or not all(isinstance(f, dict) for f in files):
        raise ApiError("unexpected API response: the files list is not a list of objects")
    return files


def _too_many_files(pr, files) -> str | None:
    count = max(len(files), pr.get("changed_files") or 0)
    if count > MAX_PR_FILES:
        return (f"the PR changes {count} files; the API lists at most {MAX_PR_FILES}, "
                "so the gate cannot see every file")
    return None


def _login(obj, key) -> str | None:
    v = obj.get(key) if isinstance(obj, dict) else None
    return v.get("login") if isinstance(v, dict) else None


def _why(classification: Classification, required_by) -> str:
    parts = []
    for by in required_by:
        if by == "always":
            parts.append("every PR needs evidence-summary")
        elif by == "base":
            parts.append("listed in base of .github/evidence.yml")
        else:
            reasons = classification.reasons.get(by, ())
            shown = "; ".join(reasons[:3]) + (f"; +{len(reasons) - 3} more" if len(reasons) > 3 else "")
            parts.append(f"{by}: {shown}")
    return " | ".join(parts)


def _check_summary(hdr, head, classification, present, report) -> set:
    """Check the evidence-summary header; add errors/warnings; return the effects validly waived."""
    err = report.errors.append
    waived: set = set()
    if hdr is None:
        err("evidence-summary has no source header (expected an HTML body that starts with "
            "<!doctype html> and an EVIDENCE-SUMMARY v1 comment block)")
        return waived
    if (hdr.kind, hdr.version) != ("EVIDENCE-SUMMARY", 1):
        err(f"evidence-summary: header kind must be 'EVIDENCE-SUMMARY v1' (got {hdr.kind} v{hdr.version})")
    for p in hdr.problems:
        err(f"evidence-summary: {p}")
    tested = hdr.keys.get("tested-sha")
    if not tested:
        err("evidence-summary: tested-sha is missing")
    elif tested.lower() != head:
        err(f"evidence-summary: tested-sha {tested} is not the head {head}")
    if not SHA_RE.match(hdr.keys.get("base-sha", "").lower()):
        err(f"evidence-summary: base-sha must be a full 40 or 64 hex sha (got {hdr.keys.get('base-sha')!r})")
    if not hdr.keys.get("ci-run"):
        err("evidence-summary: ci-run is missing")
    verdict = hdr.keys.get("verdict")
    if not hdr.claims:
        err("evidence-summary: no claims")
    if verdict not in VERDICTS:
        err(f"evidence-summary: verdict must be one of {', '.join(VERDICTS)} (got {verdict!r})")
    elif hdr.claims:
        computed = computed_verdict(c.status for c in hdr.claims)
        if verdict != computed:
            err(f"evidence-summary: verdict {verdict} does not match the claims ({computed})")
    if verdict == "blocked" or (hdr.claims and computed_verdict(c.status for c in hdr.claims) == "blocked"):
        err("evidence-summary: verdict is blocked")
    for c in hdr.claims:
        if c.status != "proven":
            continue
        name = c.artifact
        if name is None:
            err(f"evidence-summary: claim {c.number} is [proven] but names no artifact after =>")
        elif name not in present:
            err(f"evidence-summary: claim {c.number} is [proven] but names {name}, which is not present at the head")
    for e in hdr.effects:
        if e not in EFFECTS:
            err(f"evidence-summary: unknown effect {e!r} in effects:")
    for e in classification.effects:
        if e not in hdr.effects:
            err(f"evidence-summary does not declare effect {e} (effects: {', '.join(hdr.effects) or 'none'})")
    waivable = set(WAIVER_CODES.values())
    # no-perf-claim covers a path match only: a perf title or label is itself a performance claim.
    perf_requests = [rule for eff, rule in classification.signals
                     if eff == "performance" and rule.startswith(("title prefix", "label "))]
    for w in hdr.waivers:
        if w.effect not in EFFECTS:
            err(f"evidence-summary: waiver for unknown effect {w.effect!r}")
        elif w.effect not in waivable:
            err(f"evidence-summary: effect {w.effect} has no waiver (got code {w.code!r})")
        elif w.code not in WAIVER_CODES:
            err(f"evidence-summary: unknown waiver code {w.code!r} for effect {w.effect}")
        elif WAIVER_CODES[w.code] != w.effect:
            err(f"evidence-summary: waiver {w.code} is valid only for effect {WAIVER_CODES[w.code]}, not {w.effect}")
        elif not w.proof:
            err(f"evidence-summary: waiver {w.code} for {w.effect} has no proof")
        elif w.code == "no-perf-claim" and perf_requests:
            err(f"evidence-summary: waiver no-perf-claim is not valid: performance was requested by "
                f"{', '.join(perf_requests)}")
        elif w.effect not in classification.effects:
            report.warnings.append(f"waiver for {w.effect} ignored: the effect was not classified for this PR")
        else:
            waived.add(w.effect)
    return waived


def verify(source, head: str | None = None, repo: str | None = None, number: int | None = None) -> Report:
    """The gate: does the PR's head carry every artifact its changes require?"""
    pr = source.pull()
    live = str(_field(pr, "head", "sha")).lower()
    base = str(_field(pr, "base", "sha")).lower()
    if repo is None:
        base_repo = (pr.get("base") or {}).get("repo") or {}
        repo = base_repo.get("full_name") if isinstance(base_repo, dict) else None
    report = Report(repo=repo, pr=number if number is not None else pr.get("number"), head=None, base=base)
    if head is not None:
        if not SHA_RE.match(head.lower()):
            raise UsageError(f"--head must be a full 40 or 64 hex sha (got {head!r})")
        head = head.lower()
    else:
        head = live
    report.head = head
    if head != live:
        # The PR's changes are those of the live head; a pass here could merge another commit.
        report.errors.append(f"stale head: PR head is now {live}; this run's head {head} cannot be merged, "
                             "re-run on the current head")
        return report

    files = _pr_files(source, pr)
    try:
        config, warning = _judging_config(source, base, head, files)
    except ConfigError as exc:
        report.errors.append(str(exc))
        report.config_error = True
        return report
    if warning:
        report.warnings.append(warning)
    if config is None:
        report.errors.append(f"no {CONFIG_PATH} at the base sha {base} or the head {head}")
        return report

    too_many = _too_many_files(pr, files)
    if too_many:
        report.errors.append(too_many)
        return report
    if _changes_config(files):
        try:
            if _read_config(source, head) is None:
                report.errors.append(f"proposed {CONFIG_PATH} is invalid: no file at the head {head}")
        except ConfigError as exc:
            report.errors.append(f"proposed {CONFIG_PATH} is invalid: {exc.message}")
    labels = [lb.get("name", "") for lb in pr.get("labels") or [] if isinstance(lb, dict)]
    c = classify(config, files, pr.get("title") or "", labels)
    report.classification, report.effects = c, c.effects
    for path in c.unknown:
        report.errors.append(f"unknown effect: {path} (no glob in {CONFIG_PATH} matches)")

    artifacts = source.artifacts(head)
    if not isinstance(artifacts, list):
        raise ApiError("unexpected API response: the artifacts list is not a list")
    allowed = set(config.creators)
    present: dict = {}
    refused: dict = {}
    for a in artifacts:
        if not isinstance(a, dict) or a.get("commit_oid") != head:
            continue
        name = a.get("name")
        if name in RESERVED_NAMES:
            continue
        who = (_login(a, "creator"), _login(a, "updated_by_actor"))
        if who[0] in allowed and who[1] in allowed:
            present.setdefault(name, []).append(a)
        else:
            refused.setdefault(name, []).append(who[0] if who[0] not in allowed else who[1])

    waived: set = set()
    summary_ok = True
    summaries = present.get(SUMMARY_NAME, [])
    if summaries:
        newest = max(summaries, key=lambda a: (str(a.get("updated_at") or ""), a.get("id") or 0))
        if len(summaries) > 1:
            report.warnings.append(f"{len(summaries)} evidence-summary artifacts at the head from allowed "
                                   f"creators; using the newest (id {newest.get('id')})")
        before = len(report.errors)
        waived = _check_summary(parse_source_header(newest.get("body")), head, c, present, report)
        summary_ok = len(report.errors) == before

    stale: dict = {}
    for name, items in present.items():
        if name == SUMMARY_NAME:
            continue
        for a in items:
            if not _is_html(a.get("body")):
                continue
            hdr = parse_source_header(a.get("body"))
            tested = hdr.keys.get("tested-sha") if hdr else None
            if tested is not None and tested.lower() != head:
                report.errors.append(f"{name}: tested-sha {tested} is not the head {head}")
                stale[name] = tested

    for name, by in c.required:
        live_by = [b for b in by if b not in waived]
        is_present = name in present
        if not live_by:
            status = "waived"
        elif not is_present:
            status = "missing"
            hint = ""
            if refused.get(name):
                who = ", ".join(sorted({str(x) for x in refused[name]}))
                hint = f"; present only from creators not in creators: {who}"
            by_text = ", ".join({"always": "every PR", "base": "base in evidence.yml"}.get(b, b) for b in by)
            report.errors.append(f"missing {name} at the head {head} (required by {by_text}{hint})")
        elif name == SUMMARY_NAME and not summary_ok:
            status = "invalid"
        elif name in stale:
            status = "stale"
        else:
            status = "ok"
        report.rows.append({"name": name, "required_by": list(by), "present": is_present, "status": status,
                            "why": _why(c, by)})
    return report


# ---------------------------------------------------------------- output
def _oneline(text) -> str:
    """Printable on one log line: control characters are shown escaped, never emitted."""
    return re.sub(r"[\x00-\x1f\x7f\u2028\u2029\x85]",
                  lambda m: {"\n": "\\n", "\r": "\\r", "\t": "\\t"}.get(m.group(0), f"\\x{ord(m.group(0)):02x}"),
                  str(text))


def _command_data(text) -> str:
    """Escape a workflow command's message the way the Actions runner expects."""
    return str(text).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _md(text) -> str:
    return _oneline(text).replace("|", "\\|").replace("<", "&lt;").replace("`", "'")


def _table(rows, header) -> list:
    widths = [max(len(header[i]), *(len(r[i]) for r in rows)) if rows else len(header[i]) for i in range(len(header))]
    fmt = "  ".join("{:<%d}" % w for w in widths)
    return [fmt.format(*header).rstrip()] + [fmt.format(*r).rstrip() for r in rows]


def step_summary_markdown(report: Report) -> str:
    out = [f"## pr-evidence: {'pass' if report.exit_code == 0 else 'fail'}", ""]
    out.append(f"PR {_md(report.repo or '')}#{report.pr} at `{_md(report.head or '')}`; "
               f"effects: {', '.join(report.effects) or 'none'}")
    out.append("")
    if report.rows:
        out += ["| Artifact | Required by | Present at head | Status |", "|---|---|---|---|"]
        for r in report.rows:
            out.append(f"| `{_md(r['name'])}` | {_md(', '.join(r['required_by']))} | "
                       f"{'yes' if r['present'] else 'no'} | {r['status']} |")
        out.append("")
    c = report.classification
    if c is not None and (c.effects or c.dropped):
        out += ["### Why each effect was classified", ""]
        for e in c.effects:
            out.append(f"- **{e}**: " + "; ".join(f"`{_md(x)}`" for x in c.reasons.get(e, ())))
        for e in c.dropped:
            out.append(f"- {e} (not counted: only_if_alone and other effects are present)")
        out.append("")
    for title, items in (("Errors", report.errors), ("Warnings", report.warnings), ("Notices", report.notices)):
        if items:
            out += [f"### {title}", ""] + [f"- {_md(x)}" for x in items] + [""]
    return "\n".join(out) + "\n"


def print_report(report: Report, env=None, stream=None) -> None:
    env = os.environ if env is None else env
    stream = stream or sys.stdout
    in_actions = env.get("GITHUB_ACTIONS") == "true"

    def say(line=""):
        print(_oneline(line) if line else "", file=stream)

    say(f"pr-evidence {VERSION} verify {report.repo or '?'}#{report.pr} head {report.head}")
    say(f"effects: {', '.join(report.effects) or 'none'}")
    c = report.classification
    if c is not None:
        for e in c.effects:
            reasons = c.reasons.get(e, ())
            say(f"  {e}: " + "; ".join(reasons[:5]) + (f"; +{len(reasons) - 5} more" if len(reasons) > 5 else ""))
        if c.dropped:
            say(f"not counted (only_if_alone): {', '.join(c.dropped)}")
    if report.rows:
        say()
        rows = [(r["name"], ", ".join(r["required_by"]), "yes" if r["present"] else "no", r["status"])
                for r in report.rows]
        for line in _table(rows, ("artifact", "required by", "at head", "status")):
            say(line)
    say()
    for n in report.notices:
        say(f"notice: {n}")
    for w in report.warnings:
        say(f"warning: {w}")
        if in_actions:
            print(f"::warning::{_command_data(w)}", file=stream)
    for e in report.errors:
        say(f"error: {e}")
        if in_actions:
            print(f"::error::{_command_data(e)}", file=stream)
    verdict = "PASS" if report.exit_code == 0 else ("FAIL" if report.exit_code == 1 else "ERROR")
    say(f"RESULT: {verdict} ({len(report.errors)} errors, {len(report.warnings)} warnings)")
    write_step_summary(step_summary_markdown(report), env)


def write_step_summary(markdown: str, env) -> None:
    path = env.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(markdown)
    except OSError as exc:
        print(f"warning: cannot write GITHUB_STEP_SUMMARY: {exc}", file=sys.stderr)


# ---------------------------------------------------------------- GitHub REST client
def _origin(url: str) -> tuple:
    p = urllib.parse.urlsplit(url)
    return (p.scheme, p.netloc)


def _next_link(header) -> str | None:
    for part in (header or "").split(","):
        m = re.match(r'\s*<([^>]+)>\s*;(.*)', part)
        if m and re.search(r'\brel="?next"?', m.group(2)):
            return m.group(1)
    return None


class GitHubClient:
    """Minimal GitHub REST client on urllib: JSON, raw contents, Link pagination, one retry."""

    MAX_PAGES = 100

    def __init__(self, token: str, api_url: str | None = None, opener=None, timeout: float = 30):
        self._token = token
        self.api = (api_url or "https://api.github.com").rstrip("/")
        self.opener = opener or urllib.request.urlopen
        self.timeout = timeout

    def url(self, path: str, params=None) -> str:
        q = ("?" + urllib.parse.urlencode(params)) if params else ""
        return self.api + urllib.parse.quote(path, safe="/-_.~") + q

    def request(self, url: str, accept: str = "application/vnd.github+json"):
        if _origin(url) != _origin(self.api) or not url.startswith(self.api + "/"):
            raise ApiError(f"refusing to follow a URL outside {self.api}: {_oneline(url)[:200]}")
        safe_url = url
        for attempt in (1, 2):
            req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": f"pr-evidence/{VERSION}"})
            req.add_unredirected_header("Authorization", f"Bearer {self._token}")
            try:
                with self.opener(req, timeout=self.timeout) as resp:
                    return resp.read(), resp.headers
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    raise NotFound(f"GitHub API 404 for {safe_url}") from None
                if exc.code >= 500 and attempt == 1:
                    continue
                raise ApiError(f"GitHub API {exc.code} for {safe_url}: {self._message(exc)}") from None
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as exc:
                if attempt == 1:
                    continue
                reason = getattr(exc, "reason", exc)
                raise ApiError(f"GitHub API unreachable for {safe_url}: {reason}") from None
        raise ApiError(f"GitHub API failed for {safe_url}")  # not reached

    def _message(self, exc) -> str:
        try:
            data = json.loads(exc.read().decode("utf-8", "replace"))
            msg = str(data.get("message", "")) if isinstance(data, dict) else ""
        except Exception:
            msg = ""
        return _oneline(msg.replace(self._token, "***") if self._token else msg)[:300] or str(exc.reason)

    def _decode(self, body: bytes, url: str):
        try:
            return json.loads(body.decode("utf-8"))
        except ValueError:
            raise ApiError(f"GitHub API returned invalid JSON for {url}") from None

    def get_json(self, path: str, params=None):
        url = self.url(path, params)
        body, _ = self.request(url)
        return self._decode(body, url)

    def get_raw(self, path: str, params=None) -> str:
        url = self.url(path, params)
        body, _ = self.request(url, accept="application/vnd.github.raw")
        return body.decode("utf-8")

    def paginate(self, path: str, params=None) -> list:
        url: str | None = self.url(path, params)
        items: list = []
        pages = 0
        while url:
            pages += 1
            if pages > self.MAX_PAGES:
                raise ApiError(f"more than {self.MAX_PAGES} pages for {path}")
            body, headers = self.request(url)
            data = self._decode(body, url)
            if not isinstance(data, list):
                raise ApiError(f"unexpected API response for {path}: expected a list")
            items.extend(data)
            url = _next_link(headers.get("Link") if headers is not None else None)
        return items


def resolve_token(env=None, which=shutil.which, run=subprocess.run) -> str:
    """GH_TOKEN, else GITHUB_TOKEN, else `gh auth token` when gh exists."""
    env = os.environ if env is None else env
    for key in ("GH_TOKEN", "GITHUB_TOKEN"):
        value = (env.get(key) or "").strip()
        if value:
            return value
    gh = which("gh", path=env.get("PATH") or os.defpath)
    if gh:
        try:
            out = run([gh, "auth", "token"], capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            out = None
        if out is not None and out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    raise UsageError("no GitHub token: set GH_TOKEN or GITHUB_TOKEN (or log in with gh)")


# ---------------------------------------------------------------- CLI
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def build_parser(prog: str | None = None, extra_help: str = "") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog, description="pr-evidence gate: classify a PR's changes and verify its PR artifacts.",
        epilog=extra_help or None, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", metavar="command")
    sub.required = True

    def common(p):
        p.add_argument("--repo", help="owner/repo (optional with --from-dir)")
        p.add_argument("--pr", type=int, help="pull request number (optional with --from-dir)")
        p.add_argument("--from-dir", metavar="DIR",
                       help="offline: read DIR/pr.json, files.json, artifacts.json and evidence.yml")

    v = sub.add_parser("verify", help="fail unless the head carries every required artifact (exit 0/1/2/3)")
    common(v)
    v.add_argument("--head", help="the head sha this run is for; fails when the PR's live head differs "
                   "(default: the PR's live head)")
    v.add_argument("--json", action="store_true", help="print the result as JSON")
    c = sub.add_parser("classify", help="print the PR's effects and the artifacts they require")
    common(c)
    mode = c.add_mutually_exclusive_group()
    mode.add_argument("--explain", action="store_true", help="show which rule matched each file and why")
    mode.add_argument("--names", action="store_true", help="print only the required artifact names")
    mode.add_argument("--json", action="store_true", help="print the classification as JSON")
    sub.add_parser("version", help="print the version")
    return parser


def _source(args, env):
    if args.from_dir:
        if args.repo and not _REPO_RE.match(args.repo):
            raise UsageError(f"--repo must be owner/repo (got {args.repo!r})")
        return DirSource(args.from_dir)
    if not args.repo or args.pr is None:
        raise UsageError("--repo and --pr are required (or use --from-dir)")
    if not _REPO_RE.match(args.repo):
        raise UsageError(f"--repo must be owner/repo (got {args.repo!r})")
    client = GitHubClient(resolve_token(env), env.get("GITHUB_API_URL") or None)
    return GitHubSource(client, args.repo, args.pr)


def _load_classification(source):
    pr = source.pull()
    base = str(_field(pr, "base", "sha")).lower()
    head = str(_field(pr, "head", "sha")).lower()
    files = _pr_files(source, pr)
    config, warning = _judging_config(source, base, head, files)
    notes = [warning] if warning else []
    if config is None:
        raise GateError(f"no {CONFIG_PATH} at the base sha {base} or the head {head}")
    too_many = _too_many_files(pr, files)
    if too_many:
        raise GateError(too_many)
    labels = [lb.get("name", "") for lb in pr.get("labels") or [] if isinstance(lb, dict)]
    return classify(config, files, pr.get("title") or "", labels), notes


def _print_classification(c: Classification, args, notes) -> None:
    say = lambda line="": print(_oneline(line) if line else "")  # noqa: E731
    if args.json:
        print(json.dumps({"tool": "pr-evidence", "version": VERSION, "command": "classify", **c.to_json(),
                          "notes": notes}, indent=2, sort_keys=False))
        return
    for n in notes:
        print(f"warning: {_oneline(n)}", file=sys.stderr)
    if args.names:
        for name in c.required_names():
            say(name)
        for path in c.unknown:
            print(f"error: unknown effect: {_oneline(path)} (no glob in {CONFIG_PATH} matches)", file=sys.stderr)
        return
    say(f"effects: {', '.join(c.effects) or 'none'}")
    if args.explain:
        say()
        say("files:")
        for f in c.files:
            rules = [f"{e} ({r})" for e, r in f.matches] or [
                "UNKNOWN (every match was excluded)" if f.excluded else "UNKNOWN (no glob matches)"]
            rules += [f"{e} excluded ({r})" for e, r in f.excluded]
            say(f"  {f.path}: {'; '.join(rules)}")
        if c.signals:
            say("signals:")
            for e, r in c.signals:
                say(f"  {e}: {r}")
        if c.dropped:
            say(f"not counted (only_if_alone, other effects present): {', '.join(c.dropped)}")
        say("required artifacts:")
        for name, by in c.required:
            say(f"  {name}: required by {', '.join(by)}")
    else:
        say(f"required: {', '.join(c.required_names())}")
    for path in c.unknown:
        say(f"unknown effect: {path} (no glob in {CONFIG_PATH} matches)")


def _print_error(exc: GateError, args, env) -> None:
    if getattr(args, "json", False):
        print(json.dumps({"tool": "pr-evidence", "version": VERSION, "command": args.command,
                          "result": "error", "exit_code": exc.exit_code, "errors": [str(exc)]}, indent=2))
        return
    print(f"error: {_oneline(exc)}", file=sys.stderr)
    if env.get("GITHUB_ACTIONS") == "true":
        print(f"::error::{_command_data(exc)}")


def main(argv=None, prog: str | None = None, extra_help: str = "", env=None) -> int:
    env = os.environ if env is None else env
    args = build_parser(prog, extra_help).parse_args(argv)
    if args.command == "version":
        print(VERSION)
        return EXIT_PASS
    try:
        source = _source(args, env)
        if args.command == "classify":
            c, notes = _load_classification(source)
            _print_classification(c, args, notes)
            return EXIT_FAIL if c.unknown else EXIT_PASS
        report = verify(source, head=args.head, repo=args.repo, number=args.pr)
        if args.json:
            print(json.dumps(report.to_json(), indent=2))
            write_step_summary(step_summary_markdown(report), env)
        else:
            print_report(report, env=env)
        return report.exit_code
    except GateError as exc:
        _print_error(exc, args, env)
        return exc.exit_code


if __name__ == "__main__":
    sys.exit(main())
