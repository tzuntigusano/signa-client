"""My calls: montar TU propia call (Call/Put, ticker, strike, vencimiento, contratos) y comprarla a mercado en Paper o
Live, con un SL opcional en %. La compra la hace el servidor con el motor del copiador (own_calls.py); desde ahí la
operación sale en Trades y se gestiona con «Trade» como las de los proveedores. No decide nada: manda lo que pones.

«Save trade» la guarda en una lista (solo en este PC, my_calls.json) para comprarla luego con un clic: a mercado o
con una orden de compra a tu precio, con los contratos que elijas en ese momento."""
import json
from datetime import date, datetime, timedelta

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import QComboBox, QLineEdit, QVBoxLayout

from ...core.logs import HOME
from ...core.market import NY
from ..widgets import Card, Segmented, button, hbox, label, vbox, widget
from .base import Page
from .chain_table import ChainTable
from .drawer import Stepper

SENDING_MAX = 90  # s: el servidor contesta «aún no» a los 60 (own_calls.BUY_ANSWER)

DAYS_AHEAD = 10   # días hábiles uno a uno (0DTE, 1DTE…)
WEEKS_AHEAD = 26  # y después, los viernes hasta medio año
QUOTE_EVERY = 2000  # ms: el precio del contrato mientras estás en la pantalla
CHAIN_EVERY = 3000  # ms: la tabla de strikes (18/12)
MAX_CONTRACTS = 50
SAVED = HOME / "my_calls.json"  # tus calls guardadas (solo en este PC)
KEYS = ("account", "right", "symbol", "strike", "expiry", "contracts", "sl_pct")  # lo que se guarda de cada una


