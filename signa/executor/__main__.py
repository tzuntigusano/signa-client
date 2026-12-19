"""EJECUTOR de Signa (en el PC de cada usuario): el brazo con IBKR y con sus bots de Telegram. NO decide nada: el
motor (en el servidor) le pide «plan / quote / execute / set_stop…» y él lo hace con el broker.py de siempre.

    venv\\Scripts\\python -m signa.executor

Configuración local en %APPDATA%\\Signa\\executor.json (nada de esto sale del PC):
    {"paper": {"port": 4002, "client_id": 95},
     "live":  {"port": 4001, "client_id": 96},
     "telegram": {"hacedor": {"token": "...", "chat_id": "...", "username": "..."}}}
Los bots se enlazan desde la app (pantalla Telegram) y el ejecutor los recoge al vuelo (signa.core.bots).
La clave de la app se lee del llavero (la misma de la app). Solo se conecta a la cuenta (paper/live) que el
servidor pida para un proveedor.
"""
import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import aiohttp

from signa import __version__
from signa.core import bots, link, logs, test_card, wire
from signa.core.appkey import saved_key
from signa.core.logs import HOME, Log, single_instance

sys.path.insert(0, str(Path(__file__).with_name("copier")))
from broker import DONE, Broker, Plan, PlanError  # noqa: E402
from calls import Call, Leg  # noqa: E402
from telegram_ui import Telegram  # noqa: E402

from signa.executor import keepalive  # noqa: E402
from signa.executor.ibevents import IbEvents  # noqa: E402
from signa.executor import rivals  # noqa: E402
from signa.executor.accounts import SignaBroker  # noqa: E402
from signa.executor.under import Under  # noqa: E402
from signa.executor.chain import Chains  # noqa: E402

_log = Log("executor")
LOCK_PORT = 47691
RETRY = (2, 5, 10, 30)
GW_WAIT = 8  # s: lo que espera una acción de Gateway pedida desde el móvil antes de contestar «working»
STATUS = HOME / "executor_status.json"  # lo lee la pantalla IBKR de la app (solo local)
SUMMARY_TAGS = {"NetLiquidation": "net_liq", "AvailableFunds": "available", "BuyingPower": "buying_power"}
DEFAULTS = {"paper": {"port": 4002, "client_id": 95}, "live": {"port": 4001, "client_id": 96}, "telegram": {}}


def log(msg: str):
    _log("executor", msg)


def load_config() -> dict:
    f = HOME / "executor.json"
    cfg = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    return {**DEFAULTS, **cfg}


async def port_open(port: int, timeout: float = 1.0) -> bool:
    """¿Responde el IB Gateway en ese puerto? (abrir y cerrar sin saludo: el Gateway no lo cuenta como cliente)"""
    try:
        _r, w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), timeout)
    except (OSError, asyncio.TimeoutError):
        return False
    w.close()
    return True


def chosen_account(name: str) -> str:
    """La cuenta de IBKR elegida en Signa › IBKR para paper/live (solo cuenta si el usuario de IBKR ve varias).
    Se lee del fichero cada vez: la app la cambia sin reiniciar el ejecutor."""
    return str((bots.load().get("ib_accounts") or {}).get(name) or "")


def account_status(cfg: dict, broker: Broker | None, gateway: bool) -> dict:
    """Estado de una cuenta para la app, con lo que ib_async ya tiene en memoria (no pide nada aquí)."""
    st = {"port": int(cfg["port"]), "client_id": int(cfg["client_id"]), "gateway": gateway,
          "used": broker is not None, "connected": bool(broker and broker.ib.isConnected())}
    if broker is not None and len(getattr(broker, "accounts", [])) > 1:  # varias cuentas: el selector de la app
        st["ib_accounts"] = list(broker.accounts)
        st["choice_error"] = broker.choice_error
    if not st["connected"]:
        return st
    ib = broker.ib
    st["account"] = broker.account
    vals: dict[str, float] = {}
    for v in ib.accountValues():
        key = SUMMARY_TAGS.get(v.tag)
        if key and v.currency in ("USD", "BASE") and (key not in vals or v.currency == "USD"):
            try:
                vals[key] = float(v.value)
            except ValueError:
                pass
    st.update(vals)
    st["positions"] = sum(1 for p in ib.positions() if p.position)
    st["orders"] = len(ib.openTrades())
    return st


