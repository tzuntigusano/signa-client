"""REGLAS EDITABLES de la estrategia de un proveedor (Ivan 09/11/2026): Providers › cada interruptor principal lleva
debajo sus reglas, cada una con su casilla y sus números. Lo comparten la app (pinta y valida) y el servidor (valida,
guarda y se lo pasa al motor), así que es la única fuente de los valores por defecto.

Se guarda en signa_subscriptions.rules (migración 009) SOLO lo que el usuario cambia respecto a Signa:
    {"chase": {"lo": 15}, "tp1": {"on": false}}
Lo que no está = lo de Signa, así un cambio de la estrategia llega a quien no lo tocó.

PRIORIDADES (de más a menos; ver tests/test_rules.py y tests/test_rules_engine.py):
  1. Lo que hagas TÚ en una operación (vender, poner SL/TP…) -> la llevas tú (reason='manual'): ninguna regla la toca
     hasta «Apply rules». El cierre del día también la cierra (como siempre).
  2. El interruptor principal apagado (Auto buy / protection / rules) -> sus reglas no actúan solas: tarjeta.
  3. Una regla desmarcada -> esa regla no actúa (las demás, sí).
  4. Los números de la regla. Cambiarlos vale YA también para lo abierto (en la siguiente vuelta del motor), pero un
     stop nunca baja y lo que ya pasó (la venta del TP, su aviso) no se repite.
"""
import copy
import datetime as dt
from fractions import Fraction

