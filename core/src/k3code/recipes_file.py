"""Recipe files: a YAML file that bundles a prompt, typed parameters and run settings for a headless run.

Not the setup recipes of :mod:`k3code.learning.recipes` (stack-detection suggestions). Found in
``$K3CODE_HOME/recipes/*.yaml`` and, only when the project is trusted, ``<project>/.k3code/recipes/*.yaml``; a user
recipe wins over a project recipe of the same name, as user agents do. A recipe can never change permissions, the
sandbox, the provider or a key: such keys are rejected, as is every other unknown key. Its ``max_turns`` can only
lower the configured limit.
"""

from __future__ import annotations

import datetime
import errno
import math
import os
import re
import stat
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

import yaml

from k3code import paths, trust

TOP_KEYS = ("title", "description", "prompt", "parameters", "settings")
SETTINGS_KEYS = ("max_turns", "tier")
PARAM_KEYS = ("key", "input_type", "requirement", "description", "default", "options")
INPUT_TYPES = ("string", "number", "boolean", "date", "file", "select")
REQUIREMENTS = ("required", "optional", "user_prompt")
TIERS = ("main", "strong", "cheap", "fast")  # k3code.routing.tiers.Tier
#: keys that would widen what a run may do; named in the error so nobody mistakes them for a typo
FORBIDDEN_KEYS = frozenset(
    {"permission", "permissions", "permission_mode", "provider", "providers", "api_key", "allow", "sandbox"}
)
FILE_CAP = 100_000  # bytes of a file parameter's content
RECIPE_CAP = 256_000  # bytes of a recipe file
_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
#: what a person writes as a number; float() also takes "1_000", " 1", "infinity" and non-ASCII digits
_NUMBER = re.compile(r"[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?\Z")


class _UniqueKeyLoader(yaml.SafeLoader):
    """``yaml.safe_load`` that refuses a mapping with the same key twice (the last one silently won)."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict:
        seen: set = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                duplicate = key in seen
            except TypeError:  # unhashable: the base class reports it
                continue
            if duplicate:
                raise yaml.constructor.ConstructorError(None, None, f"duplicate key {key!r}", key_node.start_mark)
            seen.add(key)
        return super().construct_mapping(node, deep)


def _read_regular(path: Path, cap: int) -> bytes:
    """Up to ``cap + 1`` bytes of a regular file (a symlink to one is fine). A FIFO, device or socket raises OSError:
    reading a FIFO would block the run. Opened non-blocking and checked on the open file, so a swap cannot slip in."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(errno.EINVAL, "not a regular file")
    with os.fdopen(fd, "rb") as f:
        return f.read(cap + 1)


class RecipeError(ValueError):
    """Every problem found, one per line."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("\n".join(problems))


@dataclass(frozen=True)
class Param:
    key: str
    input_type: str = "string"
    requirement: str = "required"
    description: str = ""
    default: str | None = None
    options: tuple[str, ...] = ()


@dataclass(frozen=True)
class Recipe:
    name: str
    path: Path | None
    source: str  # user, project or path
    title: str
    description: str
    prompt: str
    params: tuple[Param, ...] = ()
    max_turns: int | None = None
    tier: str | None = None


def _scalar(value: object) -> str | None:
    """A YAML scalar as the string a user would have typed (``true``, ``5``); None for anything else."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str | int | float):
        return str(value)
    return None


def check_value(param: Param, value: str) -> str | None:
    """The problem with ``value`` for ``param`` (the file type checks its path elsewhere), or None."""
    kind = param.input_type
    if kind == "number":
        ok = bool(_NUMBER.match(value)) and math.isfinite(float(value))
        return None if ok else f"parameter {param.key}: {value!r} is not a number"
    if kind == "boolean" and value not in ("true", "false"):
        return f"parameter {param.key}: {value!r} is not true or false"
    if kind == "date":
        try:
            ok = bool(_DATE.match(value)) and bool(datetime.date.fromisoformat(value))
        except ValueError:
            ok = False
        return None if ok else f"parameter {param.key}: {value!r} is not a date (YYYY-MM-DD)"
    if kind == "select" and value not in param.options:
        return f"parameter {param.key}: {value!r} is not one of {', '.join(param.options)}"
    return None


def _check_keys(data: dict, allowed: Iterable[str], where: str, problems: list[str]) -> None:
    for key in data:
        if key in FORBIDDEN_KEYS:
            problems.append(f"{where}forbidden key {key!r}: a recipe cannot change permissions, provider or sandbox")
        elif key not in allowed:
            problems.append(f"{where}unknown key {key!r}")


