"""GRABADORA de precios (solo en el PC de Ivan): bid/ask de CADA contrato que mande cualquier proveedor, cada pocos
segundos mientras esté vivo, para tener la curva completa de cada call y poder simular.

Qué grabar lo dice el servidor (sus entradas de los últimos días que no han vencido). Conexión a IB Gateway
SIEMPRE en solo lectura (readonly=True) y con su propio id de cliente: no puede mandar ni cancelar órdenes."""
import asyncio
import datetime as dt
import math
from zoneinfo import ZoneInfo

from signa.core.logs import Log

NY = ZoneInfo("America/New_York")
SAMPLE = 5          # s entre muestras
# (Ivan 01/12) el primer minuto de una call es el que decide la entrada de la sim: el contrato nuevo se pide EN CUANTO
# llega (sin esperar a la vuelta siguiente), su primer precio se manda nada más llegar y se muestrea cada segundo
# durante FAST_S. Antes el primer dato salía 5-10 s tarde (SPY 735P de Hacedor: 0.78 cuando compramos a 0.72)
FAST, FAST_S, FIRST_TICK_S = 1, 60, 3
HEARTBEAT = 60      # s: aunque no cambie, un punto por minuto (para saber que seguía igual)
OPEN, CLOSE = dt.time(9, 30), dt.time(16, 15)


_log = Log("agent")


def log(msg: str):
    _log("recorder", msg)


def market_open(now: dt.datetime | None = None) -> bool:
    now = now or dt.datetime.now(NY)
    return now.weekday() < 5 and OPEN <= now.time() <= CLOSE


def clean(v) -> float | None:
    return None if v is None or (isinstance(v, float) and math.isnan(v)) or v < 0 else round(float(v), 4)


def greeks(t) -> dict:
    """(Ivan 02/12) Lo que IBKR calcula de la opción en ese instante (modelGreeks): delta, volatilidad implícita y el
    precio del subyacente. Para simular reglas según lo dentro del dinero que esté y sobre el subyacente. Solo lo que
    haya: sin dato (o NaN) no se manda. La delta de una put es negativa: se guarda con su signo."""
    g = getattr(t, "modelGreeks", None)
    if g is None:
        return {}
    out = {}
    for k, attr in (("und", "undPrice"), ("iv", "impliedVol")):
        v = clean(getattr(g, attr, None))
        if v is not None:
            out[k] = v
    d = getattr(g, "delta", None)
    if d is not None and not (isinstance(d, float) and math.isnan(d)) and -1 <= d <= 1:
        out["delta"] = round(float(d), 4)
    return out


