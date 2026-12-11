from __future__ import annotations

import time
from datetime import datetime

import requests


class QuoteError(RuntimeError):
    """Raised when the quote provider returns no usable data."""


UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": UA,
    "Referer": "https://finance.qq.com/",
    "Accept": "application/json,text/plain,*/*",
}
INDEX_SYMBOLS = {
    "sh000001",
    "sz399001",
    "sz399006",
    "sh000688",
    "bj899050",
    "sh000300",
    "sh000905",
}


def _float(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def market_status(now: datetime | None = None) -> tuple[str, int]:
    now = now or datetime.now()
    if now.weekday() >= 5:
        return "休市", 0
    value = now.hour * 60 + now.minute
    if value < 9 * 60 + 15:
        return "未开盘", 0
    if value < 9 * 60 + 30:
        return "集合竞价", 1
    if value <= 11 * 60 + 30:
        return "交易中", 1
    if value < 13 * 60:
        return "午间休市", 0
    if value <= 15 * 60:
        return "交易中", 1
    return "已收盘", 0


class QuoteClient:
    def __init__(self) -> None:
        self._session = requests.Session()
        self._session.headers.update(HEADERS)

    def _get(self, url: str, params: dict | None = None) -> requests.Response:
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                response = self._session.get(url, params=params, timeout=(3, 7))
                response.raise_for_status()
                return response
            except requests.RequestException as exc:
                last_error = exc
                if attempt == 0:
                    time.sleep(0.2)
        raise QuoteError("网络请求失败") from last_error

    def quote_symbol(self, symbol: str) -> dict:
        response = self._get(
            f"https://qt.gtimg.cn/q={symbol}",
        )
        response.encoding = "gbk"
        for chunk in response.text.split(";"):
            chunk = chunk.strip()
            if '="' not in chunk:
                continue
            body = chunk.split('="', 1)[1].rstrip('"')
            fields = body.split("~")
            if len(fields) < 38:
                continue
            price = _float(fields[3])
            if price <= 0:
                continue
            return {
                "symbol": symbol,
                "code": fields[2] or symbol[2:],
                "name": fields[1] or symbol,
                "price": price,
                "prev_close": _float(fields[4]),
                "open": _float(fields[5]),
                "volume": _float(fields[6]),
                "time": fields[30],
                "change": _float(fields[31]),
                "pct": _float(fields[32]),
                "high": _float(fields[33]),
                "low": _float(fields[34]),
                "amount": _float(fields[37]) * 1e4,
            }
        raise QuoteError("腾讯报价为空")

    def intraday(self, symbol: str) -> dict:
        response = self._get(
            "https://web.ifzq.gtimg.cn/appstock/app/minute/query",
            params={"code": symbol},
        )
        try:
            payload = response.json()
        except ValueError as exc:
            raise QuoteError("分时数据格式错误") from exc
        node = payload.get("data", {}).get(symbol, {})
        body = node.get("data", {}) if isinstance(node, dict) else {}
        raw = body.get("data", []) if isinstance(body, dict) else []
        is_index = symbol in INDEX_SYMBOLS
        points: list[dict] = []
        for line in raw:
            parts = str(line).split()
            if len(parts) < 3:
                continue
            clock = parts[0]
            if len(clock) != 4 or not clock.isdigit():
                continue
            if not (clock <= "1130" or "1300" <= clock <= "1500"):
                continue
            try:
                price = float(parts[1])
                volume = float(parts[2])
                amount = float(parts[3]) if len(parts) > 3 else 0.0
            except (TypeError, ValueError):
                continue
            average = None
            if not is_index and volume > 0 and amount > 0:
                average = amount / (volume * 100)
            points.append(
                {
                    "time": clock,
                    "price": price,
                    "average": average,
                    "volume": volume,
                }
            )
        if not points:
            raise QuoteError("分时数据为空")
        return {
            "symbol": symbol,
            "date": str(body.get("date") or ""),
            "points": points,
        }
