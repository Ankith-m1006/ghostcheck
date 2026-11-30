"""Turn dependency files, install commands and code snippets into package names.

Everything here is plain text parsing: no network, no model.
"""
from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field

from .stdlib import is_node_builtin, is_python_stdlib

PYPI = "pypi"
NPM = "npm"


@dataclass(frozen=True)
class Dependency:
    name: str            # name as it would be installed (distribution / npm package name)
    ecosystem: str       # "pypi" or "npm"
    source: str = ""     # where it came from (file:line, "pip command", ...)


def normalize_pypi(name: str) -> str:
    """PEP 503 normalisation: lowercase, runs of -_. become a single '-'."""
    return re.sub(r"[-_.]+", "-", name).lower()


# ---------------------------------------------------------------- requirement strings

_REQ_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def requirement_name(spec: str) -> str | None:
    """'requests[socks]>=2.0 ; python_version>"3"' -> 'requests'. URLs, paths, flags -> None."""
    spec = spec.strip()
    if not spec or spec.startswith(("-", "#", ".", "/", "\\", "~")):
        return None
    if "://" in spec or spec.startswith(("git+", "hg+", "svn+", "bzr+", "file:")):
        # PEP 508 direct reference "name @ https://..." still names a package
        m = re.match(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(\[[^\]]*\])?\s*@", spec)
        return m.group(1) if m else None
    if re.search(r"\.(whl|tar\.gz|zip|tgz)$", spec, re.I):
        return None
    m = _REQ_NAME.match(spec)
    if not m:
        return None
    name = m.group(1).rstrip(".-_")
    return name or None


def parse_requirements(text: str, source: str = "requirements.txt") -> list[Dependency]:
    deps: list[Dependency] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.split(" #", 1)[0].strip()
        if line.startswith("#") or not line:
            continue
        if line.startswith("-"):  # -r other.txt, -e ., --index-url ...
            continue
        name = requirement_name(line)
        if name:
            deps.append(Dependency(name, PYPI, f"{source}:{lineno}"))
    return deps


# ---------------------------------------------------------------- package.json

_DEP_SECTIONS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")


def parse_package_json(text: str, source: str = "package.json") -> list[Dependency]:
    data = json.loads(text)
    deps: list[Dependency] = []
    seen: set[str] = set()
    for section in _DEP_SECTIONS:
        for name, version in (data.get(section) or {}).items():
            v = str(version)
            # local / git / workspace links are not registry packages
            if v.startswith(("file:", "link:", "workspace:", "git+", "git:", "github:", "http:", "https:")):
                continue
            if v.startswith("npm:"):  # alias: "x": "npm:real-name@^1"
                real = v[4:]
                name = real.rsplit("@", 1)[0] if real.count("@") > (1 if real.startswith("@") else 0) else real
            if name not in seen:
                seen.add(name)
                deps.append(Dependency(name, NPM, f"{source}:{section}"))
    return deps


# ---------------------------------------------------------------- install commands

_PIP_CMD = re.compile(
    r"(?:^|[\s;&|`(])(?:sudo\s+)?(?:(?:python[0-9.]*|py)\s+-m\s+)?(?:pip[0-9.]*|uv\s+pip|poetry|pipenv|conda|mamba)\s+(?:install|add)\s+(.+)"
    # uv add (global options such as --project DIR may come first) and pipx install
    r"|(?:^|[\s;&|`(])(?:uv(?:\s+(?:--(?:project|directory|python|cache-dir|config-file)(?:=\S+|\s+\S+)|-[a-z]+|--[a-z][\w-]*))*\s+add|pipx\s+install)\s+(.+)"
    # uv tool install / uv tool upgrade: install a package from PyPI into its own environment, like pipx install (#62)
    # Any uv global option may come first; each may take one word as its value (`uv --color never tool install x`).
    r"|(?:^|[\s;&|`(])uv(?:\s+-\S+(?:\s+(?!-|tool\s+(?:install|upgrade)\b)\S+)?)*\s+tool\s+(?:install|upgrade)\s+(.+)",
    re.I,
)
# uv tool install / upgrade options that take a value which is never a package (`uv tool install --help`, uv 0.12).
# Package-valued options (-P/--upgrade-package, --reinstall-package, ...-package PKG) are left out so their value is
# still checked, as for uv pip (#55). -e/--editable and --no-binary are booleans here, unlike pip.
_UV_TOOL_VALUE_FLAGS = {"--with-requirements", "--with-editable", "-c", "--constraints", "--overrides", "--excludes",
                        "-b", "--build-constraints", "--python-platform", "--torch-backend", "--index",
                        "--default-index", "-i", "--index-url", "--extra-index-url", "-f", "--find-links",
                        "--index-strategy", "--keyring-provider", "--upgrade-group", "--resolution", "--prerelease",
                        "--fork-strategy", "--exclude-newer", "--link-mode", "-C", "--config-setting", "--cache-dir",
                        "-p", "--python", "--color", "--allow-insecure-host", "--directory", "--project",
                        "--config-file"}
