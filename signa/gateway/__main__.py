"""SUPERVISOR de un IB Gateway (una cuenta): el bucle de StartIBC.bat en Python. Lanza el Gateway con IBC y lo relanza
en su reinicio diario (sin login), en frío o si caducó el 2FA / el diálogo de login, y si se cierra SOLO con el
mercado abierto (revive). Termina cuando lo para Signa (STOP desde la app) o lo cierras tú fuera de horario.

    venv\\Scripts\\pythonw -m signa.gateway paper|live      (lo arranca la app: pantalla IBKR)"""
import subprocess
import sys
import time

from signa.core import runtime
from signa.core.logs import Log, single_instance

from signa.core.market import market_open

from . import ACCOUNTS, HEALTH_EVERY, GatewayError, Health, api_alive, command_line, credentials, install, \
    kill_orphans, kill_tree, new_session, next_step, port_open, restart_option, revive, revive_wait, settings_dir, \
    stop_flag, write_config

MAX_RELOGINS = 10  # reintentos seguidos con login (2FA sin aprobar…): no avisar al móvil eternamente
LOGIN_WAIT = 180  # s: lo más que se dejan las credenciales en el config.ini esperando a que entre


def watch(proc, account: str, say, every: float = HEALTH_EVERY, alive=api_alive, market=market_open,
          health: Health | None = None) -> tuple[int, bool]:
    """Espera a que la JVM termine (como proc.wait()) pero, con el mercado abierto y la API ya levantada, comprueba
    cada `every` s que el Gateway CONTESTA. Colgado (Health): lo mata y devuelve (código, True) para relanzarlo.
    (Paula 07/12: colgado con el proceso vivo, el supervisor esperaba para siempre y Signa no lo reabría.)"""
    health = health or Health()
    up = False
    while True:
        try:
            return proc.wait(timeout=every), False
        except subprocess.TimeoutExpired:
            pass
        up = up or port_open(ACCOUNTS[account]["api"])  # con 2FA pendiente aún no hay API: no se juzga
        if not up or not market():
            health.feed(True, market=False)
            continue
        if health.feed(alive(account)):
            say(f"IB Gateway isn't answering (API port {ACCOUNTS[account]['api']}) for {health.strikes} checks in a "
                "row: closing it and starting it again")
            kill_tree(proc)
            try:
                code = proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                code = -1
            return code, True


def main(account: str) -> int:
    log = Log(f"gateway-{account}")

    def say(msg: str):
        log(f"gateway:{account}", msg)

    lock = single_instance(ACCOUNTS[account]["lock"])
    if lock is None:
        say("already running: exiting")
        return 3
    try:
        gw = install()
        if credentials(account) is None:
            raise GatewayError("no IBKR credentials saved for this account")
        config = write_config(account)
    except GatewayError as e:
        say(f"can't start: {e}")
        return 1
    settings = settings_dir(account)
    stop_flag(account).unlink(missing_ok=True)  # una marca vieja (un STOP que no llegó a cerrarlo) no cuenta
    session = new_session()
    relogins, cold, closes = 0, False, []
    out = (log.path.parent / f"gateway-{account}.java.log").open("a", encoding="utf-8", errors="ignore")
    while True:
        opt, _ = (None, False) if cold else restart_option(settings)
        cold = False
        try:  # un Gateway de esa cuenta que no es el nuestro (huérfano): fuera antes de lanzar el nuestro
            if gone := kill_orphans(account):
                say(f"closed {len(gone)} leftover Gateway process(es) of this account (pid {gone}): two Gateways "
                    "with the same user keep logging each other out")
        except Exception as e:
            say(f"couldn't check for leftover Gateways: {type(e).__name__}: {e}")
        say(f"starting IB Gateway {gw.name} with IBC" + (f" ({opt}: no login needed)" if opt else ""))
        creds = credentials(account)  # se releen: si las cambias en la app, el próximo login ya usa las nuevas
        if creds is None:
            say("credentials removed in Signa: stopping")
            return 1
        # usuario y contraseña en el config.ini SOLO mientras inicia sesión (no en la línea de comandos)
        write_config(account, creds)
        proc = subprocess.Popen(command_line(account, gw, config, session, opt), cwd=str(settings),
                                stdin=subprocess.DEVNULL, stdout=out, stderr=out, **runtime.no_window())
        try:
            for _ in range(LOGIN_WAIT):
                if proc.poll() is not None or port_open(ACCOUNTS[account]["api"]):
                    break
                time.sleep(1)
        finally:
            write_config(account)  # dentro (o ya fuera): sin credenciales en el disco
        code, hung = watch(proc, account, say)
        step = None if hung else next_step(code, settings, session)
        wait = 2
        if step is None and (hung or revive(account)):
            step = "restart"
            now = time.monotonic()
            closes = [t for t in closes if now - t <= 600] + [now]
            wait = revive_wait(closes, now)
            say(("Gateway was stuck" if hung else f"Gateway closed by itself during market hours (code {code})")
                + f" -> starting it again in {wait} s")
        else:
            say(f"Gateway exited (code {code}) -> {step or 'stop'}")
        if step is None:
            return 0
        if step == "restart":
            relogins += 1
            if relogins > MAX_RELOGINS:
                say("too many failed logins in a row: giving up (start it again from Signa)")
                return 2
        else:
            relogins = 0
        cold = step == "cold"
        time.sleep(wait)


if __name__ == "__main__":
    acct = sys.argv[1] if len(sys.argv) > 1 else ""
    if acct not in ACCOUNTS:
        print("usage: python -m signa.gateway paper|live")
        sys.exit(1)
    sys.exit(main(acct))