# id de la regla -> grupo (el interruptor del que cuelga), si viene marcada y sus campos (valor por defecto, tipo,
# mínimo, máximo). Tipos: pct (número), int (entero), frac («2/3»), time («15:55»)
SCHEMA: dict[str, dict] = {
    "chase": {"group": "auto_buy", "on": True,
              # (Ivan 22/11) 30 % en las dos franjas: con Hacedor, el +20 % / +10 % de antes se dejaba pelotazos (SPY
              # 768C +23 % → +489 %; SPY 735P de 2,60 a +18 % → +523 %). trade-copier/reviews/hacedor_signa/chase.py
              "fields": {"lo": (30.0, "pct", 0, 100), "hi": (30.0, "pct", 0, 100)}},
    "mismatch": {"group": "auto_buy", "on": True,
                 "fields": {"below": (50.0, "pct", 1, 99), "above": (80.0, "pct", 1, 500)}},
    # «1 contrato si duda»: apagado desde el 03/11 (siempre sus contratos); quien quiera, lo enciende
    "doubt": {"group": "auto_buy", "on": False, "fields": {"n": (1, "int", 1, 50)}},
    # (Ivan 02/12) «Scale in»: `first` contratos al instante y el resto a los `wait` min si la operación sigue abierta
    # (sin vender nada); desde ahí, las reglas sobre la media. APAGADA por defecto. Hacedor 27/10-01/12 con persecución
    # 20 %: +4.745 $ frente a +4.131 $ y la peor racha −500 frente a −922 (server/signahub/time_engine.py)
    "scale": {"group": "auto_buy", "on": False, "fields": {"first": (1, "int", 1, 50), "wait": (2, "int", 1, 30)}},
    "warn": {"group": "auto_protect", "on": True,
             "fields": {"ref": (100.0, "pct", 1, 1000), "sl": (30.0, "pct", 1, 99)}},
    "tp1": {"group": "auto_rules", "on": True,
            "fields": {"pct": (25.0, "pct", 1, 1000), "frac": ("2/3", "frac", None, None)}},
    # la SEGUNDA venta parcial (Ivan 17/11, Harvey): tras el TP1, a +pct se vende «frac» de lo que quede, una vez; el
    # resto sigue con el stop en break-even. Apagada por defecto (Hacedor: una sola venta parcial)
    "tp2": {"group": "auto_rules", "on": False,
            "fields": {"pct": (50.0, "pct", 1, 1000), "frac": ("1/2", "frac", None, None)}},
    # (Ivan 02/12) «Trail the rest»: vendida la parte del TP parcial, el resto va −trail % bajo el máximo, sin bajar
    # del break-even (en vez de break-even hasta doblar). APAGADA por defecto. Hacedor 27/10-01/12 con «Scale in» 1+1 y
    # persecución 20 %: +4.420 $ frente a +4.170 $, mejora 12 calls y no empeora ninguna
    # (Ivan 02/12) y desde +at % sobre la media el trailing se aprieta a −tight %: tras triplicar, la bajada de Hacedor
    # es fuerte y rápida. 54 calls 27/10-02/12: +4.788 $ frente a +4.471 $, mejora 6 de las 10 que más suben (735P
    # +493 → +541, 736P +472 → +528) y no empeora ninguna; −20 % ya es demasiado (la 760P de +1.447 a +289)
    "rest": {"group": "auto_rules", "on": False,
             "fields": {"trail": (30.0, "pct", 1, 99), "at": (200.0, "pct", 1, 10000), "tight": (25.0, "pct", 1, 99)}},
    "double": {"group": "auto_rules", "on": True,
               "fields": {"pct": (100.0, "pct", 1, 1000), "trail": (30.0, "pct", 1, 99)}},
    # «Exit by time» (salir a los 90 min si no gana +20 %): APAGADA por defecto desde el 23/11 (Ivan: «si Hacedor
    # sale a los 90 min, quita esa regla»). Quien la quiera, la enciende en Providers
    "time": {"group": "auto_rules", "on": False,
             "fields": {"hold": (90, "int", 1, 390), "floor": (20.0, "pct", 0, 1000), "trail": (30.0, "pct", 1, 99)}},
    # «End of day» (todo fuera a una hora, venza hoy o no): APAGADA para todos desde el 07/12 (Ivan: «quitar para todos
    # la regla de que cierre automáticamente a cierta hora»). Apagada, a las 15:55 solo sale lo que VENCE HOY (si no,
    # IBKR lo ejerce). Quien la quiera, la enciende en Providers
    "eod": {"group": "auto_rules", "on": False, "fields": {"at": ("15:55", "time", "09:35", "15:55")}},
    # (Ivan 01/12) «His exit»: cuando ÉL dice que sale («I'm out», «stopped out», «stop me out», «Out on this»), todo
    # lo nuestro de su última entrada fuera a mercado. APAGADA por defecto: en el histórico de Hacedor (27/10-01/12, 59
    # calls) sale en retrocesos que luego se recuperan y gana menos (+3.933 $ frente a +4.131 $). Quien la quiera, la
    # enciende en Providers
    "exit": {"group": "auto_rules", "on": False, "fields": {}},
}
# LO PROPIO DE CADA PROVEEDOR sobre las de Signa (antes runners.RULE_DEFAULTS del servidor; aquí desde el 09/12 para que
# la app enseñe SUS valores y guarde solo lo distinto de ELLOS). Todos usan el motor de Hacedor (time_engine.py)
PROVIDER_DEFAULTS: dict[str, dict] = {
    # PipoSavage (Ivan 20/11): 2 de 3 a +200 % y el resto a break-even, SIN SL (PipoRunner: no_sl), nada más
    "piposavage": {"tp1": {"pct": 200.0, "frac": "2/3"}, "tp2": {"on": False}, "double": {"on": False},
                   "time": {"on": False}, "eod": {"on": False}, "warn": {"on": False}},
}
# Wolves y los otros admins (Ivan 25/11 y 01/12): 3 contratos, 2 a +25 % y el último a break-even con el trailing si
# dobla; SU salida cierra todo («His exit» marcada); sin su aviso ni 2º parcial (trade-copier/reviews/wolves/sim_3c.py)
# (Ivan 17/12) «Partial take profit» DESMARCADA por defecto: así se venden los 2/3 a +25 % o en SU PRIMER TRIM yendo en
# verde, lo que llegue antes (runners.WolvesRunner). Marcada, solo la regla del usuario (su % y su parte): su trim no
# cuenta
for _w in ("banks", "christian", "norisk", "paul", "ep"):
    PROVIDER_DEFAULTS[_w] = {"tp1": {"on": False, "pct": 25.0, "frac": "2/3"}, "tp2": {"on": False},
                             "warn": {"on": False}, "time": {"on": False}, "eod": {"on": False}, "exit": {"on": True}}