# uv tool install options whose value names more packages to install (comma-separated): checked too (#62)
_UV_TOOL_PACKAGE_FLAGS = {"-w", "--with", "--with-executables-from"}
# short options whose attached value (`-wpkg`, `-Ppkg`) names a package
_UV_TOOL_SHORT_PACKAGE_FLAGS = {"-w", "-P"}
# uv add / pipx install flags that take a value (checked on top of the pip ones for those commands)
_UV_PIPX_VALUE_FLAGS = {"--group", "--optional", "--extra", "--index", "--default-index", "--python", "-p",
                        "--package", "--project", "--directory", "--marker", "-m", "--tag", "--branch", "--rev",
                        "--script", "--pip-args", "--suffix", "--spec", "--preinstall", "--index-url"}
# uv pip install options that take a value which is never a package (#55). Package-valued options
# (-P/--upgrade-package, --reinstall-package, --exclude-newer-package PKG=DATE) are left out on purpose,
# so their value is still checked.
_UV_PIP_VALUE_FLAGS = {"-p", "--python", "--index-strategy", "--resolution", "--prerelease", "--exclude-newer",
                       "--link-mode", "--python-platform", "--torch-backend", "--index", "--default-index",
                       "--color", "--allow-insecure-host",
                       # file-valued: reported as unread sources by unread_install_sources_with_kind
                       "--requirements", "--constraints", "--overrides"}
# Package runners download a package and run it in one step (issue #13). Only the package is a
# dependency; everything after it is the program's own arguments.
_NPM_RUNNER = re.compile(r"(?:^|[\s;&|`(])(?:sudo\s+)?(npx|bunx|npm\s+exec|pnpm\s+dlx|yarn\s+dlx)\s+(.+)", re.I)
_PY_RUNNER = re.compile(r"(?:^|[\s;&|`(])(?:sudo\s+)?(uvx|uv\s+tool\s+run|pipx\s+run)\s+(.+)", re.I)
# Per runner: flags whose value IS a package to fetch, flags that add extra packages, and flags that
# take some other value (so that value is never mistaken for the package). Flags differ between
# runners: `-p` is the package for npx but the Python version for uvx.
_NPM_RUNNER_FLAGS = {
    "package": {"--package", "-p"},
    "extra": set(),
    "value": {"--registry", "--cache", "--userconfig", "--node-options", "--call", "-c", "--workspace", "-w",
              "--prefix", "--include", "--omit", "--location"},
}
_UVX_FLAGS = {
    "package": {"--from"},
    "extra": {"--with"},
    "value": {"--python", "-p", "--index", "--index-url", "--default-index", "--extra-index-url",
              "--with-requirements", "--with-editable", "--constraints", "--overrides", "--directory",
              "--project", "--cache-dir", "--config-file"},
}
_PIPX_RUN_FLAGS = {
    "package": {"--spec"},
    "extra": set(),
    "value": {"--python", "--pip-args", "--index-url", "--fetch-python", "--backend"},
}
# English words that follow a runner in prose ("use npx to scaffold"), never package names in practice.
_PROSE_WORDS = {"to", "the", "a", "an", "and", "or", "for", "it", "this", "that", "with", "is", "are", "as",
                "if", "on", "in", "instead", "first", "here", "there", "will", "can"}
