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

import pandas as pd
import yfinance as yf
from matplotlib.figure import Figure
from yfinance.exceptions import YFRateLimitError

from aliases import ETF_NAMES, KR_ALIASES, US_ALIASES

CACHE_FILE = Path(__file__).with_name("krx_cache.json")
KRX_CSV = ("https://raw.githubusercontent.com/FinanceData/fdr_krx_data_cache/"
           "refs/heads/master/data/listing/krx/{}.csv")
FX_SYMBOL = "KRW=X"  # 1달러 = 몇 원
QUOTE_TTL = 30       # 같은 종목은 30초 동안 다시 요청하지 않음
CHART_TTL = 60
MAX_QUOTE_AGE = timedelta(minutes=30)

POPULAR = 300        # 줄임말은 시가총액 상위 300개 종목에서만 자동으로 찾음
KST = ZoneInfo("Asia/Seoul")
# 화면 이름: (Yahoo 조회 기간, 봉 간격)
PERIODS = {"1일": ("1d", "5m"), "1주": ("5d", "30m"), "1개월": ("1mo", "1d"), "1년": ("1y", "1d")}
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
        self.popular = []  # [(Stock, 검색용 이름들)], 시가총액 순
        self.nicks = {}
        self._cache = {}
        self._charts = {}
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
        # 시가총액 순서를 지키려고 새 주식 목록을 맨 앞에 둡니다.
        # 둘 중 하나라도 실패하면 예전 목록으로 빈 곳을 채웁니다.
        old = {} if fresh and etfs else rows
        rows = {**fresh, **{s: n for part in (old, etfs) for s, n in part.items() if s not in fresh}}
        if fresh or etfs:
            CACHE_FILE.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        self.set_listing(rows)
        return len(rows)

    def set_listing(self, rows):
        """rows는 시가총액이 큰 종목부터 들어 있어야 합니다."""
        rows = {**rows, **{f"{c}.KS": n for c, n in ETF_NAMES.items() if f"{c}.KS" not in rows}}
        stocks = {s: Stock(s, n) for s, n in rows.items()}
        self.by_code = {s[:-3]: st for s, st in stocks.items()}
        self.by_name = {_key(st.name): st for st in stocks.values()}
        common = [st for st in stocks.values() if not self._is_preferred(st)]
        self.popular = [(st, _spellings(st.name)) for st in common[:POPULAR]]
        nicks = {n: self.by_code[c] for n, c in KR_ALIASES.items() if c in self.by_code}
        nicks |= {n: _us(t) for n, t in US_ALIASES.items()}
        self.nicks = nicks
        self.soft_nicks = {_soften(n): st for n, st in nicks.items()}
        self.stocks = stocks

    def _is_preferred(self, stock):
        base = re.sub(r"\d?우B?$", "", _key(stock.name))
        return base != _key(stock.name) and base in self.by_name

    def _abbreviated(self, q):
        """'두에빌'처럼 이름의 글자를 순서대로 딴 줄임말에 맞는 유명 종목."""
        if len(q) < 2:
            return []
        return [st for st, names in self.popular if any(_is_abbrev(q, n) for n in names)]

    def _nick(self, q):
        return self.nicks.get(q) or self.soft_nicks.get(_soften(q))

    def suggest(self, text, limit=25):
        """자동완성 후보를 (표시 이름, 값)으로 돌려줍니다. 네트워크를 쓰지 않습니다."""
        q = _key(text)
        if not q:
            picks = [("", self._nick(n)) for n in ("삼전", "하닉", "현차", "애플", "엔비", "테슬라", "쏙쓸", "슨피")]
        else:
            soft = _soften(q)
            picks = [(q, self._nick(q))]
            picks += [("", self.by_name.get(q))]
            if text.strip().isascii() and _is_us_ticker(q):
                picks.append(("미국 티커", _us(q)))
            # 입력 중인 별명: '쏙'만 쳐도 쏙쓸이 나옵니다.
            picks += [(n, st) for n, st in self.nicks.items() if _soften(n).startswith(soft)][:8]
            hits = [st for st in self.stocks.values() if q in _key(st.name) or st.symbol.startswith(q)]
            hits.sort(key=lambda s: not _key(s.name).startswith(q))  # 그 안에서는 시가총액 순
            picks += [("", st) for st in hits[:limit]]
            picks += [("", st) for st in self._abbreviated(q)[:limit]]
        out, seen = [], set()
        for note, st in picks:
            if st is None or st.symbol in seen:
                continue
            seen.add(st.symbol)
            if st.market == "KR":
                label, value = f"{st.name} ({st.symbol[:-3]})", st.symbol
            else:
                label, value = st.symbol, f"${st.symbol}"
            if note and _key(note) not in (_key(st.name), st.symbol):
                label = f"{note} → {label}" if note != "미국 티커" else f"{label} (미국 티커)"
            out.append((label[:100], value))
        return out[:limit]

    def resolve(self, text):
        """입력(이름, 별명, 코드, 티커)을 종목으로 바꿉니다. '$GS'는 항상 미국 티커입니다."""
        raw = text.strip()
        q = _key(raw)
        if raw.startswith("$") and _is_us_ticker(q):
            return _us(q)
        found = (self.stocks.get(q) or self.by_code.get(q) or self.nicks.get(q)
                 or self.by_name.get(q) or self._nick(q))
        if found:
            return found
        if _is_us_ticker(q):
            return _us(q)
        if len(self.stocks) <= len(ETF_NAMES):
            raise MarketError("한국 종목 목록을 아직 받지 못했어요. 잠시 후 다시 시도해 주세요.")
        # 이름 일부가 맞는 종목 -> 줄임말 순서로, 후보가 하나일 때만 고릅니다.
        # 두 글자는 이름 중간에 우연히 겹치기 쉬워서(대건 -> 현대건설) 맨 앞일 때만 인정합니다.
        def part(name):
            return bool(q) and (q in name if len(q) > 2 else name.startswith(q))
        partial = [s for s in self.stocks.values() if part(_key(s.name))]
        famous = [st for st, names in self.popular if len(q) >= 2 and any(part(n) for n in names)]
        for hits in (partial, famous, [] if partial or famous else self._abbreviated(q)):
            if len(hits) == 1:
                return hits[0]
        hits = famous or partial or self._abbreviated(q)
        if hits:
            names = ", ".join(s.name for s in hits[:5])
            raise MarketError(f"여러 종목이 검색돼요: {names}\n자동완성 목록에서 골라 주세요.")
        raise MarketError("종목을 찾지 못했어요. 이름, 줄임말, 종목코드, 미국 티커 중 하나로 입력해 주세요.")

    # ---------- 시세 ----------
    async def quote(self, symbol):
        lock = self._locks.setdefault(symbol, asyncio.Lock())
        async with lock:
            hit = self._cache.get(symbol)
            if hit and time.monotonic() - hit[0] < QUOTE_TTL:
                return hit[1]
            df, meta = await self._fetch(symbol, "5d", "1d")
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

    async def chart(self, symbol, label, prev_close):
        """(차트 이미지, 기간 수익률 %)를 돌려줍니다. 1일은 전일 종가와 비교합니다."""
        key = (symbol, label)
        hit = self._charts.get(key)
        if hit and time.monotonic() - hit[0] < CHART_TTL:
            close = hit[1]
        else:
            df, _ = await self._fetch(symbol, *PERIODS[label])
            close = df["Close"]
            if len(self._charts) > 200:
                self._charts.clear()
            self._charts[key] = (time.monotonic(), close)
        base = prev_close if label == "1일" else float(close.iloc[0])
        image = await asyncio.to_thread(draw_chart, close, symbol, label, base)
        return image, (float(close.iloc[-1]) / base - 1) * 100

    async def _fetch(self, symbol, period, interval):
        async with self._gate:
            if time.monotonic() < self._blocked_until:
                raise MarketError("시세 요청이 많아 잠시 제한됐어요. 2분쯤 뒤에 다시 시도해 주세요.")
            try:
                df, meta = await asyncio.to_thread(_history, symbol, period, interval)
            except YFRateLimitError:
                self._blocked_until = time.monotonic() + 120
                raise MarketError("시세 요청이 많아 잠시 제한됐어요. 2분쯤 뒤에 다시 시도해 주세요.")
            except Exception as e:
                print(f"[시세 오류] {symbol}: {type(e).__name__}: {e}")
                raise MarketError(f"`{symbol}` 시세를 가져오지 못했어요.") from e
        if df.empty:
            raise MarketError(f"`{symbol}` 시세가 없어요. 종목을 다시 확인해 주세요.")
        return df, meta


