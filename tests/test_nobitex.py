"""Nobitex adapter: Ed25519 signing, Rial<->Toman mapping, orders (mocked HTTP)."""
import base64
import json

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tradebot.exchange.nobitex import NobitexExchange, from_nobitex, split_symbol, to_nobitex
from tradebot.models import Side

PRIV = Ed25519PrivateKey.generate()
PRIV_B64 = base64.urlsafe_b64encode(PRIV.private_bytes_raw()).decode()

STATS = {"status": "ok", "stats": {
    "btc-usdt": {"isClosed": False, "latest": "60000", "volumeDst": "1000000", "dayChange": "1.5"},
    "btc-rls": {"isClosed": False, "latest": "178000000010", "volumeDst": "2750000000000", "dayChange": "0.5"},
    "usdt-rls": {"isClosed": False, "latest": "2970000", "volumeDst": "5000000000000", "dayChange": "0"},
    "foo-rls": {"isClosed": True, "latest": "1"}}}
BOOKS = {"status": "ok",
         "BTCUSDT": {"bids": [["59999.5", "0.5"]], "asks": [["60000.25", "0.25"]], "lastTradePrice": "60000"},
         "BTCIRT": {"bids": [["178000000000", "0.002339"]], "asks": [["178050000000", "0.000066"]], "lastTradePrice": "178000000010"},
         "USDTIRT": {"bids": [["2965010", "6.35"]], "asks": [["2970270", "889.04"]], "lastTradePrice": "2965010"}}


def venue(handler):
    return NobitexExchange(api_key="pub", private_key=PRIV_B64, transport=httpx.MockTransport(handler))


def public(req):
    if req.url.path == "/market/stats":
        return httpx.Response(200, json=STATS)
    if req.url.path == "/v3/orderbook/all":
        return httpx.Response(200, json=BOOKS)
    raise AssertionError(req.url)


def test_symbol_mapping():
    assert to_nobitex("BTCTMN") == "BTCIRT" and from_nobitex("BTCIRT") == "BTCTMN"
    assert split_symbol("BTCTMN") == ("btc", "rls") and split_symbol("XAUTUSDT") == ("xaut", "usdt")


def test_markets_and_stats_are_in_toman():
    ex = venue(public)
    mk = ex.markets()
    assert set(mk) == {"BTCUSDT", "BTCTMN", "USDTTMN"}           # closed market skipped
    assert mk["BTCTMN"].last_price == pytest.approx(17_800_000_001) and mk["BTCTMN"].quote == "TMN"
    assert mk["BTCUSDT"].min_notional == 5 and mk["BTCTMN"].min_notional == 300_000
    st = ex.market_stats()
    assert st["USDTTMN"].bid == pytest.approx(296_501) and st["BTCUSDT"].ask == 60000.25


def test_signed_request_verifies_and_balances_convert_rial():
    seen = {}

    def h(req):
        if req.url.path == "/users/wallets/list":
            ts, sig = req.headers["Nobitex-Timestamp"], req.headers["Nobitex-Signature"]
            msg = (ts + "POST" + "/users/wallets/list" + req.content.decode()).encode()
            PRIV.public_key().verify(base64.urlsafe_b64decode(sig), msg)       # raises if wrong
            seen["ua"] = req.headers["User-Agent"]
            assert req.headers["Nobitex-Key"] == "pub"
            return httpx.Response(200, json={"status": "ok", "wallets": [
                {"currency": "rls", "balance": "3000000", "blockedBalance": "1000000"},
                {"currency": "usdt", "balance": "12.5", "blockedBalance": "0"}]})
        return public(req)
    b = venue(h).balances()
    assert b["TMN"].free == 200_000 and b["TMN"].locked == 100_000 and b["USDT"].free == 12.5
    assert seen["ua"].startswith("TraderBot/")


def test_place_get_cancel_order_round_trip():
    bodies = []

    def h(req):
        if req.url.path.startswith("/market/orders/"):
            body = json.loads(req.content)
            bodies.append((req.url.path, body))
            order = {"id": 77, "type": "buy", "execution": "Limit", "market": "BTC-RLS", "price": "178100000000",
                     "amount": "0.0001", "matchedAmount": "0.0001", "totalPrice": "17810000", "status": "Done",
                     "fee": "0", "clientOrderId": "TBX1"}
            if req.url.path.endswith("update-status"):
                return httpx.Response(200, json={"status": "ok", "updatedStatus": "Canceled", "order": order})
            return httpx.Response(200, json={"status": "ok", "order": order})
        return public(req)
    ex = venue(h)
    o = ex.place_limit_order("BTCTMN", Side.BUY, 0.00012345678, 17_810_000_000.04, "TBX1")
    path, body = bodies[0]
    assert path == "/market/orders/add"
    assert body["srcCurrency"] == "btc" and body["dstCurrency"] == "rls" and body["execution"] == "limit"
    assert body["price"] == "178100000001" and body["amount"] == "0.000123"   # Rial integer, rounded up for a buy
    assert o.executed_qty == 0.0001 and o.avg_price == pytest.approx(17_810_000_000) and not o.active
    ex.get_order("TBX1")
    assert bodies[1] == ("/market/orders/status", {"id": 77})                  # by id once known
    ex.cancel_order("TBX1")
    assert bodies[2] == ("/market/orders/update-status", {"order": 77, "status": "canceled"})


def test_failed_order_raises_with_reason():
    def h(req):
        if req.url.path == "/market/orders/add":
            return httpx.Response(200, json={"status": "failed", "code": "InvalidOrderPrice",
                                             "message": "Price Validation Failed"})
        return public(req)
    with pytest.raises(Exception, match="Price Validation Failed"):
        venue(h).place_limit_order("BTCUSDT", Side.SELL, 0.001, 60000, "TBX2")


def test_missing_keys_refuse_private_calls():
    ex = NobitexExchange(api_key="", private_key="", transport=httpx.MockTransport(public))
    ex.api_key = ""
    ex._signer = None
    with pytest.raises(Exception, match="not configured"):
        ex.balances()


def test_orderbook_falls_back_to_all_markets_when_single_book_is_blocked():
    def h(req):
        if req.url.path == "/v3/orderbook/USDTIRT":
            return httpx.Response(403, text="<!DOCTYPE html><html>blocked</html>")
        return public(req)
    ob = venue(h).orderbook("USDTTMN")
    assert ob.best_bid == pytest.approx(296_501) and ob.best_ask == pytest.approx(297_027)


def test_taker_fee_by_quote():
    from tradebot.exchange.nobitex import NobitexExchange
    ex = NobitexExchange(api_key="", private_key="")
    assert ex.taker_fee_rate("USDTTMN") == 0.0025 and ex.taker_fee_rate("BTCUSDT") == 0.0013
