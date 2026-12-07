"""Lo que la app hace en ESTE PC, sin el servidor: leer el estado que publica el ejecutor, arrancarlo, y conectar /
desconectar / reiniciar los IB Gateway con el IBC que lleva Signa (signa.gateway). Parar o reiniciar un Gateway
corta a TODO lo conectado a él (también el copiador): la pantalla lo pide confirmar."""
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from .. import gateway
from ..core import runtime
from ..core.logs import HOME, is_running

EXECUTOR_PORT, AGENT_PORT = 47691, 47690
STATUS = HOME / "executor_status.json"
STALE = 40  # s: un estado más viejo es de un ejecutor que ya no está


def module_running(module: str, port: int) -> bool:
    """¿Corre ya `python -m <module>`? Por su candado o, si es de antes del candado, por su proceso."""
    if is_running(port):
        return True
    import psutil
    for p in psutil.process_iter(["cmdline"]):
        try:
            cmd = p.info["cmdline"] or []
        except (psutil.Error, KeyError):
            continue
        if module in cmd and "-m" in cmd:
            return True
    return False


def executor_running() -> bool:
    return is_running(EXECUTOR_PORT)


def read_status() -> dict | None:
    """Último estado del ejecutor, o None si no lo hay o es viejo."""
    try:
        st = json.loads(STATUS.read_text(encoding="utf-8"))
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(st["at"])).total_seconds()
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return st if age < STALE else None


