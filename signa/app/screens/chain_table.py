"""(Ivan 18/12) My calls › tabla de strikes, como la cadena de IBKR: calls a la izquierda, strike en medio, puts a la
derecha, de menor a mayor, con una fila con el precio del subyacente donde cae. Los precios llegan del IBKR del
usuario (servidor own_chain → ejecutor chain.py) cada CHAIN_EVERY mientras la pantalla está abierta.

Un clic NUNCA compra: rellena el formulario de arriba. En el bid o el ask = ese precio como límite; en el strike o el
último = a mercado."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtWidgets import (QAbstractItemView, QHeaderView, QStyledItemDelegate, QTableWidget,
                               QTableWidgetItem)

from .. import theme

COLS = ("Bid", "Ask", "Last", "Strike", "Bid", "Ask", "Last")
SIDE = {0: ("C", "bid"), 1: ("C", "ask"), 2: ("C", "last"), 4: ("P", "bid"), 5: ("P", "ask"), 6: ("P", "last")}
STRIKE = 3
ROW_H = 30


def fmt(v) -> str:
    return f"{v:.2f}" if isinstance(v, (int, float)) else "—"


def layout_rows(chain: dict) -> list[tuple]:
    """Las filas de la tabla: ("strike", k) por strike y ("spot", precio) donde cae el subyacente."""
    spot, out, placed = chain.get("spot"), [], False
    for r in chain.get("rows") or []:
        if spot is not None and not placed and r["strike"] > spot:
            out.append(("spot", spot))
            placed = True
        out.append(("strike", r["strike"]))
    if spot is not None and not placed and out:
        out.append(("spot", spot))
    return out


def pick(chain: dict, rows: list[tuple], row: int, col: int) -> dict | None:
    """Lo que significa un clic: {strike, right, limit|None}, o None (fila del subyacente, sin precio…)."""
    if not 0 <= row < len(rows) or rows[row][0] != "strike":
        return None
    k = rows[row][1]
    data = next((r for r in chain.get("rows") or [] if r["strike"] == k), None)
    if data is None:
        return None
    if col == STRIKE:
        return {"strike": k, "right": None, "limit": None}
    if col not in SIDE:
        return None
    right, field = SIDE[col]
    q = data.get(right) or {}
    limit = q.get(field) if field in ("bid", "ask") else None
    if field in ("bid", "ask") and not limit:
        return None  # sin precio no hay límite que poner
    return {"strike": k, "right": right, "limit": limit}


class Shade(QStyledItemDelegate):
    """El fondo de cada celda (dentro del dinero, la elegida, el subyacente): la hoja de estilo de la app
    (QTableWidget::item) no deja pintar el de los items."""

    def paint(self, painter, option, index):
        brush = index.data(Qt.BackgroundRole)
        if isinstance(brush, QBrush) and brush.style() != Qt.NoBrush:
            painter.fillRect(option.rect, brush)
        super().paint(painter, option, index)


class ChainTable(QTableWidget):
    picked = Signal(dict)  # {strike, right|None, limit|None}

    def __init__(self):
        super().__init__(0, len(COLS))
        self.chain: dict = {}
        self.rows: list[tuple] = []
        self.mark: tuple | None = None  # (strike, right) del formulario: su celda resaltada
        self.setHorizontalHeaderLabels(COLS)
        self.verticalHeader().hide()
        self.setShowGrid(False)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setSelectionMode(QAbstractItemView.NoSelection)
        self.setFocusPolicy(Qt.NoFocus)
        self.setWordWrap(False)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.verticalHeader().setDefaultSectionSize(ROW_H)
        hh = self.horizontalHeader()
        hh.setHighlightSections(False)
        hh.setSectionResizeMode(QHeaderView.Stretch)
        for col in range(len(COLS)):
            self.horizontalHeaderItem(col).setTextAlignment(Qt.AlignCenter)
        self.setMouseTracking(True)
        self.viewport().setCursor(Qt.PointingHandCursor)
        self.cellClicked.connect(self._clicked)
        self.setItemDelegate(Shade(self))
        self.setFixedHeight(40)

    def set_chain(self, chain: dict | None, mark: tuple | None = None):
        self.chain, self.mark = chain or {}, mark
        rows = layout_rows(self.chain)
        if rows != self.rows:
            self.rows = rows
            self.setRowCount(len(rows))
            self.clearSpans()
        self._paint()
        self.setFixedHeight(40 + ROW_H * len(self.rows) + 2)

    def set_mark(self, mark: tuple | None):
        if mark != self.mark:
            self.mark = mark
            self._paint()

    def _paint(self):
        c = theme.current
        spot = self.chain.get("spot")
        by_k = {r["strike"]: r for r in self.chain.get("rows") or []}
        itm = QBrush(QColor(c["side"]))
        marked = QBrush(QColor(c["acbg"]))
        bold = QFont()
        bold.setBold(True)
        for i, (kind, v) in enumerate(self.rows):
            if kind == "spot":
                self.setSpan(i, 0, 1, len(COLS))
                it = self._item(i, 0, f"▶ {self.chain.get('symbol') or ''} {v:,.2f}")
                it.setForeground(QColor(c["ac"]))
                it.setFont(bold)
                it.setBackground(QBrush(QColor(c["acbg"])))
                continue
            r = by_k.get(v, {})
            for col in range(len(COLS)):
                if col == STRIKE:
                    it = self._item(i, col, f"{v:g}")
                    it.setFont(bold)
                    if self.mark and self.mark[0] == v:
                        it.setBackground(marked)
                    continue
                right, field = SIDE[col]
                q = r.get(right) or {}
                it = self._item(i, col, fmt(q.get(field)))
                if field in ("bid", "ask"):
                    it.setForeground(QColor(c[field]))
                    it.setToolTip(f"Buy order at the {field} {fmt(q.get(field))}" if q.get(field) else "")
                else:
                    it.setToolTip("Fill the form (at market)")
                inside = spot is not None and ((right == "C" and v < spot) or (right == "P" and v > spot))
                if self.mark == (v, right):
                    it.setBackground(marked)
                elif inside:  # dentro del dinero, sombreado como en IBKR
                    it.setBackground(itm)

    def _item(self, row: int, col: int, text: str) -> QTableWidgetItem:
        it = self.item(row, col)
        if it is None:
            it = QTableWidgetItem()
            it.setTextAlignment(Qt.AlignCenter)
            self.setItem(row, col, it)
        it.setText(text)
        it.setBackground(QBrush())
        it.setForeground(QColor(theme.current["tx"]))
        it.setFont(QFont())
        return it

    def _clicked(self, row: int, col: int):
        p = pick(self.chain, self.rows, row, col)
        if p is not None:
            self.picked.emit(p)
