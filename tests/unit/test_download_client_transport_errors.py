"""#80: a slow or briefly unreachable download client is not a permanent route failure."""

import httpx
import pytest

from app.adapters.contracts import AdapterError, FailureKind
from app.adapters.deluge import DelugeClient
from app.adapters.nzbget import NzbClient
from app.adapters.qbittorrent import QbitClient
from app.adapters.sabnzbd import SabClient
from app.adapters.transmission import TransmissionClient

CLIENTS = {
    "qbittorrent": lambda transport: QbitClient("http://qbit.test", "u", "p", transport=transport),
    "sabnzbd": lambda transport: SabClient("http://sab.test", "private-key", transport=transport),
    "nzbget": lambda transport: NzbClient("http://nzbget.test", "u", "p", transport=transport),
    "transmission": lambda transport: TransmissionClient("http://tr.test", transport=transport),
    "deluge": lambda transport: DelugeClient("http://deluge.test", transport=transport),
}


@pytest.mark.parametrize("client", sorted(CLIENTS))
@pytest.mark.parametrize(
    ("failure", "kind"),
    [
        (httpx.ReadTimeout, FailureKind.TIMEOUT),
        (httpx.ConnectTimeout, FailureKind.TIMEOUT),
        (httpx.ConnectError, FailureKind.UNAVAILABLE),
        (httpx.RemoteProtocolError, FailureKind.UNAVAILABLE),
        (httpx.UnsupportedProtocol, FailureKind.ROUTE),
    ],
)
async def test_status_check_transport_failures_are_classified(client, failure, kind):
    def handler(request):
        raise failure("fixture", request=request)

    async with CLIENTS[client](httpx.MockTransport(handler)) as adapter:
        with pytest.raises(AdapterError) as caught:
            await adapter.capabilities()
    assert caught.value.kind == kind
    assert "private-key" not in str(caught.value)