def _parse_param(raw: object, index: int, problems: list[str]) -> Param | None:
    if not isinstance(raw, dict):
        problems.append(f"parameters[{index}]: not a mapping")
        return None
    key = raw.get("key")
    label = f"parameter {key}" if isinstance(key, str) and key else f"parameters[{index}]"
    _check_keys(raw, PARAM_KEYS, f"{label}: ", problems)
    if not isinstance(key, str) or not _KEY.match(key):
        problems.append(f"{label}: key must be a name (letters, digits, _)")
        return None
    input_type = raw.get("input_type", "string")
    requirement = raw.get("requirement", "required")
    bad = len(problems)
    if input_type not in INPUT_TYPES:
        problems.append(f"{label}: input_type {input_type!r} is not one of {', '.join(INPUT_TYPES)}")
    if requirement not in REQUIREMENTS:
        problems.append(f"{label}: requirement {requirement!r} is not one of {', '.join(REQUIREMENTS)}")
    description = raw.get("description", "")
    if not isinstance(description, str):
        problems.append(f"{label}: description must be a string")
    options: tuple[str, ...] = ()
    if "options" in raw:
        opts = raw["options"]
        scalars = [_scalar(o) for o in opts] if isinstance(opts, list) else [None]
        if None in scalars:
            problems.append(f"{label}: options must be a list of strings")
        else:
            options = tuple(s for s in scalars if s is not None)
    if input_type == "select" and not options:
        problems.append(f"{label}: a select parameter needs options")
    default = None
    if "default" in raw:
        default = _scalar(raw["default"])
        if default is None:
            problems.append(f"{label}: default must be a string")
        if input_type == "file":
            problems.append(f"{label}: a file parameter cannot have a default (the user names the file)")
    elif requirement == "optional":
        problems.append(f"{label}: an optional parameter needs a default")
    if len(problems) > bad:
        return None
    param = Param(key, input_type, requirement, description, default, options)
    if default is not None and (err := check_value(param, default)):
        problems.append(f"{err} (default)")
        return None
    return param


def parse(data: object, *, name: str, path: Path | None = None, source: str = "path") -> Recipe:
    """A :class:`Recipe` from loaded YAML; raises :class:`RecipeError` listing every problem."""
    if not isinstance(data, dict):
        raise RecipeError(["a recipe is a YAML mapping"])
    problems: list[str] = []
    _check_keys(data, TOP_KEYS, "", problems)
    for field in ("title", "description", "prompt"):
        value = data.get(field)
        if not isinstance(value, str) or not value.strip():
            problems.append(f"missing {field} (a non-empty string)")
    raw_params = data.get("parameters") or []
    params: list[Param] = []
    if not isinstance(raw_params, list):
        problems.append("parameters must be a list")
        raw_params = []
    for i, raw in enumerate(raw_params):
        if (param := _parse_param(raw, i, problems)) is None:
            continue
        if any(p.key == param.key for p in params):
            problems.append(f"parameter {param.key}: duplicate key")
            continue
        params.append(param)
    settings = data.get("settings") or {}
    max_turns = tier = None
    if not isinstance(settings, dict):
        problems.append("settings must be a mapping")
        settings = {}
    _check_keys(settings, SETTINGS_KEYS, "settings: ", problems)
    if "max_turns" in settings:
        max_turns = settings["max_turns"]
        if isinstance(max_turns, bool) or not isinstance(max_turns, int) or max_turns < 1:
            problems.append("settings: max_turns must be a whole number >= 1 (it can only lower your own limit)")
    if "tier" in settings:
        tier = settings["tier"]
        if tier not in TIERS:
            problems.append(f"settings: tier {tier!r} is not one of {', '.join(TIERS)}")
    prompt = data.get("prompt")
    if isinstance(prompt, str):
        declared = {p.key for p in params} | {
            r.get("key") for r in raw_params if isinstance(r, dict) and isinstance(r.get("key"), str)
        }
        for key in dict.fromkeys(PLACEHOLDER.findall(prompt)):
            if key not in declared:
                problems.append(f"prompt: unknown placeholder {{{{ {key} }}}}")
    if problems:
        raise RecipeError(problems)
    return Recipe(
        name=name,
        path=path,
        source=source,
        title=data["title"],
        description=data["description"],
        prompt=data["prompt"],
        params=tuple(params),
        max_turns=max_turns,
        tier=tier,
    )


def load(path: Path, source: str = "path") -> Recipe:
    """Read and parse one ``.yaml`` recipe file."""
    if path.suffix != ".yaml":
        raise RecipeError([f"{path}: a recipe file ends in .yaml"])
    try:
        raw = _read_regular(path, RECIPE_CAP)
        if len(raw) > RECIPE_CAP:
            raise RecipeError([f"{path}: larger than {RECIPE_CAP // 1000} KB"])
        data = yaml.load(raw.decode("utf-8"), Loader=_UniqueKeyLoader)
    except OSError as e:
        raise RecipeError([f"{path}: {e.strerror or e}"]) from None
    except (yaml.YAMLError, UnicodeDecodeError) as e:
        raise RecipeError([f"{path}: not valid YAML: {e}"]) from None
    return parse(data, name=path.stem, path=path, source=source)


