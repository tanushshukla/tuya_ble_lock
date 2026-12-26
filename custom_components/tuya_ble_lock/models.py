"""Dataclasses used by the Tuya BLE lock integration."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Awaitable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from .cloud_monitor import CloudMonitor
    from .control import ControlKeys
    from .coordinator import TuyaBLELockCoordinator
    from .credential_store import CredentialStore
    from .device_store import DeviceStore
    from .directory import Directory
    from .management import Management
    from .sharing import SharingAdapter


@dataclass
class TuyaBLELockData:
    """Runtime data for the single hub config entry."""

    device_store: DeviceStore
    credential_store: CredentialStore
    coordinators: dict[str, TuyaBLELockCoordinator] = field(default_factory=dict)
    platforms: list = field(default_factory=list)
    sharing: dict[str, SharingAdapter] = field(default_factory=dict)
    cloud_monitors: dict[str, CloudMonitor] = field(default_factory=dict)
    cloud_revision: int = 0
    cloud_flows: dict[str, Callable[[str | None], None]] = field(default_factory=dict)
    cloud_platforms: list[Callable[[str], Awaitable[None]]] = field(default_factory=list)
    cloud_tasks: set[asyncio.Task] = field(default_factory=set)
    directory: Directory | None = None
    management: Management | None = None
    control: ControlKeys | None = None


@dataclass
class MemberRecord:
    member_id: int
    name: str
    ha_user_id: Optional[str]
    created_at: float


@dataclass
class CredentialRecord:
    credential_id: str
    member_id: int
    lock_entry_id: str
    cred_type: int
    hw_id: int
    name: str
    created_at: float


@dataclass
class TempPasswordRecord:
    password_id: str
    lock_entry_id: str
    name: str
    effective_ts: int
    expiry_ts: int
    created_at: float
