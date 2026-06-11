#!/usr/bin/env python3
"""
MiWi MCP Server
===============
Model Context Protocol server for the Microchip MiWi™ IEEE 802.15.4
Mesh networking project.

Exposes tools for:
  - Project navigation & source file access
  - MiWi config parameter reading & editing
  - Code search (symbol / pattern lookup)
  - MiApp API reference
  - Build invocation (Atmel Studio / make)
  - Hardware info (board specs)

Usage
-----
    pip install mcp
    python miwi_mcp_server.py

Then register in Claude Code / Cowork:
    {
      "command": "python",
      "args": ["<path>/miwi_mcp_server.py"],
      "name": "miwi"
    }
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

try:
    from mcp.server import Server
    from mcp.server.stdio import stdio_server
    from mcp import types
except ImportError:
    print("ERROR: 'mcp' package not found. Run: pip install mcp", file=sys.stderr)
    sys.exit(1)

# ---------------------------------------------------------------------------
# Project root – resolved relative to this file so it works from any cwd
# ---------------------------------------------------------------------------
SERVER_DIR = Path(__file__).parent.resolve()
PROJECT_ROOT = SERVER_DIR.parent  # MiWi/

APP_ROOTS = {
    "meshcoordinator": PROJECT_ROOT / "apps" / "meshcoordinator"
        / "WSN_MESH_COORDINATOR" / "WSN_MESH_COORDINATOR",
}

DOCS_DIR = PROJECT_ROOT / "DOCS"

# Key config files (relative to each app root)
CONFIG_FILES = {
    "miwi_config":      "src/config/miwi_config.h",
    "miwi_config_mesh": "src/config/miwi_config_mesh.h",
    "app_config":       "src/config.h",
}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _app_root(app: str = "meshcoordinator") -> Path:
    r = APP_ROOTS.get(app)
    if r is None:
        raise ValueError(f"Unknown app '{app}'. Available: {list(APP_ROOTS)}")
    return r


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return f"[File not found: {path}]"
    except Exception as e:
        return f"[Error reading {path}: {e}]"


def _grep(pattern: str, root: Path, extensions: list[str] | None = None,
          max_results: int = 40) -> list[dict]:
    """Simple regex grep across the project source tree."""
    results: list[dict] = []
    exts = set(extensions or [".c", ".h"])
    try:
        rx = re.compile(pattern, re.IGNORECASE)
    except re.error as e:
        return [{"error": f"Invalid regex: {e}"}]

    for path in root.rglob("*"):
        if path.suffix not in exts:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                results.append({
                    "file": str(path.relative_to(PROJECT_ROOT)),
                    "line": lineno,
                    "text": line.rstrip(),
                })
                if len(results) >= max_results:
                    return results
    return results


def _parse_defines(text: str) -> dict[str, str]:
    """Extract #define NAME value pairs from C header text."""
    defines: dict[str, str] = {}
    for m in re.finditer(r"#define\s+(\w+)\s+(.*?)(?:\s*//.*)?$", text, re.MULTILINE):
        name, val = m.group(1), m.group(2).strip()
        defines[name] = val
    return defines