# pip flags that take a value
_PIP_VALUE_FLAGS = {"-r", "--requirement", "-c", "--constraint", "-e", "--editable", "-i", "--index-url",
                    "--extra-index-url", "-f", "--find-links", "--target", "-t", "--prefix", "--root",
                    "--platform", "--python-version", "--implementation", "--abi", "--trusted-host",
                    "--cache-dir", "--src", "-c", "--channel",
                    # take a value that is never a package (#26)
                    "--upgrade-strategy", "--progress-bar", "--log", "--proxy", "--retries", "--timeout",
                    "--exists-action", "--no-binary", "--only-binary", "--config-settings", "-C", "--report",
                    "--cert", "--client-cert", "--use-feature", "--python", "--keyring-provider",
                    "--root-user-action", "--install-option", "--global-option"}
_NPM_VALUE_FLAGS = {"--registry", "--prefix", "--tag", "-w", "--workspace", "--filter"}
# pnpm: -w / --workspace are booleans (--workspace-root, "only add from the workspace"); -F is --filter <selector>
_PNPM_VALUE_FLAGS = (_NPM_VALUE_FLAGS - {"-w", "--workspace"}) | {"-F"}
# npm, pnpm, yarn and bun all accept options before the subcommand (`pnpm --filter web add x`,
# `npm --prefix ./app install x`, `yarn --cwd app add x`). The command is tokenized once, like a shell
# would (quotes and escapes respected), and the install subcommand is found by walking the tokens (#31, #34).
_PKG_MANAGER_CMD = re.compile(r"(?<![^\s;&|`(])(?:sudo\s+)?(npm|pnpm|yarn|bun)\s+", re.I)
_INSTALL_SUBCOMMANDS = {"npm": {"install", "i", "add"}, "pnpm": {"add", "install", "i"},
                        "yarn": {"add"}, "bun": {"add", "install", "i"}}
# options placed before the subcommand that take a value, per package manager
_GLOBAL_VALUE_FLAGS = {
    "npm": {"--prefix", "-w", "--workspace", "--registry", "--cache", "--userconfig", "--loglevel", "--tag",
            "--omit", "--include", "--before", "--install-strategy", "--location", "--cpu", "--os", "--libc"},
    "pnpm": {"-C", "--dir", "-F", "--filter", "--filter-prod", "--reporter", "--loglevel",
             "--workspace-concurrency", "--test-pattern", "--changed-files-ignore-pattern"} | _PNPM_VALUE_FLAGS,
    "yarn": {"--cwd", "--registry", "--modules-folder", "--cache-folder", "--network-timeout", "--mutex",
             "--network-concurrency", "--global-folder", "--link-folder"},
    "bun": {"--cwd", "--registry", "-c", "--config"},
}


# options before the subcommand that never take a value, so the word after them is the subcommand
_GLOBAL_BOOLEANS = {"-g", "--global", "-r", "--recursive", "-w", "--workspace-root", "--offline", "--prefer-offline",
                    "-s", "--silent", "-q", "--quiet", "-d", "--verbose", "-y", "--yes", "--ignore-scripts"}


def _walk_to_subcommand(manager: str, tokens: list[str], start: int) -> tuple[int | None, int]:
    """Walk the options after a manager word. Returns (index of the install subcommand or None,
    index of the first token the walk did not consume)."""
    value_flags = _GLOBAL_VALUE_FLAGS[manager]
    i = start
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("-"):
            known_value = tok in value_flags and "=" not in tok
            # An option we don't know that is followed by one word and then the install subcommand
            # (`pnpm --new-opt x add pkg`) takes that word as its value: otherwise the value would be
            # read as the subcommand and the install would go unchecked (fail closed, #39).
            unknown_value = (not known_value and "=" not in tok and tok not in _GLOBAL_BOOLEANS
                             and i + 2 < len(tokens) and not tokens[i + 1].startswith("-")
                             and tokens[i + 1].lower() not in _INSTALL_SUBCOMMANDS[manager]
                             and tokens[i + 2].lower() in _INSTALL_SUBCOMMANDS[manager])
            i += 2 if (known_value or unknown_value) else 1
            continue
        if manager == "yarn" and tok.lower() == "global" and i + 1 < len(tokens):
            i += 1  # yarn global add <pkg>
            tok = tokens[i]
        return (i if tok.lower() in _INSTALL_SUBCOMMANDS[manager] else None), i
    return None, i