def _history(symbol, period, interval):
    ticker = yf.Ticker(symbol)
    df = ticker.history(period=period, interval=interval, auto_adjust=False, actions=False)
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


def draw_chart(close, symbol, label, base):
    # 서버에 한글 글꼴이 없어도 깨지지 않도록 차트에는 영문과 숫자만 씁니다.
    title = f"{symbol}  {PERIODS[label][0].upper() if label != '1주' else '1W'}"
    if label == "1일":
        close = close.tz_convert(KST)  # 미국 주식도 한국 시간으로 표시
        title += "  (KST)"
    color = "#d03b3b" if close.iloc[-1] >= base else "#2a78d6"
    # 밤과 주말의 빈 구간이 생기지 않게 시간 대신 순서로 그립니다.
    xs = range(len(close))
    fig = Figure(figsize=(8, 3.6), dpi=130, facecolor="#fcfcfb", layout="constrained")
    ax = fig.add_subplot(facecolor="#fcfcfb")
    ax.axhline(base, color="#898781", linewidth=1, linestyle=(0, (4, 4)))  # 비교 기준 가격
    ax.plot(xs, close.values, color=color, linewidth=2, solid_capstyle="round")
    ax.plot(xs[-1:], close.values[-1:], "o", color=color, markersize=7)
    ax.set_title(title, loc="left", fontsize=12, color="#0b0b0b")
    digits = 0 if market_of(symbol) == "KR" else 2
    ax.yaxis.set_major_formatter(lambda v, _: f"{v:,.{digits}f}")
    ticks, names = _ticks(close.index, label)
    ax.set_xticks(ticks, names)
    ax.grid(axis="y", color="#e1e0d9", linewidth=0.8)
    ax.spines[:].set_visible(False)
    ax.tick_params(length=0, labelsize=9, labelcolor="#52514e")
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    buf.seek(0)
    return buf