def _list_miwi_api_functions(header_text: str) -> list[dict]:
    """Extract MiApp_ function signatures from miwi_api.h."""
    fns: list[dict] = []
    # Match: return_type MiApp_FuncName(params)
    pattern = re.compile(
        r"([\w\s\*]+?)\s+(MiApp_\w+)\s*\(([^)]*)\)\s*;",
        re.MULTILINE | re.DOTALL,
    )
    for m in pattern.finditer(header_text):
        ret = " ".join(m.group(1).split())
        name = m.group(2)
        params = " ".join(m.group(3).split())
        fns.append({"name": name, "returns": ret, "params": params})
    return fns


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------
server = Server("miwi")


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    return [
        types.Tool(
            name="project_overview",
            description=(
                "Return a structured summary of the MiWi project: apps, protocols, "
                "hardware, documentation, and key source layout."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="list_source_files",
            description=(
                "List all C/H source files in an app. "
                "Optionally filter by subdirectory or extension."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "app":     {"type": "string", "default": "meshcoordinator",
                                "description": "App name (default: meshcoordinator)"},
                    "subdir":  {"type": "string",
                                "description": "Limit to this subdirectory (relative to app root src/)"},
                    "ext":     {"type": "string", "default": ".c",
                                "description": "File extension filter (.c or .h)"},
                    "exclude_asf": {"type": "boolean", "default": True,
                                    "description": "Exclude ASF framework files (default: true)"},
                },
                "required": [],
            },
        ),
        types.Tool(
            name="read_source_file",
            description="Read the content of a source file. Path is relative to PROJECT_ROOT (MiWi/).",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string",
                             "description": "File path relative to MiWi/ root"},
                    "start_line": {"type": "integer", "default": 1},
                    "end_line":   {"type": "integer", "default": 200},
                },
                "required": ["path"],
            },
        ),
        types.Tool(
            name="search_code",
            description=(
                "Search for a regex pattern across all C/H source files. "
                "Returns file path, line number, and matching line."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "pattern":     {"type": "string",
                                    "description": "Regex pattern to search for"},
                    "app":         {"type": "string", "default": "meshcoordinator"},
                    "extensions":  {"type": "array", "items": {"type": "string"},
                                    "default": [".c", ".h"]},
                    "max_results": {"type": "integer", "default": 40},
                },
                "required": ["pattern"],
            },
        ),
        types.Tool(
            name="get_config",
            description=(
                "Read MiWi configuration #defines from the config headers. "
                "Returns all defines or those matching an optional name filter."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "config_file": {
                        "type": "string",
                        "enum": ["miwi_config", "miwi_config_mesh", "app_config"],
                        "default": "miwi_config_mesh",
                        "description": "Which config header to read",
                    },
                    "filter": {"type": "string",
                               "description": "Optional substring filter on define name"},
                    "app":    {"type": "string", "default": "meshcoordinator"},
                },
                "required": [],
            },
        ),
        types.Tool(
            name="set_config",
            description=(
                "Update a single #define value in a MiWi config header. "
                "Creates a backup (.bak) before editing."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "config_file": {
                        "type": "string",
                        "enum": ["miwi_config", "miwi_config_mesh", "app_config"],
                    },
                    "define_name":  {"type": "string", "description": "Exact #define name to change"},
                    "new_value":    {"type": "string", "description": "New value to set"},
                    "app":          {"type": "string", "default": "meshcoordinator"},
                },
                "required": ["config_file", "define_name", "new_value"],
            },
        ),
        types.Tool(
            name="get_network_params",
            description=(
                "Return a structured view of the active MiWi Mesh network configuration: "
                "PAN ID, channel map, coordinator counts, timeouts, security settings."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "app": {"type": "string", "default": "meshcoordinator"},
                },
                "required": [],
            },
        ),
        types.Tool(
            name="list_miwi_api",
            description=(
                "List all MiApp_ API functions defined in miwi_api.h with their "
                "return types and parameters."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "filter": {"type": "string",
                               "description": "Optional substring filter on function name"},
                    "app":    {"type": "string", "default": "meshcoordinator"},
                },
                "required": [],
            },
        ),
        types.Tool(
            name="find_symbol",
            description=(
                "Find where a C symbol (function, macro, variable, type) is defined "
                "and where it is used across the project."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Symbol name to look up"},
                    "app":    {"type": "string", "default": "meshcoordinator"},
                    "mode":   {"type": "string", "enum": ["all", "definition", "usage"],
                               "default": "all"},
                },
                "required": ["symbol"],
            },
        ),
        types.Tool(
            name="get_hardware_info",
            description=(
                "Return hardware information about the SAMR30 devboard: "
                "board name, MCU, radio transceiver, extension headers, BOM summary."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="build_project",
            description=(
                "Attempt to build the project using 'make' or Atmel Studio's atprogram CLI. "
                "Returns stdout/stderr and exit code. Requires the toolchain to be on PATH."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "app":    {"type": "string", "default": "meshcoordinator"},
                    "target": {"type": "string", "default": "all",
                               "description": "Make target (all, clean, etc.)"},
                    "tool":   {"type": "string", "enum": ["make", "atprogram"],
                               "default": "make"},
                },
                "required": [],
            },
        ),
        types.Tool(
            name="get_app_message_structure",
            description=(
                "Return the AppMessage_t structure layout used by the WSN Demo "
                "(command ID, node type, address fields, sensor fields, caption)."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="list_docs",
            description="List available documentation files (PDFs, guides, links) in the DOCS directory.",
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
    ]


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------

@server.call_tool()
async def call_tool(name: str, arguments: dict[str, Any]) -> list[types.TextContent]:

    def out(data: Any) -> list[types.TextContent]:
        if isinstance(data, str):
            return [types.TextContent(type="text", text=data)]
        return [types.TextContent(type="text", text=json.dumps(data, indent=2))]

    # ------------------------------------------------------------------ #
    if name == "project_overview":
        overview = {
            "project": "MiWi™ IEEE 802.15.4 Mesh Networking Stack",
            "vendor": "Microchip Technology Inc.",
            "miwi_version": "6.7",
            "protocol": "PROTOCOL_MESH",
            "hardware": {
                "mcu": "ATSAMR30G18A (ARM Cortex-M0+ + AT86RF215 transceiver)",
                "board": "SAMR30 Module Xplained Pro",
                "radio": "AT86RF215 / AT86RF212B (sub-GHz), IEEE 802.15.4",
            },
            "apps": {
                "meshcoordinator": {
                    "description": "WSN Demo – PAN Coordinator role collecting sensor data over mesh",
                    "solution_file": "apps/meshcoordinator/WSN_MESH_COORDINATOR/WSN_MESH_COORDINATOR.atsln",
                    "device_types": ["PAN_COORDINATOR", "COORDINATOR", "ENDDEVICE"],
                    "key_sources": [
                        "src/main.c          – entry point, MAC address init",
                        "src/wsndemo.c       – WSN Demo app state machine",
                        "src/commands.c      – UART command handler",
                        "src/config/         – MiWi config headers",
                        "src/ASF/thirdparty/wireless/miwi/ – MiWi stack",
                    ],
                }
            },
            "features": [
                "MiWi Mesh multi-hop routing",
                "OTAU – Over-The-Air Update",
                "Network Freezer (persistent NVM state)",
                "Security (AES-128, MESH_SECURITY)",
                "Sleep / End Device power management",
                "WSNMonitor PC serial protocol",
            ],
            "key_api": "src/ASF/thirdparty/wireless/miwi/include/miwi_api.h",
            "docs": str(DOCS_DIR),
        }
        return out(overview)

    # ------------------------------------------------------------------ #
    elif name == "list_source_files":
        app = arguments.get("app", "meshcoordinator")
        subdir = arguments.get("subdir", "")
        ext = arguments.get("ext", ".c")
        exclude_asf = arguments.get("exclude_asf", True)

        root = _app_root(app) / "src"
        if subdir:
            root = root / subdir
        if not root.exists():
            return out(f"Directory not found: {root}")

        files = []
        for p in sorted(root.rglob(f"*{ext}")):
            rel = str(p.relative_to(PROJECT_ROOT))
            if exclude_asf and "ASF" in rel.split(os.sep):
                continue
            files.append(rel)
        return out({"count": len(files), "files": files})

    # ------------------------------------------------------------------ #
    elif name == "read_source_file":
        path = arguments["path"]
        start = int(arguments.get("start_line", 1))
        end   = int(arguments.get("end_line", 200))
        full_path = PROJECT_ROOT / path
        text = _read_text(full_path)
        lines = text.splitlines()
        sliced = lines[start - 1 : end]
        return out("\n".join(f"{start + i:>4}: {l}" for i, l in enumerate(sliced)))

    # ------------------------------------------------------------------ #
    elif name == "search_code":
        pattern  = arguments["pattern"]
        app      = arguments.get("app", "meshcoordinator")
        exts     = arguments.get("extensions", [".c", ".h"])
        max_res  = int(arguments.get("max_results", 40))
        root     = _app_root(app)
        results  = _grep(pattern, root, exts, max_res)
        return out({"query": pattern, "count": len(results), "results": results})

    # ------------------------------------------------------------------ #
    elif name == "get_config":
        config_key = arguments.get("config_file", "miwi_config_mesh")
        filt       = arguments.get("filter", "").upper()
        app        = arguments.get("app", "meshcoordinator")
        rel_path   = CONFIG_FILES.get(config_key)
        if rel_path is None:
            return out(f"Unknown config file key: {config_key}")
        full_path = _app_root(app) / rel_path
        text = _read_text(full_path)
        defines = _parse_defines(text)
        if filt:
            defines = {k: v for k, v in defines.items() if filt in k}
        return out({
            "config_file": str(full_path.relative_to(PROJECT_ROOT)),
            "defines": defines,
        })

    # ------------------------------------------------------------------ #
    elif name == "set_config":
        config_key   = arguments["config_file"]
        define_name  = arguments["define_name"]
        new_value    = arguments["new_value"]
        app          = arguments.get("app", "meshcoordinator")

        rel_path = CONFIG_FILES.get(config_key)
        if rel_path is None:
            return out(f"Unknown config file key: {config_key}")
        full_path = _app_root(app) / rel_path
        if not full_path.exists():
            return out(f"File not found: {full_path}")

        text = full_path.read_text(encoding="utf-8")
        # Match: #define SYMBOL <value>  (may have inline comment)
        pattern = re.compile(
            rf"(#define\s+{re.escape(define_name)}\s+)([^\n/]+)",
            re.MULTILINE,
        )
        if not pattern.search(text):
            return out(f"#define {define_name} not found in {rel_path}")

        new_text = pattern.sub(rf"\g<1>{new_value}", text, count=1)
        # Backup
        backup = full_path.with_suffix(full_path.suffix + ".bak")
        backup.write_text(text, encoding="utf-8")
        full_path.write_text(new_text, encoding="utf-8")

        return out({
            "status": "updated",
            "file":   str(full_path.relative_to(PROJECT_ROOT)),
            "backup": str(backup.relative_to(PROJECT_ROOT)),
            "define": define_name,
            "new_value": new_value,
        })

    # ------------------------------------------------------------------ #
    elif name == "get_network_params":
        app = arguments.get("app", "meshcoordinator")
        root = _app_root(app)

        # Aggregate from both config headers
        params: dict[str, Any] = {}
        for key in ("miwi_config", "miwi_config_mesh"):
            rel = CONFIG_FILES[key]
            text = _read_text(root / rel)
            params.update(_parse_defines(text))

        # Present curated view
        net = {
            "PAN_ID":                        params.get("MY_PAN_ID"),
            "CHANNEL_MAP":                   params.get("CHANNEL_MAP"),
            "NUM_OF_COORDINATORS":           params.get("NUM_OF_COORDINATORS"),
            "NUM_OF_NONSLEEPING_ENDDEVICES": params.get("NUM_OF_NONSLEEPING_ENDDEVICES"),
            "NUM_OF_SLEEPING_ENDDEVICES":    params.get("NUM_OF_SLEEPING_ENDDEVICES"),
            "MAX_NUMBER_OF_DEVICES_IN_NETWORK": params.get("MAX_NUMBER_OF_DEVICES_IN_NETWORK"),
            "KEEP_ALIVE_COORDINATOR_SEND_INTERVAL": params.get("KEEP_ALIVE_COORDINATOR_SEND_INTERVAL"),
            "KEEP_ALIVE_COORDINATOR_TIMEOUT":       params.get("KEEP_ALIVE_COORDINATOR_TIMEOUT_IN_SEC"),
            "DATA_REQUEST_SEND_INTERVAL":    params.get("DATA_REQUEST_SEND_INTERVAL"),
            "ED_LINK_FAILURE_ATTEMPTS":      params.get("ED_LINK_FAILURE_ATTEMPTS"),
            "FRAME_RETRY":                   params.get("FRAME_RETRY"),
            "ROUTE_UPDATE_INTERVAL":         params.get("ROUTE_UPDATE_INTERVAL"),
            "INDIRECT_DATA_WAIT_INTERVAL":   params.get("INDIRECT_DATA_WAIT_INTERVAL"),
            "REBROADCAST_TABLE_SIZE":        params.get("REBROADCAST_TABLE_SIZE"),
            "MAX_BEACON_RESULTS":            params.get("MAX_BEACON_RESULTS"),
            "MY_ADDRESS_LENGTH":             params.get("MY_ADDRESS_LENGTH"),
            "TX_BUFFER_SIZE":                params.get("TX_BUFFER_SIZE"),
            "RX_BUFFER_SIZE":                params.get("RX_BUFFER_SIZE"),
            "MESH_SECURITY_LEVEL":           params.get("MESH_SECURITY_LEVEL"),
            "SECURITY_KEY_SIZE":             "16 bytes (AES-128)",
        }
        return out(net)

    # ------------------------------------------------------------------ #
    elif name == "list_miwi_api":
        app    = arguments.get("app", "meshcoordinator")
        filt   = arguments.get("filter", "").lower()
        root   = _app_root(app)
        header = root / "src" / "ASF" / "thirdparty" / "wireless" / "miwi" / "include" / "miwi_api.h"
        text   = _read_text(header)
        fns    = _list_miwi_api_functions(text)
        if filt:
            fns = [f for f in fns if filt in f["name"].lower()]
        return out({"count": len(fns), "functions": fns})

    # ------------------------------------------------------------------ #
    elif name == "find_symbol":
        symbol = arguments["symbol"]
        app    = arguments.get("app", "meshcoordinator")
        mode   = arguments.get("mode", "all")
        root   = _app_root(app)

        # Definition patterns
        def_patterns = [
            rf"#define\s+{re.escape(symbol)}\b",
            rf"\b{re.escape(symbol)}\s*\(",         # function definition: name(
            rf"\btypedef\b.*\b{re.escape(symbol)}\b",
        ]
        use_pattern = rf"\b{re.escape(symbol)}\b"

        definitions: list[dict] = []
        usages:      list[dict] = []

        for path in root.rglob("*"):
            if path.suffix not in {".c", ".h"}:
                continue
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except Exception:
                continue
            for lineno, line in enumerate(lines, 1):
                rel = str(path.relative_to(PROJECT_ROOT))
                entry = {"file": rel, "line": lineno, "text": line.rstrip()}
                if mode in ("all", "definition"):
                    for dp in def_patterns:
                        if re.search(dp, line):
                            definitions.append(entry)
                            break
                if mode in ("all", "usage"):
                    if re.search(use_pattern, line):
                        usages.append(entry)
                if len(definitions) + len(usages) > 80:
                    break

        return out({
            "symbol": symbol,
            "definitions": definitions[:20],
            "usages": usages[:40],
        })

    # ------------------------------------------------------------------ #
    elif name == "get_hardware_info":
        hw = {
            "board": "ATSAMR30 Module Xplained Pro (SAMR30_MODULE_XPLAINED_PRO)",
            "mcu": {
                "part":        "ATSAMR30G18A",
                "core":        "ARM Cortex-M0+",
                "flash":       "256 KB",
                "sram":        "32 KB",
                "radio":       "AT86RF215 IEEE 802.15.4 Sub-GHz / 2.4 GHz transceiver",
                "package":     "Module (LGA)",
            },
            "devboard_extension": {
                "name":      "SAMR30 XPRO Extension board (Rev 3)",
                "schematic": "DOCS/Devboard/PCBA_Revision_3/",
                "gerbers":   "DOCS/Devboard/PCBA_Revision_3/Gerber/",
                "bom":       "DOCS/Devboard/PCBA_Revision_3/BOM/",
                "step_3d":   "DOCS/Devboard/PCBA_Revision_3/ExportSTEP/SAMR30_XPRO_Extension.step",
            },
            "serial_interface": {
                "driver":    "SERCOM USART",
                "purpose":   "WSNMonitor PC tool communication (PAN Coordinator only)",
                "baud":      "115200 (default)",
            },
            "supported_boards": [
                "SAMR30_MODULE_XPLAINED_PRO",
                "SAMR30_XPLAINED_PRO",
                "SAMR21_XPLAINED_PRO",
                "SAMR21ZLL_EK",
            ],
            "phy_options": ["AT86RF212B (Sub-GHz)", "AT86RF233 (2.4 GHz)"],
        }
        return out(hw)

    # ------------------------------------------------------------------ #
    elif name == "build_project":
        app    = arguments.get("app", "meshcoordinator")
        target = arguments.get("target", "all")
        tool   = arguments.get("tool", "make")
        root   = _app_root(app)

        if tool == "make":
            # Look for a Makefile in the project
            makefile = root / "Makefile"
            if not makefile.exists():
                makefile = root / "GccApplication" / "Makefile"
            if not makefile.exists():
                return out({
                    "status": "error",
                    "message": (
                        "No Makefile found. Use Atmel Studio to build, or generate "
                        "a Makefile with 'Project > Export Makefile'."
                    ),
                    "searched": str(root),
                })
            result = subprocess.run(
                ["make", target],
                cwd=str(makefile.parent),
                capture_output=True,
                text=True,
                timeout=120,
            )
        elif tool == "atprogram":
            result = subprocess.run(
                ["atprogram", "--help"],
                capture_output=True, text=True, timeout=30,
            )
        else:
            return out({"status": "error", "message": f"Unknown tool: {tool}"})

        return out({
            "status": "success" if result.returncode == 0 else "failed",
            "returncode": result.returncode,
            "stdout": result.stdout[-3000:] if result.stdout else "",
            "stderr": result.stderr[-2000:] if result.stderr else "",
        })

    # ------------------------------------------------------------------ #
    elif name == "get_app_message_structure":
        structure = {
            "struct": "AppMessage_t",
            "source": "apps/meshcoordinator/.../src/wsndemo.c",
            "packed": True,
            "fields": [
                {"name": "commandId",      "type": "uint8_t",  "note": "APP_COMMAND_ID_NETWORK_INFO = 0x01"},
                {"name": "nodeType",       "type": "uint8_t",  "note": "APP_NODE_TYPE (PAN_COORDINATOR / COORDINATOR / ENDDEVICE)"},
                {"name": "extAddr",        "type": "uint64_t", "note": "Extended IEEE address"},
                {"name": "shortAddr",      "type": "uint16_t", "note": "16-bit mesh short address"},
                {"name": "softVersion",    "type": "uint32_t", "note": "0x01100000 = v1.1.0"},
                {"name": "channelMask",    "type": "uint32_t", "note": "Active channel bitmask"},
                {"name": "panId",          "type": "uint16_t", "note": "PAN identifier"},
                {"name": "workingChannel", "type": "uint8_t",  "note": "Current operating channel (11–26)"},
                {"name": "nextHopAddr",    "type": "uint16_t", "note": "Next hop toward PAN coordinator"},
                {"name": "lqi",            "type": "uint8_t",  "note": "Link quality indicator (0–255)"},
                {"name": "rssi",           "type": "int8_t",   "note": "Received signal strength (dBm)"},
                {"name": "sensors",        "type": "struct",   "subfields": [
                    {"name": "type",        "type": "uint8_t",  "note": "= 1"},
                    {"name": "size",        "type": "uint8_t",  "note": "= sizeof(int32_t)*3 = 12"},
                    {"name": "battery",     "type": "int32_t",  "note": "Simulated battery level"},
                    {"name": "temperature", "type": "int32_t",  "note": "Simulated temperature"},
                    {"name": "light",       "type": "int32_t",  "note": "Simulated light level"},
                ]},
                {"name": "caption",        "type": "struct",   "subfields": [
                    {"name": "type",  "type": "uint8_t", "note": "= 32"},
                    {"name": "size",  "type": "uint8_t", "note": "APP_CAPTION_SIZE"},
                    {"name": "text",  "type": "char[]",  "note": "Node label, e.g. 'Coord-0x0100'"},
                ]},
            ],
            "serial_framing": {
                "start": "0x10 0x02",
                "end":   "0x10 0x03",
                "checksum": "sum of all bytes including framing bytes",
                "escape": "0x10 byte in payload doubled to 0x10 0x10",
            },
        }
        return out(structure)

    # ------------------------------------------------------------------ #
    elif name == "list_docs":
        docs = []
        for p in sorted(DOCS_DIR.rglob("*")):
            if p.is_file():
                docs.append({
                    "path": str(p.relative_to(PROJECT_ROOT)),
                    "size_kb": round(p.stat().st_size / 1024, 1),
                })
        return out({"count": len(docs), "docs": docs})

    # ------------------------------------------------------------------ #
    else:
        return out({"error": f"Unknown tool: {name}"})


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
async def main():
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream,
                         server.create_initialization_options())


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
