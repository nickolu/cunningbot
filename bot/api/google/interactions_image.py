"""
interactions_image.py
Nano Banana 3 (gemini-nano-banana-3) image calls via the Gemini Interactions API.

Google documents NB3 only through ``client.interactions.create`` (google-genai >= 3.8.0,
which sends the required ``Api-Revision`` header itself). Older Gemini image models keep
using ``models.generate_content`` in the generation/edit clients; only NB3 goes through here.
Both the generation and edit clients share this module.
"""

import asyncio
import base64
from typing import Any, List, Optional, Sequence, Tuple

from bot.app.utils.logger import get_logger

logger = get_logger()

NANO_BANANA_3 = "gemini-nano-banana-3"

# Aspect ratios that only NB3 accepts (other models would 400).
NB3_ONLY_ASPECT_RATIOS = ("1:4", "4:1", "1:8", "8:1")

# v1 exposes 1K and 2K only (4K is tracked as a follow-up; 8K is not offered).
NB3_IMAGE_SIZES = ("1K", "2K")
NB3_BACKGROUNDS = ("auto", "transparent", "opaque")

# Image generation can take minutes; Google recommends >= 300s timeouts.
NB3_TIMEOUT_SECONDS = 300

RATE_LIMIT_MESSAGE = "RATE_LIMIT: Google Gemini is currently experiencing high demand. Please try again in a few moments."


def is_nano_banana_3(model: Optional[str]) -> bool:
    return model == NANO_BANANA_3


def check_aspect_ratio(model: Optional[str], aspect_ratio: Optional[str]) -> str:
    """Return an error message if the aspect ratio is not valid for the model, else ''."""
    if aspect_ratio in NB3_ONLY_ASPECT_RATIOS and not is_nano_banana_3(model):
        return (
            f"Aspect ratio {aspect_ratio} is only supported by Nano Banana 3 "
            f"({NANO_BANANA_3}). Pick another aspect ratio or switch model."
        )
    return ""


def resolve_nb3_options(
    image_size: Optional[str],
    background: Optional[str],
    mime_type: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str], str, str]:
    """Validate NB3 options.

    Returns (image_size, background, mime_type, error). Transparent backgrounds force PNG
    (the API rejects JPEG + transparent). ``error`` is '' when the options are valid.
    """
    size = image_size.upper() if isinstance(image_size, str) else image_size
    if size is not None and size not in NB3_IMAGE_SIZES:
        return None, None, "", (
            f"Unsupported image size '{image_size}' for Nano Banana 3. "
            f"Supported sizes: {', '.join(NB3_IMAGE_SIZES)}."
        )
    bg = background.lower() if isinstance(background, str) else background
    if bg is not None and bg not in NB3_BACKGROUNDS:
        return None, None, "", (
            f"Unsupported background '{background}'. Supported: {', '.join(NB3_BACKGROUNDS)}."
        )
    mime = mime_type or "image/png"
    if bg == "transparent":
        mime = "image/png"
    return size, bg, mime, ""


def sniff_mime(data: bytes, default: str = "image/png") -> str:
    """Detect png/jpeg/webp from magic bytes (raw bytes inputs carry no filename)."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return default


MAX_REFERENCE_IMAGES = 14


def build_input(prompt: str, images: Optional[Sequence[Tuple[bytes, str]]] = None) -> Any:
    """Build the Interactions ``input``: a plain string, or image parts + text for edits."""
    if not images:
        return prompt
    parts: List[dict] = [
        {"type": "image", "data": base64.b64encode(data).decode("ascii"), "mime_type": mime}
        for data, mime in images
    ]
    parts.append({"type": "text", "text": prompt})
    return parts


def build_response_format(
    mime_type: str,
    aspect_ratio: Optional[str],
    image_size: Optional[str],
    background: Optional[str],
) -> dict:
    fmt: dict = {"type": "image", "mime_type": mime_type}
    if aspect_ratio:
        fmt["aspect_ratio"] = aspect_ratio
    if image_size:
        fmt["image_size"] = image_size
    if background:
        fmt["background"] = background
    return fmt


def _decode(data: Any) -> Optional[bytes]:
    if not data:
        return None
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    return base64.b64decode(data)


def extract_images(interaction: Any) -> List[bytes]:
    """Collect image bytes from ``steps[]`` (model_output content) with ``output_image`` fallback."""
    found: List[bytes] = []
    for step in getattr(interaction, "steps", None) or []:
        if getattr(step, "type", None) != "model_output":
            continue
        for item in getattr(step, "content", None) or []:
            if getattr(item, "type", None) == "image":
                decoded = _decode(getattr(item, "data", None))
                if decoded:
                    found.append(decoded)
    if not found:
        output_image = getattr(interaction, "output_image", None)
        decoded = _decode(getattr(output_image, "data", None)) if output_image else None
        if decoded:
            found.append(decoded)
    return found


def friendly_error(exc: Exception) -> str:
    """Map an exception to the same user-facing strings the other Gemini clients use."""
    text = str(exc)
    lowered = text.lower()
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "timed out" in lowered or "timeout" in lowered:
        return "Nano Banana 3 timed out before returning an image. Please try again."
    if (
        "429" in text
        or "too many requests" in lowered
        or "resource_exhausted" in lowered
        or "quota" in lowered
        or getattr(exc, "status_code", None) == 429
    ):
        return RATE_LIMIT_MESSAGE
    if not text or text == "'error'":
        return f"Gemini API error ({type(exc).__name__}): {exc!r}"
    return text


async def run_interaction_image(
    client: Any,
    model: str,
    prompt: str,
    *,
    images: Optional[Sequence[Tuple[bytes, str]]] = None,
    aspect_ratio: Optional[str] = None,
    image_size: Optional[str] = None,
    background: Optional[str] = None,
    mime_type: Optional[str] = None,
    timeout: float = NB3_TIMEOUT_SECONDS,
) -> Tuple[List[bytes], str]:
    """Run one NB3 interaction. Returns (images, error); error is '' on success.

    The SDK call is blocking, so it runs in a worker thread. ``images`` is a sequence of
    (bytes, mime_type) reference images for edits. No temperature/top_p is sent (deprecated
    for NB3) and thinking_level is left at the API default.
    """
    size, bg, mime, err = resolve_nb3_options(image_size, background, mime_type)
    if err:
        return [], err
    err = check_aspect_ratio(model, aspect_ratio)
    if err:
        return [], err

    kwargs = dict(
        model=model,
        input=build_input(prompt, images),
        response_format=build_response_format(mime, aspect_ratio, size, bg),
        timeout=timeout,
    )
    try:
        interaction = await asyncio.wait_for(
            asyncio.to_thread(client.interactions.create, **kwargs),
            timeout=timeout + 30,
        )
    except Exception as e:  # noqa: BLE001 - mapped to a user-facing string
        logger.error(f"Nano Banana 3 interaction failed: {e!r}", exc_info=True)
        return [], friendly_error(e)

    status = getattr(interaction, "status", None)
    result = extract_images(interaction)
    if not result:
        logger.warning(f"Nano Banana 3 returned no image (status={status}).")
        return [], "Image generation failed: No image data in response."
    return result, ""
