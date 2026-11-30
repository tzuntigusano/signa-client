"""Trades: las operaciones REALES de Signa (todas las cuentas y proveedores), también las que no compró y por qué."""
from datetime import datetime

from PySide6.QtCore import QDate, QLocale, Qt, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QComboBox, QDateEdit, QFrame, QHBoxLayout, QHeaderView, QScrollArea, QSizePolicy,
                               QVBoxLayout, QWidget)

from .. import theme
from ..widgets import Card, Segmented, button, chip_cell, hbox, kpi, label, provider_chip, table, tag, vbox, widget
from .base import Page

STATUS = {"open": ("Open", "accent"), "closed": ("Closed", "neutral"), "skipped": ("Not bought", "warn"),
          "error": ("Error", "bad"), "pending": ("Pending", "neutral"),
          # (Ivan 05/11) órdenes vivas en IBKR sin posición: de una operación de Signa ya sin contratos, o de nada
          "noposition": ("No position", "neutral"), "noexist": ("Not in Signa", "neutral")}


def when(ts: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(ts).astimezone()
    except (TypeError, ValueError):
        return None


def money(v) -> str:
    return "—" if v is None else f"{v:+,.2f}"


def contract_label(text: str, opened: datetime | None = None) -> str:
    """«SPY 769C 20261027» (como lo guarda el motor) -> «SPY 769C 0DTE» o «SPY 769C Oct 30»."""
    parts = (text or "").split()
    if parts and len(parts[-1]) == 8 and parts[-1].isdigit():
        try:
            exp = datetime.strptime(parts[-1], "%Y%m%d").date()
        except ValueError:
            return text
        same = opened is not None and exp == opened.date()
        parts[-1] = "0DTE" if same else exp.strftime("%b %d").replace(" 0", " ")
    return " ".join(parts)


def pnl_pct(t: dict) -> float | None:
    """% sobre lo vendido: precio medio de venta frente a la entrada (en una abierta con el TP1 cobrado, lo de
    ese contrato). Sin ventas, nada."""
    entry, exit_px = t.get("entry_px"), t.get("exit_px")
    if not entry or not exit_px or t["status"] in ("skipped", "error"):
        return None
    return exit_px / entry - 1


def prices(entry, exit_px) -> str:
    if not entry:
        return "—"
    return f"{entry:.2f} → {exit_px:.2f}" if exit_px else f"{entry:.2f}"


# los motivos del motor del copiador, en claro (el texto original va en el tooltip). Lo que no esté aquí se enseña
# tal cual: el motor ya lo escribe en inglés («TP1 +100%», «SL −50%», «chasing: ask …»)
REASONS = {"his exit": "{p} called the exit", "his warning": "{p}'s warning", "his manage": "{p}'s manage",
           "ladder": "Trailing (ladder)", "end of day": "End of day", "stop at break-even": "Stop at break-even",
           "left open by a restart": "Lost track after a restart", "no live quote": "No live price",
           "outside regular session": "Outside market hours", "already holding that contract": "Already holding it",
           "re-entry: same strike still open": "Same strike still open",
           "your sell (Signa)": "You sold it (Trade)", "manual": "Your manual control"}


def reason_label(reason: str | None, provider: str) -> str:
    if not reason:
        return ""
    r = REASONS.get(reason)
    if r:
        return r.format(p=provider)
    if reason.startswith("chasing:"):
        return "Price ran " + reason.split("=", 1)[1].split(" over")[0].strip() if "=" in reason else reason
    if reason.startswith("too expensive"):
        return "Too expensive" + (f" ({reason.split('=', 1)[1].strip()})" if "=" in reason else "")
    if reason.startswith("plan/quote:"):
        return "Couldn't price it: " + reason.split(":", 1)[1].strip()
    return reason[:1].upper() + reason[1:]


TIMELINE_H = 380      # px: más alta, la cronología hace scroll (se abre abajo del todo: lo último)
LIVE_EVERY = 10_000   # ms: las desplegadas que siguen vivas se vuelven a pedir solas
LIVE_AFTER = 15 * 60  # s: y las cerradas hace poco (el servidor añade su charla hasta 5 min después)
QUOTES_EVERY = 1000   # ms: el % de ahora de las abiertas
# origen de cada evento del detalle: (texto, tono). Los del proveedor llevan su chip y el tipo de enlace
ENGINE_KINDS = {"plan": ("Signa", "accent"), "skip": ("Skipped", "warn"), "order": ("Order", "accent"),
                "result": ("IBKR", "neutral"), "fill": ("Filled", "good"), "stop": ("SL", "warn"),
                "tp": ("TP", "good"), "protect": ("Order", "neutral"), "sale": ("Sold", "good"),
                "card": ("Card", "neutral"), "error": ("Error", "bad")}
LINKS = {"entry": "call", "reply": "reply", "edit": "edit", "chat": "chat"}


def event_chip(e: dict, provider_name: str, provider_id: str) -> QWidget:
    if e.get("kind") == "provider":
        chip = provider_chip(f"{provider_name} · {LINKS.get(e.get('link'), 'msg')}", provider_id)
    else:
        text, tone = ENGINE_KINDS.get(e.get("kind"), (e.get("kind") or "?", "neutral"))
        chip = tag(text, tone)
    return chip_cell(chip)


class TradesScreen(Page):
    detail_requested = Signal(str)  # order_ref -> la ventana lo pide al servidor
    trade_requested = Signal(str)   # order_ref -> la ventana abre el drawer «Trade»
    quotes_requested = Signal(list)  # [order_ref] de las abiertas a la vista -> precios (cada segundo)
    sell_all_requested = Signal(str)  # order_ref -> la ventana confirma y vende todo a mercado
    cancel_order_requested = Signal(str, int, str)  # (order_ref, orden de IBKR, su texto) -> confirma y la cancela
    live_orders_requested = Signal()  # sus órdenes vivas SIN operación abierta (cada 2 s, mientras se ve)
    live_cancel_requested = Signal(dict)  # una de esas -> la ventana confirma y la cancela
    cancel_buy_requested = Signal(str)  # order_ref de una compra «Waiting to fill» -> confirma y la cancela

    def __init__(self):
        super().__init__("Trades")
        self.trades: list[dict] = []
        self.names: dict[str, str] = {"mine": "My calls"}
        self.expanded: set[str] = set()
        self._last = None  # lo último pintado: si llega igual, no se rehace
        self.details: dict[str, list | str | None] = {}  # None = cargando; str = error
        self.scrolled: dict[str, int] = {}  # cronologías que has subido a mano (su posición); si no, abajo del todo
        self.live = QTimer(self)
        self.live.setInterval(LIVE_EVERY)
        self.live.timeout.connect(self._live_tick)
        self.live.start()
        self.quotes: dict[str, dict] = {}  # order_ref -> {bid, entry, held…} (el último que llegó)
        self.now_items: dict[str, object] = {}  # order_ref -> su celda «Now» (se cambia sin rehacer la tabla)
        self.painted_orders: dict[str, tuple] = {}  # order_ref -> sus órdenes vivas pintadas (si cambian, se repinta)
        self.loose: list[dict] = []  # órdenes vivas sin operación abierta con posición (live_orders)
        self._ticks = 0
        self.qtimer = QTimer(self)
        self.qtimer.setInterval(QUOTES_EVERY)
        self.qtimer.timeout.connect(self._ask_quotes)
        self.qtimer.start()
        self.period = "today"
        self.seg = Segmented([("today", "Today"), ("open", "Today · open"), ("week", "Last 7 days"),
                               ("all", "All"), ("range", "Dates")], "today")
        self.seg.changed.connect(self._set_period)
        # (Ivan 30/11) «Dates»: de un día a otro, los dos incluidos (por defecto los últimos 7)
        today = QDate.currentDate()
        self.d_from, self.d_to = self._date_box(today.addDays(-6)), self._date_box(today)
        self.range_box = hbox(label("From", "mu"), self.d_from, label("to", "mu"), self.d_to, spacing=6)
        self.range_w = widget(self.range_box)
        self.range_w.setVisible(False)
        self.provider = ""  # "" = todos; si no, el id del proveedor (o "mine")
        self.prov = QComboBox()
        self.prov.setMinimumWidth(170)
        self.prov.currentIndexChanged.connect(self._set_provider)
        self._fill_providers()
        self.msg = label("", "small", wrap=True)
        self.bar = hbox(self.seg, self.range_w, self.prov, self.msg, None, spacing=12)
        self.add(self.bar)
        self.host = Card()
        self.add(self.host)
        self.finish()
        self.refresh()

    def set_demo(self):
        self.bar.addWidget(tag("Demo data · not your real trades", "warn"))

    def set_data(self, trades: list[dict] | None = None, providers: list[dict] | None = None):
        sig = repr((trades, sorted((p["id"], p["name"]) for p in providers) if providers is not None else None))
        if trades is not None and providers is not None and sig == self._last:
            return  # nada nuevo (llega cada sincronización): no se rehace la tabla
        self._last = sig
        if trades is not None:
            self.trades = trades
            for t in trades:  # una desplegada que sigue viva puede tener novedades: se vuelve a pedir
                if t["order_ref"] in self.expanded and t["status"] == "open":
                    self.detail_requested.emit(t["order_ref"])  # sin vaciarla: nada de «Loading…» entretanto
        if providers is not None:
            self.names = {"mine": "My calls", **{p["id"]: p["name"] for p in providers}}
        self._fill_providers()
        self.refresh()

    def _fill_providers(self):
        """«All providers» + los que tienen operaciones (y los que sigues), sin perder lo elegido."""
        ids = sorted({t.get("provider_id") for t in self.trades if t.get("provider_id")} | set(self.names) - {"mine"},
                     key=lambda p: self.names.get(p, p).lower())
        if "mine" in {t.get("provider_id") for t in self.trades}:
            ids.append("mine")
        self.prov.blockSignals(True)
        self.prov.clear()
        self.prov.addItem("All providers", "")
        for pid in ids:
            self.prov.addItem(self.names.get(pid, pid), pid)
        i = self.prov.findData(self.provider)
        self.prov.setCurrentIndex(max(i, 0))
        self.provider = self.prov.currentData() or ""
        self.prov.blockSignals(False)

    def _set_provider(self, _index: int):
        self.provider = self.prov.currentData() or ""
        self.refresh()

    def _date_box(self, d: QDate) -> QDateEdit:
        box = QDateEdit(d)
        box.setCalendarPopup(True)
        box.setLocale(QLocale(QLocale.English, QLocale.UnitedStates))  # la app va en inglés («Nov 27», no «nov.»)
        box.setDisplayFormat("MMM d, yyyy")
        box.setFixedWidth(140)
        box.setMaximumDate(QDate.currentDate().addYears(1))
        box.dateChanged.connect(lambda _d: self.refresh())
        return box

    def _range(self) -> tuple:
        """(desde, hasta) como date, en orden aunque se elijan al revés."""
        a, b = self.d_from.date().toPython(), self.d_to.date().toPython()
        return (a, b) if a <= b else (b, a)

    def _set_period(self, key: str):
        self.period = key
        self.range_w.setVisible(key == "range")
        self.refresh()

    def _visible(self) -> list[dict]:
        now = datetime.now().astimezone()
        lo, hi = self._range()
        out = []
        for t in sorted(self.trades, key=lambda t: when(t.get("opened_at")) or now, reverse=True):
            d = when(t.get("opened_at"))
            if d is None:
                continue
            if self.provider and t.get("provider_id") != self.provider:
                continue
            if self.period in ("today", "open") and d.date() != now.date():
                continue
            if self.period == "open" and t["status"] not in ("open", "pending"):  # las vivas (y compras sin llenar)
                continue
            if self.period == "week" and (now - d).days >= 7:
                continue
            if self.period == "range" and not lo <= d.date() <= hi:
                continue
            out.append(t)
        return out

    def refresh(self):
        """Rehace la tabla conservando dónde estabas (scroll) y lo desplegado."""
        bar = self.scroll_area.verticalScrollBar()
        pos = bar.value()
        self._paint()
        QTimer.singleShot(0, lambda: bar.setValue(min(pos, bar.maximum())))

    def _paint(self):
        lay = self.host.lay
        self.now_items = {}
        while lay.count():
            w = lay.takeAt(0).widget()
            if w:
                w.hide()
                w.deleteLater()
        rows = self._visible()
        loose = self._loose_rows(rows)
        if not rows and not loose:
            empty = "No open trades today" if self.period == "open" else "No trades in this period"
            box = vbox(label("No trades yet" if not self.trades else empty, "h2"),
                       label("Every order Signa places shows up here with its provider, prices, exit and P&L. Calls "
                             "it doesn't buy are listed too, with the reason.", "mu", wrap=True),
                       spacing=6, margins=(20, 20, 20, 20))
            w = QFrame()
            w.setLayout(box)
            lay.addWidget(w)
            return
        done = [t for t in rows if t["status"] in ("open", "closed")]
        closed = [t for t in done if t["status"] == "closed"]
        pnl = sum(t.get("pnl") or 0 for t in done)
        wins = sum(1 for t in closed if (t.get("pnl") or 0) > 0)
        strip = QFrame()
        strip.setLayout(hbox(kpi("P&L", money(pnl), "Closed and partial sales", "good" if pnl >= 0 else "bad"),
                             kpi("Trades", str(len(done)), f"{len(done) - len(closed)} still open"),
                             kpi("Winners", f"{wins}/{len(closed)}" if closed else "—", "Closed trades"),
                             kpi("Not bought", str(sum(1 for t in rows if t["status"] == "skipped")),
                                 f"{errors} with errors" if (errors := sum(1 for t in rows if t["status"] == "error"))
                                 else "Price ran, too expensive…", "bad" if errors else None),
                             spacing=12, margins=(12, 12, 12, 12)))
        lay.addWidget(strip)
        rows = loose + rows  # las órdenes sin operación de Signa, arriba (atenuadas)
        data = []
        for t in rows:
            d = when(t.get("opened_at"))
            stamp = "%H:%M" if self.period in ("today", "open") else "%b %d %H:%M"
            name = self.names.get(t["provider_id"], t["provider_id"])
            qty = t.get("qty") or 0
            held = t.get("held") or 0
            shown_qty = f"{held}/{qty}" if t["status"] == "open" and held != qty else str(qty or "")
            pnl = t.get("pnl")
            if t["status"] in ("skipped", "error") or t["status"] == "open" and not pnl:
                pnl_text = "—" if t["status"] == "open" else ""  # abierta sin ventas: aún no hay nada realizado
            else:
                pnl_text = money(pnl)
            arrow = "▾ " if t["order_ref"] in self.expanded else "▸ "
            pct = pnl_pct(t)
            data.append([arrow + (d.strftime(stamp).replace(" 0", " ") if d else ""), "",
                         contract_label(t.get("contract", ""), d), shown_qty,
                         prices(t.get("entry_px"), t.get("exit_px")),
                         reason_label(t.get("exit_reason"), name), pnl_text,
                         f"{pct:+.1%}" if pct is not None else "", "", "", ""])
        tones = {}
        for i, t in enumerate(rows):
            p = t.get("pnl") or 0
            tones[(i, 6)] = tones[(i, 7)] = "good" if p > 0 else "bad" if p < 0 else "mu"
        tbl = table(["Opened", "Provider", "Contract", "Qty", "Entry → exit", "Exit / reason", "P&L", "% P&L",
                     "Now", "Status", ""], data, right={3, 6, 7, 8}, tones=tones, stretch=5)
        tbl.horizontalHeader().setMinimumSectionSize(40)
        # anchos fijos ANTES de meter chips y botones: si no, se quedan con el ancho de antes y salen cortados
        for col, w in ((1, 130), (8, 70), (9, 120), (10, 176)):
            tbl.horizontalHeader().setSectionResizeMode(col, QHeaderView.Fixed)
            tbl.setColumnWidth(col, w)
        for i, t in enumerate(rows):
            dim = t.get("live_only") or (self._loose_of(t) and not self._holds(t))
            if t.get("live_only"):
                tbl.setCellWidget(i, 1, chip_cell(tag("IBKR", "neutral")))
            else:
                tbl.setCellWidget(i, 1, chip_cell(provider_chip(self.names.get(t["provider_id"], t["provider_id"]),
                                                                t["provider_id"])))
            name, kind = STATUS.get("noposition" if dim and not t.get("live_only") else t["status"], STATUS["error"])
            if dim:  # atenuada: no hay posición (sus órdenes, debajo, sí se pueden cancelar)
                for col in range(tbl.columnCount()):
                    if tbl.item(i, col):
                        tbl.item(i, col).setForeground(QColor(theme.current["mu"]))
                tbl.item(i, 2).setToolTip("Working orders in IBKR but no position: cancel them below if you don't "
                                          "want them")
            tbl.setCellWidget(i, 9, chip_cell(tag(name, kind)))
            go = button("Trade", "key")  # igual en todas las filas
            go.setFixedSize(64, 28)
            go.setToolTip("Sell, set your stop loss / take profit or buy more" if t["status"] == "open"
                          else "Buy this contract now")
            go.clicked.connect(lambda _=False, ref=t["order_ref"]: self.trade_requested.emit(ref))
            sell = button("Sell all", "sellrow")  # rojo: que no se confunda con «Trade»
            sell.setFixedSize(76, 28)
            sell.setToolTip("Sell everything you hold of this trade at market (asks you first)")
            sell.clicked.connect(lambda _=False, ref=t["order_ref"]: self.sell_all_requested.emit(ref))
            sell.setVisible(self._holds(t))
            go.setVisible(not t.get("live_only"))
            if t["status"] == "pending":  # compra aún sin llenar: en vez de «Sell all», cancelarla
                sell.setText("Cancel buy")
                sell.setToolTip("Cancel this buy in IBKR (asks you first)")
                sell.clicked.disconnect()
                sell.clicked.connect(lambda _=False, ref=t["order_ref"]: self.cancel_buy_requested.emit(ref))
                sell.setVisible(True)
            sell.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            keep = sell.sizePolicy()
            keep.setRetainSizeWhenHidden(True)  # «Trade» siempre en el mismo sitio
            sell.setSizePolicy(keep)
            tbl.setCellWidget(i, 10, chip_cell(widget(hbox(sell, go, spacing=10))))
            if self._holds(t):
                self.now_items[t["order_ref"]] = tbl.item(i, 8)
                tbl.item(i, 8).setToolTip("Gain right now on what you hold (bid vs your entry), every second")
            if tbl.item(i, 5):
                tbl.item(i, 5).setToolTip(t.get("exit_reason") or "")
            if not dim:
                tbl.item(i, 2).setToolTip(f"{t.get('contract', '')} · "
                                          + ("Live account" if t.get("account") == "live" else "Paper account"))
        tbl.setTextElideMode(Qt.ElideRight)
        tbl.setStyleSheet(f"QTableWidget {{ border: 0; border-top: 1px solid {theme.current['line']}; "
                          "border-radius: 0; }")
        # debajo de cada una (de abajo arriba para no mover índices): sus ÓRDENES VIVAS en IBKR, sangradas como hijas
        # suyas con su botón de cancelar, y, si está desplegada, su cronología a todo lo ancho
        row_of = list(rows)
        self.painted_orders = {}
        for i in reversed(range(len(rows))):
            ref = rows[i]["order_ref"]
            if rows[i].get("live_only"):
                row_of[i] = None  # sin operación: no se despliega
            if ref in self.expanded and not rows[i].get("live_only"):
                tbl.insertRow(i + 1)
                tbl.setSpan(i + 1, 0, 1, tbl.columnCount())
                panel = self._timeline(rows[i])
                tbl.setCellWidget(i + 1, 0, panel)
                tbl.setRowHeight(i + 1, panel.sizeHint().height())
                row_of.insert(i + 1, None)
            orders = self._orders(rows[i]) + self._loose_of(rows[i])
            self.painted_orders[ref] = self._orders_key(orders)
            for o in reversed(orders):
                tbl.insertRow(i + 1)
                tbl.setSpan(i + 1, 0, 1, tbl.columnCount())
                tbl.setCellWidget(i + 1, 0, self._order_row(ref, o))
                tbl.setRowHeight(i + 1, 36)
                row_of.insert(i + 1, None)
        tbl.setFixedHeight(tbl.horizontalHeader().height() + sum(tbl.rowHeight(r) for r in range(tbl.rowCount())) + 2)
        tbl.setCursor(Qt.PointingHandCursor)
        tbl.cellClicked.connect(lambda r, _c: self._toggle(row_of[r]) if row_of[r] else None)
        lay.addWidget(tbl)
        self._paint_quotes()

    # --- el % de ahora de las abiertas (cada segundo) --------------------------------------------------
    @staticmethod
    def _holds(t: dict) -> bool:
        return t["status"] == "open" and bool(t.get("held"))

    def _ask_quotes(self):
        if not self.isVisible():
            return
        self._ticks += 1
        if self._ticks % 2 == 1:
            self.live_orders_requested.emit()
        refs = [t["order_ref"] for t in self._visible() if self._holds(t)]
        if refs:
            self.quotes_requested.emit(refs)

    def set_quotes(self, quotes: dict):
        self.quotes.update(quotes or {})
        if any(self._orders_key(self._orders(t)) != self.painted_orders.get(t["order_ref"], ())
               for t in self._visible() if self._holds(t)):
            self.refresh()  # una orden nueva, llena o cancelada: las filas hijas cambian
            return
        self._paint_quotes()

    # --- sus órdenes vivas en IBKR: filas hijas debajo de la operación ---------------------------------
    def _orders(self, t: dict) -> list[dict]:
        if not self._holds(t):
            return []
        return [o for o in (self.quotes.get(t["order_ref"]) or {}).get("orders") or [] if o.get("id")]

    def set_live_orders(self, orders: list[dict]):
        """Sus órdenes vivas sin operación abierta con posición (cada 2 s): si cambian, se repinta."""
        orders = [o for o in orders or [] if o.get("id")]
        if self._orders_key(orders) != self._orders_key(self.loose):
            self.loose = orders
            self.refresh()

    def _loose_of(self, t: dict) -> list[dict]:
        """Las de esa fila: las de su operación (order_ref) o, si es una sin operación, las de su contrato."""
        if t.get("live_only"):
            return [o for o in self.loose if (o.get("account"), o.get("con_id")) == t["key"]]
        return [o for o in self.loose if o.get("order_ref") == t["order_ref"]]

    def _loose_rows(self, rows: list[dict]) -> list[dict]:
        """Una fila «padre» atenuada por cada contrato con órdenes vivas cuya operación no está en la tabla."""
        shown = {t["order_ref"] for t in rows}
        out, seen = [], set()
        for o in self.loose:
            key = (o.get("account"), o.get("con_id"))
            if o.get("order_ref") in shown or key in seen:
                continue
            seen.add(key)
            out.append({"order_ref": f"live:{key[0]}:{key[1]}", "key": key, "live_only": True,
                        "status": "noexist" if not o.get("order_ref") else "noposition",
                        "contract": o.get("contract") or f"conId {key[1]}", "provider_id": "", "account": key[0],
                        "exit_reason": "Working orders in IBKR, no position in Signa"})
        return out

    @staticmethod
    def _orders_key(orders: list[dict]) -> tuple:
        return tuple((o.get("id"), o.get("text")) for o in orders)

    def _order_row(self, ref: str, o: dict) -> QWidget:
        """«   └  Stop loss · SELL 1 at 5.26 · #37269 · Submitted            [Cancel]», sangrada bajo su operación."""
        c = theme.current
        tone = {"sl": "bad", "tp": "good", "sell": "warn", "buy": "accent"}.get(o.get("kind"), "neutral")
        name = {"sl": "SL", "tp": "TP", "sell": "Sell", "buy": "Buy"}.get(o.get("kind"), "Order")
        text = label(o.get("text") or "", "small")
        text.setToolTip("Working order of this trade in IBKR")
        cancel = button("Cancel", "sellrow")
        cancel.setFixedSize(76, 26)
        cancel.setToolTip("Cancel this order in IBKR (asks you first)")
        if o.get("con_id"):  # sin operación abierta: se cancela directamente por su número
            cancel.clicked.connect(lambda _=False, order=dict(o): self.live_cancel_requested.emit(order))
        else:
            cancel.clicked.connect(lambda _=False, oid=int(o["id"]), txt=o.get("text") or "":
                                   self.cancel_order_requested.emit(ref, oid, txt))
        box = QFrame()
        box.setObjectName("OrderRow")
        box.setStyleSheet(f"QFrame#OrderRow {{ background: {c['sub']}; border-left: 3px solid {c['line']}; }}")
        box.setLayout(hbox(label("└", "mu"), chip_cell(tag(name, tone)), text, None, cancel, spacing=10,
                           margins=(56, 2, 12, 2)))
        return box

    def _paint_quotes(self):
        c = theme.current
        for ref, it in self.now_items.items():
            q = self.quotes.get(ref) or {}
            bid, entry = q.get("bid"), q.get("entry")
            if bid is None or not entry:
                it.setText("…")
                it.setForeground(QColor(c["mu"]))
                continue
            pct = bid / entry - 1
            it.setText(f"{pct:+.1%}")
            it.setForeground(QColor(c["good"] if pct > 0 else c["bad"] if pct < 0 else c["mu"]))

    def note(self, text: str, ok: bool = True):
        """Resultado de «Sell all» (o lo que la ventana quiera decir encima de la tabla)."""
        self.msg.setText(("✓  " if ok else "✕  ") + text if text else "")
        self.msg.setProperty("tone", "good" if ok else "bad")
        self.msg.style().unpolish(self.msg)
        self.msg.style().polish(self.msg)

    # --- detalle de una operación ---------------------------------------------------------------------
    def _live(self, t: dict) -> bool:
        """¿Su cronología puede cambiar aún? Abierta, o cerrada hace menos de LIVE_AFTER."""
        if t["status"] == "open":
            return True
        closed = when(t.get("closed_at"))
        return closed is not None and (datetime.now().astimezone() - closed).total_seconds() < LIVE_AFTER

    def _live_tick(self):
        if not self.isVisible():
            return
        for t in self.trades:
            if t["order_ref"] in self.expanded and self._live(t) and self.details.get(t["order_ref"]) is not None:
                self.detail_requested.emit(t["order_ref"])

    def provider_message(self, provider_id: str):
        """Ha escrito el proveedor: sus operaciones desplegadas que siguen vivas, al momento."""
        for t in self.trades:
            if t["order_ref"] in self.expanded and t["provider_id"] == provider_id and self._live(t):
                self.detail_requested.emit(t["order_ref"])

    def _toggle(self, t: dict):
        ref = t["order_ref"]
        if ref in self.expanded:
            self.expanded.discard(ref)
            self.scrolled.pop(ref, None)  # al volver a abrirla, otra vez abajo del todo
        else:
            self.expanded.add(ref)
            if ref not in self.details:
                self.details[ref] = None  # cargando
                self.detail_requested.emit(ref)
        self.refresh()

    def set_detail(self, ref: str, events: list[dict] | None, error: str = ""):
        new = events if events is not None else error or "Couldn't load the details."
        if isinstance(new, str) and isinstance(self.details.get(ref), list):
            return  # un fallo al refrescar no borra lo que ya se veía
        if new == self.details.get(ref):
            return  # nada nuevo: no se repinta (llega cada pocos segundos)
        self.details[ref] = new
        if ref in self.expanded:
            self.refresh()

    def _timeline(self, t: dict) -> QWidget:
        """Cronología: lo que dijo el proveedor (su call, respuestas, ediciones, charla) y lo que hizo Signa."""
        c = theme.current
        box = QFrame()
        box.setStyleSheet(f"QFrame#Timeline {{ background: {c['sub']}; border-top: 1px solid {c['line']}; }}")
        box.setObjectName("Timeline")
        outer = QVBoxLayout(box)
        outer.setContentsMargins(52, 10, 20, 12)
        inner = QWidget()
        inner.setObjectName("TimelineBody")
        inner.setStyleSheet("QWidget#TimelineBody { background: transparent; }")
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(0, 0, 8, 0)
        lay.setSpacing(4)
        ev = self.details.get(t["order_ref"])
        name = self.names.get(t["provider_id"], t["provider_id"])
        if ev is None:
            lay.addWidget(label("Loading what happened…", "mu"))
        elif isinstance(ev, str):
            lay.addWidget(label(ev, "mu"))
        elif not ev:
            lay.addWidget(label("Nothing recorded for this trade.", "mu"))
        else:
            opened = when(t.get("opened_at"))
            for e in ev:
                d = when(e.get("at"))
                stamp = (d.strftime("%H:%M:%S") if d and opened and d.date() == opened.date()
                         else d.strftime("%b %d %H:%M").replace(" 0", " ") if d else "")
                text = " · ".join(x.strip() for x in (e.get("text") or "").splitlines() if x.strip())
                row = QHBoxLayout()
                row.setSpacing(10)
                when_l = label(stamp, "mono")
                when_l.setFixedWidth(96)
                row.addWidget(when_l)
                who = event_chip(e, name, t["provider_id"])
                who.setFixedWidth(160)
                row.addWidget(who)
                txt = label(text, "small")
                txt.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)  # se corta, no ensancha la tabla
                txt.setToolTip(e.get("text") or "")
                txt.setTextInteractionFlags(Qt.TextSelectableByMouse)
                row.addWidget(txt, 1)
                lay.addLayout(row)
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.NoFrame)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        area.setStyleSheet("QScrollArea { background: transparent; }")
        area.viewport().setAutoFillBackground(False)
        area.setWidget(inner)
        height = min(inner.sizeHint().height(), TIMELINE_H)
        area.setFixedHeight(height)
        outer.addWidget(area)
        self._follow(area, t["order_ref"])
        box.setFixedHeight(height + 22)
        return box

    def _follow(self, area: QScrollArea, ref: str):
        """Abajo del todo (lo último), y ahí se queda al llegar más; si la has subido, se respeta dónde estabas."""
        bar = area.verticalScrollBar()

        def place(_lo=0, hi=None):
            hi = bar.maximum() if hi is None else hi
            bar.setValue(hi if ref not in self.scrolled else min(self.scrolled[ref], hi))

        def moved(v):
            if bar.maximum() and v < bar.maximum() - 4:
                self.scrolled[ref] = v
            else:
                self.scrolled.pop(ref, None)
        bar.rangeChanged.connect(place)
        place()
        bar.valueChanged.connect(moved)
