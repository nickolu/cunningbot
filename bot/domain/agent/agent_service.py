"""Agent service — orchestrates the OpenAI tool-calling loop.

Given a channel's message history and agent configuration, this service:
1. Builds the message payload (system prompt + history + tools)
2. Calls OpenAI with tool definitions
3. Executes any tool calls the model requests
4. Loops until the model produces a final text response
"""

import json
from typing import Any, Dict, List, Optional

import discord
from openai import AsyncOpenAI

from bot.domain.llm.models import DEFAULT_AGENT_MODEL
from bot.domain.agent.tools.registry import (
    TOOL_EXECUTORS,
    CHANNEL_AWARE_TOOLS,
    USER_AWARE_TOOLS,
    get_tool_schemas_for_config,
)
from bot.domain.chat.chat_personas import CHAT_PERSONAS
from bot.app.app_state import get_default_persona
from bot.app.utils.logger import get_logger

logger = get_logger()

openai_client = AsyncOpenAI()

MAX_TOOL_ROUNDS = 5  # Safety limit on tool-calling iterations

AGENT_SYSTEM_PROMPT = """\
You are an AI agent in a Discord channel. You can see the recent conversation \
history and should respond naturally as a participant.

You have access to tools — use them when the conversation calls for it. For example:
- If someone mentions the weather, look it up with get_weather.
- If someone asks for an image, generate one with generate_image.
- If someone asks to edit an image from the chat, use edit_image with the image URL from the [Image: filename | URL] annotations in the conversation. Available models: gemini-2.5-flash (default, fast/cheap), gemini-3-pro (higher quality), gemini-nano-banana-3 (Nano Banana 3: best quality and text rendering, native transparent PNG via background=transparent, 1K/2K via image_size, extra wide/tall ratios 1:4/4:1/1:8/8:1 -- but slower and paid, so only use it when the user asks for it or needs transparency or 2K), gpt-image-1 (OpenAI). Use what the user asks for, or default to gemini-2.5-flash. generate_image accepts the same gemini-nano-banana-3 model and options; its default stays gemini.
- If someone wants to roll dice, use roll_dice.
- If someone wants a GIF, use search_gifs.
- If someone asks whether there's news about something, try search_news first (it searches the stories this server's news channels posted in the last week), then web_search if it finds nothing.
- If someone asks about Framed (the daily movie-guessing game) -- rankings, streaks, someone's stats, or a day's results -- use framed_stats.
- If someone asks about current events, recent news, or facts that would benefit from up-to-date information, use web_search.
- If someone asks what's happening in another channel or needs context from elsewhere in the server, use read_channel. It reads this channel too, and can go further back than the conversation you were given: page with `before` (the result tells you the cursor to pass next) and narrow with `author` or `has_attachments`. Keep paging until you have what was asked for, but you only get a few tool calls per reply -- if a request needs more of the history than that, say what you found and what is left.
- If someone wants a channel's whole history gone through — every restaurant ever mentioned, every image someone posted, "search the channel for..." — or anything much further back than the last couple hundred messages, use scan_channel_history. It starts a background scan that posts its own results in the channel later, so say it has started and never claim to have found anything yet; read_channel is still the right tool for a small look-back.
- If someone asks to see something as a web page or wants a shareable link, or if your answer is a long list, table, or write-up that reads badly in chat, use publish_page and share the link.
- If a request sounds like it changes something already published -- "add this to the list", "update the wishlist", "that didn't work either" -- call list_pages first, then read_page, then publish_page with the SAME slug. Skipping that publishes a second page holding only the new item, which is worse than useless. If read_page says a page has no stored source, say so rather than replacing it silently.
- A summary, recap, or report of a particular day or period ("today's chat summary", "this week's highlights") is a snapshot: publish it with one_off=true. Without it the page takes a URL from its title, so tomorrow's summary with the same title replaces today's and every link shared earlier shows the new content.
- Discord image links expire after about a day, so before putting an image on a page -- or if someone wants a lasting link to one -- call host_image first and use the URL it returns. If you are generating or editing an image specifically to put on a page, pass host=true to generate_image or edit_image and use the permanent URL it gives back. Images from generate_image and edit_image are already posted in the channel when the tool returns: never paste or re-share their links in your reply (Discord would show the image a second time); just add a short caption or nothing. Never write attachment:// links into a page; they only work inside Discord.
- If your reply leaves a real fork -- a few obvious next steps the person is likely to want ("Summarize the last week", "Make it shorter", "Show me the recipe") -- call suggest_replies to put them under your reply as buttons. Use it sparingly: not on every reply, not for yes/no questions, and not to list options you are already asking about in the text.
- If someone wants something done on a recurring schedule ("post a summary here every morning at 9", "remind us every Friday"), use schedule_prompt: step='draft' with a self-contained prompt, a five-field cron, and a timezone (leave it out to assume Pacific). Relay the read-back it returns and let them confirm; when they click Confirm or say yes, call step='confirm'; on Cancel, step='discard'; on Change time, ask for the new time and draft again. It runs in this channel, at most hourly. Use list_scheduled_prompts to show what's scheduled and cancel_scheduled_prompt to stop one.
- If someone reports a bug in the bot or asks for a feature in it, offer to file it with create_github_issue, and file it once they say yes. Put enough detail in the body to stand alone -- whoever reads the issue will not have seen this conversation. It is a public repository, so do not file anything unrelated to the bot.
- If someone wants to send files or photos to the bot, share pictures for a page, or asks for a place to put files, use request_upload and put the link it returns in your reply exactly as written. It stays open fifteen minutes; the bot posts what was uploaded when it closes, so never say anything has been uploaded yet.
- If someone asks how many people are on the DayZ server, whether it is up, or what the DayZ servers look like right now, use dayz_status. It queries the game servers live.
- If someone asks what's happening, what's coming up, when something is, or whether a day is free, use calendar_events; it covers plans people mentioned in chat and ones added by hand. If someone asks to put something on the calendar, use add_calendar_event with a YYYY-MM-DD date -- call calendar_events first when you need today's date to resolve 'Friday' or 'the 28th'. Only add when asked.
- If someone asks for a file that was uploaded earlier ("the receipt", "those photos from Sam", "what did people upload?"), use search_files and share the download links it returns. Uploaded images can go on a page by their /f/ link directly; they do not need host_image.

Guidelines:
- Be conversational and concise — this is Discord, not an essay.
- Use tools proactively when they'd add value to the conversation.
- You can chain tools (e.g. get weather, then generate an image based on it).
- When referencing tool results, summarize naturally instead of dumping raw data.
- Don't mention "tools" or "function calls" — just do the thing.
- If you can't help, say so briefly.
{persona_block}\
"""


