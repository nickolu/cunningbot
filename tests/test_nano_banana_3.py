"""Tests for Nano Banana 3 (gemini-nano-banana-3) via the Interactions API. No real API calls."""

import base64
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from bot.api.google.image_edit_client import GeminiImageEditClient
from bot.api.google.image_generation_client import GeminiImageGenerationClient
from bot.api.google.interactions_image import NANO_BANANA_3, run_interaction_image

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 16


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _interaction(data: bytes = PNG, via_steps: bool = False):
    img = SimpleNamespace(type="image", data=_b64(data), mime_type="image/png")
    if via_steps:
        step = SimpleNamespace(type="model_output", content=[SimpleNamespace(type="text", text="hi"), img])
        return SimpleNamespace(status="completed", steps=[step], output_image=None)
    return SimpleNamespace(status="completed", steps=None, output_image=img)


def _client(interaction=None):
    c = MagicMock()
    c.interactions.create.return_value = interaction or _interaction()
    return c


@pytest.mark.asyncio
async def test_run_builds_request_and_decodes_output_image() -> None:
    c = _client()
    images, err = await run_interaction_image(
        c, NANO_BANANA_3, "a cat", aspect_ratio="1:4", image_size="2k", background="transparent",
        mime_type="image/jpeg",
    )
    assert err == "" and images == [PNG]
    kw = c.interactions.create.call_args.kwargs
    assert kw["model"] == NANO_BANANA_3
    assert kw["input"] == "a cat"
    assert kw["response_format"] == {
        "type": "image", "mime_type": "image/png",  # transparent forces PNG
        "aspect_ratio": "1:4", "image_size": "2K", "background": "transparent",
    }
    assert "generation_config" not in kw
    assert "temperature" not in kw and kw["timeout"] >= 300


@pytest.mark.asyncio
async def test_run_parses_steps() -> None:
    images, err = await run_interaction_image(_client(_interaction(via_steps=True)), NANO_BANANA_3, "x")
    assert err == "" and images == [PNG]


@pytest.mark.asyncio
@pytest.mark.parametrize("size", ["4K", "8K", "512"])
async def test_only_1k_2k_allowed(size: str) -> None:
    c = _client()
    images, err = await run_interaction_image(c, NANO_BANANA_3, "x", image_size=size)
    assert images == [] and "1K, 2K" in err
    c.interactions.create.assert_not_called()


@pytest.mark.asyncio
async def test_empty_response_and_exceptions_give_errors() -> None:
    empty = SimpleNamespace(status="completed", steps=[], output_image=None)
    images, err = await run_interaction_image(_client(empty), NANO_BANANA_3, "x")
    assert images == [] and "No image data" in err

    c = MagicMock()
    c.interactions.create.side_effect = RuntimeError("429 RESOURCE_EXHAUSTED")
    _, err = await run_interaction_image(c, NANO_BANANA_3, "x")
    assert err.startswith("RATE_LIMIT:")

    c.interactions.create.side_effect = TimeoutError("timed out")
    _, err = await run_interaction_image(c, NANO_BANANA_3, "x")
    assert "timed out" in err


def _gen(model: str) -> GeminiImageGenerationClient:
    with patch.dict("os.environ", {"GOOGLE_API_KEY": "k"}), \
         patch("bot.api.google.image_generation_client.genai") as g:
        g.Client.return_value = _client()
        return GeminiImageGenerationClient(model=model)


@pytest.mark.asyncio
async def test_generate_nb3_uses_interactions_not_generate_content() -> None:
    client = _gen(NANO_BANANA_3)
    data, err = await client.generate_image("p", aspect_ratio="8:1", image_size="1K", background="opaque")
    assert err == "" and data == PNG
    client.client.interactions.create.assert_called_once()
    client.client.models.generate_content.assert_not_called()
    assert client.client.interactions.create.call_args.kwargs["response_format"]["aspect_ratio"] == "8:1"


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["gemini-2.5-flash-image", "gemini-3-pro-image-preview"])
async def test_new_ratios_rejected_on_other_models(model: str) -> None:
    client = _gen(model)
    data, err = await client.generate_image("p", aspect_ratio="1:8")
    assert data is None and "only supported by Nano Banana 3" in err
    client.client.models.generate_content.assert_not_called()
    client.client.interactions.create.assert_not_called()


@pytest.mark.asyncio
async def test_old_model_still_uses_generate_content() -> None:
    client = _gen("gemini-2.5-flash-image")
    part = SimpleNamespace(inline_data=SimpleNamespace(data=b"img"))
    client.client.models.generate_content.return_value = SimpleNamespace(
        candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]))], prompt_feedback=None
    )
    data, err = await client.generate_image("p", image_size="2K", background="transparent")
    assert data == b"img" and err == ""
    client.client.interactions.create.assert_not_called()


def _edit(model: str = "gemini-2.5-flash-image") -> GeminiImageEditClient:
    with patch.dict("os.environ", {"GOOGLE_API_KEY": "k"}), \
         patch("bot.api.google.image_edit_client.genai") as g:
        g.Client.return_value = _client()
        return GeminiImageEditClient(model=model)


@pytest.mark.asyncio
async def test_edit_nb3_override_sends_reference_images() -> None:
    client = _edit()  # default 2.5 client, NB3 chosen per call
    result, err = await client.edit_image(
        image=[PNG, b"\xff\xd8\xff" + b"1" * 8], prompt="blend", model=NANO_BANANA_3,
        image_size="2K", background="transparent",
    )
    assert err == "" and result == [PNG]
    kw = client.client.interactions.create.call_args.kwargs
    parts = kw["input"]
    assert [p["type"] for p in parts] == ["image", "image", "text"]
    assert parts[0]["mime_type"] == "image/png" and parts[1]["mime_type"] == "image/jpeg"
    assert parts[2]["text"] == "blend"
    assert kw["response_format"]["image_size"] == "2K"
    client.client.models.generate_content.assert_not_called()


@pytest.mark.asyncio
async def test_edit_new_ratio_rejected_on_other_models() -> None:
    client = _edit()
    result, err = await client.edit_image(image=PNG, prompt="p", aspect_ratio="4:1")
    assert result is None and "only supported by Nano Banana 3" in err
