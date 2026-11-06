from app.core.api import reqs
from app.core.errors import not_implemented
from app.modules.energy.schemas import EnergyOverviewOut, EnergySettingsIn, EnergySettingsOut
from app.modules.identity.deps import role_router
from app.modules.identity.schemas import Role

router = role_router(Role.admin, prefix="/admin/energy", tag="admin")


@router.get(
    "",
    response_model=EnergyOverviewOut,
    summary="Current EMS level, thresholds, equipment and robot batteries",
    openapi_extra=reqs("AD-3"),
)
async def get_energy() -> EnergyOverviewOut:
    raise not_implemented("5")


@router.put(
    "/settings",
    response_model=EnergySettingsOut,
    summary="Replace the fixed L(t) thresholds and daily schedule",
    openapi_extra=reqs("AD-3"),
)
async def replace_energy_settings(body: EnergySettingsIn) -> EnergySettingsOut:
    raise not_implemented("5")


routers = [router]