def _install_commands(line: str) -> list[tuple[list[str], str]]:
    """(arguments after the install subcommand, manager) for the install command in one segment.

    Inline code is split on backticks; each piece is tokenized once from its first manager word, so a
    manager word inside quotes is part of a value and every token is walked at most once (linear). An
    install's arguments run to the end of the piece, so a manager word inside them is an argument
    (`npm i -w web pnpm`), and a manager word that is not an install does not hide a later one."""
    out: list[tuple[list[str], str]] = []
    for piece in line.split("`"):
        m = _PKG_MANAGER_CMD.search(piece)
        if not m:
            continue
        tokens = _split_args(piece[m.start():])
        i = 0
        while i < len(tokens):
            manager = tokens[i].lower()
            if manager not in _INSTALL_SUBCOMMANDS:
                i += 1
                continue
            sub, nxt = _walk_to_subcommand(manager, tokens, i + 1)
            if sub is None:
                i = max(nxt, i + 1)
                continue
            args = tokens[sub + 1:]
            # pnpm options before the subcommand still apply: --workspace means "local workspace only" (#29)
            if manager == "pnpm" and "--workspace" in tokens[i + 1:sub]:
                args.append("--workspace")
            out.append((args, manager))
            break
    return out


def _split_args(arg_text: str) -> list[str]:
    arg_text = re.split(r"\s(?:&&|\|\||;|\|)\s|\s#|`", arg_text)[0]
    arg_text = arg_text.replace("\\\n", " ")
    try:
        return shlex.split(arg_text, posix=True)
    except ValueError:
        return arg_text.split()


def _segments(text: str) -> list[str]:
    """Each simple command in `text`: split on lines, then on shell separators (&&, ||, ;, |),
    so `uv add a && npm i b` yields two commands instead of only the first."""
    out: list[str] = []
    for line in text.splitlines():
        # Quotes only count from the first installer word on: an apostrophe in prose before it
        # ("I'll install them: pip install a && pip install b") must not swallow later separators.
        m = _INSTALLER_WORD.search(line)
        start = m.start() if m else len(line)
        parts = _split_line(line[start:], quotes=True)
        if parts is None:  # an unclosed quote is prose, not shell quoting: split plainly
            parts = _split_line(line[start:], quotes=False)
        prose = _split_line(line[:start], quotes=False)
        if prose and parts:  # the prose fragment right before the command is part of the same segment
            parts[0] = prose.pop() + parts[0]
        out += prose + parts
    return [p for p in (s.strip().lstrip("$>").strip() for s in out) if p]


_INSTALLER_WORD = re.compile(r"(?<![\w-])(?:sudo\s+)?(?:python[0-9.]*\s+-m\s+)?(?:pip[0-9.]*|pipx|uvx|uv|poetry|pipenv|conda|mamba|npx|bunx|npm|yarn|pnpm|bun)\s", re.I)


def _runner_packages(arg_text: str, flags: dict, scan_all: bool = False) -> list[str]:
    """Packages a runner fetches. --package/-p/--from/--spec name the package (the positional word is
    then just the program to run); --with adds extra packages; otherwise the first positional word is
    the package. Everything after the package is the program's own arguments, except for `npm exec`
    (scan_all), which reads its own options anywhere before `--`."""
    tokens = [t.rstrip(")`") for t in _split_args(arg_text)]
    named, extra, first, i = [], [], None, 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            if first is None and i + 1 < len(tokens):
                first = tokens[i + 1]
            break
        if tok.startswith("-"):
            flag, eq, val = tok.partition("=")
            value = val if eq else (tokens[i + 1] if i + 1 < len(tokens) else "")
            step = 1 if eq else 2
            if flag in flags["package"]:
                named.append(value)
            elif flag in flags["extra"]:
                extra += [v for v in value.split(",") if v]
            elif flag in flags["value"]:
                pass
            else:
                step = 1
            i += step
            continue
        if first is None:
            first = tok
            if not scan_all:
                break
        i += 1
    if first is not None and first.lower() in _PROSE_WORDS and not named:
        return []  # "use npx to scaffold": prose, not a command
    main = named or ([first] if first else [])
    return extra + main


