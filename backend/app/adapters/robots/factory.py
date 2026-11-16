"""One gateway per process, chosen by ROBOT_MODE. Tests override `get_robot_gateway`."""

from functools import lru_cache
from typing import Annotated

from fastapi import Depends

from app.adapters.robots.base import RobotGateway
from app.adapters.robots.tactile_rest import TactileRestGateway
from app.core.config import get_settings


@lru_cache
def get_robot_gateway() -> RobotGateway:
    return TactileRestGateway(get_settings())


RobotGatewayDep = Annotated[RobotGateway, Depends(get_robot_gateway)]
