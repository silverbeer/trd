import shlex
from pathlib import Path


class TrdError(Exception):
    """Base for all trd domain errors. The CLI catches these and renders them cleanly."""


class AccountNameTakenError(TrdError):
    def __init__(self, name: str) -> None:
        super().__init__(
            f"An account is already called '{name}' (now or before a rename); pick another name."
        )


class UnknownAccountError(TrdError):
    def __init__(self, name: str) -> None:
        super().__init__(f"No account named '{name}'. Run 'trd init' or check the name.")


class UnknownSymbolError(TrdError):
    def __init__(self, symbol: str) -> None:
        super().__init__(f"Could not resolve symbol '{symbol}' with the market data provider.")


class InsufficientPositionError(TrdError):
    def __init__(self, symbol: str, held: str, requested: str) -> None:
        super().__init__(f"Cannot sell {requested} {symbol}: only {held} held.")


class NotTradableError(TrdError):
    """An instrument that cannot be held at all, not one that is merely a bad buy."""

    def __init__(self, symbol: str) -> None:
        super().__init__(
            f"{symbol} is not a tradable instrument — a calculated number such as an "
            "index, not a holding, so there are no shares to own. trd tracks it for the "
            "market-regime gate, which reads it and never trades it. To take a position "
            "on what it measures you would need a product that follows it, which is a "
            "different symbol."
        )


class EnginePositionConflictError(TrdError):
    """A manual trade would desync the engine's book from the account's."""

    def __init__(self, symbol: str, account: str) -> None:
        super().__init__(
            f"{symbol} is held by the trading engine on '{account}'. A manual trade here "
            f"would leave engine_position and the account disagreeing: the engine would "
            f"still believe it holds the original quantity and would later sell all of it, "
            f"taking the account short. Let an exit rule close it, or close it by hand "
            f"with 'trd engine close {symbol}'; 'trd engine positions' shows what the "
            f"engine is holding."
        )
        self.symbol = symbol
        self.account = account


class OpenIntentConflictError(EnginePositionConflictError):
    """A manual trade on a name a live engine has an order in flight for.

    A subclass so every caller that already refuses an engine-held symbol refuses
    this too: the shares are not on the book yet, but the fill that puts them
    there is already on its way.
    """

    def __init__(self, symbol: str, account: str) -> None:
        TrdError.__init__(
            self,
            f"{symbol} has an open order intent from the live engine on '{account}'. A "
            f"manual trade now would be booked beside the engine's own fill when it "
            f"arrives, and the engine's position would disagree with the account. Wait "
            f"for the order to resolve ('trd engine intents'), then trade.",
        )
        self.symbol = symbol
        self.account = account


class IntentAckError(TrdError):
    """An outbox ack trd refuses: the intent is already resolved, or the broker id
    offered disagrees with the one already recorded."""


class ProviderError(TrdError):
    """Market data provider failed (network, upstream change, unknown symbol)."""


class SymbolNotFoundError(ProviderError):
    """The provider has no such ticker — as opposed to being unable to answer.

    A subclass so every existing `except ProviderError` keeps catching it, while
    a caller that can act on the difference is able to. The two used to be
    distinguishable only by matching the message text, which is not a contract:
    an unknown ticker is a typo to correct, and a failed request is a reason to
    try later.
    """


class RateLimitedError(ProviderError):
    """The provider refused for now — Yahoo's 429 — as opposed to failing.

    Not a verdict on the symbol and not an outage: four engines draining the chat
    queue in the same second each asked Yahoo about the same new name, and the
    last one in was told to come back later. A caller that can wait (the chat
    queue) keeps the request and tries again; everyone else sees a ProviderError.
    """


class NotifyError(TrdError):
    """A notifier could not deliver. Never fatal — a scan that traded successfully
    must not fail because a chat message didn't send."""


class DatabaseBusyError(TrdError):
    def __init__(self) -> None:
        super().__init__(
            "Database is busy — another trd command is using it. "
            "Wait a moment and try again (DuckDB allows one writer at a time)."
        )


