"""종목 검색과 시세 조회."""
import asyncio
import io
import json
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import matplotlib.dates as mdates
import pandas as pd
import yfinance as yf
from matplotlib.figure import Figure
from yfinance.exceptions import YFRateLimitError

CACHE_FILE = Path(__file__).with_name("krx_cache.json")
KRX_CSV = ("https://raw.githubusercontent.com/FinanceData/fdr_krx_data_cache/"
           "refs/heads/master/data/listing/krx/{}.csv")
FX_SYMBOL = "KRW=X"  # 1달러 = 몇 원
QUOTE_TTL = 30       # 같은 종목은 30초 동안 다시 요청하지 않음
MAX_QUOTE_AGE = timedelta(minutes=30)

US_ALIASES = {
    "애플": "AAPL", "마이크로소프트": "MSFT", "엔비디아": "NVDA", "테슬라": "TSLA",
    "아마존": "AMZN", "구글": "GOOGL", "알파벳": "GOOGL", "메타": "META",
    "넷플릭스": "NFLX", "브로드컴": "AVGO", "인텔": "INTC", "팔란티어": "PLTR",
    "코카콜라": "KO", "스타벅스": "SBUX", "디즈니": "DIS", "나이키": "NKE",
    "마이크론": "MU", "퀄컴": "QCOM", "코인베이스": "COIN", "아이온큐": "IONQ",
}
SESSIONS = {
    "KR": (ZoneInfo("Asia/Seoul"), dtime(9, 0), dtime(15, 30)),
    "US": (ZoneInfo("America/New_York"), dtime(9, 30), dtime(16, 0)),
}


class MarketError(Exception):
    """사용자에게 그대로 보여줄 수 있는 오류."""


@dataclass(frozen=True)
class Stock:
    symbol: str  # Yahoo 심볼: 005930.KS, AAPL
    name: str

    @property
    def market(self):
        return market_of(self.symbol)


@dataclass(frozen=True)
class Quote:
    symbol: str
    name: str
    currency: str
    price: float
    prev_close: float
    high: float
    low: float
    volume: int
    time: datetime  # 이 가격이 체결된 시각

    @property
    def change(self):
        return self.price - self.prev_close

    @property
    def change_pct(self):
        return self.change / self.prev_close * 100 if self.prev_close else 0.0


def market_of(symbol):
    return "KR" if symbol.endswith((".KS", ".KQ")) else "US"


def session_open(market, now=None, grace=timedelta(0)):
    """시계 기준 정규장 여부. 휴장일은 trade_block_reason이 시세 시각으로 걸러냅니다."""
    tz, start, end = SESSIONS[market]
    local = (now or datetime.now(timezone.utc)).astimezone(tz)
    if local.weekday() >= 5:
        return False
    begin = datetime.combine(local.date(), start, tz)
    finish = datetime.combine(local.date(), end, tz) + grace
    return begin <= local < finish


def trade_block_reason(quote, now=None):
    """지금 매매할 수 없으면 이유를, 가능하면 None을 돌려줍니다."""
    now = now or datetime.now(timezone.utc)
    if not session_open(market_of(quote.symbol), now):
        return "지금은 정규장 시간이 아니에요. (한국 09:00~15:30, 미국 09:30~16:00 현지 시각)"
    if now - quote.time > MAX_QUOTE_AGE:
        return "최근 30분 안에 갱신된 시세가 없어요. 휴장일이거나 장 시작 직후일 수 있어요."
    return None