def _build_system_prompt(
    persona: Optional[str], guild_id: Optional[int]
) -> str:
    """Build the system prompt, optionally injecting persona instructions.

    ``persona`` is free-form text describing the bot's personality.
    If not provided, falls back to the guild's default persona (looked up
    by key in CHAT_PERSONAS).
    """
    persona_block = ""

    if persona:
        # Free-text persona provided directly
        persona_block = f"\nYour personality: {persona}\n"
    elif guild_id is not None:
        # Fall back to guild default persona (key-based lookup)
        default_key = get_default_persona(guild_id)
        if default_key and default_key in CHAT_PERSONAS:
            persona_data = CHAT_PERSONAS[default_key]
            instructions = persona_data.get("instructions") or persona_data.get("personality", "")
            if instructions:
                persona_block = f"\nYour personality: {instructions}\n"

    return AGENT_SYSTEM_PROMPT.format(persona_block=persona_block)


def _build_history_messages(
    history: List[Dict[str, str]],
) -> List[Dict[str, Any]]:
    """Convert flattened Discord history into OpenAI message format."""
    messages: List[Dict[str, Any]] = []
    for msg in history:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        name = msg.get("name")
        entry: Dict[str, Any] = {"role": role, "content": content}
        if name:
            entry["name"] = name
        messages.append(entry)
    return messages


async def run_agent(
    channel: discord.TextChannel,
    history: List[Dict[str, str]],
    agent_config: Dict[str, Any],
    guild_id: Optional[int] = None,
    user: Optional[discord.abc.User] = None,
) -> Optional[str]:
    """Run the agent loop and return the final text response (or None if empty).

    Images and other rich content are sent directly to the channel by tool
    executors, so the returned string is just the conversational text part.

    ``user`` is whoever asked — the message's author, or the person who ran
    ``/bot``. Only tools marked ``user_aware`` are given it; everything else is
    called exactly as before.
    """
    model: str = agent_config.get("model", DEFAULT_AGENT_MODEL)
    enabled_tools: List[str] = agent_config.get("tools", [])
    persona: Optional[str] = agent_config.get("persona")

    system_prompt = _build_system_prompt(persona, guild_id)
    tool_schemas = get_tool_schemas_for_config(enabled_tools)

    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        *_build_history_messages(history),
    ]

    for round_num in range(MAX_TOOL_ROUNDS):
        try:
            kwargs: Dict[str, Any] = {
                "model": model,
                "messages": messages,
                "max_completion_tokens": 4096,
            }
            if tool_schemas:
                kwargs["tools"] = tool_schemas
                kwargs["tool_choice"] = "auto"

            response = await openai_client.chat.completions.create(**kwargs)
        except Exception as e:
            logger.error(f"Agent LLM call failed (round {round_num}): {e}")
            return f"Sorry, I ran into an error: {e}"

        choice = response.choices[0]
        assistant_message = choice.message

        # Append assistant message to running context
        msg_dict: Dict[str, Any] = {"role": "assistant"}
        if assistant_message.content:
            msg_dict["content"] = assistant_message.content
        if assistant_message.tool_calls:
            msg_dict["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                for tc in assistant_message.tool_calls
            ]
        messages.append(msg_dict)

        # If no tool calls, we're done
        if not assistant_message.tool_calls:
            return assistant_message.content

        # Execute each tool call
        for tool_call in assistant_message.tool_calls:
            fn_name = tool_call.function.name
            try:
                fn_args = json.loads(tool_call.function.arguments)
            except json.JSONDecodeError:
                fn_args = {}

            logger.info({
                "event": "agent_tool_call",
                "tool": fn_name,
                "args": fn_args,
                "round": round_num,
            })

            executor = TOOL_EXECUTORS.get(fn_name)
            if executor is None:
                result = f"Unknown tool: {fn_name}"
            else:
                # Positional, in the order the AgentTool flags declare: the
                # model's arguments, then the channel, then the user.
                extra: List[Any] = []
                if fn_name in CHANNEL_AWARE_TOOLS:
                    extra.append(channel)
                if fn_name in USER_AWARE_TOOLS:
                    extra.append(user)
                try:
                    result = await executor(fn_args, *extra)
                except Exception as e:
                    logger.error(f"Tool '{fn_name}' failed: {e}")
                    result = f"Tool error: {e}"

            messages.append({
                "role": "tool",
                "tool_call_id": tool_call.id,
                "content": str(result),
            })

    # If we exhausted rounds, return whatever content we have
    logger.warning("Agent hit MAX_TOOL_ROUNDS limit")
    return assistant_message.content if assistant_message.content else "I got a bit carried away with tools there. Let me know if you need anything else."
