"""Named permissions and role matrix. Single source of authorization truth."""
from enum import StrEnum


class Role(StrEnum):
    ADMIN = "ADMIN"
    SUPERVISOR = "SUPERVISOR"
    DISPATCHER = "DISPATCHER"
    OBSERVER = "OBSERVER"
    # Notification-only specialist: listed among users for alarm calling, no panel/monitoring access.
    SPECIALIST = "SPECIALIST"


class Permission(StrEnum):
    # Admin realm
    MANAGE_USERS = "manage_users"
    MANAGE_HOUSES = "manage_houses"
    MANAGE_CONNECTIONS = "manage_connections"
    MANAGE_NOTIFICATION_RULES = "manage_notification_rules"
    VIEW_SECURITY_AUDIT = "view_security_audit"
    # Dashboard realm
    VIEW_SITES = "view_sites"
    ACK_ALARMS = "ack_alarms"
    ADD_NOTES = "add_notes"
    OPERATE_ACCESS_POINTS = "operate_access_points"


ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.ADMIN: frozenset({
        Permission.MANAGE_USERS,
        Permission.MANAGE_HOUSES,
        Permission.MANAGE_CONNECTIONS,
        Permission.MANAGE_NOTIFICATION_RULES,
        Permission.VIEW_SECURITY_AUDIT,
    }),
    Role.SUPERVISOR: frozenset({
        Permission.VIEW_SITES,
        Permission.ACK_ALARMS,
        Permission.ADD_NOTES,
        Permission.OPERATE_ACCESS_POINTS,
        Permission.MANAGE_NOTIFICATION_RULES,
    }),
    Role.DISPATCHER: frozenset({
        Permission.VIEW_SITES,
        Permission.ACK_ALARMS,
        Permission.ADD_NOTES,
        Permission.OPERATE_ACCESS_POINTS,
    }),
    Role.OBSERVER: frozenset({
        Permission.VIEW_SITES,
    }),
    Role.SPECIALIST: frozenset(),
}


def role_has(role: str | Role | None, permission: Permission | str) -> bool:
    if role is None:
        return False
    try:
        r = Role(str(role))
        p = Permission(str(permission))
    except ValueError:
        return False
    return p in ROLE_PERMISSIONS.get(r, frozenset())


def permissions_for(role: str | Role) -> list[str]:
    try:
        r = Role(str(role))
    except ValueError:
        return []
    return sorted(p.value for p in ROLE_PERMISSIONS.get(r, frozenset()))
