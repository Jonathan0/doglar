
import os
import requests


def get_stock_price(ticker):
    api_key = os.environ.get("TWELVE_DATA_API_KEY")

    if not api_key:
        raise ValueError("Missing TWELVE_DATA_API_KEY secret")

    url = "https://api.twelvedata.com/price"

    params = {
        "symbol": ticker,
        "apikey": api_key
    }

    response = requests.get(url, params=params, timeout=15)
    response.raise_for_status()

    data = response.json()

    if "price" not in data:
        raise ValueError(f"API error: {data}")

    return float(data["price"])


if __name__ == "__main__":
    ticker = os.environ.get("STOCK_TICKER", "").strip().upper()

    if not ticker:
        raise ValueError("Please enter a ticker symbol")

    price = get_stock_price(ticker)

    print(f"Stock ticker: {ticker}")
    print(f"Latest available price: ${price:,.2f}")