# reglas que su motor no puede aplicar: ni se enseñan ni se guardan (valen las de arriba). «Doubtful wording» y «His
# warning» salen de frases de Hacedor; la salida de Pipo va por su «manage»
HIDDEN: dict[str, set] = {"piposavage": {"doubt", "warn", "exit"},
                          **{w: {"doubt", "warn"} for w in ("banks", "christian", "norisk", "paul", "ep")}}
PROVIDERS = {"hacedor", "test"} | set(PROVIDER_DEFAULTS)  # los que llevan estas reglas editables
EOD_LAST = dt.time(15, 55)  # el cierre del motor del copiador: después no se puede (el 0DTE vence)


class RuleError(ValueError):
    pass


def has_rules(provider_id: str) -> bool:
    return provider_id in PROVIDERS


def defaults(provider: str | None = None) -> dict:
    """Las de Signa con lo propio de ese proveedor encima."""
    out = {rid: {"on": r["on"], **{k: f[0] for k, f in r["fields"].items()}} for rid, r in SCHEMA.items()}
    for rid, vals in PROVIDER_DEFAULTS.get(provider or "", {}).items():
        out[rid].update(vals)
    return out


def schema_for(provider: str | None = None) -> dict:
    """Las reglas que se enseñan para ese proveedor (sin las que su motor no aplica)."""
    hidden = HIDDEN.get(provider or "", set())
    return {rid: r for rid, r in SCHEMA.items() if rid not in hidden}


def parse_frac(v) -> Fraction:
    try:
        f = Fraction(str(v).strip().replace(" ", ""))
    except (ValueError, ZeroDivisionError):
        raise RuleError("the part to sell must be a fraction like 2/3") from None
    if not 0 < f < 1 or f.denominator > 10:
        raise RuleError("the part to sell must be between 0 and 1, like 1/2 or 2/3")
    return f


def _value(rid: str, key: str, v):
    default, kind, lo, hi = SCHEMA[rid]["fields"][key]
    if kind == "frac":
        f = parse_frac(v)
        return f"{f.numerator}/{f.denominator}"
    if kind == "time":
        try:
            t = dt.time.fromisoformat(str(v).strip())
        except ValueError:
            raise RuleError(f"{rid}.{key} must be a time like 15:55") from None
        if not dt.time.fromisoformat(lo) <= t <= dt.time.fromisoformat(hi):
            raise RuleError(f"{rid}.{key} must be between {lo} and {hi} ET")
        return f"{t:%H:%M}"
    if isinstance(v, bool):
        raise RuleError(f"{rid}.{key} must be a number")
    try:
        num = float(str(v).replace(",", ".").replace("%", "").strip())
    except ValueError:
        raise RuleError(f"{rid}.{key} must be a number") from None
    if kind == "int":
        if num != int(num):
            raise RuleError(f"{rid}.{key} must be a whole number")
        num = int(num)
    if not lo <= num <= hi:
        raise RuleError(f"{rid}.{key} must be between {lo:g} and {hi:g}")
    return num