def _raw_status() -> dict:
    try:
        return json.loads(STATUS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def stop_executor(wait: float = 10) -> int:
    """Para el ejecutor de este PC (el candado no dice de quién es: se busca por su orden). Devuelve cuántos."""
    import psutil
    procs = []
    for p in psutil.process_iter(["cmdline"]):
        try:
            cmd = p.info["cmdline"] or []
        except (psutil.Error, KeyError):
            continue
        if "signa.executor" in cmd and ("-m" in cmd or "--module" in cmd) and p.pid != os.getpid():
            procs.append(p)
    for p in procs:
        try:
            p.terminate()
        except psutil.Error:
            pass
    _gone, alive = psutil.wait_procs(procs, timeout=wait)
    for p in alive:
        try:
            p.kill()
        except psutil.Error:
            pass
    for _ in range(int(wait * 10)):  # que suelte el candado antes de arrancar el nuevo
        if not executor_running():
            break
        time.sleep(0.1)
    return len(procs)


def _spawn(module: str):
    runtime.spawn(runtime.module_cmd(module))


def start_executor():
    _spawn("signa.executor")


def start_services(new_key: bool = False) -> list[str]:
    """Al abrir Signa (también al iniciar Windows): agente, ejecutor y los Gateway con login guardado que no estén
    ya en marcha. Devuelve lo arrancado y los avisos. BLOQUEA (escanea procesos): la app lo llama en un hilo.
    Un ejecutor de OTRA versión (sigue vivo tras actualizar, con su clave vieja en memoria y, en Mac, quizá desde
    un .app que ya no existe) o recién metida una clave nueva (`new_key`): se para y se arranca el de ahora."""
    from .. import __version__
    done = []
    if executor_running() and (new_key or _raw_status().get("version") != __version__):
        if stop_executor():
            done.append("old executor stopped")
    pieces = [("signa.executor", EXECUTOR_PORT, "executor")]
    # el agente lee las notificaciones de WINDOWS (la fuente de Hacedor): solo en el PC configurado como fuente
    if runtime.IS_WIN and (HOME / "agent.json").exists():
        pieces.insert(0, ("signa.agent", AGENT_PORT, "agent"))
    for module, port, what in pieces:
        if not module_running(module, port):
            _spawn(module)
            done.append(what)
    for account in gateway.ACCOUNTS:
        try:
            if gateway.credentials(account):
                done += ensure_gateway(account)
        except Exception as e:  # un Gateway que no arranca no impide lo demás
            done.append(f"{account} Gateway failed: {e}")
    return done


def ensure_gateway(account: str) -> list[str]:
    """Al abrir Signa: que el Gateway de esa cuenta esté abierto Y CONTESTE. (Paula 07/12: se colgó con el proceso
    vivo; Signa lo veía «en marcha», no abría otro y ella tuvo que abrirlo a mano.)
      - el de Signa (su supervisor vivo): nada, el supervisor lo vigila y lo reinicia si se cuelga;
      - otro que contesta (un IBC suelto o uno abierto a mano): se deja, un segundo Gateway lo echaría;
      - otro que NO contesta: se cierra y se abre el de Signa;
      - ninguno: se abre el de Signa."""
    st = gateway.status(account)
    if st["managed"] == "signa":
        return []
    done = []
    if st["running"] or st["api"]:
        if gateway.api_alive(account):
            return []
        if st["running"]:  # Gateway con IBC sin su supervisor (Signa cerrado de golpe…)
            gateway.stop(account)
            done.append(f"stuck {account} Gateway closed")
        if gateway.port_open(gateway.ACCOUNTS[account]["api"]):  # el puerto lo tiene uno abierto a mano
            for p in foreign_gateways():
                gateway.kill_tree(p)
            done.append(f"stuck {account} IB Gateway opened outside Signa closed")
    start_gateway(account)
    return done + [f"{account} Gateway"]


def foreign_gateways() -> list:
    """Procesos de un IB Gateway abierto a mano (sin el IBC de Signa), en Windows o Mac."""
    import psutil

    from ..executor.rivals import classify
    out = []
    for p in psutil.process_iter(["name", "cmdline"]):
        try:
            if classify(p.info["name"] or "", p.info["cmdline"] or []) == "IB Gateway":
                out.append(p)
        except (psutil.Error, KeyError):
            continue
    return out


def start_gateway(account: str):
    """Arranca el Gateway de esa cuenta con el IBC que lleva Signa (supervisor signa.gateway)."""
    gateway.start(account, runtime.module_cmd("signa.gateway", account), str(runtime.ROOT))


GW_ACTIONS = ("connect", "stop", "restart")


def gateway_states() -> dict:
    """Estado de los dos Gateway (escanea procesos y el llavero: llamarlo en un hilo). El usuario, tapado."""
    out = {}
    for name in gateway.ACCOUNTS:
        st = gateway.status(name)
        creds = gateway.credentials(name) if st["credentials"] else None
        st["user"] = gateway.masked(creds[0]) if creds else None
        st["can_import"] = (gateway.OLD_IBC / name / "config.ini").exists()
        out[name] = st
    return out


def gateway_action(account: str, action: str) -> str:
    """Conectar / desconectar / reiniciar un Gateway (pantalla IBKR del PC o, vía el ejecutor, la del móvil).
    BLOQUEA (parar o reiniciar, hasta un minuto)."""
    if account not in gateway.ACCOUNTS or action not in GW_ACTIONS:
        raise gateway.GatewayError(f"unknown Gateway action {account!r} {action!r}")
    if action == "connect":
        start_gateway(account)
        return "started"
    return stop_gateway(account) if action == "stop" else restart_gateway(account)


def stop_gateway(account: str) -> str:
    return gateway.stop(account)


def restart_gateway(account: str) -> str:
    """El de Signa: RESTART de IBC (sin volver a pedir login ni IB Key). Uno de fuera o sin control: cerrarlo y
    arrancarlo desde Signa. BLOQUEA hasta un minuto: la app lo llama en un hilo."""
    st = gateway.status(account, control=True)
    if st["managed"] == "signa" and st["control"]:
        gateway.send_command(account, "RESTART")
        return "restart"
    gateway.stop(account)
    for _ in range(60):  # que suelte el puerto de la API antes de arrancar otro
        if not gateway.port_open(gateway.ACCOUNTS[account]["api"]):
            break
        time.sleep(1)
    start_gateway(account)
    return "stop+start"


# --- tu copiador local (solo para comparar en Stats; solo lectura) ----------------------------------
COPIER_DIR = Path(os.environ.get("TRADE_COPIER", Path.home() / "trade-copier"))
COPIER_DBS = {"piposavage": "pipo_auto_copier.db", "imperio": "pipo_auto_imperio_imperio.db",
              "hacedor": "pipo_auto_imperio_optex.db"}  # proveedor -> base del motor del copiador


def copier_stats(period: str) -> dict | None:
    """Métricas del copiador de este PC por proveedor, del periodo; None si aquí no hay copiador."""
    from ..core import stats
    found = {p: COPIER_DIR / f for p, f in COPIER_DBS.items() if (COPIER_DIR / f).exists()}
    if not found:
        return None
    trades = [t for p, path in found.items() for t in stats.engine_trades(path, p)]
    return stats.by(stats.in_period(trades, period), lambda t: t["provider_id"])