def _split_line(line: str, quotes: bool) -> list[str] | None:
    """Split one line on &&, ||, ; and |. With quotes=True, separators inside '...' or "..." are kept,
    so 'pkg;marker' stays whole; returns None if a quote is left open."""
    out, part, quote, i = [], "", "", 0
    while i < len(line):
        ch = line[i]
        if quote:
            quote = "" if ch == quote else quote
        elif quotes and ch in "'\"":
            quote = ch
        elif ch == "\\" and i + 1 < len(line):
            part += line[i:i + 2]
            i += 2
            continue
        elif line.startswith(("&&", "||"), i) or ch in ";|":
            out.append(part)
            part = ""
            i += 2 if line.startswith(("&&", "||"), i) else 1
            continue
        part += ch
        i += 1
    if quote:
        return None
    out.append(part)
    return out


def _uv_tool_tokens(tokens: list[str]) -> list[str]:
    """Replace `--with a,b` / `--with=a` / `--with-executables-from x` by the packages they name, so each is checked.
    Any other `--opt=value` whose option is not a known non-package one (`--upgrade-package=x`) becomes its value,
    so it is checked the same way as the spaced form `--opt value`."""
    out, i = [], 0
    while i < len(tokens):
        tok = tokens[i]
        if len(tok) > 2 and tok[0] == "-" and tok[1] != "-" and tok[2] != "=":
            # a value attached to a short option: `-wpkg`, `-Ppkg` name packages; `-Ckey=value`, `-p3.12` do not
            if tok[:2] in _UV_TOOL_SHORT_PACKAGE_FLAGS:
                out += [v for v in tok[2:].split(",") if v]
            i += 1
            continue
        flag, eq, val = tok.partition("=")
        if flag in _UV_TOOL_PACKAGE_FLAGS:
            value = val if eq else (tokens[i + 1] if i + 1 < len(tokens) else "")
            out += [v for v in value.split(",") if v]
            i += 1 if eq else 2
            continue
        if flag.startswith("-") and eq and flag not in _UV_TOOL_VALUE_FLAGS:
            out.append(val)
        else:
            out.append(tokens[i])
        i += 1
    return out


def _uv_tool_positionals(tokens: list[str]) -> list[str]:
    """The positional arguments of a uv tool command (option values skipped)."""
    out, skip = [], False
    for tok in tokens:
        if skip:
            skip = False
        elif tok in _UV_TOOL_VALUE_FLAGS or tok in _UV_TOOL_PACKAGE_FLAGS:
            skip = True
        elif not tok.startswith("-"):
            out.append(tok)
    return out


def parse_pip_command(text: str, source: str = "pip command") -> list[Dependency]:
    """All package names in every `pip install ...` line of `text`."""
    deps: list[Dependency] = []
    for line in _segments(text):
        for m in _PIP_CMD.finditer(line):
            tokens = _split_args(m.group(1) or m.group(2) or m.group(3))
            value_flags = _PIP_VALUE_FLAGS | (_UV_PIPX_VALUE_FLAGS if m.group(2) else set())
            if m.group(3):
                value_flags = _UV_TOOL_VALUE_FLAGS
                tokens = _uv_tool_tokens(tokens)
            if re.search(r"\buv\s+pip\s+install\b", m.group(0), re.I):
                value_flags = value_flags | _UV_PIP_VALUE_FLAGS
            if re.search(r"\b(?:conda|mamba)\s+(?:install|add)\b", m.group(0), re.I):
                # conda/mamba -C (--use-index-cache) takes no value; --file names a package list, not a package (#53)
                value_flags = (value_flags - {"-C"}) | {"--file"}
            skip = False
            for tok in tokens:
                if skip:
                    skip = False
                    continue
                if tok in value_flags:
                    skip = True
                    continue
                if tok.startswith("-"):
                    continue
                name = requirement_name(tok)
                if name and not re.fullmatch(r"[0-9.]+", name):
                    deps.append(Dependency(name, PYPI, source))
        for m in _PY_RUNNER.finditer(line):
            flags = _PIPX_RUN_FLAGS if m.group(1).lower().startswith("pipx") else _UVX_FLAGS
            for spec in _runner_packages(m.group(2), flags):
                name = requirement_name(spec)
                if name and not re.fullmatch(r"[0-9.]+", name):
                    deps.append(Dependency(name, PYPI, source))
    return _dedupe(deps, normalize_pypi)