def _ticks(index, label):
    if label == "1일":  # 정각마다
        ticks = [n for n, t in enumerate(index) if t.minute == 0]
        style = "%H:%M"
    elif label == "1주":  # 날짜가 바뀔 때마다
        ticks = [n for n, t in enumerate(index) if n == 0 or t.date() != index[n - 1].date()]
        style = "%m/%d"
    else:
        ticks = list(range(0, len(index), max(1, len(index) // 6)))
        style = "%m/%d" if label == "1개월" else "%Y-%m"
    return ticks, [index[n].strftime(style) for n in ticks]


def _key(text):
    return re.sub(r"\s+", "", text).upper()


def _soften(text):
    """된소리와 ㅔ/ㅐ 차이를 없앱니다: 쏙쓸, 속슬, 쏙슬 -> 같은 글자."""
    out = []
    for ch in text:
        n = ord(ch) - 0xAC00
        if 0 <= n < 11172:
            first, vowel, last = n // 588, n % 588 // 28, n % 28
            first = {1: 0, 4: 3, 8: 7, 10: 9, 13: 12}.get(first, first)
            vowel = 5 if vowel == 1 else vowel
            ch = chr(0xAC00 + first * 588 + vowel * 28 + last)
        out.append(ch)
    return "".join(out)


READINGS = (("POSCO", "포스코"), ("NAVER", "네이버"), ("SK", "에스케이"), ("LG", "엘지"), ("LS", "엘에스"),
            ("GS", "지에스"), ("CJ", "씨제이"), ("KT", "케이티"), ("KB", "케이비"), ("DB", "디비"), ("HD", ""))


def _spellings(name):
    """검색에 쓸 이름들: 원래 이름, 한글 발음, 영문 그룹명을 뺀 이름."""
    full = _key(name)
    names = {full}
    for eng, kor in READINGS:
        if full.startswith(eng) and len(full) > len(eng) + 1:
            names |= {kor + full[len(eng):], full[len(eng):]}
    return names


def _is_abbrev(q, name):
    """첫 글자가 같고 나머지 글자가 순서대로 들어 있으면 줄임말로 봅니다."""
    rest = iter(name)
    return q[0] == name[0] and all(ch in rest for ch in q)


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
