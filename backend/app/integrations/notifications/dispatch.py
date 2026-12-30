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


async def send_with_phrase(channel: NotificationChannel, *, recipient: str, subject: str, body: str, phrase_text: str | None = None):
    """Call channel.send; TTS-aware channels accept phrase_text, simple test doubles may not."""
    if phrase_text is not None:
        try:
            return await channel.send(recipient=recipient, subject=subject, body=body, phrase_text=phrase_text)
        except TypeError:
            pass
    return await channel.send(recipient=recipient, subject=subject, body=body)