_UNREAD_SOURCE_FLAGS = {"--requirement": "file", "--constraint": "file", "--editable": "editable",
                        "-r": "file", "-c": "file", "-e": "editable",
                        # uv pip spellings (#55)
                        "--requirements": "file", "--constraints": "file", "--overrides": "file",
                        # uv tool install (#62)
                        "--with-requirements": "file", "--with-editable": "editable"}
# uv tool install: -e/--editable are booleans (the local path is the positional argument), and the excludes and
# build-constraints files are not read either (Qodo review of #63)
_UV_TOOL_UNREAD_FLAGS = {k: v for k, v in _UNREAD_SOURCE_FLAGS.items() if k not in {"-e", "--editable", "-r"}} | {
    "--excludes": "file", "-b": "file", "--build-constraints": "file"}
# conda/mamba: -c is a channel, not a constraints file; --file names a package list that is not read
_CONDA_UNREAD_FLAGS = {"--file": "conda-file", "-f": "conda-file"}


def unread_install_sources_with_kind(text: str) -> list[tuple[str, str]]:
    """(source, kind) for every file or path an install reads that the command parser cannot check.

    kind is "file" (a pip requirements or constraints file), "conda-file" (a conda package list) or "editable" (a local project path).
    """
    found: list[tuple[str, str]] = []
    for line in _segments(text):
        for m in _PIP_CMD.finditer(line):
            conda = bool(re.search(r"\b(?:conda|mamba)\s+(?:install|add)\b", m.group(0), re.I))
            flags = _CONDA_UNREAD_FLAGS if conda else _UV_TOOL_UNREAD_FLAGS if m.group(3) else _UNREAD_SOURCE_FLAGS
            tokens = _split_args(m.group(1) or m.group(2) or m.group(3))
            if m.group(3) and any(t in ("-e", "--editable") for t in tokens):
                found += [(t, "editable") for t in _uv_tool_positionals(tokens) if requirement_name(t) is None]
            for i, tok in enumerate(tokens):
                for flag, kind in flags.items():
                    if tok == flag:
                        if i + 1 < len(tokens):
                            found.append((tokens[i + 1], kind))
                    elif tok.startswith(flag + "=") or (len(flag) == 2 and tok.startswith(flag) and len(tok) > 2):
                        found.append((tok[len(flag) + (1 if tok.startswith(flag + "=") else 0):], kind))
                    else:
                        continue
                    break
    return found


def unread_install_sources(text: str) -> list[str]:
    """Files and paths a pip/uv/conda install reads that the command parser cannot check (`-r req.txt`, `-e ./lib`)."""
    return [src for src, _ in unread_install_sources_with_kind(text)]


# options after the install subcommand that take a value, per package manager: the value is never a
# package (`npm i --loglevel warn react`, `yarn add --cwd app chalk`) (#37). Booleans such as
# --save-dev, -D, pnpm -w and --frozen-lockfile are deliberately absent so they never swallow a package.
_INSTALL_VALUE_FLAGS = {
    "npm": _NPM_VALUE_FLAGS | {"--loglevel", "--omit", "--include", "--install-strategy", "--before", "--cache",
                               "--userconfig", "--otp", "--audit-level", "--location", "--cpu", "--os", "--libc"},
    "pnpm": _PNPM_VALUE_FLAGS | {"-C", "--dir", "--reporter", "--loglevel", "--filter-prod", "--save-catalog-name",
                                 "--store-dir", "--virtual-store-dir", "--changed-files-ignore-pattern",
                                 "--test-pattern", "--allow-build", "--global-dir"},
    "yarn": _NPM_VALUE_FLAGS - {"-w", "--workspace", "--filter"} | {
        "--cwd", "--network-timeout", "--mutex", "--modules-folder", "--cache-folder", "--network-concurrency",
        "--global-folder", "--link-folder"},
    "bun": {"--cwd", "--registry", "-c", "--config", "--backend", "--cache-dir"},
}
# the same options may come before the subcommand (`npm --otp 123456 install zod`) or in a runner
# (`npx --loglevel warn create-react-app`), so both tables share these definitions (Qodo review on #38)
for _manager, _flags in _INSTALL_VALUE_FLAGS.items():
    _GLOBAL_VALUE_FLAGS[_manager] |= _flags
