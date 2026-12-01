"""LangGraph agent that calls this repo's MCP tools whenever the prompt needs them.

Run it:        python agent.py            (optionally: python agent.py --model <groq-model-id>)
Stop it:       type  quit / exit / stop / bye  (or press Ctrl-C / Ctrl-D)
New topic:     type  /new  to forget the conversation so far

How it works
------------
                +--------+   tool calls?   +-------+
   START ---->  | agent  | --------------> | tools |
                +--------+ <-------------- +-------+
                     |        results
                     | no tool calls
                     v
                    END   (answer is printed, then the loop asks you for the next query)

* ``agent``  : Groq chat model bound to the MCP tools. It decides per prompt whether a tool
               is needed, and can chain several tool calls before answering.
* ``tools``  : LangGraph ``ToolNode`` that executes the requested MCP tools.
* The outer ``while`` loop in ``chat_loop`` keeps asking for queries until you stop it.
  A ``MemorySaver`` checkpointer keeps the conversation, so follow-up questions work.
"""
import argparse
import asyncio
import json
import os
import sys
import uuid
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage, trim_messages
from langchain_groq import ChatGroq
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.tools import load_mcp_tools
from langgraph.checkpoint.memory import MemorySaver
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition
from rich.console import Console
from rich.markdown import Markdown
from rich.text import Text

try:
    from langfuse.langchain import CallbackHandler
except ImportError:  # Langfuse is optional until observability is configured.
    CallbackHandler = None

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
console = Console()

DEFAULT_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
STOP_WORDS = {"quit", "exit", "stop", "bye", "q", ":q"}
NEW_CHAT_WORDS = {"/new", "/clear", "/reset"}

# Max graph steps for ONE user query (each agent or tools hop is a step). Prevents endless tool loops.
RECURSION_LIMIT = 25
# Only the most recent messages are sent to the model, so long chats do not overflow its context.
# Kept larger than what one query can add (about RECURSION_LIMIT messages) so a turn is never cut.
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
                    "Authorization": f"Bearer {os.environ.get('MCP_API_KEY', "infien")}",
                },
            }
        }


def build_graph(tools, llm):
    """Compile the agent <-> tools graph with in-memory conversation state."""
    llm_with_tools = llm.bind_tools(tools)

    async def call_model(state: MessagesState):
        history = trim_messages(
            state["messages"],
            strategy="last",
            token_counter=len,  # count messages, not tokens
            max_tokens=MAX_HISTORY_MESSAGES,
            start_on="human",
        )
        messages = [SystemMessage(content=system_prompt())] + _flatten_tool_messages(history)
        response = await llm_with_tools.ainvoke(messages)
        return {"messages": [response]}

    builder = StateGraph(MessagesState)
    builder.add_node("agent", call_model)
    builder.add_node("tools", ToolNode(tools))  # tool errors are returned to the model, not raised
    builder.add_edge(START, "agent")
    builder.add_conditional_edges("agent", tools_condition)  # -> "tools" if tool calls, else END
    builder.add_edge("tools", "agent")
    return builder.compile(checkpointer=MemorySaver())


def _text(content) -> str:
    """Message content can be a string or a list of content blocks; return plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                parts.append(str(block.get("text", "")))
            else:
                parts.append(str(block))
        return "\n".join(p for p in parts if p)
    return str(content)


def _flatten_tool_messages(messages: list) -> list:
    """MCP tool results arrive as a list of content blocks; Groq expects plain-string tool content.

    Returns copies, so the stored conversation state is left untouched.
    """
    flattened = []
    for message in messages:
        if isinstance(message, ToolMessage) and not isinstance(message.content, str):
            message = message.model_copy(update={"content": _text(message.content)})
        flattened.append(message)
    return flattened


def _preview(text: str, limit: int = 300) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + " ..."


async def run_turn(graph, user_text: str, config: dict) -> None:
    """Send one user query through the graph and print what happens along the way."""
    async for update in graph.astream({"messages": [("user", user_text)]}, config, stream_mode="updates"):
        for payload in update.values():
            for message in payload.get("messages", []):
                if isinstance(message, AIMessage):
                    if message.tool_calls:
                        for call in message.tool_calls:
                            # Text() is used (not a str) so "[...]" in args is never read as rich markup
                            console.print(
                                Text(f"  [tool] {call['name']}({_preview(json.dumps(call['args']), 200)})", style="cyan")
                            )
                    elif message.content:
                        console.print()
                        console.print(Text("Agent", style="bold green"))
                        console.print(Markdown(_text(message.content)))
                        console.print()
                elif isinstance(message, ToolMessage):
                    console.print(Text(f"  [result] {_preview(_text(message.content))}", style="dim"))

async def chat_loop(graph, langfuse_handler=None) -> None:
    """Keep asking for queries until the user types a stop word."""

    def new_config() -> dict:
        config = {
            "configurable": {"thread_id": uuid.uuid4().hex},
            "recursion_limit": RECURSION_LIMIT,
        }
        if langfuse_handler is not None:
            config["callbacks"] = [langfuse_handler]
        return config

    config = new_config()
    print("MCP agent ready. Ask anything. Type 'quit' to stop, '/new' to start a fresh conversation.\n")

    while True:
        try:
            user_text = (await asyncio.to_thread(input, "You: ")).strip()
        except EOFError:
            break
        if not user_text:
            continue
        lowered = user_text.lower()
        if lowered in STOP_WORDS:
            break
        if lowered in NEW_CHAT_WORDS:
            config = new_config()
            print("Started a new conversation.\n")
            continue

        try:
            await run_turn(graph, user_text, config)
        except GraphRecursionError:
            print("\nAgent: I stopped because this took too many tool steps. Try a simpler question.\n")
        except Exception as exc:  # API/rate-limit/tool-format errors should not end the session
            print(f"\n[error] {type(exc).__name__}: {_preview(str(exc), 500)}\n")


def create_langfuse_handler():
    """Create the Langfuse callback when observability credentials are configured."""
    if CallbackHandler is None:
        return None

    if not os.getenv("LANGFUSE_PUBLIC_KEY") or not os.getenv("LANGFUSE_SECRET_KEY"):
        return None

    return CallbackHandler()


async def main(model_name: str) -> None:
    api_key = os.getenv("GROQ_API_KEY") or os.getenv("GROQ_API_KEY_2")
    if not api_key:
        sys.exit("Set GROQ_API_KEY (or GROQ_API_KEY_2) in your .env file.")

    langfuse_handler = create_langfuse_handler()
    if langfuse_handler is not None:
        print("Langfuse observability enabled")
    elif CallbackHandler is not None:
        print("Langfuse observability disabled: set LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY")

    llm = ChatGroq(model=model_name, temperature=0, api_key=api_key, max_retries=2)
    mcp_client = MultiServerMCPClient(server_connection())

    # One session = one MCP server process for the whole chat (not one per tool call).
    async with mcp_client.session("mcp_tools") as session:
        tools = await load_mcp_tools(session)
        print(f"Model: {model_name} | Loaded {len(tools)} MCP tools: {', '.join(t.name for t in tools)}")
        graph = build_graph(tools, llm)
        await chat_loop(graph, langfuse_handler)
    print("Bye!")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="LangGraph agent over the MCP tools")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Groq model id (or set GROQ_MODEL)")
    args = parser.parse_args()
    try:
        asyncio.run(main(args.model))
    except KeyboardInterrupt:
        print("\nBye!")