def normalize(raw: dict | None, provider: str | None = None) -> dict:
    """Lo que manda la app -> lo que se guarda: validado y SOLO lo distinto de lo de ese proveedor (vacío = todo como
    Signa). Las reglas ocultas para él no se guardan."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise RuleError("rules must be an object")
    base, out, hidden = defaults(provider), {}, HIDDEN.get(provider or "", set())
    for rid, vals in raw.items():
        if rid not in SCHEMA:
            raise RuleError(f"Unknown rule: {rid}")
        if rid in hidden:
            continue
        if not isinstance(vals, dict):
            raise RuleError(f"{rid} must be an object")
        diff = {}
        for k, v in vals.items():
            if k == "on":
                if not isinstance(v, bool):
                    raise RuleError(f"{rid}.on must be on or off")
            elif k not in SCHEMA[rid]["fields"]:
                raise RuleError(f"Unknown setting: {rid}.{k}")
            else:
                v = _value(rid, k, v)
            if v != base[rid][k]:
                diff[k] = v
        if _tp_implied(rid, vals, base):
            diff["on"] = True
        if diff:
            out[rid] = diff
    return out


def _tp_implied(rid: str, vals: dict, base: dict) -> bool:
    """(17/12, Wolves) su «Partial take profit» viene DESMARCADA; quien cambió su % o su parte sin decir nada de la
    casilla (las apps de antes la enseñaban marcada y no mandan «on») quiere SU TP: cuenta como marcada."""
    return (rid == "tp1" and not base["tp1"]["on"] and "on" not in vals
            and any(k in vals and vals[k] != base["tp1"][k] for k in SCHEMA["tp1"]["fields"]))


def effective(saved: dict | None, chase_pct: float | None = None, chase_default: float | None = None,
              provider: str | None = None) -> dict:
    """Las reglas completas que usa el motor: las de Signa con las del usuario encima. chase_pct = el «Max chase» de
    antes (un solo número): vale para las dos franjas mientras no las haya cambiado una a una. chase_default = el que
    haya puesto el admin para todo el proveedor (engine_config). provider = lo propio de ese proveedor como base; sus
    reglas ocultas se quedan como esa base."""
    out, hidden = defaults(provider), HIDDEN.get(provider or "", set())
    if chase_default is not None:
        out["chase"]["lo"] = out["chase"]["hi"] = float(chase_default)
    saved = saved or {}
    if chase_pct is not None and not {"lo", "hi"} & set(saved.get("chase", {})):
        out["chase"]["lo"] = out["chase"]["hi"] = float(chase_pct)
    base = copy.deepcopy(out)
    for rid, vals in saved.items():
        if rid in out and rid not in hidden:
            out[rid].update({k: v for k, v in vals.items() if k == "on" or k in SCHEMA[rid]["fields"]})
            if _tp_implied(rid, vals, base):
                out[rid]["on"] = True
    return out


def tp1_qty(held: int, frac: str = "2/3") -> int:
    """Los que se venden en el TP parcial: la parte elegida redondeando hacia arriba, pero siempre queda al menos uno
    corriendo (con 2 y 2/3, 1; con 1, ninguno). Con 2/3 es la regla de siempre."""
    if held <= 1:
        return 0
    return min(held - 1, -(-held * parse_frac(frac).numerator // parse_frac(frac).denominator))


def chase_check(r: dict, limit: float | None, ask: float | None) -> str | None:
    """Las reglas de compra «Don't chase» y «Wrong-contract guard» sobre su precio: el motivo para NO comprar o
    None. Desmarcadas, no frenan nada."""
    if not limit or not ask:
        return None
    d = ask / limit - 1
    mm = r["mismatch"]
    if mm["on"] and (d <= -mm["below"] / 100 or d >= mm["above"] / 100):
        return f"ask {ask:.2f} doesn't match his {limit:.2f} (another expiry?)"
    ch = r["chase"]
    cap = ch["hi"] if limit >= 2 else ch["lo"]
    if ch["on"] and d > cap / 100 + 1e-9:
        return f"chasing: ask {ask:.2f} = {d:+.0%} over his {limit:.2f} (max {cap:g}%)"
    return None
