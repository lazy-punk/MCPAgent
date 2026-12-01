"""Slack channel adapter for the LangGraph MCP agent.

Required environment variables:

    GROQ_API_KEY_1, GROQ_API_KEY_2, and/or GROQ_API_KEY_3
    (GROK_API_KEY_{i} aliases and GROQ_API_KEY are also supported)
    SLACK_BOT_TOKEN       # xoxb-...
    SLACK_APP_TOKEN       # xapp-..., with connections:write

Optional Langfuse variables:

    LANGFUSE_PUBLIC_KEY
    LANGFUSE_SECRET_KEY
    LANGFUSE_BASE_URL
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from pydantic import SecretStr
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage, trim_messages
from langchain_groq import ChatGroq
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.tools import load_mcp_tools
from langgraph.checkpoint.memory import MemorySaver
from langgraph.errors import GraphRecursionError
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition

try:
    from langfuse.langchain import CallbackHandler
except ImportError:
    CallbackHandler = None

try:
    from slack_bolt.app.async_app import AsyncApp
    from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
    SLACK_IMPORT_ERROR = None
except ImportError as exc:
    AsyncApp = None
    AsyncSocketModeHandler = None
    SLACK_IMPORT_ERROR = exc

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

DEFAULT_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
RECURSION_LIMIT = 10
MAX_HISTORY_MESSAGES = 5


def system_prompt() -> str:
    return (
        "You are a helpful assistant with access to tools for weather, cryptocurrency, "
        "web search, Wikipedia and manga information.\n"
        f"Current date and time: {datetime.now().strftime('%A, %Y-%m-%d %H:%M')}.\n\n"
        "Rules:\n"
        "- Call a tool whenever the question needs live or external data (weather, prices, news, "
        "recent facts). Answer directly, without tools, for general knowledge, chit-chat, "
        "maths and anything you can answer reliably yourself.\n"
        "- You may call several tools, one after another, before giving the final answer. "
        "Never invent a tool result; if a tool returns an error, say so plainly or try another tool.\n"
        "- get_weather: pass the city name; for hourly forecasts days must be greater than "
        "day_for_hourly (0 = today, 1 = tomorrow).\n"
        "- Bitcoin closing-price prediction: first get Open, High and Low with get_crypto_data, "
        "then pass them to get_bitcoin_price. Do not estimate the closing price yourself.\n"
        "- Keep answers concise and base them on what the tools returned."
    )


def server_connection() -> dict:
    """How to start the MCP server (ServerSideMCP.py, stdio) from this agent."""
    return {
            "mcp_tools": {
                "transport": "streamable_http",
                "url": os.getenv("MCP_URL", "http://localhost:8000/mcp"),
                "headers": {
                    "Authorization": f"Bearer {os.environ['MCP_API_KEY']}",
                },
            }
        }


def _text(content) -> str:
    """Convert LangChain message content into plain text for Slack."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                parts.append(str(block.get("text", "")))
            else:
                parts.append(str(block))
        return "\n".join(part for part in parts if part)
    return str(content)


def _flatten_tool_messages(messages: list) -> list:
    """Make MCP tool results compatible with the Groq chat model."""
    flattened = []
    for message in messages:
        if isinstance(message, ToolMessage) and not isinstance(message.content, str):
            message = message.model_copy(update={"content": _text(message.content)})
        flattened.append(message)
    return flattened


def build_graph(tools, llm, checkpointer=None):
    """Build the same agent/tool graph used by the CLI agent."""
    llm_with_tools = llm.bind_tools(tools)

    async def call_model(state: MessagesState):
        history = trim_messages(
            state["messages"],
            strategy="last",
            token_counter=len,
            max_tokens=MAX_HISTORY_MESSAGES,
            start_on="human",
        )
        messages = [SystemMessage(content=system_prompt())] + _flatten_tool_messages(history)
        response = await llm_with_tools.ainvoke(messages)
        return {"messages": [response]}

    builder = StateGraph(MessagesState)
    builder.add_node("agent", call_model)
    builder.add_node("tools", ToolNode(tools))
    builder.add_edge(START, "agent")
    builder.add_conditional_edges("agent", tools_condition)
    builder.add_edge("tools", "agent")
    return builder.compile(checkpointer=checkpointer or MemorySaver())


def create_langfuse_handler():
    """Create the optional Langfuse callback when credentials are available."""
    if CallbackHandler is None:
        return None
    if not os.getenv("LANGFUSE_PUBLIC_KEY") or not os.getenv("LANGFUSE_SECRET_KEY"):
        return None
    return CallbackHandler()


def remove_bot_mention(text: str) -> str:
    """Remove Slack's ``<@BOT_ID>`` prefix from an app mention."""
    return re.sub(r"<@[A-Z0-9]+>\s*", "", text, count=1).strip()


def slack_thread_id(event: dict) -> str:
    """Use one LangGraph thread for each Slack channel/DM thread."""
    team_id = event.get("team") or event.get("team_id") or "unknown-team"
    channel_id = event.get("channel") or "unknown-channel"
    root_timestamp = event.get("thread_ts") or event.get("ts") or "unknown-message"
    return f"slack:{team_id}:{channel_id}:{root_timestamp}"


