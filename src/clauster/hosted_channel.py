"""The hosted transport this app uses, picked by ``hosted.transport`` (TASK-611.4).

:class:`HostedChannel` is how the routes reach a hosted transport. It holds the one
:class:`~clauster.keeper_transport.KeeperTransport` of the app (one per state root: its
write order and its single follower per agent hold only within one instance), and reads
the claustrum daemon manager that the lifespan publishes. A spawn or a resume asks for the
selected kind. Stop, Kill and Forget of an ERROR row ask for the kind that the row
recorded, so an agent is only ever signalled over a transport of its own kind.

Only one transport is in use at a time. A kind that is not selected is refused with a
:class:`~clauster.hosted_transport.HostedTransportError` that says so (fail closed): there
is no fallback from one transport to the other.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from .hosted_transport import (
    CLAUSTRUM_KIND,
    STREAM_KEEPER_KIND,
    HostedTransport,
    HostedTransportError,
)

if TYPE_CHECKING:
    from .claustrum_daemon import ClaustrumDaemon
    from .keeper_transport import KeeperTransport

#: The detail of a spawn or a resume when the claustrum daemon manager is not there.
CLAUSTRUM_NOT_CONNECTED = "claustrum daemon not connected"

#: How a refused kind is named. A stored kind outside this map is named as unknown, so no
#: stored text reaches the operator (the same rule as ``hosted._TRANSPORT_NAMES``).
_KIND_NAMES = {
    CLAUSTRUM_KIND: "the claustrum transport",
    STREAM_KEEPER_KIND: "the stream-keeper transport",
}


class HostedChannel:
    """Resolve the hosted transport for the selected kind, or for one row's kind.

    ``selected`` is ``hosted.transport``. ``keeper`` is the app's stream keeper transport,
    or ``None`` when it could not be built; ``keeper_error`` then says why (on Windows,
    that the keeper needs POSIX). ``daemon`` returns the claustrum daemon manager the
    lifespan published, read at call time, so a later swap is seen.
    """

    def __init__(
        self,
        *,
        selected: str,
        keeper: KeeperTransport | None,
        keeper_error: str | None,
        daemon: Callable[[], ClaustrumDaemon | None],
    ) -> None:
        """Hold the selected kind and the transports that can serve it."""
        self._selected = selected
        self._keeper = keeper
        self._keeper_error = keeper_error
        self._daemon = daemon

    @property
    def selected(self) -> str:
        """Return the transport kind that ``hosted.transport`` selects."""
        return self._selected

    @property
    def keeper(self) -> KeeperTransport | None:
        """Return the app's stream keeper transport, or ``None`` when there is none."""
        return self._keeper

    def unavailable(self) -> str | None:
        """Return why the selected transport cannot serve a spawn now, or ``None``.

        A cheap check with no I/O, so a route can refuse before it checks trust or the
        binary. A ``None`` here does not promise that :meth:`connect` succeeds.
        """
        if self._selected == STREAM_KEEPER_KIND:
            if self._keeper is None:
                return self._keeper_error or "the stream keeper transport is not available"
            return None
        if self._daemon() is None:
            return CLAUSTRUM_NOT_CONNECTED
        return None

    async def connect(self, kind: str) -> HostedTransport:
        """Return a transport of ``kind``, or raise :class:`HostedTransportError`.

        Only the selected kind is served. The claustrum daemon goes through
        :meth:`~clauster.claustrum_daemon.ClaustrumDaemon.ensure`, which revalidates its
        cached connection (TASK-518). Its failure, and an ``OSError`` from preparing the
        state directory, becomes a :class:`HostedTransportError` that names the daemon.
        """
        if kind != self._selected:
            name = _KIND_NAMES.get(kind, "an unknown transport")
            raise HostedTransportError(
                f"this session runs under {name}, but hosted.transport is {self._selected}"
            )
        if kind == STREAM_KEEPER_KIND:
            if self._keeper is None:
                raise HostedTransportError(
                    self._keeper_error or "the stream keeper transport is not available"
                )
            return self._keeper
        daemon = self._daemon()
        if daemon is None:
            raise HostedTransportError(CLAUSTRUM_NOT_CONNECTED)
        try:
            return await daemon.ensure()
        except (HostedTransportError, OSError) as exc:
            # OSError: ensure() prepares the state dir and reads the token file first.
            raise HostedTransportError(f"{CLAUSTRUM_NOT_CONNECTED}: {exc}") from exc
