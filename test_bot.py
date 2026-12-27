"""python -m pytest 로 실행. 인터넷과 토큰 없이 돌아갑니다."""
import asyncio
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

os.environ["DB_FILE"] = ":memory:"
import discord
import pandas as pd
import pytest

import bot as b
import market as m
from store import Store, StoreError

LIST = {"005930.KS": "삼성전자", "005935.KS": "삼성전자우", "078930.KS": "GS", "247540.KQ": "에코프로비엠"}


def frame(n=5, tz="Asia/Seoul", end="2026-12-24"):
    idx = pd.date_range(end=end, periods=n, tz=tz)
    c = [100.0 + k for k in range(n)]
    return pd.DataFrame({"Close": c, "High": c, "Low": c, "Volume": [10] * n}, index=idx)


@pytest.fixture
def env(monkeypatch):
    """한국 장중(2026-12-24 10:00 KST) 상황. prices를 바꾸면 시세가 바뀝니다."""
    prices = {"005930.KS": 50_000.0, "AAPL": 200.0, "KRW=X": 1400.0}
    stamp = pd.Timestamp("2026-12-24 10:00", tz="Asia/Seoul")

    def fake(symbol, period, interval):
        kr = symbol.endswith(".KS")
        kind = "CURRENCY" if symbol == "KRW=X" else "EQUITY"
        return frame(60 if period != "5d" else 5), {
            "currency": "KRW" if kr or kind == "CURRENCY" else "USD", "instrumentType": kind,
            "regularMarketPrice": prices[symbol], "regularMarketTime": stamp, "shortName": symbol}

    mk = m.Market()
    mk.set_listing(LIST)
    monkeypatch.setattr(m, "_history", fake)
    monkeypatch.setattr(m, "QUOTE_TTL", 0)
    monkeypatch.setattr(b.bot, "market", mk)
    monkeypatch.setattr(b.bot, "store", Store(":memory:"))
    monkeypatch.setattr(b, "trade_block_reason", lambda q: None)
    monkeypatch.setattr(b, "session_open", lambda *a, **k: True)
    return prices


def interaction(user=1):
    return NS(guild_id=9, channel_id=5, channel=None, user=NS(id=user, display_name="철수"),
              app_permissions=discord.Permissions.all(),
              response=NS(defer=AsyncMock(), send_message=AsyncMock()), followup=NS(send=AsyncMock()))


def run(command, i, *args):
    asyncio.run(command.callback(i, *args))


def test_resolve(env):
    r = lambda t: b.bot.market.resolve(t).symbol
    assert r("삼성전자") == r("005930") == r("005930.KS") == "005930.KS"
    assert r("gs") == "078930.KS" and r("$gs") == "GS"
    assert r("애플") == r("aapl") == "AAPL" and r("BRK.B") == "BRK-B"
    assert r("에코") == "247540.KQ"
    with pytest.raises(m.MarketError):
        r("없는회사")


def test_nicknames(env):
    mk = b.bot.market
    mk.set_listing({**LIST, "000660.KS": "SK하이닉스", "005380.KS": "현대차", "005387.KS": "현대차2우B",
                    "034020.KS": "두산에너빌리티", "012450.KS": "한화에어로스페이스", "267270.KS": "HD건설기계",
                    "272210.KS": "한화시스템", "042660.KS": "한화오션", "012330.KS": "현대모비스",
                    "004170.KS": "신세계", "004990.KS": "롯데지주", "0000D0.KS": "KODEX SK하이닉스레버리지"})
    r = lambda t: mk.resolve(t).symbol
    for nick, symbol in {"쏙쓸": "SOXL", "속슬": "SOXL", "솔탑투": "0167A0.KS", "솔 탑투": "0167A0.KS",
                         "삼전": "005930.KS", "하닉": "000660.KS", "하이닉스": "000660.KS", "현차": "005380.KS",
                         "슨피": "SPY", "엔비": "NVDA", "티큐": "TQQQ", "슈드": "SCHD", "곱버스": "252670.KS"}.items():
        assert r(nick) == symbol, nick
    # 사전에 없는 줄임말
    mk.set_listing({**{s: st.name for s, st in mk.stocks.items()}, "000720.KS": "현대건설", "047050.KS": "대우조선건설"})
    assert r("대설") == "047050.KS"
    assert r("두산빌리티") == "034020.KS" and r("신계") == "004170.KS" and r("롯지") == "004990.KS"
    with pytest.raises(m.MarketError):  # 후보가 여럿이면 고르지 않음
        r("한화")
    with pytest.raises(m.MarketError):
        r("가나다")
    assert mk.suggest("쏙")[0][1] in ("$SOXL", "$SOXX")
    assert mk.suggest("삼전")[0] == ("삼전 → 삼성전자 (005930)", "005930.KS")
    for text in ("", "삼", "a", "S", "현대", "엔비", "&&"):
        picks = mk.suggest(text)
        assert len(picks) <= 25 and len({v for _, v in picks}) == len(picks)
        for _, value in picks:
            mk.resolve(value)


