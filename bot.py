"""디스코드 주식봇: 시세 조회, 가격 알림, 모의투자."""
import asyncio
import os

import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

from datetime import timedelta
from market import PERIODS, Market, MarketError, market_of, session_open, trade_block_reason
from store import Store, StoreError, alert_hit

load_dotenv()
RED, BLUE, GRAY = 0xD03B3B, 0x2A78D6, 0x898781  # 상승, 하락, 보합
NO_PING = discord.AllowedMentions.none()
PERIOD_CHOICES = [app_commands.Choice(name=p, value=p) for p in PERIODS]


def money(value, currency="KRW"):
    return f"{value:,.0f}원" if currency == "KRW" else f"${value:,.2f}"


def signed(value):
    return f"{value:+,.0f}원"


def tone(value):
    return RED if value > 0 else BLUE if value < 0 else GRAY


def parse_qty(text):
    """'10', '1,000', '전부'를 받습니다. 전부는 None."""
    text = text.replace(",", "").replace("주", "").strip()
    if text in ("전부", "전량", "풀매수", "all"):
        return None
    if not (text.isascii() and text.isdigit() and len(text) <= 10):
        raise StoreError("수량은 `10` 같은 숫자나 `전부`로 입력해 주세요.")
    return int(text)


class StockBot(discord.Client):
    def __init__(self, store, market):
        super().__init__(intents=discord.Intents.default())
        self.store, self.market = store, market
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        self.add_dynamic_items(ChartButton)  # 봇을 다시 켜도 예전 메시지의 버튼이 동작
        refresh_listing.start()
        alert_loop.start()
        synced = await self.tree.sync()
        print(f"명령어 {len(synced)}개 등록 완료")

    async def on_ready(self):
        print(f"{self.user} 로그인 완료, 서버 {len(self.guilds)}곳")


bot = StockBot(Store(os.getenv("DB_FILE", "") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "stockbot.db"),
                     int(os.getenv("START_CASH", "10000000"))), Market())
tree = bot.tree


async def stock_choices(_, current):
    return [app_commands.Choice(name=n, value=v) for n, v in bot.market.suggest(current)]


async def unit_krw(quote):
    return quote.price if quote.currency == "KRW" else quote.price * await bot.market.fx()


# ---------- 시세 ----------
async def price_message(symbol, period):
    """시세 메시지의 (embed, 첨부 파일 목록, 버튼)을 만듭니다."""
    q = await bot.market.quote(symbol)
    arrow = "▲" if q.change > 0 else "▼" if q.change < 0 else "―"
    embed = discord.Embed(
        title=f"{q.name} ({q.symbol})", color=tone(q.change),
        description=f"## {money(q.price, q.currency)}\n"
                    f"{arrow} {money(abs(q.change), q.currency)} ({q.change_pct:+.2f}%)")
    embed.add_field(name="고가", value=money(q.high, q.currency))
    embed.add_field(name="저가", value=money(q.low, q.currency))
    embed.add_field(name="거래량", value=f"{q.volume:,}")
    embed.set_footer(text="Yahoo Finance · 시세가 지연될 수 있어요 · 가격 기준 시각")
    embed.timestamp = q.time
    files = []
    try:
        image, pct = await bot.market.chart(q.symbol, period, q.prev_close)
        embed.add_field(name=f"{period} 등락률", value=f"{pct:+.2f}%")
        embed.set_image(url="attachment://chart.png")
        files.append(discord.File(image, "chart.png"))
    except MarketError:
        embed.add_field(name="차트", value="차트를 불러오지 못했어요. 잠시 후 버튼을 다시 눌러 주세요.")
    view = discord.ui.View(timeout=None)
    for p in PERIODS:
        view.add_item(ChartButton(q.symbol, p, selected=p == period))
    return embed, files, view


