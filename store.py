"""모의투자와 가격 알림 저장소 (SQLite). 금액은 모두 원 단위 정수입니다."""
import math
import sqlite3
import time
from pathlib import Path

DB_FILE = Path(__file__).with_name("stockbot.db")
MAX_ALERTS = 10
MAX_QTY = 1_000_000_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS wallets (
    guild INTEGER, user INTEGER, cash INTEGER NOT NULL CHECK (cash >= 0),
    start INTEGER NOT NULL, PRIMARY KEY (guild, user));
CREATE TABLE IF NOT EXISTS holdings (
    guild INTEGER, user INTEGER, symbol TEXT, name TEXT NOT NULL,
    qty INTEGER NOT NULL CHECK (qty > 0), cost INTEGER NOT NULL,
    PRIMARY KEY (guild, user, symbol));
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY, guild INTEGER, user INTEGER, symbol TEXT, name TEXT,
    side TEXT, qty INTEGER, amount INTEGER, profit INTEGER, at INTEGER);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY, guild INTEGER, user INTEGER, channel INTEGER, symbol TEXT,
    name TEXT, currency TEXT, target REAL, above INTEGER, dm INTEGER);
"""


class StoreError(Exception):
    """사용자에게 그대로 보여줄 수 있는 오류."""


class Store:
    def __init__(self, path=DB_FILE, start_cash=10_000_000):
        self.start_cash = start_cash
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    # ---------- 모의투자 ----------
    def wallet(self, guild, user):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO wallets VALUES (?,?,?,?)",
                            (guild, user, self.start_cash, self.start_cash))
        return self.db.execute("SELECT * FROM wallets WHERE guild=? AND user=?", (guild, user)).fetchone()

    def find_wallet(self, guild, user):
        """지갑을 새로 만들지 않고 찾습니다. 없으면 None."""
        return self.db.execute("SELECT * FROM wallets WHERE guild=? AND user=?", (guild, user)).fetchone()

    def wallets(self, guild):
        return self.db.execute("SELECT * FROM wallets WHERE guild=?", (guild,)).fetchall()

    def holdings(self, guild, user=None):
        if user is None:
            return self.db.execute("SELECT * FROM holdings WHERE guild=?", (guild,)).fetchall()
        return self.db.execute("SELECT * FROM holdings WHERE guild=? AND user=? ORDER BY cost DESC",
                               (guild, user)).fetchall()

    def buy(self, guild, user, symbol, name, unit_krw, qty=None):
        """unit_krw는 1주의 원화 가격. qty가 None이면 살 수 있는 만큼 전부 삽니다."""
        cash = self.wallet(guild, user)["cash"]
        if qty is None:
            qty = int(cash // unit_krw)
            while qty > 0 and math.ceil(unit_krw * qty) > cash:
                qty -= 1
            if qty < 1:
                raise StoreError(f"1주를 살 현금이 부족해요. 보유 현금은 {cash:,}원이에요.")
        _check_qty(qty)
        amount = math.ceil(unit_krw * qty)
        if amount > cash:
            raise StoreError(f"현금이 부족해요. 필요 금액 {amount:,}원, 보유 현금 {cash:,}원")
        with self.db:
            self.db.execute("UPDATE wallets SET cash=cash-? WHERE guild=? AND user=?", (amount, guild, user))
            self.db.execute(
                "INSERT INTO holdings VALUES (?,?,?,?,?,?) ON CONFLICT (guild,user,symbol) "
                "DO UPDATE SET qty=qty+excluded.qty, cost=cost+excluded.cost",
                (guild, user, symbol, name, qty, amount))
            self._log(guild, user, symbol, name, "매수", qty, amount, None)
        return qty, amount, cash - amount

    def sell(self, guild, user, symbol, unit_krw, qty=None):
        cash = self.wallet(guild, user)["cash"]
        row = self.db.execute("SELECT * FROM holdings WHERE guild=? AND user=? AND symbol=?",
                              (guild, user, symbol)).fetchone()
        if row is None:
            raise StoreError("보유하지 않은 종목이에요.")
        qty = row["qty"] if qty is None else qty
        _check_qty(qty)
        if qty > row["qty"]:
            raise StoreError(f"보유 수량보다 많아요. 현재 {row['qty']:,}주를 갖고 있어요.")
        amount = math.floor(unit_krw * qty)
        cost = row["cost"] * qty // row["qty"]  # 평균단가 방식, 전량 매도면 전액
        profit = amount - cost
        with self.db:
            if qty == row["qty"]:
                self.db.execute("DELETE FROM holdings WHERE guild=? AND user=? AND symbol=?",
                                (guild, user, symbol))
            else:
                self.db.execute("UPDATE holdings SET qty=qty-?, cost=cost-? "
                                "WHERE guild=? AND user=? AND symbol=?", (qty, cost, guild, user, symbol))
            self.db.execute("UPDATE wallets SET cash=cash+? WHERE guild=? AND user=?", (amount, guild, user))
            self._log(guild, user, symbol, row["name"], "매도", qty, amount, profit)
        return qty, amount, profit, cash + amount

    def trades(self, guild, user, limit=10):
        return self.db.execute("SELECT * FROM trades WHERE guild=? AND user=? ORDER BY id DESC LIMIT ?",
                               (guild, user, limit)).fetchall()

    def _log(self, *row):
        self.db.execute("INSERT INTO trades (guild,user,symbol,name,side,qty,amount,profit,at) "
                        "VALUES (?,?,?,?,?,?,?,?,?)", (*row, int(time.time())))

    # ---------- 알림 ----------
    def add_alert(self, guild, user, channel, symbol, name, currency, target, current, dm):
        if not math.isfinite(target) or target <= 0:
            raise StoreError("목표가는 0보다 커야 해요.")
        if target == current:
            raise StoreError("이미 목표가와 같은 가격이에요.")
        if len(self.alerts(guild, user)) >= MAX_ALERTS:
            raise StoreError(f"알림은 서버마다 {MAX_ALERTS}개까지 등록할 수 있어요.")
        above = target > current
        with self.db:
            self.db.execute("INSERT INTO alerts (guild,user,channel,symbol,name,currency,target,above,dm) "
                            "VALUES (?,?,?,?,?,?,?,?,?)",
                            (guild, user, channel, symbol, name, currency, target, above, dm))
        return above

    def alerts(self, guild=None, user=None):
        if guild is None:
            return self.db.execute("SELECT * FROM alerts").fetchall()
        return self.db.execute("SELECT * FROM alerts WHERE guild=? AND user=? ORDER BY id",
                               (guild, user)).fetchall()

    def delete_alert(self, alert_id, guild=None, user=None):
        sql, args = "DELETE FROM alerts WHERE id=?", [alert_id]
        if guild is not None:  # 사용자가 지울 때는 본인 것만
            sql += " AND guild=? AND user=?"
            args += [guild, user]
        with self.db:
            return self.db.execute(sql, args).rowcount > 0


def alert_hit(alert, price):
    return price >= alert["target"] if alert["above"] else price <= alert["target"]


def _check_qty(qty):
    if not 1 <= qty <= MAX_QTY:
        raise StoreError("수량은 1 이상이어야 하고 너무 크면 안 돼요.")
