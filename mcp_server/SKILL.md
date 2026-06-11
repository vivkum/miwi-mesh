# MiWi Project Skill

## When to use this skill

Use this skill whenever the user asks about:
- The MiWi IEEE 802.15.4 mesh networking project
- Reading, searching, or modifying MiWi source code
- Changing network configuration parameters (PAN ID, channel, coordinator count, timeouts, security)
- Understanding the MiApp_ API
- Analysing the WSN Demo application architecture
- Building / compiling the firmware
- Hardware details (SAMR30 board, transceiver, PCBA)
- Debugging network topology, message flow, or sensor data

The MCP server `miwi` must be connected for file-access tools. If it is not available, fall back to the file tools (Read, Glob, Grep) using the paths described below.

---

## Project Layout

```
MiWi/
├── apps/
│   └── meshcoordinator/
│       └── WSN_MESH_COORDINATOR/
│           └── WSN_MESH_COORDINATOR/
│               ├── WSN_MESH_COORDINATOR.atsln   ← Atmel Studio solution
│               └── src/
│                   ├── main.c                   ← entry point
│                   ├── wsndemo.c                ← WSN Demo state machine
│                   ├── commands.c               ← UART command parser
│                   ├── config.h                 ← board-level defines
│                   ├── config/
│                   │   ├── miwi_config.h        ← core MiWi config
│                   │   └── miwi_config_mesh.h   ← mesh-specific config
│                   └── ASF/thirdparty/wireless/miwi/
│                       ├── include/miwi_api.h   ← public MiApp_ API
│                       └── source/miwi_mesh/    ← mesh stack implementation
├── DOCS/
│   ├── userguide/                               ← PDFs & online links
│   └── Devboard/PCBA_Revision_3/               ← Gerbers, BOM, STEP
└── mcp_server/
    ├── miwi_mcp_server.py                       ← MCP server (this)
    └── SKILL.md                                 ← you are reading this
```

---

## MCP Tools Available

| Tool | Purpose |
|------|---------|
| `project_overview` | Full project summary (protocols, apps, hardware, features) |
| `list_source_files` | List C/H files; filter by subdir, exclude ASF boilerplate |
| `read_source_file` | Read any file by path relative to MiWi/ root |
| `search_code` | Regex search across all source files |
| `get_config` | Read all `#define` values from a config header |
| `set_config` | Update a single `#define` in a config header (auto-backup) |
| `get_network_params` | Structured view of all active network parameters |
| `list_miwi_api` | List MiApp_ functions with signatures |
| `find_symbol` | Locate where a symbol is defined and used |
| `get_hardware_info` | Board, MCU, radio, serial interface details |
| `build_project` | Invoke make / atprogram; returns stdout+stderr |
| `get_app_message_structure` | WSN AppMessage_t field layout + serial framing |
| `list_docs` | All documentation files with sizes |

---

## Key Concepts

### Device Types (compile-time defines)
- `PAN_COORDINATOR` – root of the mesh, communicates with WSNMonitor via UART
- `COORDINATOR` – router node that relays packets
- `ENDDEVICE` – leaf node; may sleep (`ENABLE_SLEEP_FEATURE`)

### Address Space
- Short address: 16-bit. Coordinators use `0xNN00`; end devices use `0xNNxx`
- `COORDINATOR_ADDRESS_MASK = 0xFF00`
- `RXON_ENDEVICE_ADDRESS_MASK = 0x0080`
- PAN Coordinator short address = `0x0000`

### Sensor Data (simulated in demo)
Fields in `AppMessage_t.sensors`: `battery`, `temperature`, `light` — all `int32_t`, random values.

### UART Serial Protocol (WSNMonitor)
Framing: `0x10 0x02 <payload> 0x10 0x03 <checksum>`  
Escape: any `0x10` byte in payload is doubled.

### Network Freezer
Persistent NVM storage of network state. Enable with `ENABLE_NETWORK_FREEZER`.  
Reset to factory new: hold `BUTTON_0` during startup or call `MiApp_ResetToFactoryNew()`.

### OTAU (Over-The-Air Update)
Enable with `OTAU_ENABLED`. PAN Coordinator cannot simultaneously be `OTAU_SERVER`.

---

## Common Tasks

### Read current network config
```
get_network_params()
```
Returns all timing intervals, coordinator/device counts, PAN ID, channel map.

### Change the PAN ID
```
set_config(config_file="miwi_config", define_name="MY_PAN_ID", new_value="0xABCD")
```

### Change the operating channel (e.g. channel 20 on 2.4 GHz)
```
set_config(config_file="miwi_config_mesh", define_name="CHANNEL_MAP", new_value="(1 << 20)")
```
Channel range: 11–26 for 2.4 GHz; 1–10 for Sub-GHz (AT86RF212B).

### Increase coordinator capacity
```
set_config(config_file="miwi_config_mesh", define_name="NUM_OF_COORDINATORS", new_value="128")
```

### Enable security
Add `#define MESH_SECURITY` to `miwi_config.h`, then set keys in `miwi_config_mesh.h`:
- `PUBLIC_KEY_DEFAULT` – pre-shared key on all devices
- `NETWORK_KEY_DEFAULT` – determined by PAN Coordinator

### Find where MiApp_SendData is used
```
find_symbol(symbol="MiApp_SendData", mode="usage")
```

### Search for all OTAU-related code
```
search_code(pattern="otau|OTAU")
```

### Get the full MiApp_ API surface
```
list_miwi_api()
```

### Look at the WSN app state machine
```
read_source_file(path="apps/meshcoordinator/WSN_MESH_COORDINATOR/WSN_MESH_COORDINATOR/src/wsndemo.c")
```

---

## Workflow: Adding a New Sensor Field

1. `get_app_message_structure()` – understand current AppMessage_t layout
2. Edit `wsndemo.c` via `read_source_file` + `Edit` tool – add field to struct and `appInit()`
3. Update `appSendData()` to populate the new field
4. Rebuild: `build_project()`
5. Update WSNMonitor parser on the PC side accordingly

---

## Workflow: Topology Debugging

1. `get_network_params()` – check coordinator limits and timeouts
2. `search_code(pattern="appLinkFailureCallback")` – find link failure handler
3. `search_code(pattern="MiApp_MeshGetNextHopAddr")` – inspect routing calls
4. Check `ROUTE_UPDATE_INTERVAL` and `ED_LINK_FAILURE_ATTEMPTS` in mesh config
5. Increase `NUM_OF_COORDINATORS` or reduce `KEEP_ALIVE_COORDINATOR_TIMEOUT_IN_SEC` if needed

---

## Workflow: Dev Environment Setup

1. Install **Atmel Studio 7** (or later) for Windows  
2. Open `apps/meshcoordinator/WSN_MESH_COORDINATOR/WSN_MESH_COORDINATOR.atsln`
3. Set the build configuration: `PAN_COORDINATOR`, `COORDINATOR`, or `ENDDEVICE`
4. Flash using Atmel-ICE or embedded EDBG via `Tools > Device Programming`
5. Monitor serial: 115200 8N1, connect WSNMonitor tool

---

## Behaviour Guidelines

- When modifying config, **always call `get_config` first** to show the user current values before suggesting changes.
- When the user asks to "enable" or "disable" a feature, search for the relevant `#define` first with `search_code` or `get_config`.
- Prefer `get_network_params()` over manually reading both config headers separately.
- Always tell the user which file will be modified before calling `set_config`.
- Remind the user to rebuild after any config change.
- Do not modify ASF framework files (`src/ASF/`) — direct the user to application-layer config instead.
