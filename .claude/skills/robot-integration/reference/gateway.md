# RobotGateway

`backend/app/adapters/robots/base.py`
```python
class Destination(BaseModel):
    x: float; y: float; yaw: float; name: str

class RobotStatus(BaseModel):            # mirrors GET /status (docs/context/03-robots.md §4)
    x: float; y: float; yaw: float
    battery_percentage: float
    current_destination_index: int
    current_mission_destinations: list[Destination] = []
    wait_remaining_time: float = 0
    occupied: bool = False
    paused: bool = False
    last_mission_type: str | None = None
    last_mission_aborted: bool = False
    localization_is_fine: bool = True
    navigation_is_fine: bool = True
    configuration_is_fine: bool = True
    network_is_fine: bool = True
    cameras_are_fine: bool = True
    cloud_is_fine: bool = True
    localization_received: bool = True
    odom_received: bool = True
    error_message: str = ""
    model_config = ConfigDict(extra="allow")   # robots may send more fields; keep them

    @property
    def healthy(self) -> bool: ...              # all *_is_fine/_received true and error_message == ""

class RobotGateway(Protocol):
    async def execute_mission(self, robot: RobotRef, destinations: list[Destination],
                              mission_type: Literal["delivery", "clear", "parking"],
                              access_code: str | None = None) -> None: ...
    async def stop_mission(self, robot: RobotRef) -> None: ...
    async def get_status(self, robot: RobotRef) -> RobotStatus: ...
    async def say(self, robot: RobotRef, message: str) -> None: ...
    async def go_charge(self, robot: RobotRef) -> None: ...          # B3: parking mission to charging destination
    async def list_destinations(self, robot: RobotRef) -> list[Destination]: ...  # cloud, read-only
```
`RobotRef` = id, model, namespace, base_url, cloud token (a `SecretStr`), charging destination.

## Adapters
| File | Mode | Base URL | Auth |
|---|---|---|---|
| `tactile_rest.py` | `lan` and `fake` | `http://<ip>:18080` (fake: `http://fake-robot-N:18080`) | none |
| `tactile_cloud.py` | `cloud` | `https://cloud.tactilerobots.com/robot/<endpoint>` | `Authorization: Bearer <token>` |
| `tactile_rosbridge.py` | telemetry add-on for `lan` | `ws://<ip>:9090` | none |

Both REST adapters share one implementation, with a different URL builder and headers.
- `httpx.AsyncClient`, timeout 5 s (connect 2 s).
- Retries only on **idempotent** calls: `get_status` and `list_destinations` get 2 retries. `execute_mission` is **never** retried automatically.
- On failure, raise `RobotUnavailable`; on a 4xx, raise `RobotRejected(body)`.

`list_destinations`: `GET {cloud}/items/Destination?access_token=<token>`. Directus usually returns `{"data": [...]}`; accept a bare list too. **Never POST** to it from code paths that run automatically.

Access code (B1): if `access_code` is set:
- **fake** adds `"access_code": code` to the body
- **lan/cloud** add `{settings.TACTILE_ACCESS_CODE_FIELD: code}` if configured, else raise `NotSupported("B1")`

Logging: log the endpoint, robot id, mission summary (names only) and status code. **Never log** tokens or access codes.

## Unit tests
Use `respx` to mock httpx:
- body shape for each mission type
- the bearer header in cloud mode
- no retry on execute_mission
- status parsing with extra fields
- `healthy` false when any flag is false
