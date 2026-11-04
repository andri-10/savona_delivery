# Planner contract (draft — blocker B2)

The PhD student owns the real planner. This contract is **our proposal**; keep it in one place so a change is one edit.

`backend/app/adapters/planner/schemas.py`: Pydantic v2 models, `extra="forbid"` on requests and `extra="ignore"` on responses.

```python
class EnergyIn(BaseModel):   level: int; e_min_pct: float; e_max_pct: float
class DepotIn(BaseModel):    destination: str; x: float; y: float
class RobotIn(BaseModel):
    id: str; model: Literal["TR3", "TR4"]; state: Literal["idle", "delivering", "charging"]
    battery_pct: float; battery_capacity_wh: float
    open_shelves: int; locked_compartments: int; payload_parcels: int
    speed_mps: float; consumption_moving_wh_min: float; consumption_waiting_wh_min: float; charging_power_w: float
    x: float; y: float
class TimeWindowIn(BaseModel): start: datetime; end: datetime      # absolute UTC for the planning day
class ParcelIn(BaseModel):
    id: str; customer_id: str; building: str; requires_locked: bool
    arrived_at: datetime; time_windows: list[TimeWindowIn]          # empty = available all day
class BuildingIn(BaseModel): id: str; destination: str; x: float; y: float
class PlanRequest(BaseModel):
    contract_version: Literal["0.1"] = "0.1"
    planning_time: datetime; triggers: list[str]
    energy: EnergyIn; depot: DepotIn
    robots: list[RobotIn]; parcels: list[ParcelIn]; buildings: list[BuildingIn]
    distances_m: dict[str, dict[str, float]] | None = None          # optional matrix; else Euclidean

class StopOut(BaseModel):    building: str; shelf: Literal["top", "middle", "bottom", "locked"] | None = None
                             parcel_ids: list[str] = []; is_return: bool = False
class MissionOut(BaseModel): robot_id: str; stops: list[StopOut]; est_duration_s: float | None = None
class ChargingOut(BaseModel): robot_id: str; action: Literal["start", "none"]; target_pct: float | None = None
class PlanResponse(BaseModel):
    contract_version: str
    missions: list[MissionOut]; charging: list[ChargingOut] = []
    unassigned_parcel_ids: list[str] = []; meta: dict[str, Any] = {}
```

- `uv run python -m app.adapters.planner.export_schema` writes `docs/planner-contract.schema.json` (request + response) and two example JSON files. Send these to the PhD student. CI checks that the exported file is up to date.
- `http_client.py`:
  - `POST {PLANNER_URL}/plan` with a timeout
  - `GET {PLANNER_URL}/health` at startup
  - `contract_version` mismatch → error
- `planner-mock/`: a tiny FastAPI app that wraps `reference.py` behind `/plan`, so `PLANNER_MODE=http` can be tested end to end.
- Contract tests (`tests/contract/`) run the same fixtures through the reference planner and, when `PLANNER_URL` is set, through the real service. They assert schema validity and the hard rules (locked → TR4, shelves, last stop is the return).
