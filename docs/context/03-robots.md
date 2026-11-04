# Robots: Tactile Robots TR3 and TR4

Sources (Italian, in `docs/source/`): `TR3_developer_manual_Rev3.pdf` (API), `TR3_installation_manual_Rev1.pdf`, `TR4_installation_manual_Rev1.pdf`.
Manufacturer: Tactile Robots S.r.l., Lecce. Cloud portal: `https://cloud.tactilerobots.com`.
**The manuals have priority over the meeting answers.**

## 1. What the robots already do (we do NOT program them)
- They run ROS 2 and navigate autonomously (lidar localization, depth cameras, obstacle handling, speed zones, forbidden zones).
- They support three mission types:
  - **delivery**: up to 3 stops, each bound to a shelf, then a return point
  - **pickup/clear**: any number of stops, then a return point
  - **parking**: go to a destination
- The touch screen also offers **recharge** (go to the charging base and dock).
- They dock automatically on a **charging base** marked with an AprilTag (installed by Tactile).
- At each delivery stop the robot speaks which shelf to take from and **waits**. It leaves when the user taps the screen or when a timeout expires. The timeout is configured by the admin in the web portal.
- Our backend only: sends missions, stops missions, reads status, makes the robot speak, reads destinations.

## 2. Hardware

| | TR3 standard | TR3 large | TR4 |
|---|---|---|---|
| Storage | 3 + 1 open shelves | 2 + 1 open shelves | **1 locked compartment** + 1 open shelf |
| Shelf size | 47 × 47 cm | 57 × 57 cm | — |
| Max load per shelf | 10 kg | 10 kg | 30 kg |
| Total load | 30 kg | 30 kg | 60 kg |
| Max speed | 1.2 m/s | 1.2 m/s | 1.2 m/s |
| Weight | 42 kg | 42 kg | 42 kg |
| Max ramp | 8 % | 8 % | 8 % |
| Battery | LiFePO4 24 V 24 Ah (~576 Wh), 6000 cycles | same | same |
| Charging | manual plug or charging base | same | charging base only (no manual connector) |
| Operating temperature | +5 °C … +40 °C | same | same |
| Outdoors | **not suitable for outdoor use** | same | **not in rain** |

Lidar range drops in direct sunlight. The robot's wheels are locked while the TR4 door is open.

Which variant of TR3 the campus has, and how many robots: ask (the paper simulates 2 open-shelf robots + 1 locked robot; two robots have a SIM card). Seed: `tr3-1`, `tr3-2` (TR3), `tr4-1` (TR4).

## 3. Robot parameters you need (per robot)
- **Access token**: cloud portal → "Robot" page.
- **IP address and namespace**: robot screen → admin (4-digit PIN) → "info".
- **Admin PIN**: cloud portal → "Configurazioni". It is needed only on the robot's screen; the API does not use it.

These are secrets: keep them in `.env` / the DB, never send them to the frontend, never commit them.

## 4. Robot REST API (on the robot, port 18080)
Base URL `http://<ip>:18080`. JSON in and out.

### `POST /execute_mission`
```json
{
  "destinations": [
    { "x": 7.0, "y": 12.60, "yaw": 0.0,  "name": "DestinationA" },
    { "x": 7.3, "y": 11.0,  "yaw": 1.57, "name": "DestinationB" }
  ],
  "mission_type": "delivery",
  "loop_mission": false
}
```
- `mission_type`: `delivery` | `clear` (pickup) | `parking`. The manual calls the pickup type "clear" in the API.
- `x`, `y` are meters in the robot's map frame and `yaw` is in radians. `name` is the destination name.
- **delivery**:
  - Destination 1 is the **top** shelf, 2 the **middle** shelf, 3 the **bottom** shelf.
  - The **last destination is always the return point**, so a mission has at most 3 stops + 1 return = 4 destinations.
  - At every destination except the last, the robot says which shelf to use and waits for a screen tap or the timeout.
- **clear**: no shelf binding and no stop limit. The last destination is the return point and the robot waits at each stop.
- **parking**: visits each destination without speaking or waiting.
- `loop_mission`: repeat forever. **We always send `false`.**
- **TR4**: an **access code can be attached to the mission "only via API"**. On arrival the robot shows a keypad; a correct code opens the door, and the robot stays locked until the door is closed. The field name is **not in the TR3 developer manual** → see blocker B1. The code is per **mission**, so one TR4 mission carries one locked delivery.

### `POST /stop_mission`
No body. Stops the current mission.