def order_kind(t) -> str:
    """sl | tp | sell (venta a mercado o a tu precio aún sin llenar) | buy."""
    o = t.order
    if o.action == "BUY":
        return "buy"
    if o.orderType in ("STP", "STP LMT"):
        return "sl"
    return "tp" if o.orderRef == Broker.TP_REF else "sell"


def live_order(t) -> dict:
    """Una orden viva tal y como la enseña Trades (fila hija de su operación, con su botón de cancelar)."""
    o = t.order
    px = o.auxPrice if o.orderType in ("STP", "STP LMT") else o.lmtPrice if o.orderType == "LMT" else None
    px = px if isinstance(px, (int, float)) and 0 < px < 1e9 else None  # IBKR pone 1.79e308 cuando no hay
    return {"id": o.orderId, "kind": order_kind(t), "action": o.action, "qty": o.totalQuantity, "type": o.orderType,
            "price": px, "status": t.orderStatus.status}


def protections(b: Broker) -> dict:
    """{conId: {"sl": [cantidades], "tp": [cantidades], "live": [órdenes]}} de las órdenes vivas de ESTE programa, con
    las mismas funciones del broker del copiador (_our_stops / _our_tps). «live» (0.1.25): todas, también las ventas
    y compras aún sin llenar, para Trades y para no mandar una venta encima de otra."""
    out = {}
    trades = [t for t in b.ib.openTrades() if t.orderStatus.status not in DONE]
    for cid in {t.contract.conId for t in trades}:
        con = type("C", (), {"conId": cid})()
        out[str(cid)] = {"sl": [t.order.totalQuantity for t in b._our_stops(con)],
                         "tp": [t.order.totalQuantity for t in b._our_tps(con)],
                         "live": [live_order(t) for t in trades if t.contract.conId == cid]}
    return out


def positions(b: Broker) -> dict:
    """{conId: contratos} de la cuenta según IBKR (lo que ib_async ya tiene: sin peticiones nuevas). Para el cuadre
    del servidor: la cuenta ENTERA (otros programas pueden tener más del mismo contrato)."""
    return {str(p.contract.conId): p.position for p in b.ib.positions() if p.position}


