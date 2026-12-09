"""Helpers shared by more than one agent tool."""

from io import BytesIO

import discord

from bot.app.utils.logger import get_logger

logger = get_logger()


async def _send_image_and_describe(
    channel: discord.TextChannel,
    image_bytes: bytes,
    filename: str,
    summary: str,
    host: bool = False,
) -> str:
    """Post an image to the channel and tell the model not to re-share it.

    The file is attached to the channel message here, so it is already visible.
    Discord's attachment URL is still returned so tools can chain in the same turn
    (edit_image and host_image take an ``image_url``), but it is labelled an
    internal reference: the model used to paste it into its reply, and Discord
    unfurled it as a second copy of the image (#72). The real guard against that is
    ``suppress_attachment_unfurls`` in send_agent_reply plus the system prompt.

    The URL stops resolving after about a day, so it never belongs on a page. When the
    image is headed for a page, ``host=True`` uploads the bytes already in hand and
    returns a permanent URL, avoiding a re-download just to re-host it.
    """
    stream = BytesIO(image_bytes)
    stream.seek(0)
    message = await channel.send(file=discord.File(fp=stream, filename=filename))

    temp_url = ""
    if message is not None and getattr(message, "attachments", None):
        temp_url = message.attachments[0].url

    posted = f"{summary} It is already posted in the channel as an attachment."
    no_relink = (
        "Do NOT paste this or any link to the image in your reply; "
        "just reply normally (for example, a short caption)."
    )
    internal = (
        f" Internal reference URL for edit_image/host_image tools only (temporary, "
        f"expires in about a day -- never put it on a page): {temp_url}. {no_relink}"
        if temp_url
        else f" {no_relink}"
    )

    if host:
        guild = getattr(channel, "guild", None)
        if guild is None:
            return f"{posted} Could not host it (not in a server).{internal}"
        try:
            from bot.domain.pages.image_service import host_image_bytes

            hosted = await host_image_bytes(
                str(guild.id), image_bytes, content_type="image/png", filename=filename
            )
            return (
                f"{posted} Permanent URL, safe to put on a page: {hosted} -- use it only "
                f"when building a page (publish_page); do NOT paste it in chat, the image "
                f"is already posted.{internal}"
            )
        except EnvironmentError:
            return f"{posted} Image hosting is not configured.{internal}"
        except RuntimeError as e:
            return f"{posted} Could not host it ({e}).{internal}"

    return (
        f"{posted}{internal} If it needs to go on a page, call host_image first or "
        f"regenerate with host=true (never write attachment:// links)."
    )
