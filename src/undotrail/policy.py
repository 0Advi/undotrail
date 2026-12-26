"""The config file: which servers to stand in front of, and the rules for their tools."""

from __future__ import annotations

import fnmatch
import operator
import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

# {{a.b}}, {{a.b?}} (nothing if there is no such value), {{a ?? b}} (the first that there is), and
# {{a | regex}} (the part of the text that the group in the regular expression matches).
PLACEHOLDER = re.compile(r"\{\{\s*([\w.]+(?:\s*\?\?\s*[\w.]+)*)(\?)?\s*(?:\|\s*(.+?)\s*)?\}\}")
ENV = re.compile(r"\$\{(\w+)\}")
ROOTS = {"args", "result", "marker", "key"}


class PolicyError(Exception):
    """The config file, or a rule applied to real data, doesn't work."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Verify(_Model):
    """A read that shows whether the action took effect.

    It did if an item matches, or with `gone` if none does. `missing_error` is what the server says about an item
    that doesn't exist, for tools that report that as an error.
    """

    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    find: str | None = None
    match: dict[str, Any] = Field(default_factory=dict)
    missing_error: str | None = None
    gone: bool = False
    trust: bool = False

    @model_validator(mode="after")
    def _says_something(self) -> Verify:
        if not self.match and not self.missing_error:
            raise ValueError("verify needs `match` or `missing_error`, or it would always say the same")
        if self.missing_error:
            _compiles(self.missing_error)
        return self


class Undo(_Model):
    """The call that reverses this one."""

    tool: str
    args: dict[str, Any] = Field(default_factory=dict)


class Rule(_Model):
    when: dict[str, Any] = Field(default_factory=dict)
    kind: Literal["read", "write"] | None = None
    send: dict[str, Any] = Field(default_factory=dict)
    verify: Verify | None = None
    undo: Undo | None = None
    approve: bool | dict[str, Any] = False
    identity: list[str] | None = None
    ignore: list[str] = Field(default_factory=list)
    idempotent: bool = False
    redact: list[str] = Field(default_factory=list)
    window: float | None = Field(default=None, ge=0)
    timeout: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _roots(self) -> Rule:
        allowed = {"send": ROOTS - {"result"}, "verify": ROOTS - {"result"}, "undo": ROOTS}
        for part, ok in allowed.items():
            value = getattr(self, part)
            raw = value.model_dump() if isinstance(value, BaseModel) else value
            _check_patterns(raw)
            for name in placeholders(raw):
                if name.split(".")[0] not in ok:
                    options = ", ".join(sorted(ok))
                    raise ValueError(f"{part}: {{{{{name}}}}} isn't available here (use {options})")
        if any(
            n.split(".")[1:2] == [k] for k in self.redact for n in placeholders(self.model_dump(include={"undo"}))
        ):
            raise ValueError("undo can't use an argument that `redact` keeps out of the journal")
        if self.kind == "read" and (self.send or self.verify or self.undo or self.approve):
            raise ValueError("a read can't have send, verify, undo or approve")
        return self

    def fits(self, args: Mapping[str, Any]) -> bool:
        """Whether `when` holds. A value that can't be compared counts as fitting, so that no rule is dodged."""
        found = ((lookup(args, path), want) for path, want in self.when.items())
        return all(value is not MISSING and judge(value, want) is not False for value, want in found)

    @property
    def filled(self) -> set[str]:
        """What we fill in whatever the agent says. It needn't see this, and it doesn't tell calls apart."""
        return {
            k
            for k, template in self.send.items()
            if not any(n.startswith("args.") for n in placeholders(template))
        }

    def same_call(self, args: Mapping[str, Any]) -> dict[str, Any]:
        """The arguments that make two calls the same."""
        if self.identity is not None:
            return {k: v for k, v in args.items() if k in self.identity}
        return {k: v for k, v in args.items() if k not in self.filled and k not in self.ignore}

    @property
    def looks_for_a_unique_mark(self) -> bool:
        """What `verify` finds then is certainly ours."""
        names = placeholders(self.verify.match) + placeholders(self.verify.args) if self.verify else []
        return "marker" in names or "key" in names

    @property
    def safe_to_resend(self) -> bool:
        """The server itself drops a repeat, because it gets our key or the action is naturally repeatable."""
        return self.idempotent or any(name == "key" for name in placeholders(self.send))

    def needs_approval(self, args: Mapping[str, Any]) -> bool:
        if isinstance(self.approve, bool):
            return self.approve
        # An argument that is missing or of another type can't be judged, so a person decides.
        return any(judge(lookup(args, path), want) is not False for path, want in self.approve.items())


class Server(_Model):
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _one_way(self) -> Server:
        if bool(self.command) == bool(self.url):
            raise ValueError("a server needs either `command` or `url`")
        return self