class ChartButton(discord.ui.DynamicItem[discord.ui.Button],
                  template=r"chart:(?P<symbol>[A-Z0-9.\-]+):(?P<period>1일|1주|1개월|1년)"):
    def __init__(self, symbol, period, selected=False):
        self.symbol, self.period = symbol, period
        style = discord.ButtonStyle.primary if selected else discord.ButtonStyle.secondary
        super().__init__(discord.ui.Button(label=period, style=style, custom_id=f"chart:{symbol}:{period}"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["symbol"], match["period"])

    async def callback(self, i):
        await i.response.defer()
        try:
            embed, files, view = await price_message(self.symbol, self.period)
            await i.edit_original_response(embed=embed, attachments=files, view=view)
        except MarketError as e:
            await i.followup.send(str(e), ephemeral=True)


@tree.command(name="시세", description="현재가와 차트를 보여줍니다")
@app_commands.rename(stock="종목", period="기간")
@app_commands.describe(stock="종목명, 별명(삼전, 엔비), 종목코드, 미국 티커", period="차트 기간 (기본 1일)")
@app_commands.choices(period=PERIOD_CHOICES)
@app_commands.autocomplete(stock=stock_choices)
async def price(i: discord.Interaction, stock: str, period: str = "1일"):
    await i.response.defer()
    embed, files, view = await price_message(bot.market.resolve(stock).symbol, period)
    await i.followup.send(embed=embed, files=files, view=view)


# ---------- 모의투자 ----------
async def trade(i, stock, qty_text, buying):
    await i.response.defer()
    qty = parse_qty(qty_text)
    q = await bot.market.quote(bot.market.resolve(stock).symbol)
    if reason := trade_block_reason(q):
        raise MarketError(reason)
    unit = await unit_krw(q)
    if buying:
        qty, amount, cash = bot.store.buy(i.guild_id, i.user.id, q.symbol, q.name, unit, qty)
        embed = discord.Embed(title=f"매수 체결: {q.name} {qty:,}주", color=RED)
    else:
        qty, amount, profit, cash = bot.store.sell(i.guild_id, i.user.id, q.symbol, unit, qty)
        embed = discord.Embed(title=f"매도 체결: {q.name} {qty:,}주", color=BLUE)
    embed.add_field(name="체결가", value=money(q.price, q.currency))
    embed.add_field(name="거래 금액", value=money(amount))
    if not buying:
        embed.add_field(name="실현 손익", value=signed(profit))
    embed.add_field(name="남은 현금", value=money(cash))
    embed.set_footer(text="모의투자입니다 · 수수료와 세금은 없어요")
    await i.followup.send(embed=embed)


@tree.command(name="매수", description="모의투자: 가상 머니로 주식을 삽니다")
@app_commands.guild_only()
@app_commands.rename(stock="종목", qty="수량")
@app_commands.describe(stock="종목명, 별명(삼전, 엔비), 종목코드, 미국 티커", qty="숫자 또는 '전부'")
@app_commands.autocomplete(stock=stock_choices)
async def buy(i: discord.Interaction, stock: str, qty: str):
    await trade(i, stock, qty, True)


async def held_choices(i, current):
    rows = bot.store.holdings(i.guild_id, i.user.id)
    return [app_commands.Choice(name=f"{r['name']} · {r['qty']:,}주"[:100],
                                value=r["symbol"] if market_of(r["symbol"]) == "KR" else f"${r['symbol']}")
            for r in rows if current.upper() in f"{r['name']} {r['symbol']}".upper()][:25]


@tree.command(name="매도", description="모의투자: 보유한 주식을 팝니다")
@app_commands.guild_only()
@app_commands.rename(stock="종목", qty="수량")
@app_commands.describe(stock="보유 종목", qty="숫자 또는 '전부'")
@app_commands.autocomplete(stock=held_choices)
async def sell(i: discord.Interaction, stock: str, qty: str):
    await trade(i, stock, qty, False)


async def value_holdings(rows):
    """[(보유 종목, 원화 평가액, 시세 성공 여부)]. 시세를 못 받은 종목은 매입가로 계산합니다."""
    quotes = await bot.market.quotes(r["symbol"] for r in rows)
    fx = None
    if any(market_of(r["symbol"]) == "US" for r in rows):
        try:
            fx = await bot.market.fx()
        except MarketError:
            pass
    out = []
    for r in rows:
        q = quotes.get(r["symbol"])
        rate = 1 if market_of(r["symbol"]) == "KR" else fx
        ok = bool(q and rate)
        out.append((r, int(q.price * rate * r["qty"]) if ok else r["cost"], ok))
    return out


def missing_note(valued):
    missing = len({r["symbol"] for r, _, ok in valued if not ok})
    return f"{missing}종목은 시세를 받지 못해 매입가로 계산했어요" if missing else None


async def send_portfolio(i, member, wallet):
    valued = await value_holdings(bot.store.holdings(i.guild_id, member.id))
    valued.sort(key=lambda v: v[1], reverse=True)
    total = wallet["cash"] + sum(v for _, v, _ in valued)
    profit = total - wallet["start"]
    lines = []
    for r, value, ok in valued[:20]:
        gain = value - r["cost"]
        pct = gain / r["cost"] * 100 if r["cost"] else 0
        mark = "🔴" if gain > 0 else "🔵" if gain < 0 else "⚪"
        rate = f"{mark} **{pct:+.2f}%** ({signed(gain)})" if ok else "⚪ 시세 없음"
        lines.append(f"**{r['name'][:40]}** {rate}\n"
                     f"└ {r['qty']:,}주 · {money(value)} · 비중 {value / total * 100 if total else 0:.1f}%")
    if len(valued) > 20:
        lines.append(f"외 {len(valued) - 20}종목")
    embed = discord.Embed(title=f"{member.display_name}님의 포트폴리오", color=tone(profit),
                          description="\n".join(lines) or "보유한 종목이 없어요. `/매수`로 시작해 보세요.")
    embed.add_field(name="총수익률", value=f"{profit / wallet['start'] * 100:+.2f}% ({signed(profit)})")
    embed.add_field(name="총자산", value=money(total))
    embed.add_field(name="현금", value=money(wallet["cash"]))
    embed.set_footer(text=missing_note(valued))
    await i.followup.send(embed=embed)


@tree.command(name="잔고", description="모의투자: 내 현금과 종목별 수익률")
@app_commands.guild_only()
async def balance(i: discord.Interaction):
    await i.response.defer()
    await send_portfolio(i, i.user, bot.store.wallet(i.guild_id, i.user.id))


@tree.command(name="포트폴리오", description="모의투자: 다른 참여자의 종목별 수익률")
@app_commands.guild_only()
@app_commands.rename(member="참여자")
@app_commands.describe(member="볼 사람 (비우면 나)")
async def portfolio(i: discord.Interaction, member: discord.Member | None = None):
    await i.response.defer()
    member = member or i.user
    wallet = bot.store.find_wallet(i.guild_id, member.id)
    if wallet is None:
        raise StoreError(f"{member.display_name}님은 아직 모의투자에 참여하지 않았어요.")
    await send_portfolio(i, member, wallet)


@tree.command(name="랭킹", description="모의투자: 서버 수익률 순위")
@app_commands.guild_only()
@app_commands.checks.cooldown(1, 30, key=lambda i: i.guild_id)
async def ranking(i: discord.Interaction):
    await i.response.defer()
    wallets = bot.store.wallets(i.guild_id)
    valued = await value_holdings(bot.store.holdings(i.guild_id))
    totals = {w["user"]: w["cash"] for w in wallets}
    for r, value, _ in valued:
        totals[r["user"]] += value
    rate = {w["user"]: (totals[w["user"]] / w["start"] - 1) * 100 for w in wallets}
    top = sorted(totals, key=lambda u: rate[u], reverse=True)[:10]
    lines = [f"**{n}.** <@{u}> · {money(totals[u])} ({rate[u]:+.2f}%)" for n, u in enumerate(top, 1)]
    embed = discord.Embed(title="모의투자 수익률 랭킹", color=RED,
                          description="\n".join(lines) or "아직 참가자가 없어요. `/매수`로 시작해 보세요.")
    embed.set_footer(text=missing_note(valued))
    await i.followup.send(embed=embed, allowed_mentions=NO_PING)


@tree.command(name="거래내역", description="모의투자: 최근 거래 10건")
@app_commands.guild_only()
async def history(i: discord.Interaction):
    lines = []
    for t in bot.store.trades(i.guild_id, i.user.id):
        extra = "" if t["profit"] is None else f" · 손익 {signed(t['profit'])}"
        lines.append(f"<t:{t['at']}:d> **{t['side']}** {t['name'][:40]} {t['qty']:,}주 · {money(t['amount'])}{extra}")
    await i.response.send_message(embed=discord.Embed(
        title="최근 거래", color=GRAY, description="\n".join(lines) or "거래 내역이 없어요."), ephemeral=True)


# ---------- 가격 알림 ----------
alerts = app_commands.Group(name="알림", description="목표가 알림", guild_only=True)
tree.add_command(alerts)


def describe_alert(a):
    return f"**{a['name']}** {money(a['target'], a['currency'])} {'이상' if a['above'] else '이하'}"


@alerts.command(name="추가", description="목표가에 닿으면 한 번 알려줍니다")
@app_commands.rename(stock="종목", target="목표가", place="받을곳")
@app_commands.describe(stock="종목명, 별명(삼전, 엔비), 종목코드, 미국 티커", target="한국 주식은 원, 미국 주식은 달러",
                       place="기본값은 이 채널")
@app_commands.choices(place=[app_commands.Choice(name="이 채널", value="channel"),
                             app_commands.Choice(name="DM", value="dm")])
@app_commands.autocomplete(stock=stock_choices)
async def alert_add(i: discord.Interaction, stock: str, target: float, place: str = "channel"):
    await i.response.defer(ephemeral=True)
    if place == "channel":
        perms = i.app_permissions
        can_send = perms.send_messages_in_threads if isinstance(i.channel, discord.Thread) else perms.send_messages
        if not (perms.view_channel and can_send):
            raise StoreError("이 채널에 메시지를 보낼 권한이 없어요. 봇 권한을 확인하거나 DM을 선택해 주세요.")
    q = await bot.market.quote(bot.market.resolve(stock).symbol)
    above = bot.store.add_alert(i.guild_id, i.user.id, i.channel_id, q.symbol, q.name,
                                q.currency, target, q.price, place == "dm")
    await i.followup.send(f"알림을 등록했어요: **{q.name}** {money(target, q.currency)} "
                          f"{'이상' if above else '이하'} (현재 {money(q.price, q.currency)})")


@alerts.command(name="목록", description="내가 등록한 알림")
async def alert_list(i: discord.Interaction):
    rows = bot.store.alerts(i.guild_id, i.user.id)
    text = "\n".join(f"{describe_alert(a)} · {'DM' if a['dm'] else '<#%d>' % a['channel']}" for a in rows)
    await i.response.send_message(text or "등록한 알림이 없어요.", ephemeral=True)


async def alert_choices(i, _):
    return [app_commands.Choice(name=describe_alert(a).replace("**", "")[:100], value=a["id"])
            for a in bot.store.alerts(i.guild_id, i.user.id)]


@alerts.command(name="삭제", description="알림을 지웁니다")
@app_commands.rename(alert_id="알림")
@app_commands.describe(alert_id="목록에서 골라 주세요")
@app_commands.autocomplete(alert_id=alert_choices)
async def alert_delete(i: discord.Interaction, alert_id: int):
    done = bot.store.delete_alert(alert_id, i.guild_id, i.user.id)
    await i.response.send_message("알림을 지웠어요." if done else "그 알림을 찾지 못했어요.", ephemeral=True)


async def send_alert(a, price_now):
    """보냈거나 앞으로도 보낼 수 없으면 True (알림 삭제), 일시적 오류면 False."""
    text = f"<@{a['user']}> {describe_alert(a)} 도달! 현재 {money(price_now, a['currency'])}"
    try:
        if a["dm"]:
            target = bot.get_user(a["user"]) or await bot.fetch_user(a["user"])
        else:
            target = bot.get_channel(a["channel"]) or await bot.fetch_channel(a["channel"])
        await target.send(text, allowed_mentions=discord.AllowedMentions(users=True))
    except (discord.Forbidden, discord.NotFound) as e:
        print(f"[알림 {a['id']} 전송 불가, 삭제함] {e}")
    except discord.HTTPException as e:
        print(f"[알림 {a['id']} 전송 실패, 다음에 재시도] {e}")
        return False
    return True


async def check_alerts():
    # 시세 지연을 감안해 장 마감 뒤 30분까지 확인합니다.
    rows = [a for a in bot.store.alerts()
            if session_open(market_of(a["symbol"]), grace=timedelta(minutes=30))]
    quotes = await bot.market.quotes(a["symbol"] for a in rows)
    for a in rows:
        q = quotes.get(a["symbol"])
        if q and alert_hit(a, q.price) and await send_alert(a, q.price):
            bot.store.delete_alert(a["id"])


@tasks.loop(seconds=max(30, int(os.getenv("ALERT_INTERVAL", "60"))))
async def alert_loop():
    try:
        await check_alerts()
    except Exception as e:  # 한 번 실패해도 반복은 계속
        print(f"[알림 확인 오류] {type(e).__name__}: {e}")


@alert_loop.before_loop
async def before_alerts():
    await bot.wait_until_ready()


@tasks.loop(hours=12)
async def refresh_listing():
    try:
        count = await asyncio.to_thread(bot.market.load_listing)
        print(f"한국 종목 {count:,}개 불러옴")
    except Exception as e:
        print(f"[종목 목록 오류] {type(e).__name__}: {e}")


# ---------- 오류 처리 ----------
@tree.error
async def on_error(i: discord.Interaction, error: app_commands.AppCommandError):
    cause = getattr(error, "original", error)
    if isinstance(cause, (MarketError, StoreError)):
        text = str(cause)
    elif isinstance(error, app_commands.CommandOnCooldown):
        text = f"{error.retry_after:.0f}초 뒤에 다시 시도해 주세요."
    else:
        print(f"[명령어 오류] {type(cause).__name__}: {cause}")
        text = "문제가 생겼어요. 잠시 후 다시 시도해 주세요."
    try:
        if i.response.is_done():
            await i.followup.send(text, ephemeral=True)
        else:
            await i.response.send_message(text, ephemeral=True)
    except discord.HTTPException as e:
        print(f"[오류 메시지 전송 실패] {e}")


if __name__ == "__main__":
    token = os.getenv("DISCORD_TOKEN")
    if not token or token.startswith("여기에"):
        raise SystemExit(".env 파일에 DISCORD_TOKEN을 넣어 주세요. (.env.example 참고)")
    bot.run(token)
