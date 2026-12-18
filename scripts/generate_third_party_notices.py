#!/usr/bin/env python3
"""Write THIRD_PARTY_NOTICES from a staged CPython prefix.

    python3 scripts/generate_third_party_notices.py PREFIX TEMPLATE OUTPUT

PREFIX is the bundled interpreter (Contents/Resources/python). TEMPLATE is
the repository notice; everything before "Python packages" is kept, including
the Sparkle license. Package blocks are the license files in the staged
site-packages, including pip. The vmbridge distribution is omitted. CPython's
LICENSE.txt, OpenSSL (read from cryptography's native module), and the
macOS python-build-standalone libraries in LICENSES/cpython-runtime are appended.

The command exits 1 when a shipped distribution has no license file, when a
vendored interpreter-library license is missing or empty, or when a license
identifier is copyleft. Version suffixes count (GPLv3, GPLv2+, LGPLv2+,
LGPLv3, MPL2.0). An SPDX OR expression is copyleft only when every
alternative is copyleft: MIT OR GPL-2.0-only is not, because a permissive
alternative is listed. AND is copyleft when any term is. License bodies are
not scanned.

`uv python install 3.12` stays unpinned. LICENSES/cpython-runtime/manifest.json
is a reference snapshot of tag 20261026, not a pin. When the staged prefix
has a BUILD tag, runtime blocks are generated from that prefix: its pip
version, and downloads.json when the prefix includes one. A newer tag
succeeds. The command exits 1 when the written notice disagrees with that
prefix, or when required prefix metadata is missing (pip, a BUILD tag beside
downloads.json, or a pin inside a downloads.json that is present). A prefix
with no BUILD file is a unit-test fixture and is not checked.
"""

from __future__ import annotations

import email
import json
import re
import sys
from pathlib import Path

_MARKER = "\nPython packages\n"
_SKIP_NAMES = {"vmbridge"}
_LICENSE_NAMES = ("license", "licence", "copying", "notice", "authors", "copyright")
_OPENSSL = re.compile(rb"OpenSSL \d+\.\d+\.\d+[a-z]?")
# Word characters do not bound GPLv3, GPLv2+, LGPLv2+, LGPLv3, or MPL2.0.
# AGPL and LGPL are listed before GPL so the longer token wins at that position.
# Longer tokens come first (EUPL before EPL, CDDL before CPL).
# Version suffixes and a trailing plus match: GPLv3, GPLv2+, EPL-2.0, CDDL-1.0.
_COPYLEFT = re.compile(
    r"(?i)(?<![A-Za-z])(?:AGPL|LGPL|EUPL|CDDL|CPL|EPL|GPL|MPL|OSL)"
    r"(?:v?\d+(?:\.\d+)*)?\+?(?![A-Za-z])"
    r"|GNU General Public|GNU Lesser|Mozilla Public License"
    r"|Eclipse Public|Common Development and Distribution"
)
# downloads.json keys for the libraries both macOS targets link, and the notice name.
_MACOS_DOWNLOADS = (
    ("bzip2", "bzip2"),
    ("expat", "expat"),
    ("libffi", "libffi"),
    ("mpdecimal", "mpdecimal"),
    ("openssl-3.5", "OpenSSL"),
    ("sqlite", "SQLite"),
    ("tcl", "Tcl"),
    ("tk", "Tk"),
    ("uuid", "libuuid"),
    ("xz", "xz"),
    ("zstd", "zstd"),
)
_READLINE = re.compile(rb"GNU Readline|libreadline")
_FORBIDDEN_BINARY = ("libreadline", "libncurses", "libedit", "libdb-")
_RUNTIME_DIR = Path(__file__).resolve().parents[1] / "LICENSES" / "cpython-runtime"
# Lockfile packages that are not installed into the macOS app.
_NOT_SHIPPED = {"vmbridge", "coverage", "colorama", "pywin32", "exceptiongroup", "httpx2-jsfetch"}
_NOTICE_NAMES = {
    "pydantic-core": "pydantic_core",
    "pyjwt": "PyJWT",
    "typing-extensions": "typing_extensions",
}