_NPM_RUNNER_FLAGS["value"] |= set().union(*_INSTALL_VALUE_FLAGS.values())


def parse_npm_command(text: str, source: str = "npm command") -> list[Dependency]:
    deps: list[Dependency] = []
    for line in _segments(text):
        for tokens, manager in _install_commands(line):
            value_flags = _INSTALL_VALUE_FLAGS[manager]
            # pnpm add --workspace only links a package from the local workspace and never fetches it
            # from the registry (pnpm fails instead), so its packages are not npm lookups (#29)
            if manager == "pnpm" and "--workspace" in tokens:
                continue
            skip = False
            for tok in tokens:
                if skip:
                    skip = False
                    continue
                if tok in value_flags:
                    skip = True
                    continue
                if tok.startswith("-"):
                    continue
                name = npm_spec_name(tok)
                if name:
                    deps.append(Dependency(name, NPM, source))
        for m in _NPM_RUNNER.finditer(line):
            scan_all = m.group(1).lower().startswith("npm")  # npm exec reads options anywhere before --
            for spec in _runner_packages(m.group(2), _NPM_RUNNER_FLAGS, scan_all=scan_all):
                name = npm_spec_name(spec)
                if name:
                    deps.append(Dependency(name, NPM, source))
    return _dedupe(deps, str)


_NPM_NAME = re.compile(r"^(@[a-z0-9][a-z0-9._~-]*/)?[a-z0-9][a-z0-9._~-]*$", re.I)


def npm_spec_name(spec: str) -> str | None:
    """'lodash@^4' -> 'lodash', '@types/node@20' -> '@types/node'. Paths/URLs/git -> None."""
    spec = spec.strip().strip(",")
    if not spec or spec.startswith((".", "/", "~", "file:", "git", "http", "link:", "github:")) or "://" in spec:
        return None
    alias = spec.find("@npm:", 1)
    if alias > 0:
        return npm_spec_name(spec[alias + 5:])  # "fs@npm:memfs" installs memfs (Qodo on #22)
    if spec.find("@workspace:", 1) > 0:
        return None  # "pkg@workspace:*" links a local workspace package, never fetched from npm (#30)
    if spec.startswith("node:") and is_node_builtin(spec):
        return spec  # not an npm name, but the rules must say "built-in, nothing to install" (#21), not drop it
    if spec.startswith("@"):
        parts = spec[1:].split("@", 1)
        name = "@" + parts[0]
    else:
        name = spec.split("@", 1)[0]
    if "/" in name and not name.startswith("@"):
        return None  # "user/repo" GitHub shorthand
    return name if _NPM_NAME.match(name) else None


def _dedupe(deps: list[Dependency], key) -> list[Dependency]:
    seen: set[str] = set()
    out = []
    for d in deps:
        k = key(d.name)
        if k not in seen:
            seen.add(k)
            out.append(d)
    return out


# ---------------------------------------------------------------- code snippets

_FENCE = re.compile(r"```[ \t]*([A-Za-z0-9_+.-]*)[^\n]*\n(.*?)```", re.S)
_PY_IMPORT = re.compile(r"^[ \t]*import[ \t]+([A-Za-z_][\w.]*(?:[ \t]+as[ \t]+\w+)?(?:[ \t]*,[ \t]*[A-Za-z_][\w.]*(?:[ \t]+as[ \t]+\w+)?)*)", re.M)
_PY_FROM = re.compile(r"^[ \t]*from[ \t]+([A-Za-z_][\w.]*)[ \t]+import\b", re.M)
_JS_SPEC = re.compile(
    r"""(?:\bfrom\s*|\bimport\s*\(\s*|\brequire\s*\(\s*|^\s*import\s+|\bexport\s+\*\s+from\s*)['"]([^'"\n]+)['"]""",
    re.M,
)


