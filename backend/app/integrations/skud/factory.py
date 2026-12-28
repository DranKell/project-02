"""Adapter selection for access controllers."""
from app.core.config import get_settings
from app.integrations.skud.base import AccessControlAdapter
from app.integrations.skud.simulator import SimulatorAccessControlAdapter, simulator_adapter


def default_simulator() -> SimulatorAccessControlAdapter:
    return simulator_adapter


def adapter_for_controller(controller_type: str) -> AccessControlAdapter:
    s = get_settings()
    if controller_type == "simulator":
        return simulator_adapter
    if controller_type == "perco":
        from app.integrations.skud.perco import PercoAdapter
        return PercoAdapter.from_settings()
    return simulator_adapter
