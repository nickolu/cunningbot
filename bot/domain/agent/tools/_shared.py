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
    The Discord CDN URL is deliberately NOT returned: the model used to paste it
    into its reply and Discord unfurled it, showing every image twice. The result
    says the image is already posted and must not be linked again.

    The model still must not invent URLs such as ``attachment://generated_image``
    (a Discord-internal scheme that is broken on the open web), so the result also
    says how to get a real one: when the image is headed for a page, ``host=True``
    uploads the bytes already in hand and returns a permanent URL, avoiding a
    re-download just to re-host it. That URL is for page building only.
    """
    stream = BytesIO(image_bytes)
    stream.seek(0)
    message = await channel.send(file=discord.File(fp=stream, filename=filename))

    posted = f"{summary} It is already posted in the channel as an attachment."
    no_relink = (
        "Do NOT paste a link to it or describe it as a link in your reply; "
        "just reply normally (for example, a short caption)."
    )

    if host:
        guild = getattr(channel, "guild", None)
        if guild is None:
            return f"{posted} Could not host it (not in a server). {no_relink}"
        try:
            from bot.domain.pages.image_service import host_image_bytes

            hosted = await host_image_bytes(
                str(guild.id), image_bytes, content_type="image/png", filename=filename
            )
            return (
                f"{posted} Permanent URL, safe to put on a page: {hosted} -- use it only "
                f"when building a page (publish_page); do NOT paste it in chat, the image "
                f"is already posted."
            )
        except EnvironmentError:
            return f"{posted} Image hosting is not configured. {no_relink}"
        except RuntimeError as e:
            return f"{posted} Could not host it ({e}). {no_relink}"

    return (
        f"{posted} {no_relink} If it needs to go on a page, regenerate with host=true "
        f"(never write attachment:// links)."
    )