def test_soft_aliases_do_not_collide():
    seen = {}
    for nick, target in {**m.KR_ALIASES, **m.US_ALIASES}.items():
        assert seen.setdefault(m._soften(nick), target) == target, nick


def test_period_buttons(env):
    i = interaction()
    run(b.price, i, "삼전", "1일")
    sent = i.followup.send.call_args.kwargs
    ids = [x.custom_id for x in sent["view"].children]
    assert ids == [f"chart:005930.KS:{p}" for p in m.PERIODS]
    i.edit_original_response = AsyncMock()

    async def click():
        match = b.ChartButton.__discord_ui_compiled_template__.fullmatch(ids[3])
        item = await b.ChartButton.from_custom_id(i, None, match)
        await item.callback(i)
    asyncio.run(click())
    edited = i.edit_original_response.call_args.kwargs
    assert edited["attachments"] and edited["embed"].fields[-1].name == "1년 등락률"


def test_portfolio(env):
    run(b.buy, interaction(1), "삼전", "10")
    run(b.buy, interaction(1), "애플", "1")
    env["005930.KS"], env["AAPL"] = 55_000.0, 190.0
    viewer = interaction(2)
    run(b.portfolio, viewer, NS(id=1, display_name="영희"))
    embed = viewer.followup.send.call_args.kwargs["embed"]
    assert "영희" in embed.title and "+10.00%" in embed.description and "-5.00%" in embed.description
    with pytest.raises(StoreError):
        run(b.portfolio, viewer, None)
    assert b.bot.store.find_wallet(9, 2) is None  # 보기만 해서는 참여자가 되지 않음


def test_quote_prev_close(env):
    meta = {"currency": "KRW", "instrumentType": "EQUITY", "regularMarketPrice": 104,
            "regularMarketTime": pd.Timestamp("2026-12-24 10:00", tz="Asia/Seoul")}
    q = m.make_quote("005930.KS", "삼성전자", frame(), meta)
    assert q.prev_close == 103
    with pytest.raises(m.MarketError):
        m.make_quote("BTC", None, frame(), {**meta, "currency": "USD", "instrumentType": "CRYPTOCURRENCY"})


def test_trading_hours():
    at = lambda s: datetime.fromisoformat(s)
    q = lambda s, sym="005930.KS": m.Quote(sym, "x", "KRW", 1, 1, 1, 1, 1, at(s))
    ok = at("2026-12-24T10:00+09:00")
    assert m.trade_block_reason(q("2026-12-24T09:41+09:00"), ok) is None
    assert m.trade_block_reason(q("2026-12-23T15:30+09:00"), ok)  # 휴장일이면 시세가 어제 것
    assert m.trade_block_reason(q("2026-12-24T15:30+09:00"), at("2026-12-24T15:31+09:00"))
    assert m.trade_block_reason(q("2026-12-26T10:00+09:00"), at("2026-12-26T10:00+09:00"))  # 토요일
    # 미국: 겨울 23:30 KST 개장
    assert m.session_open("US", at("2026-12-23T23:30+09:00"))
    assert not m.session_open("US", at("2026-12-23T23:29+09:00"))