### `GET /status`
Example response (from the manual):
```json
{
  "current_mission_destinations": [
    { "x": 12.808664, "y": 11.133693, "yaw": 0.696243, "name": "room 2" },
    { "x": 0.0, "y": 0.0, "yaw": 0.0, "name": "Origin" }
  ],
  "x": 0.0, "y": 0.0, "yaw": 0.0,
  "battery_percentage": 0.0,
  "current_destination_index": 1,
  "wait_remaining_time": 0,
  "loop_mission": false,
  "last_mission_type": "delivery",
  "last_mission_aborted": false,
  "occupied": false,
  "paused": false,
  "localization_received": true,
  "odom_received": true,
  "localization_is_fine": true,
  "navigation_is_fine": true,
  "configuration_is_fine": true,
  "network_is_fine": true,
  "cameras_are_fine": true,
  "cloud_is_fine": true,
  "error_message": ""
}
```
How we interpret it (verify on the real robot; see B8):

| Signal | Meaning for us |
|---|---|
| `occupied == true` | probably executing a mission (busy) |
| `current_destination_index` | index into `current_mission_destinations`; when it increases, the robot left the previous stop |
| `wait_remaining_time > 0` | waiting at a stop for the customer |
| `last_mission_aborted` | the last mission was stopped or failed |
| any `*_is_fine == false`, `*_received == false`, or non-empty `error_message` | robot in ERROR |
| `battery_percentage` | 0–100 |
| no answer within the timeout | robot OFFLINE |

### `POST /say`
`{"message": "text"}`: the robot speaks the message. Used for demos and admin actions.

## 5. Cloud API (`https://cloud.tactilerobots.com`, Directus CMS)
- **List destinations** of the robot's map: `GET /items/Destination?access_token=<token>`. Directus usually wraps the result as `{"data": [...]}`; handle both shapes.
- **Add a destination**: `POST /items/Destination?access_token=<token>` with `{"x","y","yaw","name"}`.
  - ⚠ Changes are **permanent and may affect the whole fleet**.
  - Our app is **read-only** on cloud destinations. Never POST without an explicit admin action and confirmation.
- **Proxy to the robot API**: `https://cloud.tactilerobots.com/robot/<endpoint>` with header `Authorization: Bearer <token>`.
  - Example: `/robot/status`, `/robot/execute_mission`.
  - Works when we are not on the robot's network (robots with a SIM card).
  - REST only: no rosbridge through the cloud.

## 6. rosbridge WebSocket (port 9090)
- `ws://<ip>:9090`, rosbridge v2 protocol. In Python use **roslibpy**.
- Always prefix topics with the namespace: `/<ns>/odom`.
- Useful topics (all **read-only** for us):

| Topic | Type | Use |
|---|---|---|
| `/<ns>/pose` | geometry_msgs/PoseStamped | live position |
| `/<ns>/amcl_pose` | geometry_msgs/PoseWithCovarianceStamped | localized position |
| `/<ns>/odom` | nav_msgs/Odometry | speed (twist.linear) |
| `/<ns>/battery_state` | sensor_msgs/BatteryState | battery %, charging status |
| `/<ns>/plan`, `/<ns>/global_plan` | nav_msgs/Path | planned route to draw on the map |
| `/<ns>/input_at_waypoint/remaining_time` | builtin_interfaces/Duration | wait countdown at a stop |
| `/<ns>/input_at_waypoint/input` | std_msgs/Empty | appears when the user taps "go" at a stop (subscribe only; candidate for telling DELIVERED from timeout, see B8) |
| `/<ns>/diagnostics` | diagnostic_msgs/DiagnosticArray | health |
| `/<ns>/amcl_map` | nav_msgs/OccupancyGrid | the map (for the frontend map background) |

### 🚫 Safety rules (from the manual's warnings)
- **Never publish** to `cmd_vel`, `input/*` (default, joystick, keyop, navigation, remote, webapp), `goal_pose`, or `initialpose`. Publishing Twist messages can move the robot **without some safety systems**.
- Do not publish to `input_at_waypoint/*`, and never install ROS 2 packages on the robot. Using the robot from external devices can disable safety systems.
- Every movement goes through `/execute_mission` only. Someone must be able to press the emergency stop during field tests.

## 7. Charging
- The robot docks by itself when sent to the charging base (screen: "Ricaricare" → choose the base).
- **The REST API has no "charge" mission type** → blocker B3. Hypothesis: a `parking` mission to the charging base destination, then the robot docks. Undocking happens when the next mission starts.
- Charging can be detected via `/battery_state` (power_supply_status) or a rising battery %.

## 8. On-screen behaviour at a stop
- The wait countdown is configurable by the admin in the web portal.
- The user can **extend** the wait (pause the countdown) or tap to continue. Stopping a mission on the screen needs the PIN.
- If a paused mission is not stopped or resumed within 5 s, it resumes automatically.
