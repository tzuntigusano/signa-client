"""¿QUÉ MÁS DE IBKR HAY ABIERTO EN ESTE ORDENADOR? (Ivan 25/11/2026: Paula y Maite sin precios todo el día por
«No market data during competing live session», 10197, y no había forma de saber si era su móvil o algo de su PC.)

IBKR solo dice que hay OTRA sesión con el mismo usuario, no dónde. Desde aquí se ve lo que corre en este ordenador
(Mac o Windows): TWS, IBKR Desktop, un IB Gateway que no es el de Signa, o un Gateway de Signa de esa cuenta que
sobra (huérfano de un Signa que se cerró mal: lo de Paula el 19/11). El móvil, la web u otro ordenador no se ven.
Solo nombres y pid: la línea de comandos de un Gateway puede llevar credenciales y no se guarda ni se enseña."""
from ..gateway import ENTRY, processes

# trozos del nombre o de la línea de comandos de los programas de IBKR (en minúsculas)
APPS = (("trader workstation", "TWS (Trader Workstation)"), ("jts4launch", "TWS (Trader Workstation)"),
        ("tws.exe", "TWS (Trader Workstation)"), ("ibkr desktop", "IBKR Desktop"), ("ibkrdesktop", "IBKR Desktop"),
        ("ib gateway", "IB Gateway"), ("ibgateway", "IB Gateway"))


def classify(name: str, cmd: list[str]) -> str | None:
    """El programa de IBKR que es ese proceso, o None. Los Gateways de Signa (IBC) no cuentan: van aparte."""
    if ENTRY in cmd:
        return None
    hay = " ".join([name or "", *(cmd or [])]).lower()
    return next((label for key, label in APPS if key in hay), None)


def scan(account: str) -> dict:
    """{'apps': [(programa, pid)…] ajenos a Signa, 'own': nº de Gateways de Signa de esa cuenta}. (Los Gateways
    paper y live de Signa a la vez NO chocan: Ivan los tiene así y los dos tienen precios.)"""
    import psutil
    apps, seen = [], set()
    for p in psutil.process_iter(["name", "cmdline"]):
        try:
            label = classify(p.info["name"] or "", p.info["cmdline"] or [])
        except (psutil.Error, KeyError):
            continue
        if label and label not in seen:  # un programa abre varios procesos: basta con nombrarlo una vez
            seen.add(label)
            apps.append((label, p.pid))
    return {"apps": apps, "own": len(processes(account))}


def report(account: str, found: dict) -> str:
    """Lo que se le cuenta al usuario (inglés: lo lee él) según lo encontrado."""
    lines = []
    if found["apps"]:
        names = ", ".join(f"{label} (pid {pid})" for label, pid in found["apps"])
        lines.append(f"🔎 Open on this computer: {names}. Close it (log out) while Signa is running.")
    if found["own"] > 1:
        lines.append(f"🔎 {found['own']} IB Gateways of Signa's {account} account are running on this computer: one "
                     "is left over from an earlier run and keeps fighting with the other. Quit Signa completely and "
                     "open it again.")
    if not lines:
        lines.append("🔎 Nothing else from IBKR is open on this computer, so the other session is on your phone, "
                     "the website or another computer. If you aren't logged in anywhere, it's a stuck session: "
                     "quit Signa completely and open it again (its new login closes the stuck one).")
    return "\n".join(lines)


def check(account: str) -> str:
    try:
        return report(account, scan(account))
    except Exception as e:  # sin permiso para ver procesos, psutil roto…: el aviso sale igual, sin esto
        return f"🔎 (couldn't check this computer for other IBKR apps: {type(e).__name__})"