def test_buy_sell_accounting():
    s = Store(":memory:", 1_000_000)
    assert s.buy(1, 1, "A", "A", 100_000, 3) == (3, 300_000, 700_000)
    s.buy(1, 1, "A", "A", 200_000, 1)
    qty, amount, profit, cash = s.sell(1, 1, "A", 150_000, 2)
    assert (amount, profit, cash) == (300_000, 50_000, 800_000)
    assert s.sell(1, 1, "A", 150_000)[2] == 50_000
    assert s.holdings(1, 1) == []
    assert s.wallet(1, 1)["cash"] == 1_100_000
    assert s.wallet(2, 1)["cash"] == 1_000_000  # 서버마다 지갑이 따로


def test_trade_limits():
    s = Store(":memory:", 1000)
    for bad in (0, -5, 11):
        with pytest.raises(StoreError):
            s.buy(1, 1, "A", "A", 100, bad)
    with pytest.raises(StoreError):
        s.sell(1, 1, "A", 100, 1)
    qty, amount, cash = s.buy(1, 1, "A", "A", 33.37)
    assert qty == 29 and cash >= 0
    with pytest.raises(StoreError):
        s.sell(1, 1, "A", 100, 30)


def test_parse_qty():
    assert b.parse_qty("1,000주") == 1000 and b.parse_qty("전부") is None
    for bad in ("-1", "1.5", "abc", "", "²"):
        with pytest.raises(StoreError):
            b.parse_qty(bad)


def test_commands(env):
    i = interaction()
    run(b.price, i, "삼성전자", "1년")
    assert i.followup.send.call_args.kwargs["files"]
    run(b.buy, i, "삼성전자", "10")
    run(b.buy, i, "$AAPL", "2")
    assert b.bot.store.wallet(9, 1)["cash"] == 10_000_000 - 500_000 - 560_000
    env["005930.KS"] = 60_000.0
    run(b.balance, i)
    fields = {f.name: f.value for f in i.followup.send.call_args.kwargs["embed"].fields}
    assert fields["총자산"] == "10,100,000원"
    run(b.ranking, i)
    assert "+1.00%" in i.followup.send.call_args.kwargs["embed"].description
    run(b.sell, i, "005930.KS", "전부")
    assert b.bot.store.trades(9, 1)[0]["profit"] == 100_000
    run(b.history, i)


def test_alert_flow(env, monkeypatch):
    i = interaction()
    run(b.alert_add, i, "삼성전자", 55_000.0, "channel")
    chan = NS(send=AsyncMock())
    monkeypatch.setattr(b.bot, "get_channel", lambda _: chan)
    asyncio.run(b.check_alerts())
    chan.send.assert_not_called()
    env["005930.KS"] = 55_000.0
    chan.send.side_effect = discord.HTTPException(NS(status=500, reason="x"), "x")
    asyncio.run(b.check_alerts())
    assert len(b.bot.store.alerts()) == 1  # 일시적 오류면 남겨 둠
    chan.send.side_effect = None
    asyncio.run(b.check_alerts())
    assert "55,000원 이상" in chan.send.call_args.args[0] and not b.bot.store.alerts()
    asyncio.run(b.check_alerts())
    assert chan.send.call_count == 2


def test_others_cannot_delete_alert(env):
    run(b.alert_add, interaction(1), "삼성전자", 1000.0, "dm")
    alert_id = b.bot.store.alerts()[0]["id"]
    assert not b.bot.store.delete_alert(alert_id, 9, 2)
    assert b.bot.store.delete_alert(alert_id, 9, 1)


def test_command_payloads():
    names = {c.name for c in b.tree.get_commands()}
    assert names == {"시세", "매수", "매도", "잔고", "포트폴리오", "랭킹", "거래내역", "알림"}
    for c in b.tree.get_commands():
        assert c.to_dict(b.tree)