class Market:
    def __init__(self):
        self.stocks = {}   # symbol -> Stock (한국)
        self.by_code = {}
        self.by_name = {}
        self._cache = {}
        self._locks = {}
        self._gate = asyncio.Semaphore(4)
        self._blocked_until = 0.0

    # ---------- 종목 목록과 검색 ----------
    def load_listing(self):
        """한국 종목 목록을 받습니다. 실패하면 지난번에 저장한 목록을 씁니다."""
        rows = {}
        if CACHE_FILE.exists():
            rows = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        fresh, etfs = _download_krx(), _download_etf()
        # 둘 다 받았으면 통째로 교체하고, 하나라도 실패하면 예전 목록 위에 덮어씁니다.
        rows = {**etfs, **fresh} if fresh and etfs else {**rows, **etfs, **fresh}
        if fresh or etfs:
            CACHE_FILE.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        self.set_listing(rows)
        return len(rows)

    def set_listing(self, rows):
        stocks = {s: Stock(s, n) for s, n in rows.items()}
        self.by_code = {s[:-3]: st for s, st in stocks.items()}
        self.by_name = {_key(st.name): st for st in stocks.values()}
        self.stocks = stocks

    def suggest(self, text, limit=25):
        """자동완성 후보를 (표시 이름, 값)으로 돌려줍니다. 네트워크를 쓰지 않습니다."""
        q = _key(text)
        out = []
        if not q:
            for code in ("005930", "000660", "035420", "035720"):
                if code in self.by_code:
                    st = self.by_code[code]
                    out.append((f"{st.name} ({code})", st.symbol))
            out += [(f"{n} ({t})", f"${t}") for n, t in list(US_ALIASES.items())[:5]]
            return out[:limit]
        hits = [st for st in self.stocks.values()
                if q in _key(st.name) or st.symbol.startswith(q)]
        hits.sort(key=lambda s: (_key(s.name) != q, not _key(s.name).startswith(q), len(s.name)))
        us = [(f"{n} ({t})", f"${t}") for n, t in US_ALIASES.items() if q in n]
        if _is_us_ticker(q) and text.strip().isascii():
            us.append((f"{q.lstrip('$')} (미국 티커)", f"${q.lstrip('$')}"))
        out = us[:5] + [(f"{s.name} ({s.symbol[:-3]})", s.symbol) for s in hits]
        return [(label[:100], value) for label, value in out[:limit]]

    def resolve(self, text):
        """입력(이름, 코드, 티커)을 종목으로 바꿉니다. '$GS'는 항상 미국 티커입니다."""
        raw = text.strip()
        q = _key(raw)
        if raw.startswith("$") and _is_us_ticker(q):
            return _us(q)
        if q in self.stocks:
            return self.stocks[q]
        if q in self.by_code:
            return self.by_code[q]
        if q in self.by_name:
            return self.by_name[q]
        if q in US_ALIASES:
            return _us(US_ALIASES[q])
        if _is_us_ticker(q):
            return _us(q)
        if not self.stocks:
            raise MarketError("한국 종목 목록을 아직 받지 못했어요. 잠시 후 다시 시도해 주세요.")
        hits = [s for s in self.stocks.values() if q and q in _key(s.name)]
        if len(hits) == 1:
            return hits[0]
        if hits:
            names = ", ".join(s.name for s in sorted(hits, key=lambda s: len(s.name))[:5])
            raise MarketError(f"여러 종목이 검색돼요: {names}\n자동완성 목록에서 골라 주세요.")
        raise MarketError("종목을 찾지 못했어요. 한국은 이름이나 코드, 미국은 티커를 입력해 주세요.")

    # ---------- 시세 ----------
    async def quote(self, symbol):
        lock = self._locks.setdefault(symbol, asyncio.Lock())
        async with lock:
            hit = self._cache.get(symbol)
            if hit and time.monotonic() - hit[0] < QUOTE_TTL:
                return hit[1]
            df, meta = await self._fetch(symbol, "5d")
            name = self.stocks[symbol].name if symbol in self.stocks else None
            quote = make_quote(symbol, name, df, meta)
            self._cache[symbol] = (time.monotonic(), quote)
            return quote

    async def quotes(self, symbols):
        """여러 종목 조회. 실패한 종목은 결과에서 빠집니다."""
        symbols = list(dict.fromkeys(symbols))
        found = await asyncio.gather(*(self.quote(s) for s in symbols), return_exceptions=True)
        for item in found:
            if isinstance(item, BaseException) and not isinstance(item, MarketError):
                raise item
        return {s: q for s, q in zip(symbols, found) if isinstance(q, Quote)}

    async def fx(self):
        return (await self.quote(FX_SYMBOL)).price

    async def chart(self, symbol, period):
        df, _ = await self._fetch(symbol, period)
        return await asyncio.to_thread(draw_chart, df["Close"], symbol)

    async def _fetch(self, symbol, period):
        async with self._gate:
            if time.monotonic() < self._blocked_until:
                raise MarketError("시세 요청이 많아 잠시 제한됐어요. 2분쯤 뒤에 다시 시도해 주세요.")
            try:
                df, meta = await asyncio.to_thread(_history, symbol, period)
            except YFRateLimitError:
                self._blocked_until = time.monotonic() + 120
                raise MarketError("시세 요청이 많아 잠시 제한됐어요. 2분쯤 뒤에 다시 시도해 주세요.")
            except Exception as e:
                print(f"[시세 오류] {symbol}: {type(e).__name__}: {e}")
                raise MarketError(f"`{symbol}` 시세를 가져오지 못했어요.") from e
        if df.empty:
            raise MarketError(f"`{symbol}` 시세가 없어요. 종목을 다시 확인해 주세요.")
        return df, meta