class Executor:
    def __init__(self, cfg: dict, key: str):
        self.cfg, self.key = cfg, key
        self.brokers: dict[str, Broker] = {}
        self.unders: dict[str, Under] = {}  # cuenta -> sus órdenes «vender al precio del subyacente» (under.py)
        self.chains: dict[str, Chains] = {}  # cuenta -> la tabla de strikes de My calls (chain.py)
        self.bots: dict[str, Telegram] = {}
        self.bot_tasks: dict[str, asyncio.Future] = {}
        self.test_cards: dict[int, dict] = {}  # message_id -> estado de la tarjeta de prueba (core.test_card)
        self.account_subs: set[str] = set()
        self.reconnecting: set[str] = set()
        self.ws: aiohttp.ClientWebSocketResponse | None = None

    # --- IBKR ---------------------------------------------------------------------------------------
    def broker(self, account: str) -> Broker:
        if account not in ("paper", "live"):
            raise ValueError(f"unknown account {account!r}")
        if account not in self.brokers:
            c = self.cfg[account]
            self.brokers[account] = SignaBroker(
                "127.0.0.1", int(c["port"]), int(c["client_id"]), live=account == "live",
                wanted=lambda acc=account: chosen_account(acc),
                on_choice=lambda text: self.alert(f"⚠️ IBKR ({account}): {text}"))
            self.unders[account] = Under(account, self.brokers[account], log)
            IbEvents(account, log, alert=lambda text, acc=account: self.alert(text, acc)).attach(
                self.brokers[account].ib)  # al log (diagnóstico)
        return self.brokers[account]

    async def rpc(self, method: str, a: dict):
        """Una llamada del motor. Devuelve algo que se pueda mandar en JSON."""
        if method.startswith("tg_"):
            return await self.telegram(method, a)
        if method == "diag":  # panel de admin › usuario › Status & logs: su estado y sus logs (sin secretos ni dinero)
            return await asyncio.to_thread(logs.diagnostics, bool(a.get("logs")))
        if method == "ibkr":  # IBKR del móvil (0.1.30): lo mismo que la pantalla IBKR del PC
            return await self.ibkr_status()
        if method == "gw":  # IBKR del móvil: conectar / desconectar / reiniciar un Gateway
            return await self.gateway_action(str(a.get("account")), str(a.get("action")))
        b = self.broker(a.get("account", "paper"))
        if method == "ensure":
            await b.ensure()
            return {"client_id": b.client_id}
        if method in ("plan", "next_day_plan"):
            c = wire.call_from(a["call"], Call, Leg)
            p = await (b.plan(c, a.get("suggest", True)) if method == "plan" else b.next_day_plan(c, a.get("days", 5)))
            return {"plan": wire.plan_to(p) if p else None, "call": wire.call_to(c)}
        if method == "spot":  # precio del subyacente (prueba diaria: elegir el strike). Solo lectura
            from ib_async import Index, Stock
            await b.ensure()
            sym = str(a.get("symbol", "SPY")).upper()
            con = Index(sym, "CBOE", "USD") if sym in ("SPX", "NDX", "VIX") else Stock(sym, "SMART", "USD")
            await b.ib.qualifyContractsAsync(con)
            [t] = await b.ib.reqTickersAsync(con)
            px = t.marketPrice()
            return None if px != px else float(px)  # NaN -> None
        if method == "chain":  # (18/12) My calls › tabla de strikes. Solo lectura
            acc = a.get("account", "paper")
            ch = self.chains.setdefault(acc, Chains(b, log))
            return await ch.get(str(a.get("symbol", "")), str(a.get("expiry", "")), int(a.get("n", 10)))
        if method == "expiry_by_price":
            r = await b.expiry_by_price(wire.call_from(a["call"], Call, Leg), a["price"], a.get("tries", 4))
            return list(r) if r else None
        plan = wire.plan_from(a["plan"], Plan) if "plan" in a else None
        if method == "quote":
            bid, ask = await b.quote(plan)
            return {"bid": bid, "ask": ask, "info": wire._plain(plan.info)}
        cb = self._callback(a.get("cb"))
        under = self.unders[a.get("account", "paper")]
        if method == "execute":
            if plan.action == "SELL" and plan.contract is not None:  # vende el motor: fuera la del subyacente
                await under.before_sell(plan.contract.conId)
            return await b.execute(plan, a.get("limit"), on_fill=cb)
        if method == "under_set":  # Trades › Trade › vender al precio del subyacente
            return await under.set(plan, a["symbol"], a["level"], a["op"], a.get("kind", "tp"))
        if method == "under_remove":
            return await under.remove(plan, a.get("kind"))
        if method == "set_stop":
            return await b.set_stop(plan, a["stop"], a.get("stop_limit", False), on_fill=cb)
        if method == "set_tp":
            return await b.set_tp(plan, a["price"], on_fill=cb)
        if method == "remove_protect":
            return await b.remove_protect(plan, a["kind"])
        if method == "cancel_order":  # Trades › la orden viva de una operación › Cancel (0.1.25)
            await b.ensure()
            oid, cid = int(a["order_id"]), int(a["con_id"])
            trs = [t for t in b.ib.openTrades() if t.order.orderId == oid and t.contract.conId == cid
                   and t.orderStatus.status not in DONE]
            if not trs:
                return f"ℹ️ #{oid} isn't working any more (filled or cancelled)"
            await b._cancel(trs)
            st = trs[0].orderStatus.status
            if st == "Filled":
                return f"ℹ️ #{oid} filled before it could be cancelled"
            return f"✅ #{oid} cancelled" if st in ("Cancelled", "ApiCancelled") else f"⏳ #{oid} → {st}"
        if method == "executions":
            await b.ensure()
            return [{"side": f.execution.side, "client_id": getattr(f.execution, "clientId", None),
                     "order_id": getattr(f.execution, "orderId", None),  # el hub adopta sus compras pendientes
                     "shares": f.execution.shares, "price": f.execution.price, "exec_id": f.execution.execId,
                     "time": f.execution.time.isoformat() if getattr(f.execution, "time", None) else None,
                     "con_id": f.contract.conId} for f in await b.ib.reqExecutionsAsync()]
        if method == "qualify":
            await b.ensure()
            cs = [wire.contract_from(c) for c in a["contracts"]]
            await b.ib.qualifyContractsAsync(*cs)
            return [wire.contract_to(c) for c in cs]
        raise ValueError(f"unknown method {method}")

    async def ibkr_status(self) -> dict:
        """Los dos Gateway (proceso, API, login guardado con el usuario tapado) y la conexión de Signa con cada
        cuenta (con su dinero: solo lo ve el dueño, en su móvil). Sin efectos: no suscribe ni reconecta."""
        from signa.app import local
        gws = await asyncio.to_thread(local.gateway_states)
        accounts = {name: account_status(self.cfg[name], self.brokers.get(name),
                                         await port_open(int(self.cfg[name]["port"])))
                    for name in ("paper", "live")}
        return {"gateways": gws, "accounts": accounts}

    async def gateway_action(self, account: str, action: str) -> dict:
        """Lo hace en un hilo; si tarda más de GW_WAIT (parar/reiniciar espera al Gateway) sigue solo y se contesta
        «working»: el móvil ve el resultado en el siguiente estado."""
        from signa.app import local
        log(f"IBKR from the phone: {action} {account} Gateway")
        task = asyncio.ensure_future(asyncio.to_thread(local.gateway_action, account, action))
        try:
            return {"done": True, "how": await asyncio.wait_for(asyncio.shield(task), GW_WAIT)}
        except asyncio.TimeoutError:
            task.add_done_callback(lambda t: t.cancelled() or not t.exception() or
                                   log(f"IBKR {action} {account} failed: {t.exception()}"))
            return {"done": False, "how": "working"}

    def _callback(self, cb: int | None):
        """La orden se llena MÁS TARDE: se avisa al motor con el mismo id."""
        if cb is None:
            return None

        def fire(*args):
            if self.ws is not None and not self.ws.closed:
                asyncio.ensure_future(self.ws.send_json({"type": "cb", "cb": cb, "args": wire._plain(list(args))}))
        return fire

    async def ticks(self):
        """Cada segundo, bid/ask de todo lo suscrito (el motor lo lee al instante con peek()). Y cada 2 s, los SL y
        TP vivos de este programa por contrato: con eso el motor sabe si a una operación le falta su protección
        (_heal la repone; sin esto, a través del puente creía que siempre la tenía)."""
        n = 0
        while True:
            await asyncio.sleep(1)
            n += 1
            if self.ws is None or self.ws.closed:
                continue
            for account, b in self.brokers.items():
                items = {}
                for cid, t in list(b._subs.items()) + list(b._hot.items()):
                    bid, ask = wire._plain(t.bid), wire._plain(t.ask)
                    if bid is not None or ask is not None:
                        items[str(cid)] = [bid, ask]
                if items:
                    await self.ws.send_json({"type": "ticks", "account": account, "items": items})
                if n % 2 == 0 and b.ib.isConnected():
                    under = self.unders.get(account)
                    if under is not None:
                        try:
                            await under.keep()
                        except Exception as e:  # que un fallo aquí no pare los precios ni la foto de órdenes
                            log(f"under {account}: {type(e).__name__}: {e}")
                    st = account_status(self.cfg[account], b, True)
                    await self.ws.send_json({"type": "orders", "account": account, "items": protections(b),
                                             "under": under.snapshot() if under is not None else {},
                                             "positions": positions(b), "net_liq": st.get("net_liq")})

    # --- Telegram -----------------------------------------------------------------------------------
    def alert(self, text: str, account: str | None = None):
        """Un aviso de IBKR para el usuario (otra sesión con su usuario…) por su bot de HACEDOR (o, sin él, el primero
        de sus bots). (Ivan 25/11) Antes se mira qué más de IBKR hay abierto en este ordenador (rivals): así dice si
        es TWS, un Gateway que sobra… o que tiene que ser el móvil, la web u otro ordenador."""
        asyncio.ensure_future(self._alert(text, account))

    async def _alert(self, text: str, account: str | None):
        if account:
            found = await asyncio.to_thread(rivals.check, account)
            text = f"{text}\n\n{found}"
        for line in text.splitlines():
            if line.strip():
                log(line)
        bot = self.bots.get("hacedor") or next(iter(self.bots.values()), None)
        if bot is not None:
            await bot.send(text)

    async def telegram(self, method: str, a: dict):
        bot = self.bots.get(a.get("provider"))
        if bot is None:
            return None  # sin bot para ese proveedor: el motor sigue igual
        if method == "tg_send":
            return await bot.send(a["text"], buttons=a.get("buttons"), force_reply=a.get("force_reply", False),
                                  silent=a.get("silent", False), html=a.get("html", False))
        if method == "tg_edit":
            return await bot.edit(a["message_id"], a["text"], buttons=a.get("buttons"), html=a.get("html", False),
                                  live=a.get("live", False))
        if method == "tg_delete":
            return await bot.delete(a["message_id"])
        raise ValueError(f"unknown method {method}")

    def sync_bots(self, wanted: dict[str, dict]):
        """Deja corriendo exactamente los bots de `wanted` ({proveedor: {token, chat_id}}). Se llama al arrancar y
        cada vez que la app cambia executor.json (enlazar / quitar un bot en la pantalla Telegram)."""
        for provider in list(self.bots):
            t = wanted.get(provider)
            bot = self.bots[provider]
            if t and bot.base.endswith(f"{t['token']}/") and bot.chat_id == str(t["chat_id"]):
                continue
            self.bot_tasks.pop(provider).cancel()
            del self.bots[provider]
            if bot.session is not None:
                asyncio.ensure_future(bot.session.close())
            log(f"Telegram bot for {provider} stopped")
        for provider, t in wanted.items():
            if provider in self.bots:
                continue
            bot = Telegram(t["token"], str(t["chat_id"]))

            async def on_button(action, cid, msg_id, p=provider, bot=bot):
                if test_card.is_test(action):  # la tarjeta de prueba: responde aquí mismo y no opera
                    await self.test_button(bot, p, action, msg_id)
                    return
                await self._send({"type": "tg_button", "provider": p, "action": action, "cid": cid, "msg_id": msg_id})

            async def on_text(text, reply_to, p=provider):
                await self._send({"type": "tg_text", "provider": p, "text": text})
            bot.on_button, bot.on_text = on_button, on_text
            self.bots[provider] = bot
            self.bot_tasks[provider] = asyncio.ensure_future(bot.poll())
            log(f"Telegram bot for {provider} ready")

    async def test_button(self, bot, provider: str, action: str, msg_id: int):
        """Botón de la tarjeta de prueba (Telegram › Send test): cambia la tarjeta, sin orden ni IBKR."""
        st = self.test_cards.setdefault(msg_id, test_card.new(provider))  # tras un reinicio, una nueva igual
        note = test_card.press(st, action)
        text, buttons = test_card.render(st, note)
        await bot.edit(msg_id, text, buttons=buttons, html=True)

    async def watch_bots(self, every: float = 3):
        last = None
        while True:
            wanted = bots.linked()
            if wanted != last:
                self.sync_bots(wanted)
                last = wanted
            await asyncio.sleep(every)

    async def _send(self, d: dict):
        if self.ws is not None and not self.ws.closed:
            await self.ws.send_json(d)

    # --- servidor -----------------------------------------------------------------------------------
    async def handle(self, d: dict):
        try:
            res = await self.rpc(d["method"], d.get("args") or {})
            await self._send({"type": "rpc_result", "id": d["id"], "ok": True, "result": wire._plain(res)})
        except PlanError as e:
            await self._send({"type": "rpc_result", "id": d["id"], "ok": False, "etype": "PlanError",
                              "msg": str(e), "suggest": getattr(e, "suggest", None)})
        except Exception as e:
            log(f"{d.get('method')}: {type(e).__name__}: {e}")
            await self._send({"type": "rpc_result", "id": d["id"], "ok": False, "etype": type(e).__name__,
                              "msg": str(e)})

    async def status(self) -> dict:
        accounts = {}
        for name in ("paper", "live"):
            b = self.brokers.get(name)
            if b is None or not b.ib.isConnected():
                self.account_subs.discard(name)  # al reconectar hay que volver a suscribirse
            elif name not in self.account_subs:  # el broker del copiador solo trae posiciones: una suscripción de
                self.account_subs.add(name)      # lectura a los valores de la cuenta (net liq, disponible)
                asyncio.ensure_future(b.ib.reqAccountUpdatesAsync(b.account))
            want = chosen_account(name)
            if b is not None and b.ib.isConnected() and len(getattr(b, "accounts", [])) > 1 and want and \
                    want != b.account:  # eligió otra cuenta en la app: se reconecta con ella
                log(f"IBKR {name}: switching from {b.account} to {want} (chosen in Signa)")
                b.ib.disconnect()
            gw = await port_open(int(self.cfg[name]["port"]))
            # varias cuentas sin elegir (o con una que no está): no se reintenta hasta que elija otra
            waiting = b is not None and getattr(b, "choice_error", "") and b.choice_for == want
            if b is not None and not b.ib.isConnected() and gw and name not in self.reconnecting and not waiting:
                asyncio.ensure_future(self.reconnect(name, b))  # p. ej. tras reiniciar el Gateway
            accounts[name] = account_status(self.cfg[name], self.brokers.get(name), gw)
        return {"at": datetime.now(timezone.utc).isoformat(), "version": __version__,
                "server": self.ws is not None and not self.ws.closed,
                "accounts": accounts, "bots": sorted(self.bots)}

    async def reconnect(self, name: str, b: Broker):
        """Como hace el copiador: si se cae la conexión con una cuenta en uso y su Gateway vuelve, se reconecta ya
        (no en la próxima orden, que pagaría la espera)."""
        self.reconnecting.add(name)
        try:
            await b.ensure()
            self.account_subs.discard(name)  # nueva conexión: volver a suscribir los valores de la cuenta
            log(f"IBKR {name} reconnected ({b.account})")
        except Exception as e:
            log(f"IBKR {name} reconnect failed: {type(e).__name__}: {e}")
        finally:
            self.reconnecting.discard(name)

    async def status_loop(self, every: float = 10):
        while True:
            try:
                tmp = STATUS.with_suffix(".tmp")
                tmp.write_text(json.dumps(await self.status()), encoding="utf-8")
                tmp.replace(STATUS)
            except Exception as e:  # el estado es informativo: nunca tumba al ejecutor
                log(f"status: {type(e).__name__}: {e}")
            await asyncio.sleep(every)

    async def run(self):
        asyncio.ensure_future(self.status_loop())
        asyncio.ensure_future(keepalive.watchdog(self, log))  # conexión con IBKR muerta sin cerrarse -> reconectar
        asyncio.ensure_future(keepalive.Awake(log).run())  # Mac/Windows: no dormirse en horario de mercado
        asyncio.ensure_future(self.watch_bots())
        asyncio.ensure_future(self.ticks())
        attempt, rejected = 0, False
        while True:
            # clave rechazada: se relee del llavero por si el usuario metió una nueva en la app (Settings › Invite
            # key). Solo entonces: en Mac cada lectura del llavero puede pedir su contraseña
            if rejected:
                self.key, rejected = saved_key() or self.key, False
            try:
                async with aiohttp.ClientSession() as s, s.ws_connect(
                        link.url("/exec"), ssl=link.ssl_context(), heartbeat=30, max_msg_size=4 * 1024 * 1024) as ws:
                    await ws.send_json({"type": "auth", "key": self.key, "version": __version__})
                    hello = await ws.receive(timeout=15)
                    if hello.type != aiohttp.WSMsgType.TEXT or json.loads(hello.data).get("type") != "welcome":
                        rejected = ws.close_code == 4000 or hello.type in (aiohttp.WSMsgType.CLOSE,
                                                                           aiohttp.WSMsgType.CLOSED)
                        raise ConnectionError(f"rejected ({ws.close_code or hello.type})")
                    hello = json.loads(hello.data)
                    self.ws, attempt = ws, 0
                    log(f"connected to signahub as {hello.get('user')}")
                    async for m in ws:
                        if m.type == aiohttp.WSMsgType.TEXT:
                            d = json.loads(m.data)
                            if d.get("type") == "rpc":  # en paralelo: una orden no espera a un precio
                                asyncio.ensure_future(self.handle(d))
                    self.ws = None
                    if ws.close_code == 4000:
                        log("the server rejected this app key: stopping")
                        return
            except (aiohttp.ClientError, ConnectionError, asyncio.TimeoutError, OSError, TypeError, ValueError) as e:
                self.ws = None
                wait = RETRY[min(attempt, len(RETRY) - 1)]
                attempt += 1
                log(f"server unreachable ({type(e).__name__}: {e}); retry in {wait}s")
                await asyncio.sleep(wait)


def main() -> int:
    lock = single_instance(LOCK_PORT)
    if lock is None:
        log("another executor is already running on this PC: exiting")
        return 3
    key = saved_key()
    if not key:
        log("no Signa app key on this PC: open the app and sign in first")
        return 1
    try:
        asyncio.run(Executor(load_config(), key).run())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
