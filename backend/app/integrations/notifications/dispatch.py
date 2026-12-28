"""Channel registry for notifications."""
from app.integrations.notifications.base import NotificationChannel
from app.integrations.notifications.email_smtp import SmtpEmailChannel, smtp_channel
from app.integrations.notifications.max_messenger import MaxMessengerChannel, max_channel
from app.integrations.notifications.mikopbx import MikoPbxCallChannel, mikopbx_channel

CHANNELS: dict[str, NotificationChannel] = {
    "email": smtp_channel,
    "max": max_channel,
    "miko_pbx": mikopbx_channel,
}


def get_channel(name: str) -> NotificationChannel | None:
    return CHANNELS.get(name)


def set_channel(name: str, channel: NotificationChannel) -> None:
    CHANNELS[name] = channel
