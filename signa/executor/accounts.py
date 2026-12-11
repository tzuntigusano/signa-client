"""VARIAS CUENTAS EN UN MISMO USUARIO DE IBKR (Solbap 11/12/2026: su live empezó a ver dos cuentas e IBKR rechazó
todas las compras con «[435] You must specify an account»).

El bróker del copiador (copier/broker.py, copia exacta: no se toca) se queda con la PRIMERA cuenta de la sesión y no
pone la cuenta en las órdenes: con una sola cuenta da igual; con varias, IBKR las rechaza. Aquí, sin tocarlo:
  - si el usuario de IBKR ve varias cuentas, se opera SOLO con la elegida en Signa › IBKR (executor.json,
    "ib_accounts": {"paper"|"live": "U…"}). Sin elegir (o si la elegida no está en esa sesión) NO se conecta para
    operar: nunca se coge «la primera», que podría mandar órdenes reales a la cuenta equivocada;
  - con varias, cada orden lleva su cuenta y lo que se lee de IBKR (posiciones, órdenes vivas, ejecuciones, valores
    de la cuenta) se limita a esa cuenta: el motor y el cuadre del servidor no ven las de las otras.
Con UNA sola cuenta (lo normal) todo va exactamente igual que antes."""
from broker import Broker, ModeError  # noqa: E402  (copier/, en sys.path desde executor/__main__)
from ib_async import ExecutionFilter


class AccountChoice(ModeError):
    """El usuario de IBKR ve varias cuentas y no hay una elegida válida: no se opera (texto para el usuario)."""
    friendly = True


def pick(accounts: list[str], wanted: str) -> str:
    """La cuenta con la que operar de las que ve la sesión. Con varias, solo la elegida."""
    wanted = (wanted or "").strip()
    if len(accounts) <= 1:
        return accounts[0] if accounts else ""
    if wanted in accounts:
        return wanted
    listed = ", ".join(accounts)
    if wanted:
        raise AccountChoice(f"Your IBKR user doesn't have the account {wanted} you chose in Signa (it has {listed}). "
                            "Choose one in Signa › IBKR.")
    raise AccountChoice(f"Your IBKR user has several accounts ({listed}). Choose the one Signa trades in "
                        "Signa › IBKR: until then nothing is bought or sold here.")


class SignaBroker(Broker):
    """El bróker del copiador con la cuenta elegida cuando el usuario de IBKR ve varias."""

    def __init__(self, *args, wanted=lambda: "", on_choice=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.wanted = wanted          # () -> la cuenta elegida en Signa (se lee cada vez: la app la cambia en vivo)
        self.on_choice = on_choice    # (texto) -> aviso al usuario cuando hay que elegir cuenta
        self.accounts: list[str] = []  # las que ve la sesión de IBKR (para el selector de la app)
        self.choice_error = ""
        self.choice_for = ""          # la elección con la que falló: no se reintenta hasta que cambie
        self._warned = ""
        _scope(self)

    @property
    def multi(self) -> bool:
        return len(self.accounts) > 1

    async def _connect(self):
        await super()._connect()
        self.accounts = list(self.ib.managedAccounts())
        wanted = self.wanted()
        try:
            self.account = pick(self.accounts, wanted)
        except AccountChoice as e:
            self.choice_error, self.choice_for, self.account = str(e), wanted, ""
            self.ib.disconnect()
            if self.on_choice is not None and self._warned != self.choice_error:  # una vez por situación
                self._warned = self.choice_error
                self.on_choice(self.choice_error)
            raise
        self.choice_error = self._warned = ""


def _scope(b: SignaBroker):
    """Las llamadas de ib_async que dependen de la cuenta, limitadas a la elegida SOLO si la sesión ve varias."""
    ib = b.ib
    place, positions, open_trades = ib.placeOrder, ib.positions, ib.openTrades
    fills, values, portfolio, executions = ib.fills, ib.accountValues, ib.portfolio, ib.reqExecutionsAsync

    def mine(acct: str) -> bool:
        return not acct or acct == b.account

    def place_order(contract, order):
        if b.multi:
            if not b.account:
                raise AccountChoice(b.choice_error or "No IBKR account chosen in Signa › IBKR.")
            if not order.account:
                order.account = b.account
        return place(contract, order)

    ib.placeOrder = place_order
    ib.positions = lambda account="": positions(account or (b.account if b.multi else ""))
    ib.accountValues = lambda account="": values(account or (b.account if b.multi else ""))
    ib.portfolio = lambda account="": portfolio(account or (b.account if b.multi else ""))
    ib.openTrades = lambda: [t for t in open_trades() if not b.multi or mine(t.order.account)]
    ib.fills = lambda: [f for f in fills() if not b.multi or mine(f.execution.acctNumber)]
    ib.reqExecutionsAsync = lambda execFilter=None: executions(
        execFilter if execFilter is not None or not b.multi else ExecutionFilter(acctCode=b.account))