def _history(symbol, period):
    ticker = yf.Ticker(symbol)
    df = ticker.history(period=period, interval="1d", auto_adjust=False, actions=False)
    if df.empty:
        return df, {}
    return df.dropna(subset=["Close"]), dict(ticker.history_metadata or {})


def make_quote(symbol, name, df, meta):
    currency = meta.get("currency")
    expected = "KRW" if symbol == FX_SYMBOL or market_of(symbol) == "KR" else "USD"
    kinds = {"CURRENCY"} if symbol == FX_SYMBOL else {"EQUITY", "ETF"}
    if currency != expected or meta.get("instrumentType") not in kinds:
        raise MarketError("한국·미국에 상장된 주식과 ETF만 지원해요.")
    stamp = meta.get("regularMarketTime")
    price = meta.get("regularMarketPrice")
    if stamp is None or not price or price <= 0:
        raise MarketError(f"`{symbol}`의 현재가를 확인하지 못했어요.")
    ts = pd.Timestamp(stamp, unit="s", tz="UTC") if isinstance(stamp, (int, float)) else pd.Timestamp(stamp)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    today = ts.tz_convert(df.index.tz).date() if df.index.tz else ts.date()
    before = df[[d.date() < today for d in df.index]]
    last = df.iloc[-1]
    prev = float(before["Close"].iloc[-1]) if len(before) else float(price)
    return Quote(symbol, name or meta.get("shortName") or meta.get("longName") or symbol,
                 currency, round(float(price), 4), prev, float(last["High"]), float(last["Low"]),
                 int(last["Volume"]) if pd.notna(last["Volume"]) else 0, ts.to_pydatetime())


def draw_chart(close, symbol):
    # 서버에 한글 글꼴이 없어도 깨지지 않도록 차트에는 심볼만 씁니다.
    color = "#d03b3b" if close.iloc[-1] >= close.iloc[0] else "#2a78d6"
    fig = Figure(figsize=(8, 3.6), dpi=130, facecolor="#fcfcfb", layout="constrained")
    ax = fig.add_subplot(facecolor="#fcfcfb")
    ax.plot(close.index, close.values, color=color, linewidth=2, solid_capstyle="round")
    ax.plot(close.index[-1:], close.values[-1:], "o", color=color, markersize=7)
    ax.set_title(symbol, loc="left", fontsize=12, color="#0b0b0b")
    digits = 0 if market_of(symbol) == "KR" else 2
    ax.yaxis.set_major_formatter(lambda v, _: f"{v:,.{digits}f}")
    locator = mdates.AutoDateLocator(minticks=4, maxticks=8)
    ax.xaxis.set_major_locator(locator)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%y-%m-%d"))
    ax.grid(axis="y", color="#e1e0d9", linewidth=0.8)
    ax.spines[:].set_visible(False)
    ax.tick_params(length=0, labelsize=9, labelcolor="#52514e")
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    buf.seek(0)
    return buf


def _key(text):
    return re.sub(r"\s+", "", text).upper()


def _is_us_ticker(text):
    return bool(re.fullmatch(r"\$?[A-Z]{1,5}([.-][A-Z])?", text))


def _us(ticker):
    ticker = ticker.lstrip("$").replace(".", "-")
    return Stock(ticker, ticker)


def _download_krx():
    """최근 2주 중 가장 최신 목록. 코스피는 .KS, 코스닥은 .KQ가 붙습니다."""
    for back in range(15):
        day = date.today() - timedelta(days=back)
        try:
            df = pd.read_csv(KRX_CSV.format(day.isoformat()), dtype=str)
            suffix = df["MarketId"].map({"STK": ".KS", "KSQ": ".KQ"})
            df = df[suffix.notna()]
            return dict(zip(df["Code"].str.zfill(6) + suffix.dropna(), df["Name"]))
        except Exception as e:
            if getattr(e, "code", None) != 404:
                print(f"[종목 목록 오류] {type(e).__name__}: {e}")
                return {}
    return {}


def _download_etf():
    try:
        import FinanceDataReader as fdr
        df = fdr.StockListing("ETF/KR")
        return {f"{str(c).zfill(6)}.KS": n for c, n in zip(df["Symbol"], df["Name"])}
    except Exception as e:
        print(f"[ETF 목록을 받지 못해 주식만 검색됩니다] {type(e).__name__}")
        return {}
