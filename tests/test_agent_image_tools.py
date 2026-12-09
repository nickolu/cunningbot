"""Agent generate_image / edit_image tools with Nano Banana 3. No real API calls."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.domain.agent.tools import edit_image as edit_tool
from bot.domain.agent.tools import image as gen_tool


def test_schemas_offer_nb3_but_default_unchanged() -> None:
    gen_props = gen_tool.SCHEMA["function"]["parameters"]["properties"]
    assert "gemini-nano-banana-3" in gen_props["model"]["enum"]
    assert gen_props["model"]["default"] == "gemini"
    assert gen_props["image_size"]["enum"] == ["1K", "2K"]  # no 4K/8K in v1
    assert "transparent" in gen_props["background"]["enum"]
    edit_props = edit_tool.SCHEMA["function"]["parameters"]["properties"]
    assert "gemini-nano-banana-3" in edit_props["model"]["enum"]
    assert edit_props["model"]["default"] == "gemini-2.5-flash"
    assert edit_props["image_size"]["enum"] == ["1K", "2K"]
    assert edit_tool.DEFAULT_IMAGE_EDIT_MODEL == "gemini-2.5-flash"


@pytest.mark.asyncio
async def test_generate_routes_to_nb3_with_options() -> None:
    client = MagicMock()
    client.generate_image = AsyncMock(return_value=(b"png", ""))
    with patch.object(gen_tool.GeminiImageGenerationClient, "factory", return_value=client) as factory, \
         patch.object(gen_tool, "_send_image_and_describe", new=AsyncMock(return_value="ok")):
        out = await gen_tool.execute_generate_image(
            {"prompt": "logo", "model": "gemini-nano-banana-3", "image_size": "2K",
             "background": "transparent", "aspect_ratio": "4:1"},
            MagicMock(),
        )
    assert out == "ok"
    factory.assert_called_once_with(model="gemini-nano-banana-3")
    kw = client.generate_image.call_args.kwargs
    assert kw["image_size"] == "2K" and kw["background"] == "transparent" and kw["aspect_ratio"] == "4:1"


@pytest.mark.asyncio
async def test_generate_default_gemini_rejects_nb3_only_ratio() -> None:
    out = await gen_tool.execute_generate_image({"prompt": "x", "aspect_ratio": "1:8"}, MagicMock())
    assert "gemini-nano-banana-3" in out


@pytest.mark.asyncio
async def test_edit_routes_to_nb3_with_options() -> None:
    client = MagicMock()
    client.edit_image = AsyncMock(return_value=([b"png"], ""))
    resp = MagicMock(status=200)
    resp.read = AsyncMock(return_value=b"src")
    session = MagicMock()
    session.get.return_value.__aenter__ = AsyncMock(return_value=resp)
    session.get.return_value.__aexit__ = AsyncMock(return_value=False)
    session_cm = MagicMock()
    session_cm.__aenter__ = AsyncMock(return_value=session)
    session_cm.__aexit__ = AsyncMock(return_value=False)
    with patch.object(edit_tool.aiohttp, "ClientSession", return_value=session_cm), \
         patch.object(edit_tool.GeminiImageEditClient, "factory", return_value=client) as factory, \
         patch.object(edit_tool, "_send_image_and_describe", new=AsyncMock(return_value="ok")):
        out = await edit_tool.execute_edit_image(
            {"image_url": "http://x/y.png", "prompt": "cut out", "model": "gemini-nano-banana-3",
             "image_size": "2K", "background": "transparent"},
            MagicMock(),
        )
    assert out == "ok"
    factory.assert_called_once_with(model="gemini-nano-banana-3")
    kw = client.edit_image.call_args.kwargs
    assert kw["image_size"] == "2K" and kw["background"] == "transparent"