class Recorder:
    def __init__(self, send, port: int = 4002, client_id: int = 91, host: str = "127.0.0.1"):
        self.send = send  # corrutina: manda un dict al servidor
        self.host, self.port, self.client_id = host, port, client_id
        self.want: dict[tuple, int] = {}      # contrato -> id de la señal (la entrada) a la que van los precios
        self.tickers: dict[tuple, object] = {}
        self.last_sent: dict[tuple, tuple] = {}
        self.ib = None
        self.since: dict[tuple, float] = {}   # contrato -> cuándo se pidió (para muestrear rápido al principio)
        self._wake: asyncio.Event | None = None

    # --- qué grabar (lo manda el servidor) -----------------------------------------------------
    def set_tracks(self, items: list[dict]):
        for it in items:
            self.track(it)

    def track(self, it: dict):
        c = it.get("contract")
        if not c or not all(c[:4]):
            return
        key = (str(c[0]).upper(), float(c[1]), str(c[2]).upper(), str(c[3]))
        if key[3] < dt.datetime.now(NY).strftime("%Y%m%d"):
            return  # ya vencido
        if key not in self.want:
            self.want[key] = int(it["signal_id"])
            if self._wake is not None:
                self._wake.set()  # a por él ya, no en la vuelta siguiente

    # --- IBKR ----------------------------------------------------------------------------------
    async def _connect(self):
        from ib_async import IB
        self.ib = IB()
        await self.ib.connectAsync(self.host, self.port, clientId=self.client_id, readonly=True, timeout=15)
        self.ib.reqMarketDataType(1)
        self.tickers.clear()
        log(f"connected to IB Gateway {self.port} (read only, client {self.client_id})")

    async def _subscribe(self, key: tuple):
        from ib_async import Option
        sym, strike, right, expiry = key
        opt = Option(sym, expiry, strike, right, "SMART", currency="USD", tradingClass="SPXW" if sym == "SPX" else "")
        q = await self.ib.qualifyContractsAsync(opt)
        if not q or not getattr(q[0], "conId", 0):
            # (Ivan 01/12) sin fecha se entiende 0DTE, y no todas las acciones vencen cada día (GOOGL 290P de Hacedor
            # el martes: el motor compró la del miércoles y aquí no se grababa nada): el siguiente vencimiento con ese
            # strike, como hace el motor (broker.next_expiry)
            nxt = await self._next_expiry(sym, strike, expiry)
            if nxt:
                opt = Option(sym, nxt, strike, right, "SMART", currency="USD",
                             tradingClass="SPXW" if sym == "SPX" else "")
                q = await self.ib.qualifyContractsAsync(opt)
        if not q or not getattr(q[0], "conId", 0):
            log(f"unknown contract {sym} {strike:g}{right} {expiry}: not recorded")
            self.want.pop(key, None)
            return
        if q[0].lastTradeDateOrContractMonth[:8] != expiry:
            log(f"{sym} {strike:g}{right}: no {expiry} expiry, recording {q[0].lastTradeDateOrContractMonth[:8]}")
        self.tickers[key] = t = self.ib.reqMktData(q[0], "", False, False)
        self.since[key] = asyncio.get_running_loop().time()
        log(f"recording {sym} {strike:g}{right} {expiry}")
        for _ in range(int(FIRST_TICK_S / 0.1)):  # su primer precio en cuanto llegue
            if clean(t.bid) is not None or clean(t.ask) is not None:
                break
            await asyncio.sleep(0.1)

    async def _next_expiry(self, sym: str, strike: float, after: str) -> str | None:
        """El primer vencimiento desde `after` (incluido) que tenga ese strike, o None."""
        from ib_async import Index, Stock
        try:
            und = Index("SPX", "CBOE", "USD") if sym == "SPX" else Stock(sym, "SMART", "USD")
            await self.ib.qualifyContractsAsync(und)
            chains = await self.ib.reqSecDefOptParamsAsync(sym, "", und.secType, und.conId)
            tclass = "SPXW" if sym == "SPX" else sym
            exps = sorted({e for ch in chains if ch.tradingClass == tclass and strike in ch.strikes
                           for e in ch.expirations})
            return next((e for e in exps if e >= after), None)
        except Exception as e:
            log(f"next expiry {sym}: {type(e).__name__}: {e}")
            return None

    def _drop_expired(self):
        today = dt.datetime.now(NY).strftime("%Y%m%d")
        after_close = dt.datetime.now(NY).time() > CLOSE
        for key in [k for k in self.want if k[3] < today or (k[3] == today and after_close)]:
            self.want.pop(key, None)
            t = self.tickers.pop(key, None)
            self.since.pop(key, None)
            if t is not None and self.ib is not None:
                self.ib.cancelMktData(t.contract)

    async def _sample(self):
        now = dt.datetime.now(dt.timezone.utc)
        batch: dict[int, list] = {}
        for key, t in list(self.tickers.items()):
            bid, ask, last = clean(t.bid), clean(t.ask), clean(t.last)
            if bid is None and ask is None:
                continue
            prev = self.last_sent.get(key)
            if prev and prev[1:] == (bid, ask) and (now - prev[0]).total_seconds() < HEARTBEAT:
                continue
            self.last_sent[key] = (now, bid, ask)
            batch.setdefault(self.want[key], []).append({"ts": now.isoformat(timespec="milliseconds"),
                                                         "bid": bid, "ask": ask, "last": last, **greeks(t)})
        for signal_id, points in batch.items():
            await self.send({"type": "quotes", "signal_id": signal_id, "points": points})

    def _fast(self) -> bool:
        """¿Hay algún contrato recién pedido? Entonces se muestrea cada segundo."""
        now = asyncio.get_running_loop().time()
        return any(now - t < FAST_S for t in self.since.values())

    async def run(self):
        self._wake = asyncio.Event()
        while True:
            if not market_open():
                await asyncio.sleep(30)
                continue
            self._wake.clear()  # antes de mirar: lo que llegue mientras tanto despierta la espera de abajo
            try:
                if self.ib is None or not self.ib.isConnected():
                    await self._connect()
                self._drop_expired()
                new = [k for k in self.want if k not in self.tickers]
                for key in new:
                    await self._subscribe(key)
                    if key in self.tickers:
                        await self._sample()  # su primer precio sale ya, sin esperar a los demás
                await self._sample()
            except Exception as e:  # Gateway cerrado, reinicio diario…: se reintenta
                log(f"{type(e).__name__}: {e}; retrying")
                self.ib = None
                await asyncio.sleep(15)
                continue
            try:
                await asyncio.wait_for(self._wake.wait(), FAST if self._fast() else SAMPLE)
            except asyncio.TimeoutError:
                pass