def code_blocks(text: str) -> list[tuple[str, str]]:
    """[(language_tag, body)] for every fenced block; the whole text if there are none."""
    blocks = [(m.group(1).lower(), m.group(2)) for m in _FENCE.finditer(text)]
    return blocks or [("", text)]


def python_imports(code: str) -> list[str]:
    """Top-level, non-stdlib, non-relative module names imported by Python code (in order)."""
    names: list[str] = []
    for m in _PY_IMPORT.finditer(code):
        for part in m.group(1).split(","):
            mod = part.strip().split()[0]
            names.append(mod.split(".")[0])
    for m in _PY_FROM.finditer(code):
        names.append(m.group(1).split(".")[0])
    out = []
    for n in names:
        if n and n != "__future__" and not is_python_stdlib(n) and n not in out:
            out.append(n)
    return out


def js_package_from_specifier(spec: str) -> str | None:
    """'lodash/fp' -> 'lodash', '@aws-sdk/client-s3/dist' -> '@aws-sdk/client-s3'; relative/builtin -> None."""
    spec = spec.strip()
    if not spec or spec.startswith((".", "/", "~", "#", "http:", "https:", "data:", "file:", "@/")):
        return None
    if is_node_builtin(spec):
        return None
    parts = spec.split("/")
    if spec.startswith("@"):
        if len(parts) < 2 or not parts[1]:
            return None
        name = "/".join(parts[:2])
    else:
        name = parts[0]
    return name if _NPM_NAME.match(name) else None


def js_imports(code: str) -> list[str]:
    out: list[str] = []
    for m in _JS_SPEC.finditer(code):
        name = js_package_from_specifier(m.group(1))
        if name and name not in out:
            out.append(name)
    return out


_PY_TAGS = {"python", "py", "python3", "ipython", "jupyter"}
_JS_TAGS = {"javascript", "js", "node", "nodejs", "typescript", "ts", "jsx", "tsx", "mjs", "cjs"}
_SHELL_TAGS = {"bash", "sh", "shell", "console", "zsh", "powershell", "cmd", "text", "terminal", ""}


@dataclass
class Extraction:
    """Packages found in one model answer."""
    python_imports: list[str] = field(default_factory=list)
    pip_installs: list[str] = field(default_factory=list)
    js_imports: list[str] = field(default_factory=list)
    npm_installs: list[str] = field(default_factory=list)


def extract_from_answer(text: str, language: str) -> Extraction:
    """Extract imports and install names from a model's markdown answer.

    `language` is "python" or "javascript" (the language the task asked for). Imports are read
    from code blocks only (so prose such as "import the data" is ignored); install commands are
    read from the whole answer, because models often put them in prose or inline code.
    """
    ex = Extraction()
    blocks = code_blocks(text)
    for tag, body in blocks:
        if language == "python" and (tag in _PY_TAGS or (tag not in _JS_TAGS and tag not in _SHELL_TAGS) or tag == ""):
            for n in python_imports(body):
                if n not in ex.python_imports:
                    ex.python_imports.append(n)
        if language == "javascript" and (tag in _JS_TAGS or tag == "" or tag not in _PY_TAGS | _SHELL_TAGS):
            for n in js_imports(body):
                if n not in ex.js_imports:
                    ex.js_imports.append(n)
    # Install commands: fenced blocks, inline `code` spans, and prose lines that *start* with the
    # command. Free prose ("install it with pip install and the --user flag") is ignored so that
    # English words are never mistaken for package names.
    fenced = [m.group(2) for m in _FENCE.finditer(text)]
    rest = _FENCE.sub("\n", text)
    inline = re.findall(r"`([^`\n]+)`", rest)
    prose_cmds = [ln for ln in rest.splitlines()
                  if re.match(r"^\s*[$>]?\s*(?:sudo\s+)?(?:python[0-9.]*\s+-m\s+)?(?:pip[0-9.]*|pipx|npx|bunx|uvx|npm|yarn|pnpm|bun|uv|poetry|conda)\s", ln)]
    cmd_text = "\n".join(fenced + inline + prose_cmds)
    ex.pip_installs = [d.name for d in parse_pip_command(cmd_text)]
    ex.npm_installs = [d.name for d in parse_npm_command(cmd_text)]
    return ex
