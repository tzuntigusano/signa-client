"""(Ivan 18/12) My calls › tabla de strikes, como la cadena de IBKR: los strikes alrededor del precio del subyacente
con el bid/ask/último de la call y la put de cada uno. Solo LEE precios de IBKR (reqMktData); no manda órdenes.

Una cadena viva por cuenta: al pedir otro ticker o vencimiento se cancelan las líneas de la anterior, y si nadie la
pide en IDLE_S (pantalla cerrada) también. 10 strikes arriba y 10 abajo = 41 líneas de datos (IBKR deja ~100)."""
import asyncio
import math
import time

IDLE_S = 20         # s sin que la app la pida: fuera sus líneas de datos
FIRST_WAIT = 2.0    # s esperando los primeros precios al abrirla
MAX_SIDE = 12       # strikes por encima y por debajo, como mucho
INDICES = ("SPX", "NDX", "VIX", "RUT", "XSP")
CLASS = {"SPX": "SPXW", "NDX": "NDXP", "RUT": "RUTW"}  # los que vencen cada día


class ChainError(Exception):
    pass


def clean(v) -> float | None:
    return None if v is None or (isinstance(v, float) and math.isnan(v)) or v < 0 else round(float(v), 2)


def pick_strikes(strikes, spot: float | None, n: int) -> list[float]:
    """Los n strikes más cercanos por debajo (o en) el precio y los n por encima, de menor a mayor. Sin precio, los
    del medio de la lista."""
    ks = sorted({float(k) for k in strikes})
    if not ks:
        return []
    if spot is None:
        mid = len(ks) // 2
        return ks[max(0, mid - n):mid + n]
    below = [k for k in ks if k <= spot][-n:]
    above = [k for k in ks if k > spot][:n]
    return below + above


def choose(chains, symbol: str, expiry: str):
    """De lo que devuelve reqSecDefOptParams: la cadena (clase y strikes) que tiene ese vencimiento. Preferida la de
    SMART y la clase diaria (SPXW…). None si ninguna vence ese día."""
    want = CLASS.get(symbol, symbol)
    ok = [c for c in chains if expiry in c.expirations]
    if not ok:
        return None
    return sorted(ok, key=lambda c: (c.tradingClass != want, c.exchange != "SMART"))[0]


def next_expiries(chains, expiry: str, k: int = 3) -> list[str]:
    return sorted({e for c in chains for e in c.expirations if e >= expiry})[:k]


class Chains:
    def __init__(self, broker, log=print):
        self.b, self.log = broker, log
        self.params: dict[str, tuple] = {}  # ticker -> (subyacente, cadenas de IBKR): no cambian en el día
        self.key: tuple | None = None
        self.under = None                    # ticker del subyacente
        self.tickers: dict[tuple, object] = {}  # (strike, C|P) -> ticker de IBKR
        self.strikes: list[float] = []
        self.used = 0.0
        self.idle: asyncio.TimerHandle | None = None
        self.lock = asyncio.Lock()

    async def get(self, symbol: str, expiry: str, n: int = 10) -> dict:
        symbol, n = symbol.strip().upper().lstrip("$"), max(1, min(int(n), MAX_SIDE))
        async with self.lock:
            await self.b.ensure()
            key = (symbol, expiry, n)
            if key != self.key:
                self.drop()
                try:
                    await self._open(symbol, expiry, n)
                except Exception:
                    self.drop()
                    raise
                self.key = key
            self.used = time.monotonic()
            self._arm()
            return self.snapshot()

    def _arm(self):
        if self.idle is not None:
            self.idle.cancel()
        self.idle = asyncio.get_running_loop().call_later(IDLE_S, self._idle)

    def _idle(self):
        if time.monotonic() - self.used >= IDLE_S - 0.5 and not self.lock.locked():
            self.drop()

    async def _open(self, symbol: str, expiry: str, n: int):
        from ib_async import Index, Option, Stock
        ib = self.b.ib
        if symbol not in self.params:
            und = Index(symbol, "CBOE", "USD") if symbol in INDICES else Stock(symbol, "SMART", "USD")
            if not await ib.qualifyContractsAsync(und) or not und.conId:
                raise ChainError(f"IBKR doesn't know the ticker {symbol}.")
            chains = await ib.reqSecDefOptParamsAsync(symbol, "", und.secType, und.conId)
            if not chains:
                raise ChainError(f"IBKR has no options for {symbol}.")
            self.params[symbol] = (und, chains)
        und, chains = self.params[symbol]
        ch = choose(chains, symbol, expiry)
        if ch is None:
            nxt = ", ".join(f"{e[4:6]}/{e[6:]}" for e in next_expiries(chains, expiry))
            raise ChainError(f"{symbol} has no options expiring {expiry[4:6]}/{expiry[6:]}"
                             + (f" (next: {nxt})." if nxt else "."))
        self.under = ib.reqMktData(und, "", False, False)
        spot = await self._spot()
        self.strikes = pick_strikes(ch.strikes, spot, n)
        opts = [Option(symbol, expiry, k, r, "SMART", currency="USD", tradingClass=ch.tradingClass)
                for k in self.strikes for r in ("C", "P")]
        await ib.qualifyContractsAsync(*opts)
        for o in opts:
            if getattr(o, "conId", 0):
                self.tickers[(float(o.strike), o.right)] = ib.reqMktData(o, "", False, False)
        if not self.tickers:
            raise ChainError(f"IBKR doesn't show {symbol} options for {expiry[4:6]}/{expiry[6:]}.")
        for _ in range(int(FIRST_WAIT / 0.1)):  # los primeros precios, si llegan pronto
            if sum(clean(t.bid) is not None or clean(t.ask) is not None for t in self.tickers.values()) \
                    >= len(self.tickers) // 2:
                break
            await asyncio.sleep(0.1)
        self.log(f"strike table {symbol} {expiry}: {len(self.strikes)} strikes around {spot}")

    async def _spot(self) -> float | None:
        for _ in range(int(FIRST_WAIT / 0.1)):
            px = self._under_px()
            if px is not None:
                return px
            await asyncio.sleep(0.1)
        return self._under_px()

    def _under_px(self) -> float | None:
        t = self.under
        if t is None:
            return None
        for v in (t.last, (t.bid + t.ask) / 2 if clean(t.bid) and clean(t.ask) else None, t.close):
            if clean(v):
                return clean(v)
        return None

    def snapshot(self) -> dict:
        def side(k, r):
            t = self.tickers.get((k, r))
            if t is None:
                return None
            return {"bid": clean(t.bid), "ask": clean(t.ask), "last": clean(t.last) or clean(t.close)}
        sym, exp, _n = self.key if self.key else (None, None, None)
        return {"symbol": sym, "expiry": exp, "spot": self._under_px(),
                "rows": [{"strike": k, "C": side(k, "C"), "P": side(k, "P")} for k in self.strikes]}

    def drop(self):
        """Fuera todas las líneas de datos de la cadena abierta."""
        ib = getattr(self.b, "ib", None)
        for t in [self.under, *self.tickers.values()]:
            if t is not None and ib is not None:
                try:
                    ib.cancelMktData(t.contract)
                except Exception:
                    pass
        self.under, self.tickers, self.strikes, self.key = None, {}, [], None