def user_dir() -> Path:
    return paths.home() / "recipes"


def discover(project_dir: str | Path) -> dict[str, tuple[Path, str]]:
    """name -> (path, source). User recipes first; a trusted project's only add new names."""
    found: dict[str, tuple[Path, str]] = {}
    dirs = [(user_dir(), "user")]
    if trust.content_allowed(project_dir):
        dirs.append((Path(project_dir) / ".k3code" / "recipes", "project"))
    for directory, source in dirs:
        for path in sorted(directory.glob("*.yaml")) if directory.is_dir() else []:
            if path.is_file():
                found.setdefault(path.stem, (path, source))
    return found


def resolve(ref: str, project_dir: str | Path) -> Recipe:
    """A recipe by name (see :func:`discover`) or by path (anything ending in .yaml or holding a slash)."""
    if ref.endswith(".yaml") or "/" in ref:
        return load(Path(ref).expanduser())
    found = discover(project_dir)
    if ref not in found:
        known = ", ".join(sorted(found)) or "none"
        raise RecipeError([f"no recipe named {ref!r} (known: {known})"])
    path, source = found[ref]
    return load(path, source)


def parse_param_args(items: Iterable[str]) -> dict[str, str]:
    """``--param k=v`` values as a dict; a repeated key or one without ``=`` is an error."""
    out: dict[str, str] = {}
    problems: list[str] = []
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not key:
            problems.append(f"--param {item!r}: expected KEY=VALUE")
        elif key in out:
            problems.append(f"--param {key}: given twice")
        else:
            out[key] = value
    if problems:
        raise RecipeError(problems)
    return out


def _read_file_param(param: Param, value: str) -> tuple[str | None, str | None]:
    try:
        raw = _read_regular(Path(value).expanduser(), FILE_CAP)
    except OSError as e:
        return None, f"parameter {param.key}: cannot read {value}: {e.strerror or e}"
    if len(raw) > FILE_CAP:
        return None, f"parameter {param.key}: {value} is larger than {FILE_CAP // 1000} KB"
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, f"parameter {param.key}: {value} is not UTF-8 text"


def bind(recipe: Recipe, given: dict[str, str], ask: Callable[[Param], str] | None = None) -> dict[str, str]:
    """The value of every parameter (a file parameter's is the file's text). ``ask`` asks for a ``user_prompt``
    parameter the command line left out; without it (no terminal) that is an error, as is any other missing value."""
    declared = {p.key for p in recipe.params}
    problems = [f"--param {key}: the recipe has no such parameter" for key in given if key not in declared]
    missing: list[str] = []
    values: dict[str, str] = {}
    for param in recipe.params:
        value = given.get(param.key, param.default)
        if value is None and param.requirement == "user_prompt":
            if ask is None:
                problems.append(f"parameter {param.key}: needs an answer, and this run cannot ask (no terminal)")
                continue
            value = ask(param)
        if value is None:
            missing.append(param.key)
            continue
        if param.input_type == "file":
            value, err = _read_file_param(param, value)
        else:
            err = check_value(param, value)
        if err or value is None:
            problems.append(err or f"parameter {param.key}: no value")
            continue
        values[param.key] = value
    if missing:
        problems.append(f"missing required parameters: {', '.join(missing)}")
    if problems:
        raise RecipeError(problems)
    return values


def render(recipe: Recipe, values: dict[str, str]) -> str:
    """The prompt with every ``{{ key }}`` replaced in one pass: a value that holds ``{{ x }}`` stays as written."""
    return PLACEHOLDER.sub(lambda m: values[m.group(1)], recipe.prompt)


def explain_lines(recipe: Recipe) -> list[str]:
    lines = [recipe.title, "", recipe.description, ""]
    if recipe.max_turns is not None or recipe.tier:
        lines += [f"settings: max_turns={recipe.max_turns}, tier={recipe.tier}", ""]
    if not recipe.params:
        return [*lines, "parameters: none"]
    rows = [("KEY", "TYPE", "REQUIREMENT", "DEFAULT", "OPTIONS", "DESCRIPTION")]
    rows += [
        (p.key, p.input_type, p.requirement, p.default or "-", ",".join(p.options) or "-", p.description)
        for p in recipe.params
    ]
    widths = [max(len(r[i]) for r in rows) for i in range(5)]
    return lines + [
        ("  ".join(c.ljust(w) for c, w in zip(r[:5], widths, strict=True)) + "  " + r[5]).rstrip() for r in rows
    ]