def load_saved() -> list[dict]:
    try:
        data = json.loads(SAVED.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [d for d in data if isinstance(d, dict) and all(k in d for k in KEYS)] if isinstance(data, list) else []


def store_saved(items: list[dict]):
    SAVED.parent.mkdir(parents=True, exist_ok=True)
    SAVED.write_text(json.dumps(items, indent=1), encoding="utf-8")


def call_name(o: dict) -> str:
    """«SPY 770C Fri Oct 30» (el año solo si no es este)."""
    day = datetime.strptime(o["expiry"], "%Y%m%d").date()
    when = day.strftime("%a %b %d" if day.year == datetime.now(NY).year else "%a %b %d, %Y")
    return f"{o['symbol']} {o['strike']:g}{o['right']} {when}"


def expiries(today: date) -> list[tuple[str, str]]:
    """(YYYYMMDD, texto) de los vencimientos que se ofrecen: hoy y los próximos días hábiles, luego viernes."""
    out, d = [], today
    while len(out) < DAYS_AHEAD:
        if d.weekday() < 5:
            text = d.strftime("%a %b %d")
            out.append((d.strftime("%Y%m%d"), f"{text} · 0DTE" if d == today else text))
        d += timedelta(days=1)
    last = d - timedelta(days=1)
    fri = last + timedelta(days=(4 - last.weekday()) % 7 or 7)
    for _ in range(WEEKS_AHEAD):
        out.append((fri.strftime("%Y%m%d"), fri.strftime("%a %b %d, %Y")))
        fri += timedelta(days=7)
    return out


def parse_strike(text: str) -> float | None:
    try:
        k = float((text or "").strip().replace(",", "."))
    except ValueError:
        return None
    return k if k > 0 else None


def parse_sl(text: str) -> float | None | str:
    """El SL en % de pérdida («50», «-50», «50%»): None = sin SL; "bad" = no se entiende."""
    t = (text or "").strip().replace(",", ".").replace("%", "").lstrip("-").strip()
    if not t:
        return None
    try:
        v = float(t)
    except ValueError:
        return "bad"
    return v if 0 < v <= 95 else "bad"


class MyCallsScreen(Page):
    quote_requested = Signal(dict)  # el contrato: la app pide su bid/ask al servidor
    buy_requested = Signal(dict)    # comprar (la ventana lo confirma antes)
    chain_requested = Signal(dict)  # (18/12) la tabla de strikes: {account, symbol, expiry}

    def __init__(self):
        super().__init__("My calls", "Build your own call and buy it at market")
        self.quote: dict | None = None
        self.quoted_for: tuple | None = None  # el contrato del último precio pedido
        self.waiting = False
        self.busy = False
        self.saved = load_saved()
        self.saved_btns: list = []  # los botones de comprar de la lista (se apagan mientras se manda una compra)
        self.from_saved = False  # la compra en curso salió de la lista: su resultado se enseña ahí
        self.share_as: str | None = None  # (23/11) quien comparte (CryptoLynx): su botón «Buy sharing»
        self.chain_waiting = False
        self.chain_asked: tuple | None = None
        self.picked_for: tuple | None = None  # (ticker, vencimiento) de lo que rellenó la tabla
        self.picked_limit = ""                # el precio que puso la tabla (si lo cambias tú, ya es tuyo)
        self.filling = False

        card = Card()
        self.account = Segmented([("paper", "Paper"), ("live", "Live")], "paper")
        self.right = Segmented([("C", "Call"), ("P", "Put")], "C")
        self.symbol = QLineEdit()
        self.symbol.setPlaceholderText("SPY")
        self.symbol.setFixedWidth(140)
        self.symbol.textEdited.connect(lambda t: self.symbol.setText(t.upper()))
        self.strike = QLineEdit()
        self.strike.setPlaceholderText("770")
        self.strike.setFixedWidth(140)
        self.expiry = QComboBox()
        self.expiry.setMinimumWidth(200)
        self._fill_expiries()
        self.contracts = Stepper(1, MAX_CONTRACTS, 1)
        self.sl = QLineEdit()
        self.sl.setPlaceholderText("e.g. 50 (empty = none)")
        self.sl.setFixedWidth(180)
        self.limit = QLineEdit()
        self.limit.setPlaceholderText("Empty = at market")
        self.limit.setFixedWidth(180)
        card.add_row("Account", "Live sends a real order with real money (you confirm it first).", self.account)
        card.add_row("Type", None, self.right)
        card.add_row("Ticker", None, self.symbol)
        card.add_row("Strike", None, self.strike)
        card.add_row("Expiry", None, self.expiry)
        card.add_row("Contracts", None, self.contracts)
        card.add_row("Price", "Empty = at market. With a price: a buy order at that price (limit, valid today). "
                     "Clicking a bid or ask in the strike table puts it here.", self.limit)
        card.add_row("Stop loss %", "Below your entry, placed in IBKR as soon as it fills. Empty = no stop loss: "
                     "you manage it from Trades.", self.sl)
        self.add(card)

        self.prices = Card(16)
        self.bid_lb, self.ask_lb, self.cost_lb = label("—", "h2"), label("—", "h2"), label("—", "h2")
        self.live_lb = label("", "small")
        self.prices.add(hbox(self._price("Bid", self.bid_lb), self._price("Ask", self.ask_lb),
                             self._price("Cost ≈", self.cost_lb), None, self.live_lb, spacing=28))
        self.go = button("Buy at market", "buy")
        # (Ivan 07/12) quien comparte: el botón grande COMPARTE (es el que se pulsa sin pensar); el que no comparte
        # es el azul pequeño «Buy NOT sharing»
        self.go.clicked.connect(lambda: self._buy(share=bool(self.share_as)))
        self.keep = button("Save trade")
        self.keep.setMinimumHeight(38)
        self.keep.setToolTip("Keep this call in the list below to buy it later with one click")
        self.keep.clicked.connect(self._save)
        # «Buy sharing» (Ivan 23/11, solo quien comparte): la misma compra, publicada a quien la sigue, que copia sus
        # ventas y su SL; a esta operación se le aplican las reglas de Hacedor (servidor: sharing.py). Desde el 07/12
        # compartir lo hace el botón grande y este es el de comprar SIN compartir, del tamaño de «Save trade»
        self.share = button("Buy NOT sharing", "notshare")
        self.share.setMinimumHeight(38)
        self.share.setToolTip("Buy it only for you: your followers don't get it")
        self.share.clicked.connect(lambda: self._buy(share=False))
        self.share.setVisible(False)
        self.note = label("", "small", wrap=True)
        row = hbox(self.go, self.share, self.keep, spacing=10)
        row.setStretchFactor(self.go, 2)  # el que comparte, el grande: media fila
        row.setStretchFactor(self.share, 1)
        row.setStretchFactor(self.keep, 1)
        self.prices.add(row)
        self.prices.add(self.note)
        self.add(self.prices)

        # (Ivan 18/12) la tabla de strikes, como en IBKR: un clic rellena el formulario de arriba, nunca compra
        self.add(label("Strike table", "sec"))
        self.chain_card = Card(16)
        self.chain_head = label("Type a ticker above to see its strikes.", "small", wrap=True)
        self.chain_card.add(self.chain_head)
        self.chain_card.add(hbox(label("CALLS", "small"), None, label("PUTS", "small")))
        self.chain = ChainTable()
        self.chain.picked.connect(self._picked)
        self.chain_card.add(self.chain)
        self.chain_card.add(label("Click a bid or an ask: that contract and that price go to the form above (a buy "
                                  "order). Click the strike or the last price: at market. Nothing is bought until "
                                  "you press Buy and confirm.", "small", wrap=True))
        self.add(self.chain_card)

        self.add(label("Saved trades", "sec"))
        self.saved_card = Card(16)
        self.saved_list = QVBoxLayout()
        self.saved_list.setSpacing(10)
        self.saved_card.add(self.saved_list)
        self.saved_note = label("", "small", wrap=True)
        self.saved_card.add(self.saved_note)
        self.add(self.saved_card)
        self.add(label("Bought at market during regular hours (9:30–16:00 ET). Your risk limits (Settings) apply. "
                       "0DTE leftovers are sold at 15:55 ET. After that it's a trade like any other: sell, move the "
                       "stop or set a take profit from Trades › Trade.", "small", wrap=True))
        self.finish()

        self.debounce = QTimer(self)
        self.debounce.setSingleShot(True)
        self.debounce.setInterval(500)
        self.debounce.timeout.connect(self._ask_quote)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._ask_quote)
        self.chain_timer = QTimer(self)
        self.chain_timer.timeout.connect(self._ask_chain)
        self.chain_debounce = QTimer(self)
        self.chain_debounce.setSingleShot(True)
        self.chain_debounce.setInterval(700)
        self.chain_debounce.timeout.connect(self._ask_chain)
        self.stuck = QTimer(self)  # «Sending…» sin respuesta del servidor: se suelta (18/12, CryptoLynx con la MU)
        self.stuck.setSingleShot(True)
        self.stuck.setInterval(SENDING_MAX * 1000)
        self.stuck.timeout.connect(self._no_answer)
        for w in (self.symbol, self.strike):
            w.textChanged.connect(self._changed)
        self.sl.textChanged.connect(lambda _t: self._paint())
        self.limit.textChanged.connect(lambda _t: self._paint())
        self.expiry.currentIndexChanged.connect(self._changed)
        self.account.changed.connect(self._changed)
        self.right.changed.connect(self._changed)
        self.symbol.textChanged.connect(self._chain_changed)
        self.expiry.currentIndexChanged.connect(self._chain_changed)
        self.account.changed.connect(self._chain_changed)
        self.contracts.changed.connect(lambda _v: self._paint())
        self._render_saved()
        self._paint()

    @staticmethod
    def _price(name: str, value) -> object:
        return widget(vbox(label(name, "small"), value, spacing=0))

    def _fill_expiries(self):
        today = datetime.now(NY).date()
        if getattr(self, "expiries_for", None) == today:
            return
        self.expiries_for = today
        keep = self.expiry.currentData()
        self.expiry.blockSignals(True)
        self.expiry.clear()
        for value, text in expiries(today):
            self.expiry.addItem(text, value)
        i = self.expiry.findData(keep)
        self.expiry.setCurrentIndex(max(0, i))
        self.expiry.blockSignals(False)

    # --- la orden ---------------------------------------------------------------------------------
    def order(self) -> dict | None:
        """La call del formulario, o None si falta algo (ticker o strike)."""
        sym, k = self.symbol.text().strip().upper().lstrip("$"), parse_strike(self.strike.text())
        if not sym or k is None:
            return None
        sl = parse_sl(self.sl.text())
        o = {"account": self.account.value, "right": self.right.value, "symbol": sym, "strike": k,
             "expiry": self.expiry.currentData(), "contracts": self.contracts.value,
             "sl_pct": None if sl == "bad" else sl}
        limit = self.limit_value()
        if isinstance(limit, float):
            o["limit"] = limit
        return o

    def limit_value(self) -> float | None | str:
        """El precio del formulario: None = a mercado, 'bad' si no es un precio."""
        text = self.limit.text().strip()
        if not text:
            return None
        v = parse_strike(text)
        return round(v, 2) if v is not None and v < 100000 else "bad"

    @staticmethod
    def key(o: dict | None) -> tuple | None:
        return (o["account"], o["right"], o["symbol"], o["strike"], o["expiry"]) if o else None

    def name(self, o: dict) -> str:
        return f"{o['symbol']} {o['strike']:g}{o['right']} {self.expiry.currentText().split(' · ')[0]}"

    # --- precios ----------------------------------------------------------------------------------
    def showEvent(self, e):
        super().showEvent(e)
        self._fill_expiries()
        self.timer.start(QUOTE_EVERY)
        self.chain_timer.start(CHAIN_EVERY)
        self._ask_quote()
        self._ask_chain()

    def hideEvent(self, e):
        self.timer.stop()
        self.chain_timer.stop()
        super().hideEvent(e)

    def _changed(self, *_a):
        if not self.filling and self.picked_limit and self.limit.text() == self.picked_limit and \
                self.sender() in (self.strike, self.right):  # la tabla puso el precio de OTRO contrato: fuera
            self.limit.clear()
            self.picked_limit = ""
        if self.key(self.order()) != self.quoted_for:
            self.quote, self.quoted_for = None, None
            self.note.setText("")
        self._paint()
        self.debounce.start()

    def _ask_quote(self):
        o = self.order()
        if o is None or self.waiting or not self.isVisible():
            return
        self.waiting = True
        self.asked = self.key(o)
        self.quote_requested.emit(o)

    def set_quote(self, quote: dict | None, error: str = ""):
        self.waiting = False
        asked = getattr(self, "asked", None)
        if asked != self.key(self.order()):  # cambiaste el contrato mientras llegaba: se pide el nuevo
            self.debounce.start()
            return
        self.quoted_for = asked
        if quote is None:
            self.quote = None
            if not self.busy:
                self.note.setText(f"✕  {error}")
                self.note.setProperty("tone", "bad")
                self.note.style().polish(self.note)
        else:
            self.quote = quote
            if self.note.text().startswith("✕") and not self.busy:
                self.note.setText("")
        self._paint()

    def _paint(self):
        o, q = self.order(), self.quote or {}
        bid, ask = q.get("bid"), q.get("ask")
        self.bid_lb.setText(f"{bid:.2f}" if bid is not None else "—")
        self.ask_lb.setText(f"{ask:.2f}" if ask is not None else "—")
        n = self.contracts.value
        self.cost_lb.setText(f"${ask * 100 * n:,.0f}" if ask else "—")
        self.live_lb.setText("● live" if self.quote and ask is not None else "")
        sl = parse_sl(self.sl.text())
        bad_limit = self.limit_value() == "bad"
        if self.busy:
            self.go.setText("Sending…")
        elif o is None:
            self.go.setText("Type the ticker and the strike")
        else:
            how = f"at {o['limit']:.2f}" if o.get("limit") else "at market"
            self.go.setText(f"Buy {n} {self.name(o)} {how}" + (" · LIVE" if o["account"] == "live" else ""))
        self.go.setEnabled(o is not None and not self.busy and sl != "bad" and not bad_limit)
        self.share.setText("Sending…" if self.busy else "Buy NOT sharing" + (" · LIVE" if o and o["account"] == "live"
                                                                              else ""))
        self.share.setEnabled(o is not None and not self.busy and sl != "bad")
        self.keep.setEnabled(o is not None and sl != "bad")
        for b in self.saved_btns:
            b.setEnabled(not self.busy and b.property("live") is True)
        if sl == "bad":
            self.note.setText("✕  Stop loss: a % between 1 and 95 (e.g. 50), or leave it empty.")
        elif bad_limit:
            self.note.setText("✕  Price: type a price (e.g. 1.25), or leave it empty to buy at market.")
        if o is not None and self.chain.chain.get("symbol") == o["symbol"] and \
                self.chain.chain.get("expiry") == o["expiry"]:
            self.chain.set_mark((o["strike"], o["right"]))
        else:
            self.chain.set_mark(None)

    # --- tabla de strikes (18/12) -------------------------------------------------------------------
    def chain_key(self) -> tuple | None:
        sym = self.symbol.text().strip().upper().lstrip("$")
        return (self.account.value, sym, self.expiry.currentData()) if sym else None

    def _chain_changed(self, *_a):
        """Otro ticker, vencimiento o cuenta: la tabla se vacía y se pide la nueva; lo que rellenó la tabla de
        otro ticker o vencimiento se borra (para no comprar otra cosa por error)."""
        if self.filling:
            return
        k = self.chain_key()
        if self.picked_for and (k is None or k[1:] != self.picked_for):
            self.picked_for = None
            self.strike.clear()
            if self.picked_limit and self.limit.text() == self.picked_limit:
                self.limit.clear()
            self.picked_limit = ""
        if k != self.chain_asked:
            self.chain.set_chain(None)
            self.chain_head.setText("Loading the strikes…" if k else "Type a ticker above to see its strikes.")
        self.chain_debounce.start()

    def _ask_chain(self):
        k = self.chain_key()
        if k is None or self.chain_waiting or not self.isVisible():
            return
        self.chain_waiting = True
        self.chain_asked = k
        self.chain_requested.emit({"account": k[0], "symbol": k[1], "expiry": k[2]})

    def set_chain(self, chain: dict | None, error: str = ""):
        self.chain_waiting = False
        if self.chain_asked != self.chain_key():  # cambiaste de ticker mientras llegaba: se pide la nueva
            self.chain_debounce.start()
            return
        if chain is None:
            self.chain.set_chain(None)
            self.chain_head.setText(f"✕  {error}" if error else "No strikes.")
            return
        o = self.order()
        self.chain.set_chain(chain, (o["strike"], o["right"]) if o else None)
        spot = chain.get("spot")
        when = datetime.now().strftime("%H:%M:%S")
        self.chain_head.setText(f"{chain.get('symbol')} {spot:,.2f} · {len(chain.get('rows') or [])} strikes · "
                                f"updated {when}" if spot is not None else
                                f"{chain.get('symbol')} · no price for the underlying · updated {when}")

    def _picked(self, p: dict):
        """Un clic en la tabla: el contrato (y el precio, si fue en el bid o el ask) al formulario. No compra."""
        k = self.chain_key()
        if k is None:
            return
        self.filling = True
        try:
            if p.get("right"):
                self.right.set(p["right"])
            self.strike.setText(f"{p['strike']:g}")
            self.picked_limit = f"{p['limit']:.2f}" if p.get("limit") else ""
            self.limit.setText(self.picked_limit)
            self.picked_for = k[1:]
        finally:
            self.filling = False
        self._changed()

    # --- comprar ----------------------------------------------------------------------------------
    def set_share(self, provider: str | None):
        """El servidor dice si esta cuenta comparte (y con qué proveedor): enseña o esconde «Buy sharing»."""
        self.share_as = provider
        self.share.setVisible(bool(provider))
        self.go.setToolTip("Buy it and share it: your followers get this buy and then copy what you do on it (sales, "
                           "stop loss). Hacedor's rules run on it." if provider else "")
        self._paint()

    def _buy(self, share: bool = False):
        o = self.order()
        if o is None or self.busy:
            return
        if share and self.share_as:
            o["share"] = True
        elif self.share_as:
            o["unshared"] = True  # quien comparte y elige NO compartir: la confirmación lo dice
        o["name"] = self.name(o)
        o["ask"] = (self.quote or {}).get("ask") if self.quoted_for == self.key(o) else None
        self.from_saved = False
        self.buy_requested.emit(o)

    def sending(self):
        self.stuck.start()
        self.busy = True
        self._say(self.saved_note if self.from_saved else self.note,
                  "Sending… (it waits for the fill, a few seconds)", "")
        self._paint()

    def _no_answer(self):
        if self.busy:
            self.set_result(False, "No answer from the Signa server: check Trades before trying again (it may have "
                                   "been bought).")

    def set_result(self, ok: bool, text: str):
        self.stuck.stop()
        self.busy = False
        self._say(self.saved_note if self.from_saved else self.note, text if ok else f"✕  {text}",
                  "good" if ok else "bad")
        self.from_saved = False
        self._paint()

    def connection_lost(self):
        """Se cortó la conexión con el servidor: lo que esperaba respuesta se suelta (al volver, precios otra vez)."""
        self.waiting = False
        self.chain_waiting = False
        if self.busy:
            self.set_result(False, "Lost the connection to the Signa server while buying: check Trades before "
                                   "trying again (it may have been bought).")

    @staticmethod
    def _say(lb, text: str, tone: str):
        lb.setText(text)
        lb.setProperty("tone", tone)
        lb.style().polish(lb)

    # --- guardadas --------------------------------------------------------------------------------
    def _save(self):
        """La call del formulario, a la lista (la misma call otra vez = se actualizan sus contratos y su SL)."""
        o = self.order()
        if o is None or parse_sl(self.sl.text()) == "bad":
            return
        item = {k: o[k] for k in KEYS}
        same = next((i for i, d in enumerate(self.saved) if self.key(d) == self.key(item)), None)
        if same is None:
            self.saved.insert(0, item)
        else:
            self.saved[same] = item
        store_saved(self.saved)
        self._render_saved()
        self._say(self.saved_note, f"✓  Saved {call_name(item)}", "good")

    def _render_saved(self):
        while self.saved_list.count():
            it = self.saved_list.takeAt(0)
            if it.widget() is not None:
                it.widget().deleteLater()
        self.saved_btns = []
        if not self.saved:
            self.saved_list.addWidget(label("Nothing saved yet: build a call above and press «Save trade».",
                                            "small", wrap=True))
            return
        today = datetime.now(NY).strftime("%Y%m%d")
        for i, o in enumerate(self.saved):
            self.saved_list.addWidget(self._saved_row(i, o, o["expiry"] < today))
        self._paint()

    def _saved_row(self, i: int, o: dict, expired: bool):
        info = [o["account"].capitalize(), f"SL −{o['sl_pct']:g}%" if o.get("sl_pct") else "no stop loss"]
        text = vbox(label(call_name(o), "name"), label(" · ".join(info + (["expired"] if expired else [])),
                                                       "small", "bad" if expired else None), spacing=2)
        n = Stepper(1, MAX_CONTRACTS, o.get("contracts") or 1)
        n.changed.connect(lambda v, i=i: self._saved_contracts(i, v))
        market = button("Buy at market" + (" · LIVE" if o["account"] == "live" else ""), "buy")
        market.setFixedWidth(170)  # con y sin «· LIVE», las filas alineadas
        price = QLineEdit()
        price.setPlaceholderText("Price")
        price.setFixedWidth(90)
        order = button("Buy order", "primary")
        order.setMinimumHeight(38)
        order.setToolTip("A buy order at your price (limit, valid today)")
        drop = button("✕", "quiet")
        drop.setToolTip("Remove from the list")
        market.clicked.connect(lambda _=False, i=i, n=n: self._buy_saved(i, n.value, None))
        order.clicked.connect(lambda _=False, i=i, n=n, p=price: self._buy_saved(i, n.value, p.text()))
        price.returnPressed.connect(order.click)
        drop.clicked.connect(lambda _=False, i=i: self._drop(i))
        for b in (market, order):
            b.setProperty("live", not expired)
            self.saved_btns.append(b)
        row = hbox(spacing=10)
        row.addLayout(text, 1)
        for w in (n, market, price, order, drop):
            row.addWidget(w)
        return widget(row)

    def _saved_contracts(self, i: int, v: int):
        if 0 <= i < len(self.saved):
            self.saved[i]["contracts"] = v
            store_saved(self.saved)

    def _drop(self, i: int):
        if 0 <= i < len(self.saved):
            gone = self.saved.pop(i)
            store_saved(self.saved)
            self._render_saved()
            self._say(self.saved_note, f"Removed {call_name(gone)}", "")

    def _buy_saved(self, i: int, n: int, price: str | None):
        """Comprar una guardada: a mercado (price None) o con una orden a tu precio. La ventana lo confirma."""
        if self.busy or not 0 <= i < len(self.saved):
            return
        o = {**self.saved[i], "contracts": n}
        if price is not None:
            limit = parse_strike(price)
            if limit is None:
                self._say(self.saved_note, "✕  Buy order: type your price (e.g. 1.25) next to the button.", "bad")
                return
            o["limit"] = round(limit, 2)
        o["name"], o["ask"] = call_name(o), None
        self.from_saved = True
        self.buy_requested.emit(o)
