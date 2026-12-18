#!/usr/bin/env python3
"""Keep MCP tool documentation aligned with parallels_mcp.server registration.

Registered tools, parameter names, and defaults come from the live MCP server.
``docs/MCP_TOOLS.md`` is the canonical reference. README.md and the site mcp-tools
page must list the same tool names (no extra stale names, nothing missing).

Usage:
    python scripts/check_docs_tools.py --write   # refresh docs/MCP_TOOLS.md
    python scripts/check_docs_tools.py           # exit 1 on drift
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CANONICAL = ROOT / "docs" / "MCP_TOOLS.md"
README = ROOT / "README.md"
BUILD_SITE = ROOT / "site" / "build_site.py"
SITE_OUT_MCP_MD = ROOT / "site" / "out" / "docs" / "mcp-tools" / "index.md"
SOURCE_REPO = "https://github.com/AlexmChadwick/vmbridge"

SKIP_PARAMS = frozenset({"ctx", "approval", "consent"})


NONE_DEFAULT = "(none)"


def _user_facing(text: str) -> str:
    """Replace typographic dashes and ellipses so user-facing docs stay ASCII."""

    # A cell whose only content is a spaced en dash (U+2013) is an empty value.
    # Write "none", the same word the API tables use for an empty body.
    if text.strip() == "\u2013":
        return "none"

    text = text.replace("https://\u2026", "https://<url>")
    text = text.replace("https://...", "https://<url>")
    text = re.sub(r"\[\[x, y\],\s*(?:\u2026|\.{3})\]", "[[x, y], <point>]", text)
    text = re.sub(r",\s*(?:\u2026|\.{3})(\s*[\]\})])", r", <item>\1", text)
    text = re.sub(
        r'\[\{"host":\s*(?:\u2026|\.{3}),\s*"guest":\s*(?:\u2026|\.{3})\}\]',
        '[{"host": <path>, "guest": <path>}]',
        text,
    )
    text = re.sub(
        r'\[\{"guest":\s*(?:\u2026|\.{3}),\s*"host":\s*(?:\u2026|\.{3})\}\]',
        '[{"guest": <path>, "host": <path>}]',
        text,
    )
    text = text.replace("link\u2026", "link, and similar")
    text = text.replace("link...", "link, and similar")
    text = re.sub(r"(\d)\u2013(\d)", r"\1 to \2", text)
    text = (
        text.replace("\u2014", ", ")
        .replace("\u2015", ", ")
        .replace("\u2013", " to ")
        .replace("\u2012", "-")
    )
    # List and code ellipses are already <point>, <item>, <path>, or <url>.
    # Drop any U+2026 still left. That is a prose ellipsis or a stray mark.
    text = text.replace("\u2026", "")
    text = re.sub(r",\s*,", ", ", text)
    return text


def _tool_description_for_docs(text: str) -> str:
    paragraphs = [_user_facing(part).strip() for part in text.split("\n")]
    return "\n".join(part for part in paragraphs if part)


def _param_description_for_docs(text: str) -> str:
    return _user_facing(text).replace("\n", " ").strip()



TOOL_NAME = re.compile(r"`((?:vm|agent|snapshot)_[a-z0-9_]+)`")


def _default_str(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, list):
        return json.dumps(value)
    return json.dumps(value)


async def registered_tools() -> dict[str, dict[str, Any]]:
    from parallels_mcp.server import mcp

    catalog: dict[str, dict[str, Any]] = {}
    for tool in sorted(await mcp.list_tools(), key=lambda item: item.name):
        schema = tool.input_schema or {}
        props = schema.get("properties", {})
        required = set(schema.get("required", []))
        parameters: dict[str, dict[str, Any]] = {}
        for key, field in sorted(props.items()):
            if key in SKIP_PARAMS:
                continue
            entry: dict[str, Any] = {"required": key in required}
            if "default" in field:
                entry["default"] = field["default"]
            if field.get("description"):
                entry["description"] = str(field["description"]).strip()
            parameters[key] = entry
        catalog[tool.name] = {
            "title": tool.title or tool.name,
            "description": (tool.description or "").strip(),
            "parameters": parameters,
        }
    return catalog


def render_mcp_tools_md(tools: dict[str, dict[str, Any]]) -> str:
    lines = [
        "# MCP tools reference",
        "",
        "This file is generated from ``parallels_mcp.server`` registration. "
        "Do not edit by hand. Refresh it with:",
        "",
        "```bash",
        "python scripts/check_docs_tools.py --write",
        "```",
        "",
        "VMBridge exposes these tools over MCP (stdio on the Mac, HTTP with a VM token inside a guest). "
        "Resolver-filled parameters ``consent`` and ``approval`` are omitted here; clients fill them via MCP elicitation.",
        "",
    ]
    for name, info in sorted(tools.items()):
        lines.append(f"## `{name}`")
        lines.append("")
        lines.append(f"**{_user_facing(info['title'])}**")
        lines.append("")
        for paragraph in _tool_description_for_docs(info["description"]).split("\n"):
            lines.append(paragraph)
        lines.append("")
        params = info["parameters"]
        if not params:
            lines.append("_No parameters._")
            lines.append("")
            continue
        lines.append("| Parameter | Required | Default | Description |")
        lines.append("| --- | --- | --- | --- |")
        for pname, meta in params.items():
            req = "yes" if meta.get("required") else "no"
            default = _default_str(meta["default"]) if "default" in meta else NONE_DEFAULT
            desc = _param_description_for_docs(meta.get("description") or "").replace("|", "\\|")
            lines.append(f"| `{pname}` | {req} | {default} | {desc} |")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def parse_mcp_tools_md(text: str) -> dict[str, dict[str, Any]]:
    """Parse generated MCP_TOOLS.md back into the same shape as registered_tools."""

    tools: dict[str, dict[str, Any]] = {}
    sections = re.split(r"\n## `([^`]+)`\n", text)
    if len(sections) < 2:
        return tools
    # sections[0] is preamble; then name, body, name, body, ...
    it = iter(sections[1:])
    for name, body in zip(it, it):
        title_match = re.search(r"\*\*(.+?)\*\*", body)
        title = title_match.group(1) if title_match else name
        desc_lines: list[str] = []
        in_table = False
        parameters: dict[str, dict[str, Any]] = {}
        for line in body.splitlines():
            if line.startswith("| `") and "Parameter" not in line and not line.startswith("| ---"):
                in_table = True
                cells = [cell.strip() for cell in line.strip("|").split("|")]
                if len(cells) >= 4:
                    pname = cells[0].strip("`")
                    required = cells[1].lower() == "yes"
                    default_raw = cells[2]
                    desc = cells[3]
                    entry: dict[str, Any] = {"required": required}
                    if default_raw != NONE_DEFAULT:
                        try:
                            entry["default"] = json.loads(default_raw)
                        except json.JSONDecodeError:
                            entry["default"] = default_raw.strip('"')
                    if desc:
                        entry["description"] = desc.replace("\\|", "|")
                    parameters[pname] = entry
                continue
            if in_table:
                continue
            if line.startswith("**") or line.startswith("|") or line.startswith("_No parameters"):
                continue
            if line.strip():
                desc_lines.append(line.strip())
        tools[name] = {
            "title": title,
            "description": "\n".join(desc_lines),
            "parameters": parameters,
        }
    return tools


def tool_names_in_text(text: str) -> set[str]:
    return set(TOOL_NAME.findall(text))


def readme_tool_section(text: str) -> str:
    start = text.find("## What agents can do")
    if start < 0:
        return text
    end = text.find("\n## ", start + 1)
    return text[start:end] if end > 0 else text[start:]


def mcp_tools_site_section(text: str) -> str:
    match = re.search(r'"mcp-tools":\s*"""(.*?)"""', text, re.DOTALL)
    return match.group(1) if match else ""


def site_tool_index_md(tool_names: set[str]) -> str:
    """Short public index for site/build_site.py (full reference lives in docs/MCP_TOOLS.md)."""

    groups = [
      ("Discovery", ("vm_list", "vm_status", "agent_status", "vm_log", "vm_doctor", "vm_changelog")),
      (
          "Screen and input",
          (
              "vm_screenshot",
              "vm_read_screen",
              "vm_find_text",
              "vm_wait",
              "vm_click",
              "vm_click_text",
              "vm_mouse",
              "vm_cursor",
              "vm_drag",
              "vm_scroll",
              "vm_type",
              "vm_key",
              "vm_send_keys",
              "vm_act",
              "vm_set_resolution",
          ),
      ),
      (
          "Sign-in and secrets",
          ("vm_sign_in", "vm_set_signin_password", "vm_type_secret"),
      ),
      (
          "Commands and jobs",
          ("vm_run", "vm_exec", "vm_job_status", "vm_job_stop", "vm_job_list", "vm_job_prune"),
      ),
      (
          "Files and clipboard",
          (
              "vm_read_file",
              "vm_write_file",
              "vm_list_dir",
              "vm_copy_to_guest",
              "vm_copy_from_guest",
              "vm_send_to_mac",
              "vm_clipboard",
              "vm_windows",
              "vm_open",
              "vm_find_files",
          ),
      ),
      ("Power", ("vm_start", "vm_stop", "vm_suspend", "vm_resume", "vm_pause", "vm_restart", "vm_wait_ready")),
      (
          "Snapshots and notes",
          ("snapshot_list", "snapshot_create", "snapshot_revert", "snapshot_delete", "agent_notes"),
      ),
      (
          "Manage VMs",
          (
              "vm_create",
              "vm_finish_install",
              "vm_systems",
              "vm_clone",
              "vm_delete",
              "vm_configure",
              "vm_set_headless",
              "vm_set_network_condition",
              "vm_share_folder",
              "vm_unshare_folder",
              "vm_port_forward",
              "vm_install_tools",
              "vm_optimize_windows",
              "vm_run_ephemeral",
          ),
      ),
    ]
    lines = [
      "# MCP tools for a Parallels Desktop VM",
      "",
      "VMBridge speaks MCP. An agent on the Mac starts `vmbridge` over stdio. "
      "An agent inside a VM uses the daemon on the Parallels Shared or Host-Only network, "
      "with a token that works only for that VM.",
      "",
      "The complete reference (every tool, parameter, and default) is in the repository at "
      "[docs/MCP_TOOLS.md](" + f"{SOURCE_REPO}/blob/main/docs/MCP_TOOLS.md" + ").",
      "",
      "## Tool index",
      "",
    ]
    listed: set[str] = set()
    for heading, names in groups:
        lines.append(f"### {heading}")
        lines.append("")
        for name in names:
            listed.add(name)
            lines.append(f"- `{name}`")
        lines.append("")
    extra = sorted(tool_names - listed)
    if extra:
        lines.append("### Also registered")
        lines.append("")
        for name in extra:
            lines.append(f"- `{name}`")
        lines.append("")
    lines.extend(
        [
            "## What it does not do",
            "",
            "- It does not record video of the VM.",
            "- It does not read the guest accessibility tree. On-screen text is OCR.",
            "- It does not rename snapshots. prlctl has no rename.",
            "- It is not a hypervisor. Parallels Desktop runs the VM.",
        ]
    )
    return "\n".join(lines)


def diff_tools(
    label: str,
    documented: dict[str, dict[str, Any]],
    live: dict[str, dict[str, Any]],
) -> list[str]:
    errors: list[str] = []
    doc_names = set(documented)
    live_names = set(live)
    missing = live_names - doc_names
    extra = doc_names - live_names
    if missing:
        errors.append(f"{label}: missing tools: {', '.join(sorted(missing))}")
    if extra:
        errors.append(f"{label}: documented but not registered: {', '.join(sorted(extra))}")
    for name in sorted(doc_names & live_names):
        doc_params = documented[name]["parameters"]
        live_params = live[name]["parameters"]
        if documented[name].get("title") != _user_facing(live[name].get("title") or name):
            errors.append(
                f"{label}: `{name}` title mismatch "
                f"(doc={documented[name].get('title')!r}, live={live[name].get('title')!r})"
            )
        if documented[name].get("description") != _tool_description_for_docs(live[name].get("description") or ""):
            errors.append(f"{label}: `{name}` description drifted")
        for key in sorted(set(doc_params) | set(live_params)):
            if key not in live_params:
                errors.append(f"{label}: `{name}` documents unknown parameter `{key}`")
                continue
            if key not in doc_params:
                errors.append(f"{label}: `{name}` missing documented parameter `{key}`")
                continue
            for field in ("required", "default"):
                if doc_params[key].get(field) != live_params[key].get(field):
                    errors.append(
                        f"{label}: `{name}`.`{key}` {field} mismatch "
                        f"(doc={doc_params[key].get(field)!r}, live={live_params[key].get(field)!r})"
                    )
            doc_desc = doc_params[key].get("description") or ""
            live_desc = _param_description_for_docs(live_params[key].get("description") or "")
            if doc_desc != live_desc:
                errors.append(f"{label}: `{name}`.`{key}` description drifted")
    return errors


def check_name_sets(label: str, documented: set[str], live: set[str]) -> list[str]:
    errors: list[str] = []
    missing = live - documented
    extra = documented - live
    if missing:
        errors.append(f"{label}: missing tool names: {', '.join(sorted(missing))}")
    if extra:
        errors.append(f"{label}: stale tool names: {', '.join(sorted(extra))}")
    return errors


def _rebuild_site_out() -> None:
    import importlib.util

    path = ROOT / "site" / "build_site.py"
    spec = importlib.util.spec_from_file_location("vmbridge_build_site", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    out = ROOT / "site" / "out"
    base = os.environ.get("VMBRIDGE_SITE_URL", module.DEFAULT_BASE)
    gsc = os.environ.get("VMBRIDGE_GSC_VERIFICATION", module.GSC_PLACEHOLDER)
    module.build(out, base, gsc)


def _expected_site_mcp_index() -> str:
    return mcp_tools_site_section(BUILD_SITE.read_text(encoding="utf-8")).strip() + "\n"


async def run_check(write: bool) -> int:
    live = await registered_tools()
    live_names = set(live)

    if write:
        CANONICAL.parent.mkdir(parents=True, exist_ok=True)
        CANONICAL.write_text(render_mcp_tools_md(live), encoding="utf-8")
        # Refresh site mcp-tools blurb in build_site.py
        new_body = site_tool_index_md(live_names)
        text = BUILD_SITE.read_text(encoding="utf-8")
        replaced, count = re.subn(
            r'("mcp-tools":\s*)""".*?"""',
            lambda m: m.group(1) + '"""' + new_body + '"""',
            text,
            count=1,
            flags=re.DOTALL,
        )
        if count != 1:
            print("Could not update site/build_site.py mcp-tools section", file=sys.stderr)
            return 1
        BUILD_SITE.write_text(replaced, encoding="utf-8")
        _rebuild_site_out()

    errors: list[str] = []
    if not CANONICAL.is_file():
        errors.append(f"{CANONICAL} is missing; run with --write")
    else:
        parsed = parse_mcp_tools_md(CANONICAL.read_text(encoding="utf-8"))
        errors.extend(diff_tools("docs/MCP_TOOLS.md", parsed, live))

    readme_names = tool_names_in_text(readme_tool_section(README.read_text(encoding="utf-8")))
    errors.extend(check_name_sets("README.md (What agents can do)", readme_names, live_names))

    site_names = tool_names_in_text(mcp_tools_site_section(BUILD_SITE.read_text(encoding="utf-8")))
    errors.extend(check_name_sets("site/build_site.py mcp-tools", site_names, live_names))

    if not SITE_OUT_MCP_MD.is_file():
        errors.append(f"{SITE_OUT_MCP_MD} is missing; run with --write to rebuild site/out")
    else:
        out_text = SITE_OUT_MCP_MD.read_text(encoding="utf-8")
        expected_index = _expected_site_mcp_index()
        if out_text != expected_index:
            errors.append("site/out/docs/mcp-tools/index.md drifted from site/build_site.py DOCS['mcp-tools']")
        out_names = tool_names_in_text(out_text)
        errors.extend(check_name_sets("site/out/docs/mcp-tools/index.md", out_names, live_names))

    if errors:
        for line in errors:
            print(line, file=sys.stderr)
        return 1
    if write:
        print(
            f"Wrote {CANONICAL.relative_to(ROOT)}, refreshed site/build_site.py mcp-tools, "
            f"and rebuilt {SITE_OUT_MCP_MD.relative_to(ROOT)}"
        )
    else:
        print(f"OK: {len(live)} tools match README, site index, and {CANONICAL.name}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="Regenerate docs/MCP_TOOLS.md and the site tool index")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(run_check(write=args.write)))


if __name__ == "__main__":
    main()
