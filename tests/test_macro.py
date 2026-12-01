"""Public Telegram preview source, de-duplication, batching, macro claims -> scoring -> view."""
import json

import httpx

from tradebot.journal import Journal
from tradebot.models import Candle, MarketInfo
from tradebot.signals import SignalService
from tradebot.signals.macro import MacroService
from tradebot.signals.sources import RawPost, TelegramWebSource, parse_preview, text_hash

from conftest import FakeLLM, FakeVenue

PAGE = """
<div class="tgme_widget_message_wrap js-widget_message_wrap"><div class="tgme_widget_message" data-post="Chan/101">
<div class="tgme_widget_message_text js-message_text" dir="auto">مرز سومار باز شد<br/>میتونه تتر رو بده پایین</div>
<time datetime="2026-12-01T20:22:00+00:00" class="time">20:22</time></div></div>
<div class="tgme_widget_message_wrap js-widget_message_wrap"><div class="tgme_widget_message" data-post="Chan/102">
<div class="tgme_widget_message_photo_wrap"></div><time datetime="2026-12-01T20:30:00+00:00"></time></div></div>
"""


def test_parse_preview_extracts_text_posts_only():
    posts = parse_preview(PAGE, "chan")
    assert len(posts) == 1 and posts[0].message_id == "101"
    assert "تتر" in posts[0].text and "\n" in posts[0].text
    assert posts[0].ts == 1796156520


def test_web_source_returns_only_new_posts(tmp_path):
    src = TelegramWebSource(["@chan"], tmp_path, transport=httpx.MockTransport(lambda r: httpx.Response(200, text=PAGE)))
    assert len(src.fetch()) == 1
    assert src.fetch() == []


def test_text_hash_ignores_spacing_and_emoji():
    assert text_hash("BTC LONG 🌪 SL 1") == text_hash("BTC  LONG\nSL 1")


class OnePost:
    kind, role = "test", "signals"

    def __init__(self, posts):
        self.posts = posts

    def fetch(self):
        out, self.posts = self.posts, []
        return out


def test_signal_reposts_are_not_parsed_twice_and_batches_wait(tmp_path):
    j, llm, v = Journal(tmp_path / "j.db"), FakeLLM(), FakeVenue()
    posts = [RawPost("t", "@c", str(i), 1_800_000_000 + i, "$SOL LONG SL 1 TP 2") for i in range(3)]
    svc = SignalService(j, [OnePost(posts)], llm, v, "TMN", min_batch=8, max_wait_minutes=60)
    svc.poll()
    rows = j.rows("SELECT parsed, summary FROM channel_signals ORDER BY id")
    assert rows[0]["parsed"] == 0 and all(r["summary"].startswith("duplicate") for r in rows[1:])
    assert llm.calls == []                      # 1 pending < min_batch, not old enough -> wait
    assert svc.parse_pending(force=True) == 1 and len(llm.calls) == 1


def test_macro_claims_scored_and_view_tilts(tmp_path):
    t0 = 1_800_000_000
    v = FakeVenue()
    v.markets = lambda: {"USDTTMN": MarketInfo("USDTTMN", "USDT", "TMN", 0, 2, False, 300_000.0)}
    j, llm = Journal(tmp_path / "j.db"), FakeLLM()
    posts = [RawPost("t", "parvaz", str(i), t0 + i, f"news {i}") for i in range(2)]
    m = MacroService(j, [OnePost(posts)], llm, v, min_batch=10, max_wait_minutes=120)
    m.poll(force=True)
    claims = j.rows("SELECT * FROM macro_claims")
    assert len(claims) == 2 and claims[0]["price_at"] == 300_000 and claims[0]["market"] == "USDTTMN"
    view = m.view(now=t0 + 3600)
    assert view["assets"]["USDT_TMN"]["tilt"] < 0 and view["assets"]["USDT_TMN"]["label"] == "down"
    # 24h later USDT/TMN fell 1% -> the "down" claims were right
    v.candles = lambda sym, tf, s, e: [Candle(e - 3600, 297_000, 297_500, 296_500, 297_000, 1)]
    assert m.evaluate(now=t0 + 25 * 3600) == 2
    acc = m.accuracy()[("parvaz", "USDT_TMN")]
    assert acc["hits"] == 2 and acc["reliability"] > 0.5
    assert m.view(now=t0 + 25 * 3600)["assets"] == {}   # expired claims leave the view


def test_levels_usable_when_quote_unstated_but_prices_match(tmp_path):
    v = FakeVenue()
    v.markets = lambda: {"XRPUSDT": MarketInfo("XRPUSDT", "XRP", "USDT", 4, 1, True, 0.95),
                         "XRPTMN": MarketInfo("XRPTMN", "XRP", "TMN", 0, 1, True, 285_000.0)}
    svc = SignalService(Journal(tmp_path / "j.db"), [], FakeLLM(), v, "TMN")
    sym, ok, px = svc._pricing({"asset": "XRP", "quote": "", "stop": 0.9333, "targets": [0.9688, 1.0168]})
    assert sym == "XRPUSDT" and ok and px == 0.95
    assert not svc._pricing({"asset": "XRP", "quote": "", "stop": 280_000, "targets": []})[1]
