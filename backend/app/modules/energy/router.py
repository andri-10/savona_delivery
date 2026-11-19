from typing import Annotated

from fastapi import Depends

from app.core.api import reqs
from app.core.db import SessionDep
from app.modules.energy import service
from app.modules.energy.schemas import EnergyOverviewOut, EnergySettingsIn, EnergySettingsOut
from app.modules.identity.deps import CurrentUser, require_role, role_router
from app.modules.identity.schemas import Role

router = role_router(Role.admin, prefix="/admin/energy", tag="admin")
AdminUser = Annotated[CurrentUser, Depends(require_role(Role.admin))]


@router.get(
    "",
    response_model=EnergyOverviewOut,
    summary="Current EMS level, thresholds, equipment and robot batteries",
    description="`provider` is `static`: there is no real EMS, L(t) comes from the fixed "
    "settings (Table I of the paper and a daily schedule in campus local time).",
    openapi_extra=reqs("AD-3"),
)
async def get_energy(session: SessionDep) -> EnergyOverviewOut:
    return await service.overview(session)


@router.put(
    "/settings",
    response_model=EnergySettingsOut,
    summary="Replace the fixed L(t) thresholds and daily schedule",
    description="Thresholds: levels 1-4 once each, `e_min_pct` < `e_max_pct`. Schedule: slots "
    "in campus local time (whole minutes; `end` 00:00 = midnight) that cover the whole day "
    "without gaps or overlaps. Otherwise 422 `invalid_energy_settings` with "
    "`details.problems`. A change triggers a planning run (charging decisions use L(t)).",
    openapi_extra=reqs("AD-3"),
)
async def replace_energy_settings(
    body: EnergySettingsIn,
    session: SessionDep,
    user: AdminUser,
) -> EnergySettingsOut:
    return await service.replace_settings(session, body, user.id)


routers = [router]
