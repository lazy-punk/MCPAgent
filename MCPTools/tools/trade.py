import os
# sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

# from MCPTools.server import mcp
# from MCPTools.loader.loader import *

from ..server import mcp
from ..loader import *

from datetime import UTC, date as Date, datetime
from typing import Any

import pandas as pd
import requests

@mcp.tool()
def get_bitcoin_price(request: dict[str, Any]) -> dict[str, Any]:
    """
    Predicts Bitcoin closing price using ML model.

    Args:
        request (dict): Must include "Open", "High", and "Low" (float).
    Example:
        request = {"Open": 120334, "High": 13600, "Low": 10089}
    Returns:
        dict: Predicted closing price or error message.
    """
    try:
        # model = joblib.load("voting_regressor.joblib")
        # feature_scaler = joblib.load("feature_scaler.joblib")
        # target_scaler = joblib.load("target_scaler.joblib")
        features = pd.DataFrame({
			'Open': [float(request['Open'])],
			'High': [float(request['High'])],
			'Low': [float(request['Low'])],
		})
        features = feature_scaler.transform(features)
        target = model.predict(features).reshape(-1, 1)
        target = target_scaler.inverse_transform(target).item()
        return {"Closing Price given from the Machine Learning Model is": target}
    except Exception as e:
        return {"Unable to predict the closing price": str(e)}
    
@mcp.tool()
def get_crypto_data(symbol: str, date: str, market: str = "USD") -> dict[str, Any]:
    """Return exact daily cryptocurrency OHLC data from Alpha Vantage.

    Args:
        symbol: Digital currency symbol, for example ``BTC`` or ``ETH``.
        date: Requested date in ``YYYY-MM-DD`` format.
        market: Fiat market code, for example ``USD`` or ``EUR``.

    Returns:
        The requested daily candle, or an ``error`` dictionary if it is
        unavailable or the upstream API returns an error.
    """
    api_key = os.getenv("ALPHAVANTAGE_API") or alphavantage_api_key
    if not api_key:
        return {"error": "ALPHAVANTAGE_API is not configured."}

    normalized_symbol = symbol.strip().upper()
    normalized_market = market.strip().upper()

    try:
        requested_date = Date.fromisoformat(date)
    except ValueError:
        return {"error": "date must use YYYY-MM-DD format."}

    if requested_date > datetime.now(UTC).date():
        return {"error": f"date cannot be in the future: {date}"}

    params = {
        "function": "DIGITAL_CURRENCY_DAILY",
        "symbol": normalized_symbol,
        "market": normalized_market,
        "outputsize": "full",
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

    if "Error Message" in payload:
        return {"error": payload["Error Message"]}
    if "Note" in payload:
        return {"error": f"Alpha Vantage rate limit reached: {payload['Note']}"}

    series = payload.get("Time Series (Digital Currency Daily)")
    if not isinstance(series, dict):
        return {"error": "Alpha Vantage response did not contain daily crypto data."}

    candle = series.get(requested_date.isoformat())
    if not isinstance(candle, dict):
        return {
            "error": (
                f"No daily {normalized_symbol}/{normalized_market} data was returned "
                f"for {requested_date.isoformat()}."
            )
        }

    required_fields = {
        "open": "1. open",
        "high": "2. high",
        "low": "3. low",
        "close": "4. close",
        "volume": "5. volume",
    }
    missing_fields = [key for key in required_fields.values() if key not in candle]
    if missing_fields:
        return {"error": f"Incomplete daily candle; missing: {', '.join(missing_fields)}."}

    return {
        "symbol": normalized_symbol,
        "market": normalized_market,
        "date": requested_date.isoformat(),
        "open": candle["1. open"],
        "high": candle["2. high"],
        "low": candle["3. low"],
        "close": candle["4. close"],
        "volume": candle["5. volume"],
        "source": "Alpha Vantage DIGITAL_CURRENCY_DAILY",
    }