def final_text(result: dict) -> str:
    """Extract the final assistant response from a completed graph run."""
    for message in reversed(result.get("messages", [])):
        if isinstance(message, AIMessage) and not message.tool_calls and message.content:
            return _text(message.content).strip()
    return "I could not produce a final response."


async def run_agent(graph, user_text: str, event: dict, langfuse_handler=None) -> str:
    """Run one Slack message through LangGraph and return the final answer."""
    config = {
        "configurable": {"thread_id": slack_thread_id(event)},
        "recursion_limit": RECURSION_LIMIT,
        "metadata": {
            "source": "slack",
            "slack_team_id": event.get("team") or event.get("team_id"),
            "slack_channel_id": event.get("channel"),
            "slack_user_id": event.get("user"),
            "slack_thread_ts": event.get("thread_ts") or event.get("ts"),
            "slack_event_id": event.get("event_id"),
        },
        "tags": ["slack", "mcp-agent"],
    }
    if langfuse_handler is not None:
        config["callbacks"] = [langfuse_handler]

    result = await graph.ainvoke({"messages": [("user", user_text)]}, config)
    return final_text(result)


def create_slack_app(graphs, langfuse_handler=None):
    """Create the Slack Bolt app and register mention/DM listeners.

    ``graphs`` are ordered by API-key priority. If a model request fails,
    the same Slack request is retried with the next graph/API key.
    """
    if AsyncApp is None:
        raise RuntimeError(
            f"Slack dependencies could not be imported: {SLACK_IMPORT_ERROR}. "
            "Install the dependencies from requirements.slack.txt before running slack_agent.py."
        )

    app = AsyncApp(token=os.environ["SLACK_BOT_TOKEN"])
    if not graphs:
        raise ValueError("At least one agent graph is required.")

    async def respond(event, say, text: str):
        thread_ts = event.get("thread_ts") or event.get("ts")
        answer = None
        last_error = None
        for graph in graphs:
            try:
                answer = await run_agent(graph, text, event, langfuse_handler)
                break
            except GraphRecursionError:
                answer = "I stopped because this request took too many tool steps. Please try a simpler question."
                break
            except Exception as exc:
                # A failed provider request should not make the user retry manually.
                # Continue with the next configured API key; the final error is
                # reported only if every key fails.
                last_error = exc

        if answer is None:
            answer = f"I could not complete that request: {type(last_error).__name__}: {last_error}"
        await say(
            text=answer[:3000],                              # fallback for notifications
            blocks=[{"type": "markdown", "text": answer}],   # the formatted version
            thread_ts=thread_ts,
        )

    @app.event("app_mention")
    async def handle_app_mention(event, say):
        text = remove_bot_mention(event.get("text", ""))
        if text:
            await respond(event, say, text)

    @app.event("message")
    async def handle_message(event, say):
        # Direct-message events use message.im. Ignore channel messages here because
        # app_mention is the explicit channel trigger and avoids bot loops.
        if event.get("channel_type") == "im" and not event.get("bot_id"):
            await respond(event, say, event.get("text", "").strip())

    return app


def configured_groq_api_keys() -> list[str]:
    """Return configured Groq keys in deterministic fallback order."""
    keys = []
    for index in range(1, 4):
        for prefix in ("GROQ", "GROK"):
            key = os.getenv(f"{prefix}_API_KEY_{index}")
            if key and key not in keys:
                keys.append(key)

    # Keep compatibility with the original single-key configuration.
    for name in ("GROQ_API_KEY", "GROK_API_KEY"):
        key = os.getenv(name)
        if key and key not in keys:
            keys.append(key)
    return keys


async def main(model_name: str) -> None:
    if AsyncSocketModeHandler is None:
        sys.exit(
            f"Slack dependencies could not be imported: {SLACK_IMPORT_ERROR}. "
            "Install the dependencies from requirements.slack.txt before running this file."
        )

    groq_keys = configured_groq_api_keys()
    if not groq_keys:
        sys.exit(
            "Set GROQ_API_KEY_1..3 (or GROK_API_KEY_1..3) in your .env file."
        )
    if not os.getenv("SLACK_BOT_TOKEN"):
        sys.exit("Set SLACK_BOT_TOKEN in your .env file.")
    if not os.getenv("SLACK_APP_TOKEN"):
        sys.exit("Set SLACK_APP_TOKEN in your .env file.")
    langfuse_handler = create_langfuse_handler()
    mcp_client = MultiServerMCPClient(server_connection())

    async with mcp_client.session("mcp_tools") as session:
        tools = await load_mcp_tools(session)
        checkpointer = MemorySaver()
        graphs = [
            build_graph(
                tools,
                ChatGroq(
                    model=model_name,
                    temperature=0,
                    api_key=SecretStr(api_key),
                    max_retries=2,
                ),
                checkpointer=checkpointer,
            )
            for api_key in groq_keys
        ]
        app = create_slack_app(graphs, langfuse_handler)
        info = await app.client.auth_test()
        print("Bot user:", info["user"], "| user_id:", info["user_id"], "| team:", info["team"])
        handler = AsyncSocketModeHandler(app, os.environ["SLACK_APP_TOKEN"])
        await handler.start_async()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Slack Socket Mode adapter for the LangGraph MCP agent")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Groq model id or set GROQ_MODEL")
    args = parser.parse_args()
    try:
        import asyncio

        asyncio.run(main(args.model))
    except KeyboardInterrupt:
        print("\nSlack agent stopped.")