class Config(_Model):
    servers: dict[str, Server] = Field(min_length=1)
    tools: dict[str, Rule | list[Rule]] = Field(default_factory=dict)
    journal: str = "~/.undotrail/journal.db"
    window: float = Field(default=86400, ge=0)
    timeout: float = Field(default=60, gt=0)
    settle: float = Field(default=2, ge=0)
    retries: int = Field(default=2, ge=0, le=10)
    approval_wait: float = Field(default=0, ge=0)
    lease: float = Field(default=10, gt=0)

    @model_validator(mode="after")
    def _names_match(self) -> Config:
        for name in self.servers:
            if not re.fullmatch(r"[A-Za-z0-9_-]+", name) or "__" in name:
                raise ValueError(f"server name {name!r}: use letters, digits, - and single _")
        for name in self.tools:
            server = name.partition(".")[0]
            if "." not in name or not any(fnmatch.fnmatchcase(s, server) for s in self.servers):
                raise ValueError(f"tool rule {name!r}: write it as server.tool, with a server from `servers`")
        return self

    def rules(self, server: str, tool: str) -> list[Rule]:
        """The rules under the exact name of a tool, or else under the first pattern that fits."""
        full = f"{server}.{tool}"
        found = self.tools.get(full)
        if found is None:
            found = next((r for pattern, r in self.tools.items() if fnmatch.fnmatchcase(full, pattern)), [])
        return found if isinstance(found, list) else [found]

    def rule(self, server: str, tool: str, args: Mapping[str, Any]) -> Rule:
        """The first rule whose `when` fits this call, or an empty one."""
        return next((r for r in self.rules(server, tool) if r.fits(args)), Rule())

    @property
    def journal_path(self) -> Path:
        return Path(self.journal).expanduser()


def load(path: Path) -> Config:
    try:
        raw = yaml.safe_load(path.read_text())
    except FileNotFoundError:
        raise PolicyError(f"no config file at {path}; `undotrail init` makes one") from None
    except yaml.YAMLError as e:
        raise PolicyError(f"{path} isn't valid YAML: {e}") from None
    if not isinstance(raw, dict):
        raise PolicyError(f"{path} is empty or isn't a mapping")
    try:
        config = Config.model_validate(_expand_env(raw))
    except ValidationError as e:
        lines = [f"  {'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in e.errors()]
        raise PolicyError(f"{path}:\n" + "\n".join(lines)) from None
    journal = config.journal_path
    if not journal.is_absolute():
        config.journal = str((path.parent / journal).resolve())
    return config


def _expand_env(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    if isinstance(value, str):

        def get(m: re.Match[str]) -> str:
            if m[1] not in os.environ:
                raise PolicyError(f"the environment variable {m[1]} isn't set")
            return os.environ[m[1]]

        return ENV.sub(get, value)
    return value


def placeholders(value: Any) -> list[str]:
    return [n.strip() for t in _texts(value) for m in PLACEHOLDER.finditer(t) for n in m[1].split("??")]


def _compiles(pattern: str) -> None:
    try:
        re.compile(pattern)
    except re.error as e:
        raise ValueError(f"{pattern!r} isn't a regular expression: {e}") from None


def _check_patterns(value: Any) -> None:
    for text in _texts(value):
        for m in PLACEHOLDER.finditer(text):
            if m[3]:
                _compiles(m[3])
        if "{{" in PLACEHOLDER.sub("", text):
            raise ValueError(f"can't read the placeholder in {text!r}")


def _texts(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [t for v in value.values() for t in _texts(v)]
    if isinstance(value, list):
        return [t for v in value for t in _texts(v)]
    return [value] if isinstance(value, str) else []


class _Missing:
    def __repr__(self) -> str:
        return "missing"


MISSING = _Missing()


def lookup(data: Any, path: str) -> Any:
    """`a.b.0` in nested dicts and lists, or MISSING."""
    for part in path.split("."):
        if isinstance(data, Mapping) and part in data:
            data = data[part]
        elif isinstance(data, list) and part.isdigit() and int(part) < len(data):
            data = data[int(part)]
        else:
            return MISSING
    return data


def render(template: Any, context: Mapping[str, Any]) -> Any:
    """Fill in placeholders. A string that is one placeholder keeps the type of its value."""
    if isinstance(template, dict):
        return {k: render(v, context) for k, v in template.items()}
    if isinstance(template, list):
        return [render(v, context) for v in template]
    if not isinstance(template, str):
        return template

    def get(m: re.Match[str]) -> Any:
        names, optional, pattern = m[1], m[2], m[3]
        found = (lookup(context, n.strip()) for n in names.split("??"))
        value = next((v for v in found if v is not MISSING and v is not None), None)
        if value is not None and pattern:
            part = re.search(pattern, str(value))
            value = part[part.re.groups and 1] if part else None
            value = int(value) if value and value.isdecimal() else value
        if value is None and not optional:
            raise PolicyError(f"{m[0]} has no value")
        return "" if value is None else value

    whole = PLACEHOLDER.fullmatch(template.strip())
    return get(whole) if whole else PLACEHOLDER.sub(lambda m: str(get(m)), template)


_OPS: dict[str, Callable[[Any, Any], Any]] = {
    "contains": operator.contains,
    "gt": operator.gt,
    "gte": operator.ge,
    "lt": operator.lt,
    "lte": operator.le,
    "in": lambda value, options: value in options,
    "not": operator.ne,
}


def judge(value: Any, want: Any) -> bool | None:
    """Whether a value is as wanted. None if they can't be compared."""
    if not (isinstance(want, dict) and want and set(want) <= _OPS.keys()):
        return None if value is MISSING else bool(value == want)
    if value is MISSING:
        return None
    try:
        return all(_OPS[op](value, x) for op, x in want.items())
    except TypeError:
        return None


def matches(data: Any, wanted: Mapping[str, Any]) -> bool:
    return all(judge(lookup(data, path), want) is True for path, want in wanted.items())