class SchemaBehindError(TrdError):
    """A read-only connection found a database older than this build. It cannot
    migrate it, and the first query to touch a new column would otherwise die
    as a raw DuckDB binder error (SB-1453)."""

    def __init__(self, path: str, pending: list[str]) -> None:
        self.pending = pending
        home = shlex.quote(str(Path(path).parent))
        super().__init__(
            f"The database at {path} is behind this build ({len(pending)} migration"
            f"{'' if len(pending) == 1 else 's'} pending: {', '.join(pending)}). "
            "This command only reads, so it cannot update it. Run a writing trd "
            f"command against the same home once (e.g. 'TRD_HOME={home} trd account ls') "
            "and retry. On a k3s-owned home (it has .k3s-owned) never migrate from here: "
            "deploy this build to its engine (./scripts/deploy-k3s.sh with that engine's "
            "flag) and its next scan migrates it."
        )


class MissingHomeError(TrdError):
    """TRD_HOME names a home that is not there. Never answered by creating one:
    a typo or an unmounted share would otherwise read as a fresh install."""

    def __init__(self, path: str) -> None:
        super().__init__(
            f"TRD_HOME points at {path}, which has no trd.duckdb. Check the path "
            "(a typo, or an unmounted or unsynced drive). Only 'trd init' or "
            "'trd restore' creates a home."
        )


class DuckDBVersionError(TrdError):
    """A read-write open of a home last written by another DuckDB build (SB-1773).
    Mixed builds writing one file corrupted a live home, and a file upgraded to
    the 2.x storage format can never be opened by 1.x again."""

    def __init__(self, home: str, written_by: str, running: str) -> None:
        self.written_by = written_by
        self.running = running
        super().__init__(
            f"{home} is written by DuckDB {written_by}, and this trd runs DuckDB {running}. "
            "Two builds writing one database can corrupt it, so this write is refused. "
            f"Reinstall this trd so it has DuckDB {written_by} (uv tool install --editable . "
            "--reinstall, deploy/live-runner.sh install, or redeploy the image). To change "
            "the version on purpose, upgrade every writer together: deploy/README.md, "
            '"DuckDB version".'
        )


class HostWriteRefusedError(TrdError):
    """A read-write open of a home that k3s pods write, from outside the cluster
    (SB-1910). DuckDB's file lock does not cross the Mac/VM share, so a host
    writer and a pod writer both get the lock and rows are silently lost."""

    def __init__(self, home: str, args: list[str] | None = None) -> None:
        self.home = home
        self.set_args(args)

    def set_args(self, args: list[str] | None) -> None:
        """Name the exact command to run in a pod. The CLI entry point fills in
        its own arguments; anywhere else they are not known."""
        shown = shlex.join(args) if args else "<the same trd arguments>"
        home = shlex.quote(self.home)
        self.args = (
            f"{self.home} is written by k3s pods (it has a .k3s-owned marker), and a write "
            "from this machine would race them: DuckDB's lock does not cross the share "
            "into the cluster VM. Run it in a pod instead: "
            f"TRD_HOME={home} deploy/trd-pod.sh {shown} . Read-only commands still work "
            "here. To write from this machine anyway (a restore, a seed): suspend every "
            "CronJob mounting the home, stop the live runner (launchctl bootout "
            "gui/$(id -u)/io.silverbeer.trd.live-runner), then run with "
            "TRD_ALLOW_HOST_WRITE=1. To hand the home back to this machine for good: "
            "delete its CronJobs, then remove its .k3s-owned.",
        )


class HostWriteInProgressError(TrdError):
    """A pod asked to write a home the Mac is writing under TRD_ALLOW_HOST_WRITE
    (SB-1910): the same race, from the other side."""

    def __init__(self, home: str) -> None:
        super().__init__(
            f"{home} is being written from the Mac (TRD_ALLOW_HOST_WRITE=1; marker "
            ".host-write-in-progress), so this pod will not write it. Wait for that "
            "command to finish; if none is running, remove the marker by hand."
        )
