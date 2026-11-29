# usv_ros

[![ROS Noetic](https://img.shields.io/badge/ROS-Noetic-22314E?logo=ros&logoColor=white)](https://wiki.ros.org/noetic)
[![Python](https://img.shields.io/badge/Python-3.8-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![MAVLink](https://img.shields.io/badge/MAVLink-v2-0B7285)](https://mavlink.io/)
[![React](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)](https://react.dev/)
[![Vite](https://img.shields.io/badge/Vite-7-646CFF?logo=vite&logoColor=white)](https://vite.dev/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

[中文](README.md) | [English](README.en.md)

`usv_ros` is the onboard ROS payload stack for the water-quality monitoring USV. It runs on Jetson Nano (Ubuntu 20.04, ROS Noetic) and packages ESP32 detector control, sampling automation, the Web console, MAVROS, and the custom MAVLink bridge into one deployable stack.

This repository does not build the flight-controller firmware or ground-station UI. It sits between Pixhawk (custom ArduRover), QGroundControl or the standalone USV GroundStation, and the ESP32 detector (`DetFirmware`). Deploy matching versions across the vessel: `DetFirmware` must support `CAP=WATCHDOG1` and phased PID timeouts (`2026.10.25-pid-phases1`), ArduRover must support `V2_EXTENSION 31021` and 26-field telemetry relay, and the ground station must match those 26 fields and the `31020` radio config protocol.

## Runtime topology

```text
QGroundControl / USV GroundStation
  |  Plan: MAV_CMD_NAV_SCRIPT_TIME (42702) + V2_EXTENSION 31021
  |  Manual: COMMAND_LONG 31010..31019 / Radio config: V2_EXTENSION 31020
  |  Uplink: NAMED_VALUE_FLOAT (26 fields)
  v
Telemetry radio -> Pixhawk 6C / custom ArduRover
  |  TELEM2, MAVLink2, 460800 bps (SERIAL2_PROTOCOL=2, SERIAL2_BAUD=460)
  v
mavlink-routerd (Jetson Nano, supervised)
  |-- UDP 127.0.0.1:14550 -> MAVROS
  |-- TCP 127.0.0.1:5760  -> usv_mavlink_router_bridge.py (comp 191)
  v
ROS Noetic / usv_ros -> ESP32 detector (stepper pumps / injection / angles / ADS)
```

`launch/usv_bringup.launch` starts eight nodes by default:

| Node | Entry point | Role |
|---|---|---|
| `/mavros` | `mavros/launch/apm.launch` | Vehicle state, mission, and mode services (`respawn` enabled by default) |
| `/link_recovery_node` | `scripts/link_recovery_node.py` | Watches MAVROS disconnects and requests `/mavros` restarts with backoff |
| `/pump_control_node` | `scripts/pump_control_node.py` | Serial handshake, pumps, preflight, automation, injection pump, ADS sampling |
| `/web_config_server` | `scripts/web_config_server.py` | Static frontend, REST API, Socket.IO, config storage, and mission archiving |
| `/lab_sim_node` | `scripts/lab_sim_node.py` | Lab simulation (virtual pose, waypoint arrival, droplet events) |
| `/system_health_node` | `scripts/system_health_node.py` | Aggregates Jetson, ROS node, and ESP32 health telemetry |
| `/usv_mavlink_bridge` | `scripts/usv_mavlink_router_bridge.py` | Router TCP bridge for telemetry, commands, ACKs, GNSS diagnostics, extensions |
| `/mavlink_trigger_node` | `scripts/mavlink_trigger_node.py` | Command parsing, mission state machine, waypoint sampling, survey scheduling |

## Quick start

Target environment: Jetson Nano / Ubuntu 20.04, ROS Noetic, Python 3.8 (Node.js 18+ only when rebuilding the frontend).

```bash
# 1. Install dependencies and build the workspace
sudo apt update
sudo apt install ros-noetic-mavros ros-noetic-mavros-extras mavlink-router python3-pip logrotate cron
sudo /opt/ros/noetic/lib/mavros/install_geographiclib_datasets.sh
python3 -m pip install pyserial flask flask-cors flask-socketio eventlet pymavlink

cd ~/usv_ws
rosdep install --from-paths src --ignore-src -r -y
catkin_make && source devel/setup.bash
chmod +x src/usv_ros/scripts/*.sh src/usv_ros/scripts/*.py

# 2. Install global CLI shortcuts (~/.local/bin, no sudo required)
bash src/usv_ros/scripts/install_usv_commands.sh install

# 3. Start the stack and check health
usvon
usvstatus
```

The Web console listens on port `5000` (LAN `http://<Jetson-IP>:5000`, hotspot `http://10.42.0.1:5000`, local `http://127.0.0.1:5000`). Prebuilt frontend assets live in `static/dist/`; rebuild with `npm install && npm run build` only after editing `frontend/`.

Installed shortcuts: `usvon`, `usvoff`, `usvrestart`, `usvstatus`, `usvhotspot`, `usvaddr`, `usvupdate`, `usvimport`, `usvbuild`, `usvdeploy`, and `usvlogs`. See [docs/current/operations.md](docs/current/operations.md) for router overrides, dual-adapter hotspot setup, boot autostart, and log retention.

## Documentation map

Technical reference docs are split by domain under `docs/` (Chinese primary reference, indexed at [docs/README.md](docs/README.md)):

| Domain | Document | Covers |
|---|---|---|
| Operations and logs | [docs/current/operations.md](docs/current/operations.md) | `usvctl` shortcuts, auto-stash updates, router config, dual-adapter hotspot, `usv-boot.service`, `usvlogs`, Windows log download |
| Config and safety | [docs/current/sampling-and-safety.md](docs/current/sampling-and-safety.md) | Config layers, launch args, preflight and homing, watchdog, stop verification, phased PID timeouts, spectrometer recovery, no-GPS policy, terminal reasons |
| MAVLink and links | [docs/current/mavlink-and-links.md](docs/current/mavlink-and-links.md) | Commands `31010..31019`, waypoint `31021`, 26 telemetry fields, radio access `31020`, MAVROS/router recovery, GNSS field diagnostics |
| Interfaces and serial | [docs/current/interfaces.md](docs/current/interfaces.md) | ROS topics/services, Web REST API and auth, Socket.IO, monitor layout, ESP32 detector serial protocol |
| Data and lab sim | [docs/current/data-and-lab-sim.md](docs/current/data-and-lab-sim.md) | Runtime paths, archiving and naming, high-rate raw CSVs, pollutant exports, lab mode, Coordinate Schema v2, surfaces and figure export |
| Verification and troubleshooting | [docs/current/verification.md](docs/current/verification.md) | Offline syntax and module test suites, frontend checks, runtime baseline criteria, troubleshooting matrix |
| Field test manual | [TESTING.md](TESTING.md) | Bench and vessel end-to-end validation procedures |
| Frontend guide | [frontend/README.md](frontend/README.md) | React/Vite entry points and build steps |
| Architecture decisions | [docs/current/adr/](docs/current/adr/0001-lab-virtual-waypoint-reached.md) | Architecture Decision Records (ADRs) |

## Repository layout

```text
usv_ros/
├── config/            # Static ROS parameter baseline (usv_params.yaml)
├── docs/              # Domain technical docs (current/), ADRs, and historical archive (archive/)
├── frontend/          # React + Vite Web console source
├── launch/            # Main launch file (usv_bringup.launch)
├── scripts/           # ROS nodes, operation scripts, and lib/ core modules
├── srv/               # Custom ROS service definitions (ControlCommand.srv)
├── static/dist/       # Committed Web frontend build output
└── tests/             # Offline unit and regression test suites
```

## Development constraints and license

- Read the flight-controller source (`Rover/GCS_MAVLink_Rover.cpp`, `Rover/sensors.cpp`, `libraries/GCS_MAVLink/`) before changing any MAVLink protocol behavior.
- `src/usv_ros/` is an independent Git repository (`https://github.com/MIGO-OvO/usv_ros.git`). Commit inside this directory using `Feat:`, `Fix:`, `Refactor:`, or `Docs:` prefixes.
- Windows is for editing and offline tests only; flashing, stop latency, PID settling, and vessel trials must be verified on Jetson, Pixhawk, and ESP32 hardware.
- Update the matching document in `docs/current/`, [TESTING.md](TESTING.md), and workspace `docs/current/40_interfaces.md` whenever Web APIs, ROS interfaces, or MAVLink fields change.

`package.xml` declares the MIT License. No standalone `LICENSE` file is committed yet; add one before public release or redistribution.
