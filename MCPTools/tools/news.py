"""The Guardian news search and summarization MCP tool."""

import os
from typing import Any

import requests

from MCPTools.loader.loader import groq_news_api_key, guardian_search_limit

from ..server import mcp

GUARDIAN_SEARCH_URL = "https://content.guardianapis.com/search"


@mcp.tool()
def get_guardian_news(
    query: str,
    intent: str,
) -> dict[str, Any]:
    """Search, read, and summarize news articles for a user's intent.

    ``query`` should be a short topic or keyword phrase used for the news
    search, not the user's complete question. ``intent`` should describe what
    the user wants to find out from the articles.

    Example:
        For ``"Did Donald Trump win the 2019 election?"``, call this tool with
        ``query="Donald Trump"`` and
        ``intent="Find out whether Donald Trump won the 2019 election"``.

    The tool searches the configured news source, fetches each article's
    content and body, and asks Groq to produce a concise, evidence-grounded
    answer.

    Args:
        query: Short search keywords, such as ``"Donald Trump"``.
        intent: The user's underlying information need, such as
            ``"Find out whether Donald Trump won the 2019 election"``.

    Returns:
        A dictionary containing the generated ``summary``. Returns an
        ``error`` field when the request cannot be completed.
    """
    normalized_query = query.strip()
    normalized_intent = intent.strip()
    if not normalized_query:
        return {"error": "query cannot be empty."}
    if not normalized_intent:
        return {"error": "intent cannot be empty."}

    try:
        normalized_limit = int(guardian_search_limit)
    except (TypeError, ValueError):
        return {"error": "limit must be an integer between 1 and 50."}

    if not 1 <= normalized_limit <= 50:
        return {"error": "limit must be between 1 and 50."}

    guardian_api_key = os.getenv("THE_GUARDIAN_API") or os.getenv("GUARDIAN_API_KEY") or "test"
    search_params = {
        "q": normalized_query,
        "api-key": guardian_api_key,
        "page-size": normalized_limit,
    }

    try:
        search_response = requests.get(
            GUARDIAN_SEARCH_URL,
            params=search_params,
            timeout=30,
        )
        search_response.raise_for_status()
        search_payload = search_response.json()
    except requests.RequestException as exc:
        return {"error": f"Guardian search request failed: {exc}"}
    except ValueError:
        return {"error": "Guardian search returned invalid JSON."}

    search_data = search_payload.get("response") if isinstance(search_payload, dict) else None
    if not isinstance(search_data, dict):
        return {"error": "Guardian search did not contain a response object."}
    if search_data.get("status") != "ok":
        return {
            "error": f"Guardian search returned status: {search_data.get('status', 'unknown')}."
        }

    raw_results = search_data.get("results")
    if not isinstance(raw_results, list):
        return {"error": "Guardian search did not contain a results list."}

    completed_results: list[dict[str, Any]] = []
    detail_errors: list[str] = []
    for article in raw_results:
        if not isinstance(article, dict):
            continue

        title = article.get("webTitle", "")
        web_url = article.get("webUrl", "")
        api_url = article.get("apiUrl", "")
        if not api_url:
            detail_errors.append(f"Missing API URL for article: {title}")
            continue

        try:
            detail_response = requests.get(
                api_url,
                params={
                    "api-key": guardian_api_key,
                    "show-fields": "body",
                },
                timeout=30,
            )
            detail_response.raise_for_status()
            detail_payload = detail_response.json()
            detail_data = (
                detail_payload.get("response")
                if isinstance(detail_payload, dict)
                else None
            )
            content = detail_data.get("content") if isinstance(detail_data, dict) else None
            fields = content.get("fields") if isinstance(content, dict) else None
            body = fields.get("body") if isinstance(fields, dict) else None
            if not isinstance(body, str) or not body.strip():
                raise ValueError("article response did not contain fields.body")
        except requests.RequestException as exc:
            detail_errors.append(f"{title}: article request failed: {exc}")
            continue
        except (ValueError, TypeError) as exc:
            detail_errors.append(f"{title}: invalid article response: {exc}")
            continue

        completed_results.append(
            {
                "title": title,
                "webUrl": web_url,
                "apiUrl": api_url,
                "body": body,
            }
        )

    if not completed_results:
        error = "No Guardian articles could be loaded with article bodies."
        if detail_errors:
            error += f" First detail error: {detail_errors[0]}"
        return {"error": error}

    try:
        from groq import Groq
    except ImportError:
        return {
            "error": "Groq SDK is not installed. Install it with: pip install groq"
        }


    system_prompt = """You summarize Guardian article content to answer the user's intent.
Use only the supplied article bodies and do not invent facts.
Give a concise, direct answer to the intent.
When claims come from an article, cite it using its reference number, such as [1].
Do not include a separate bibliography or URLs in the summary.
If the articles do not establish the answer, say that clearly."""
    article_text = "\n\n".join(
        f"[{index}] {article['title']}\n{article['body']}"
        for index, article in enumerate(completed_results, start=1)
    )
    user_prompt = f"Intent: {normalized_intent}\n\nArticles:\n{article_text}"

    try:
        client = Groq(api_key=groq_news_api_key)
        completion: Any = client.chat.completions.create(
            model=os.getenv("GROQ_MODEL", "openai/gpt-oss-20b"),
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.2,
            max_tokens=800,
        )
        summary = completion.choices[0].message.content
    except Exception as exc:
        return {"error": f"Groq summarization failed: {exc}"}

    if not isinstance(summary, str) or not summary.strip():
        return {"error": "Groq returned an empty summary."}

    result: dict[str, Any] = {
        "query": normalized_query,
        "intent": normalized_intent,
        "summary": summary.strip(),
    }
    if detail_errors:
        result["warnings"] = detail_errors
    return result
