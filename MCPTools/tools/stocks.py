"""Alpha Vantage daily stock-market MCP tools."""

from datetime import date as Date
import os
from typing import Any

import requests

from ..loader import alphavantage_api_key
from ..server import mcp


COUNTRY_SUFFIXES = {
    "US": "",
    "LON": ".LON",
    "IND": ".BSE",
    "CHN": ".SHH",
}


@mcp.tool()
def get_stock_data(
    symbol: str,
    country: str = "US",
    date: str | None = None,
) -> dict[str, Any]:
    """Return daily stock OHLC data from Alpha Vantage.

    Args:
        symbol: Ticker without an exchange suffix, for example ``IBM``,
            ``TSCO``, ``RELIANCE``, or ``600104``.
        country: Exchange literal: ``US``, ``LON``, ``IND``, or ``CHN``.
            These map to Alpha Vantage symbols ``IBM``, ``TSCO.LON``,
            ``RELIANCE.BSE``, and ``600104.SHH`` respectively.
        date: Optional date in ``YYYY-MM-DD`` format. If omitted, the most
            recent trading day returned by Alpha Vantage is used.

    Returns:
        A daily OHLCV record, or an ``error`` dictionary when the request or
        requested date is unavailable.
    """
    api_key = os.getenv("ALPHAVANTAGE_API") or alphavantage_api_key
    if not api_key:
        return {"error": "ALPHAVANTAGE_API is not configured."}

    normalized_country = country.strip().upper()
    suffix = COUNTRY_SUFFIXES.get(normalized_country)
    if suffix is None:
        return {
            "error": (
                "country must be one of: US, LON, IND, CHN. "
                "Use LON for London, IND for India, and CHN for China."
            )
        }

    normalized_symbol = symbol.strip().upper()
    if not normalized_symbol:
        return {"error": "symbol cannot be empty."}

    # Permit callers to pass an already-qualified Alpha Vantage symbol while
    # still applying the country validation above.
    qualified_symbol = (
        normalized_symbol
        if normalized_symbol.endswith(suffix) and suffix
        else normalized_symbol + suffix
    )

    requested_date = None
    if date is not None:
        try:
            requested_date = Date.fromisoformat(date)
        except ValueError:
            return {"error": "date must use YYYY-MM-DD format."}

    params = {
        "function": "TIME_SERIES_DAILY",
        "symbol": qualified_symbol,
        "apikey": api_key,
    }

    try:
        response = requests.get(
            "https://www.alphavantage.co/query",
            params=params,
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
    except requests.RequestException as exc:
        return {"error": f"Alpha Vantage request failed: {exc}"}
    except ValueError:
        return {"error": "Alpha Vantage returned invalid JSON."}

    for message_key in ("Error Message", "Information", "Note"):
        if message_key in payload:
            return {"error": f"Alpha Vantage: {payload[message_key]}"}

    series = payload.get("Time Series (Daily)")
    if not isinstance(series, dict) or not series:
        return {"error": "Alpha Vantage response did not contain daily stock data."}

    selected_date = requested_date.isoformat() if requested_date else max(series)
    candle = series.get(selected_date)
    if not isinstance(candle, dict):
        return {
            "error": f"No daily data was returned for {qualified_symbol} on {selected_date}."
        }

    required_fields = {
        "open": "1. open",
        "high": "2. high",
        "low": "3. low",
        "close": "4. close",
        "volume": "5. volume",
    }
    missing_fields = [field for field in required_fields.values() if field not in candle]
    if missing_fields:
        return {"error": f"Incomplete daily candle; missing: {', '.join(missing_fields)}."}

    return {
        "symbol": qualified_symbol,
        "country": normalized_country,
        "date": selected_date,
        "open": candle["1. open"],
        "high": candle["2. high"],
        "low": candle["3. low"],
        "close": candle["4. close"],
        "volume": candle["5. volume"],
        "source": "Alpha Vantage TIME_SERIES_DAILY",
    }