class NoticeError(Exception):
    """One or more shipped components have no usable license, or are copyleft."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("\n".join(problems))


def generate(prefix: Path, template: Path) -> str:
    preamble = _preamble(template.read_text(encoding="utf-8"))
    problems: list[str] = []
    blocks: list[str] = []
    for dist in _distributions(prefix):
        block, issues = _package_block(dist)
        problems.extend(issues)
        if block:
            blocks.append(block)
    runtime, issues = _runtime_blocks(prefix)
    problems.extend(issues)
    blocks.extend(runtime)
    libraries, issues = _vendored_library_blocks(prefix)
    problems.extend(issues)
    blocks.extend(libraries)
    extra, issues = _prefix_license_files(prefix)
    problems.extend(issues)
    blocks.extend(extra)
    problems.extend(_unexpected_native_libraries(prefix))
    problems.extend(_python_json_licenses(prefix))
    body = "\n\n".join(block for block in blocks if block)
    text = preamble + body + ("\n" if body else "")
    problems.extend(_prefix_metadata_problems(prefix, text))
    if problems:
        raise NoticeError(problems)
    return text


def macos_runtime_packages(lock_text: str) -> list[tuple[str, str]]:
    """Name and version of each lockfile package the macOS app installs.

    Dev tools, Windows-only packages, and the Python 3.10-only rpds-py pin are
    omitted. The bundled CPython is 3.12, so markers for older Pythons do not
    apply. pip is not in the lockfile; the interpreter ships it separately.
    """

    found: list[tuple[str, str]] = []
    name = ""
    version = ""
    for line in lock_text.splitlines():
        if line.startswith("[[package]]"):
            if name and version:
                found.append((name, version))
            name, version = "", ""
            continue
        if line.startswith("name = "):
            name = line.split("=", 1)[1].strip().strip('"')
        elif line.startswith("version = ") and not version:
            version = line.split("=", 1)[1].strip().strip('"')
    if name and version:
        found.append((name, version))
    selected: list[tuple[str, str]] = []
    for package, package_version in found:
        if package in _NOT_SHIPPED:
            continue
        if package == "rpds-py" and package_version == "0.30.0":
            continue
        selected.append((package, package_version))
    return selected


def notice_heading(name: str, version: str) -> str:
    """Heading the committed notices use for a lockfile package."""

    return f"{_NOTICE_NAMES.get(name, name)} {version}"


def _preamble(template: str) -> str:
    head, marker, _rest = template.partition(_MARKER)
    if not marker:
        head = template.rstrip() + "\n\n"
    else:
        head = head + _MARKER
    intro = (
        "---------------\n"
        "\n"
        "Each block is the license file shipped in that distribution's dist-info.\n"
        "A bundled copy inside the macOS app does not change the license.\n"
        "pip is included: the bundled CPython ships it, and the version below is the one in this build.\n"
        "The vmbridge distribution is this product, so it is omitted.\n"
        "The interpreter and libraries linked into native modules follow the packages.\n"
        "A distribution with no license file fails this script.\n"
        "\n"
    )
    return head + intro


def _distributions(prefix: Path) -> list[Path]:
    found: list[Path] = []
    if not prefix.is_dir():
        return found
    for path in prefix.rglob("*.dist-info"):
        if path.is_dir():
            found.append(path)
    return sorted(found, key=lambda path: _identity(path)[0].lower())


def _identity(dist: Path) -> tuple[str, str]:
    meta = dist / "METADATA"
    name, version = "", ""
    if meta.is_file():
        message = email.message_from_string(meta.read_text(encoding="utf-8", errors="replace"))
        name = (message.get("Name") or "").strip()
        version = (message.get("Version") or "").strip()
    if not name or not version:
        stem = dist.name[: -len(".dist-info")]
        parsed = stem.rsplit("-", 1)
        if not name and parsed:
            name = parsed[0]
        if not version and len(parsed) == 2:
            version = parsed[1]
    return name or dist.name, version or "unknown"


def _package_block(dist: Path) -> tuple[str, list[str]]:
    name, version = _identity(dist)
    if name.lower() in _SKIP_NAMES:
        return "", []
    files = _license_files(dist)
    identifier = _license_identifier(dist)
    heading = f"{name} {version}".rstrip()
    problems: list[str] = []
    if _is_copyleft(identifier):
        problems.append(f"{heading}: copyleft license identifier {identifier}")
    if not files:
        problems.append(f"{heading}: no license file in {dist}")
        return "", problems
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
        if not text:
            problems.append(f"{heading}: empty license file {path.name}")
    if problems:
        return "", problems
    lines = [heading, "-" * len(heading), f"License identifier: {identifier}", ""]
    for path in files:
        lines.append(f"--- {path.name} ---")
        lines.append(path.read_text(encoding="utf-8", errors="replace").rstrip("\n"))
        lines.append("")
    return "\n".join(lines).rstrip("\n"), []


def _license_files(dist: Path) -> list[Path]:
    found: list[Path] = []
    for path in sorted(dist.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(dist).as_posix().lower()
        if relative.startswith("licenses/") or path.name.lower().startswith(_LICENSE_NAMES):
            if path.suffix.lower() in {".pyc", ".so", ".exe"}:
                continue
            found.append(path)
    return found


def _license_identifier(dist: Path) -> str:
    meta = dist / "METADATA"
    if not meta.is_file():
        return "see license text"
    message = email.message_from_string(meta.read_text(encoding="utf-8", errors="replace"))
    expression = (message.get("License-Expression") or message.get("License") or "").strip()
    if expression and expression.upper() != "UNKNOWN":
        return expression
    for value in message.get_all("Classifier") or []:
        if "License ::" in value:
            return value.split("::")[-1].strip()
    return "see license text"


def _unwrap(expr: str) -> str:
    """Remove one pair of parentheses that wraps the whole expression."""

    if not (expr.startswith("(") and expr.endswith(")")):
        return expr
    depth = 0
    for index, char in enumerate(expr):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0 and index != len(expr) - 1:
                return expr
    if depth == 0:
        return expr[1:-1].strip()
    return expr


def _split_top(expr: str, operator: str) -> list[str]:
    """Split on SPDX OR or AND, ignoring that operator inside parentheses."""

    parts: list[str] = []
    depth = 0
    start = 0
    token = f" {operator} "
    index = 0
    while index < len(expr):
        char = expr[index]
        if char == "(":
            depth += 1
            index += 1
            continue
        if char == ")":
            depth = max(0, depth - 1)
            index += 1
            continue
        if depth == 0 and expr[index : index + len(token)].upper() == token:
            parts.append(expr[start:index].strip())
            index += len(token)
            start = index
            continue
        index += 1
    parts.append(expr[start:].strip())
    return [part for part in parts if part]


# The license name contains the word "and". That word is not the SPDX AND operator.
_CDDL_NAME = re.compile(r"(?i)Common Development and Distribution(?: License)?")


def _is_copyleft(identifier: str) -> bool:
    """True when shipping under this identifier would take on a copyleft term.

    An OR expression is flagged only when every alternative is copyleft.
    MIT OR GPL-2.0-only is not flagged: a permissive alternative is listed.
    An AND expression is flagged when any term is copyleft. GPLv3, GPLv2+,
    LGPLv2+, LGPLv3, MPL2.0, EPL-2.0, and CDDL-1.0 match, as do the long
    names Eclipse Public and Common Development and Distribution. License
    file bodies are not scanned.
    """

    expr = _CDDL_NAME.sub("CDDL", identifier.strip())
    if not expr or expr.lower() == "see license text":
        return False
    unwrapped = _unwrap(expr)
    if unwrapped != expr:
        return _is_copyleft(unwrapped)
    or_parts = _split_top(expr, "OR")
    if len(or_parts) > 1:
        return all(_is_copyleft(part) for part in or_parts)
    and_parts = _split_top(expr, "AND")
    if len(and_parts) > 1:
        return any(_is_copyleft(part) for part in and_parts)
    return bool(_COPYLEFT.search(expr))


def _runtime_blocks(prefix: Path) -> tuple[list[str], list[str]]:
    blocks: list[str] = []
    problems: list[str] = []
    licenses = sorted(prefix.glob("lib/python*/LICENSE.txt"))
    if not licenses:
        licenses = sorted(prefix.glob("lib/python*/LICENSE"))
    if not licenses:
        problems.append("CPython: LICENSE.txt is not in the staged prefix")
    for path in licenses:
        version = path.parent.name.removeprefix("python")
        heading = f"CPython {version}".rstrip()
        text = path.read_text(encoding="utf-8", errors="replace").strip()
        if not text:
            problems.append(f"{heading}: LICENSE.txt is empty")
            continue
        blocks.append(
            "\n".join(
                (
                    heading,
                    "-" * len(heading),
                    "License identifier: PSF-2.0",
                    "",
                    "The bundled interpreter. The text below is "
                    f"python/lib/{path.parent.name}/{path.name} in the app.",
                    "",
                    f"--- {path.name} ---",
                    path.read_text(encoding="utf-8", errors="replace").rstrip("\n"),
                )
            )
        )
    versions = _openssl_versions(prefix)
    heading = "OpenSSL (linked inside cryptography)"
    if versions:
        found = ", ".join(versions)
        detail = f"cryptography's native module contains the version string {found}."
    else:
        detail = (
            "cryptography's native module statically links OpenSSL. "
            "This prefix had no OpenSSL version string to record."
        )
    blocks.append(
        "\n".join(
            (
                heading,
                "-" * len(heading),
                "License identifier: Apache-2.0",
                "",
                detail,
                "OpenSSL 3 and later are under the Apache License, Version 2.0.",
                "The CPython runtime's own OpenSSL text is the OpenSSL block in the",
                "interpreter libraries below. That copy is separate from this one.",
                "cryptography's wheel also ships LICENSE.APACHE next to its code.",
            )
        )
    )
    return blocks, problems


def _openssl_versions(prefix: Path) -> list[str]:
    found: set[str] = set()
    for path in prefix.rglob("*"):
        if not path.is_file() or "cryptography" not in path.as_posix():
            continue
        if path.suffix not in {".so", ".dylib"} and "abi3" not in path.name:
            continue
        data = _read_native(path)
        if data is None:
            continue
        for match in _OPENSSL.findall(data):
            found.add(match.decode("ascii"))
    return sorted(found)


def _read_native(path: Path) -> bytes | None:
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size > 80_000_000:
        return None
    try:
        return path.read_bytes()
    except OSError:
        return None


def _load_snapshot() -> tuple[dict | None, list[str]]:
    manifest = _RUNTIME_DIR / "manifest.json"
    if not manifest.is_file():
        return None, [f"missing interpreter license manifest: {manifest}"]
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return None, [f"interpreter license manifest is not JSON: {exc}"]
    if not isinstance(data, dict):
        return None, ["interpreter license manifest must name a pbs_tag and a libraries list"]
    tag = str(data.get("pbs_tag") or "").strip()
    libraries = data.get("libraries")
    pip = str(data.get("pip") or "").strip()
    if not tag or not pip or not isinstance(libraries, list) or not libraries:
        return None, ["interpreter license manifest is missing pbs_tag, pip, or libraries"]
    return data, []


def _download_version(entry: dict) -> str:
    """Notice version for one downloads.json row.

    SQLite publishes actual_version 3.53.1.0 for autoconf 3530100. The notice
    uses 3.53.1. A trailing .0 is dropped only when four numeric parts remain.
    """

    actual = str(entry.get("actual_version") or "").strip()
    version = str(entry.get("version") or "").strip()
    if actual:
        parts = actual.split(".")
        if len(parts) == 4 and parts[-1] == "0":
            return ".".join(parts[:3])
        return actual
    return version


def _library_heading(entry: dict) -> str:
    name = str(entry.get("name") or "").strip()
    version = str(entry.get("version") or "").strip()
    return str(entry.get("heading") or f"{name} {version}").strip()


def _prefix_build_tag(prefix: Path) -> str | None:
    path = prefix / "BUILD"
    if not path.is_file():
        return None
    tag = path.read_text(encoding="utf-8", errors="replace").strip()
    return tag or None


def _prefix_pip_version(prefix: Path) -> str | None:
    for dist in _distributions(prefix):
        name, version = _identity(dist)
        if name.lower() == "pip" and version and version != "unknown":
            return version
    return None


def _prefix_downloads(prefix: Path) -> tuple[dict | None, str | None]:
    path = prefix / "downloads.json"
    if not path.is_file():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return None, f"staged prefix downloads.json is not JSON: {exc}"
    if not isinstance(data, dict):
        return None, "staged prefix downloads.json is not an object"
    return data, None


def _snapshot_by_name(snapshot: dict) -> dict[str, dict]:
    found: dict[str, dict] = {}
    for entry in snapshot.get("libraries") or []:
        if isinstance(entry, dict) and entry.get("name"):
            found[str(entry["name"])] = entry
    return found


def _heading_from_pin(name: str, version: str, autoconf: str) -> str:
    if name == "OpenSSL":
        return f"OpenSSL {version} (CPython runtime)"
    if name == "SQLite" and autoconf:
        return f"SQLite {version} (autoconf {autoconf})"
    return f"{name} {version}"


def _versions_from_downloads(data: dict) -> tuple[dict[str, dict[str, str]], list[str]]:
    versions: dict[str, dict[str, str]] = {}
    problems: list[str] = []
    for key, name in _MACOS_DOWNLOADS:
        row = data.get(key)
        if not isinstance(row, dict):
            problems.append(f"staged prefix downloads.json has no {key} pin")
            continue
        version = _download_version(row)
        if not version:
            problems.append(f"staged prefix downloads.json {key} has no version")
            continue
        autoconf = ""
        if row.get("actual_version"):
            autoconf = str(row.get("version") or "").strip()
        versions[name] = {"version": version, "autoconf": autoconf}
    return versions, problems


def _library_rows(snapshot: dict, versions: dict[str, dict[str, str]] | None, source: str) -> tuple[list[dict], list[str]]:
    """Rows to emit. License files stay the vendored copies. Versions follow the prefix."""

    problems: list[str] = []
    by_name = _snapshot_by_name(snapshot)
    rows: list[dict] = []
    names = list(versions) if versions is not None else [str(entry.get("name") or "") for entry in snapshot["libraries"]]
    for name in names:
        entry = by_name.get(name)
        if entry is None:
            problems.append(f"{name}: no vendored license row for a prefix library")
            continue
        identifier = str(entry.get("license") or "").strip()
        filename = str(entry.get("file") or "").strip()
        if source == "downloads":
            pin = versions[name] if versions else {}
            version = pin.get("version", "")
            heading = _heading_from_pin(name, version, pin.get("autoconf", ""))
        elif source == "snapshot-tag":
            version = str(entry.get("version") or "").strip()
            heading = _library_heading(entry)
        else:
            version = ""
            heading = f"{name} (version not in the staged prefix)"
        if not identifier or not filename or not heading:
            problems.append(f"interpreter license row is incomplete: {entry!r}")
            continue
        rows.append(
            {
                "name": name,
                "version": version,
                "license": identifier,
                "file": filename,
                "heading": heading,
            }
        )
    return rows, problems


def _runtime_plan(prefix: Path) -> tuple[dict | None, list[str]]:
    """What the notice must say about this prefix.

    None means the prefix is a unit-test fixture with no PBS metadata.
    A newer BUILD tag is a plan, not an error. downloads.json is optional
    because the stripped install ships BUILD and pip and does not ship it.
    """

    tag = _prefix_build_tag(prefix)
    downloads, error = _prefix_downloads(prefix)
    if tag is None and downloads is None and error is None:
        return None, []
    if error:
        return None, [error]
    problems: list[str] = []
    if tag is None:
        problems.append("staged prefix downloads.json has no BUILD tag beside it")
    pip = _prefix_pip_version(prefix)
    if pip is None:
        problems.append("staged prefix is missing pip, which the interpreter ships")
    snapshot, issues = _load_snapshot()
    problems.extend(issues)
    if problems or snapshot is None or tag is None or pip is None:
        return None, problems
    if downloads is not None:
        versions, issues = _versions_from_downloads(downloads)
        problems.extend(issues)
        rows, issues = _library_rows(snapshot, versions, "downloads")
        problems.extend(issues)
        if problems:
            return None, problems
        return {"tag": tag, "pip": pip, "libraries": rows, "source": "downloads"}, []
    if tag == str(snapshot["pbs_tag"]):
        rows, issues = _library_rows(snapshot, None, "snapshot-tag")
        problems.extend(issues)
        if problems:
            return None, problems
        return {"tag": tag, "pip": pip, "libraries": rows, "source": "snapshot-tag"}, []
    rows, issues = _library_rows(snapshot, None, "unversioned")
    problems.extend(issues)
    if problems:
        return None, problems
    return {"tag": tag, "pip": pip, "libraries": rows, "source": "unversioned"}, []


def _has_heading(notice: str, heading: str) -> bool:
    """True when heading is a section heading: its own line, underlined with dashes.

    Prose in the template preamble may name the reference snapshot versions.
    Only an emitted section counts as the notice recording that version.
    """

    pattern = r"(?m)^" + re.escape(heading) + r"[ \t]*\n-{3,}[ \t]*$"
    return re.search(pattern, notice) is not None


def _prefix_metadata_problems(prefix: Path, notice: str) -> list[str]:
    """Fail when the written notice disagrees with the prefix, or metadata is missing.

    The committed manifest is not the source of the versions. A newer tag
    passes when the notice records that prefix.
    """

    plan, problems = _runtime_plan(prefix)
    if problems:
        return problems
    if plan is None:
        return []
    missing: list[str] = []
    pip = str(plan["pip"])
    tag = str(plan["tag"])
    if f"pip {pip}" not in notice:
        missing.append(f"notice does not record pip {pip} from the staged prefix")
    if f"tag {tag}" not in notice:
        missing.append(f"notice does not record python-build-standalone tag {tag} from the staged prefix")
    for row in plan["libraries"]:
        heading = str(row["heading"])
        if heading not in notice:
            missing.append(f"notice does not record {heading} from the staged prefix")
    if plan["source"] == "unversioned":
        snapshot, _issues = _load_snapshot()
        if snapshot is not None:
            for entry in snapshot.get("libraries") or []:
                if not isinstance(entry, dict):
                    continue
                stale = _library_heading(entry)
                if stale and _has_heading(notice, stale):
                    missing.append(
                        f"notice records {stale} but staged prefix tag {tag} "
                        "did not include that version"
                    )
    elif plan["source"] == "downloads":
        snapshot, _issues = _load_snapshot()
        if snapshot is not None:
            for entry in snapshot.get("libraries") or []:
                if not isinstance(entry, dict):
                    continue
                stale = _library_heading(entry)
                live = next(
                    (str(row["heading"]) for row in plan["libraries"] if row["name"] == entry.get("name")),
                    "",
                )
                if stale and live and stale != live and _has_heading(notice, stale):
                    missing.append(
                        f"notice records snapshot heading {stale} "
                        f"instead of only {live} from the staged prefix"
                    )
    return missing


def _library_blurb(tag: str, source: str) -> tuple[str, ...]:
    if source == "downloads":
        origin = (
            "Versions are that prefix's downloads.json pins for the macOS link list.",
            "The committed manifest is only the tag 20261026 reference snapshot.",
        )
    elif source == "snapshot-tag":
        origin = (
            "The stripped prefix ships BUILD and pip and does not ship downloads.json.",
            "These versions are the reference snapshot for this same tag.",
        )
    else:
        origin = (
            "That install did not include downloads.json, so the linked versions",
            "are not recorded here. The license text is the vendored copy.",
        )
    return (
        "Linked into the macOS CPython from python-build-standalone",
        f"tag {tag} (aarch64-apple-darwin and x86_64-apple-darwin).",
        *origin,
        "Build-only tools (autoconf, m4, pkgconf) are not shipped.",
        "GNU readline is not linked. libedit, ncurses, and zlib are Linux-target",
        "libraries and are not in the macOS link list.",
    )


def _emit_library_blocks(tag: str, source: str, rows: list[dict]) -> tuple[list[str], list[str]]:
    blocks: list[str] = []
    problems: list[str] = []
    seen: set[str] = set()
    for row in rows:
        heading = str(row["heading"])
        identifier = str(row["license"])
        filename = str(row["file"])
        if _is_copyleft(identifier):
            problems.append(f"{heading}: copyleft license identifier {identifier}")
        path = _RUNTIME_DIR / filename
        if not path.is_file():
            problems.append(f"{heading}: license file is missing: {path}")
            continue
        text = path.read_text(encoding="utf-8", errors="replace").strip()
        if not text:
            problems.append(f"{heading}: license file is empty: {path.name}")
            continue
        if heading in seen:
            problems.append(f"{heading}: duplicate interpreter library heading")
            continue
        seen.add(heading)
        blocks.append(
            "\n".join(
                (
                    heading,
                    "-" * len(heading),
                    f"License identifier: {identifier}",
                    "",
                    *_library_blurb(tag, source),
                    "",
                    f"--- {path.name} ---",
                    text,
                )
            )
        )
    return blocks, problems


def _vendored_library_blocks(prefix: Path) -> tuple[list[str], list[str]]:
    """License texts for the macOS link set, versions taken from the prefix when it has any."""

    plan, problems = _runtime_plan(prefix)
    if problems:
        return [], problems
    if plan is None:
        snapshot, issues = _load_snapshot()
        if snapshot is None:
            return [], issues
        rows, issues = _library_rows(snapshot, None, "snapshot-tag")
        if issues:
            return [], issues
        return _emit_library_blocks(str(snapshot["pbs_tag"]), "snapshot-tag", rows)
    return _emit_library_blocks(str(plan["tag"]), str(plan["source"]), list(plan["libraries"]))


def _prefix_license_files(prefix: Path) -> tuple[list[str], list[str]]:
    """Include license files the interpreter ships outside a Python dist-info.

    Wheel licenses are already copied with their package. An empty file fails
    the build. python-build-standalone's stripped install often omits this
    directory; the vendored copies above still apply.
    """

    blocks: list[str] = []
    problems: list[str] = []
    for path in sorted(prefix.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(prefix)
        parts = [part.lower() for part in relative.parts]
        if "licenses" not in parts:
            continue
        if any(part.endswith(".dist-info") for part in relative.parts):
            continue
        if path.suffix.lower() in {".pyc", ".so", ".exe"}:
            continue
        text = path.read_text(encoding="utf-8", errors="replace").strip()
        if not text:
            problems.append(f"empty license file in the prefix: {relative.as_posix()}")
            continue
        heading = f"Interpreter license file {relative.as_posix()}"
        blocks.append(
            "\n".join(
                (
                    heading,
                    "-" * len(heading),
                    "License identifier: see license text",
                    "",
                    f"--- {path.name} ---",
                    path.read_text(encoding="utf-8", errors="replace").rstrip("\n"),
                )
            )
        )
    return blocks, problems


def _unexpected_native_libraries(prefix: Path) -> list[str]:
    problems: list[str] = []
    for path in prefix.rglob("*"):
        if not path.is_file():
            continue
        if path.suffix.lower() not in {".so", ".dylib"} and ".so." not in path.name:
            continue
        lowered = path.name.lower()
        for marker in _FORBIDDEN_BINARY:
            if marker in lowered:
                problems.append(
                    f"{path.name}: bundled binary is not in the macOS license set ({marker})"
                )
        data = _read_native(path)
        if data and _READLINE.search(data):
            problems.append(f"{path.name}: native module references GNU readline")
    return problems


def _python_json_licenses(prefix: Path) -> list[str]:
    problems: list[str] = []
    for path in prefix.rglob("PYTHON.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            problems.append(f"{path}: could not read PYTHON.json ({exc})")
            continue
        for identifier in _walk_license_ids(payload):
            if _is_copyleft(identifier):
                problems.append(f"PYTHON.json: copyleft license {identifier}")
    return problems


def _walk_license_ids(value: object) -> list[str]:
    found: list[str] = []
    if isinstance(value, dict):
        licenses = value.get("licenses")
        if isinstance(licenses, list):
            for item in licenses:
                if isinstance(item, str):
                    found.append(item)
        for child in value.values():
            found.extend(_walk_license_ids(child))
    elif isinstance(value, list):
        for child in value:
            found.extend(_walk_license_ids(child))
    return found


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print("usage: generate_third_party_notices.py PREFIX TEMPLATE OUTPUT", file=sys.stderr)
        return 2
    prefix, template, output = (Path(argv[1]), Path(argv[2]), Path(argv[3]))
    if not prefix.is_dir():
        print(f"error: prefix is not a directory: {prefix}", file=sys.stderr)
        return 1
    if not template.is_file():
        print(f"error: template is missing: {template}", file=sys.stderr)
        return 1
    try:
        text = generate(prefix, template)
    except NoticeError as exc:
        print("error: a shipped dependency has no license, or is copyleft", file=sys.stderr)
        for problem in exc.problems:
            print(f"error: {problem}", file=sys.stderr)
        return 1
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
