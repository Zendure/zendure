"""ZendureClient read path against a fake device over real HTTP."""

import asyncio
from typing import Any

import aiohttp
import pytest
from aiohttp.test_utils import TestServer
from fake_device import FakeDevice

from zendure import (
    Availability,
    ClientClosedError,
    DeviceAvailabilityChanged,
    DeviceMismatchError,
    DevicePropertiesChanged,
    MalformedResponseError,
    PackState,
    UnsupportedDeviceError,
    ZendureClient,
    ZendureConnectionError,
    ZendureEvent,
    ZendureProtocolError,
    create_local_client,
)

SERIAL = "TESTDEV00000001"


def _client(
    server: TestServer, session: aiohttp.ClientSession, **kwargs: Any
) -> ZendureClient:
    kwargs.setdefault("timeout", 1.0)
    return create_local_client("127.0.0.1", session, port=server.port, **kwargs)


async def _fail_times(client: ZendureClient, times: int) -> None:
    for _ in range(times):
        with pytest.raises(ZendureProtocolError):
            await client.async_refresh()


async def test_refresh_returns_snapshot(
    server: TestServer, session: aiohttp.ClientSession
) -> None:
    async with _client(server, session) as client:
        assert client.snapshot is None
        assert client.availability is Availability.INITIALIZING
        snapshot = await client.async_refresh()
        assert snapshot.serial_number == SERIAL
        assert snapshot.availability is Availability.ONLINE
        assert client.snapshot == snapshot


async def test_concurrent_refreshes_share_one_request(
    server: TestServer, session: aiohttp.ClientSession, device: FakeDevice
) -> None:
    device.delay = 0.05
    async with _client(server, session) as client:
        results = await asyncio.gather(*(client.async_refresh() for _ in range(5)))
    assert device.report_calls == 1
    assert len({id(r) for r in results}) == 1


async def test_sequential_refreshes_each_send_a_request(
    server: TestServer, session: aiohttp.ClientSession, device: FakeDevice
) -> None:
    async with _client(server, session) as client:
        await client.async_refresh()
        await client.async_refresh()
    assert device.report_calls == 2


async def test_offline_after_three_failed_reads(
    server: TestServer, session: aiohttp.ClientSession, device: FakeDevice
) -> None:
    events: list[ZendureEvent] = []
    async with _client(server, session) as client:
        client.subscribe(events.append)
        await client.async_refresh()
        device.report_status = 503

        await _fail_times(client, 2)
        assert client.availability is Availability.ONLINE
        assert client.snapshot is not None
        assert client.snapshot.properties["electricLevel"] == 10

        await _fail_times(client, 1)
        assert client.availability is Availability.OFFLINE

    offline = [e for e in events if isinstance(e, DeviceAvailabilityChanged)]
    assert offline[-1].current is Availability.OFFLINE


async def test_recovers_on_first_success(
    server: TestServer, session: aiohttp.ClientSession, device: FakeDevice
) -> None:
    async with _client(server, session) as client:
        await client.async_refresh()
        device.report_status = 503
        await _fail_times(client, 3)
        device.report_status = 200
        snapshot = await client.async_refresh()
    assert snapshot.availability is Availability.ONLINE


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"properties": {}, "packData": []},
        {"properties": {"ignored": []}},
        {"properties": {"electricLevel": None}},
        {"properties": {"getAll": 1}},
        {"packData": [{"sn": "TESTBAT00000001", "packType": 1}]},
    ],
)
async def test_empty_report_does_not_restore_cached_state(
    server: TestServer,
    session: aiohttp.ClientSession,
    device: FakeDevice,
    body: dict[str, Any],
) -> None:
    events: list[ZendureEvent] = []
    async with _client(server, session, offline_threshold=1) as client:
        await client.async_refresh()
        device.report_status = 503
        await _fail_times(client, 1)
        offline = client.snapshot
        client.subscribe(events.append)
        device.report_status = 200
        device.report = {"sn": SERIAL, "product": device.report["product"], **body}
        with pytest.raises(MalformedResponseError):
            await client.async_refresh()
        assert client.availability is Availability.OFFLINE
        assert client.snapshot == offline
        assert events == []

        # A partial report containing a real zero is enough to recover.
        device.report["properties"] = {"electricLevel": 0}
        snapshot = await client.async_refresh()
        assert snapshot.availability is Availability.ONLINE
        assert snapshot.properties["electricLevel"] == 0
        assert isinstance(events[0], DeviceAvailabilityChanged)


@pytest.mark.parametrize("last", [None, 99])
async def test_invalid_final_pack_value_does_not_restore_cached_state(
    server: TestServer,
    session: aiohttp.ClientSession,
    device: FakeDevice,
    last: int | None,
) -> None:
    events: list[ZendureEvent] = []
    device.report["properties"] = {"gridInputPower": 0}
    device.report["packData"] = [{"sn": "A", "packState": 1}]
    async with _client(server, session, offline_threshold=1) as client:
        await client.async_refresh()
        device.report_status = 503
        await _fail_times(client, 1)
        offline = client.snapshot
        client.subscribe(events.append)

        device.report_status = 200
        device.report["properties"] = {}
        device.report["packData"] = [
            {"sn": "A", "packState": 1},
            {"sn": "A", "packState": last},
        ]
        with pytest.raises(MalformedResponseError):
            await client.async_refresh()
        assert client.availability is Availability.OFFLINE
        assert client.snapshot == offline
        assert events == []

        # A real zero on a different pack still permits recovery.
        device.report["packData"].insert(1, {"sn": "B", "packState": 0})
        recovered = await client.async_refresh()
        assert recovered.availability is Availability.ONLINE
        assert recovered.batteries[0].properties["packState"] is None
        assert recovered.batteries[1].properties["packState"] is PackState.STANDBY
        assert isinstance(events[0], DeviceAvailabilityChanged)


@pytest.mark.parametrize(
    "fields",
    [
        '"sn":"OTHER","properties":{"electricLevel":8}',
        '"properties":{"inverseMaxPower":100,"inverseMaxPower":800}',
        '"properties":{"electricLevel":NaN}',
        '"properties":{"inverseMaxPower":1e309}',
        '"properties":{"load":Infinity}',
        '"packData":[{"sn":"TESTBAT00000001","socLevel":-Infinity}]',
    ],
)
async def test_invalid_json_values_do_not_restore_cached_state(
    server: TestServer,
    session: aiohttp.ClientSession,
    device: FakeDevice,
    fields: str,
) -> None:
    events: list[ZendureEvent] = []
    async with _client(server, session, offline_threshold=1) as client:
        await client.async_refresh()
        device.report_status = 503
        await _fail_times(client, 1)
        offline = client.snapshot
        client.subscribe(events.append)

        device.report_status = 200
        device.report_raw = (
            f'{{"product":"{device.report["product"]}",{fields},"sn":"{SERIAL}"}}'
        ).encode()
        with pytest.raises(MalformedResponseError):
            await client.async_refresh()
        assert client.snapshot == offline
        assert events == []

        device.report_raw = None
        device.report["properties"] = {"electricLevel": 0.0}
        recovered = await client.async_refresh()
        assert recovered.availability is Availability.ONLINE
        assert recovered.properties["electricLevel"] == 0.0


@pytest.mark.parametrize(
    "limits",
    [
        '"inverseMaxPower":100,"inverseMaxPower":800',
        '"inverseMaxPower":1e309',
        '"inverseMaxPower":NaN',
    ],
)
async def test_invalid_limit_response_cannot_authorize_write(
    server: TestServer,
    session: aiohttp.ClientSession,
    device: FakeDevice,
    limits: str,
) -> None:
    async with _client(server, session) as client:
        device.report["properties"] = {"inverseMaxPower": 800, "outputLimit": 500}
        await client.async_refresh()
        device.report_raw = (
            f'{{"sn":"{SERIAL}","product":"{device.report["product"]}",'
            f'"properties":{{{limits},"outputLimit":500}}}}'
        ).encode()
        with pytest.raises(MalformedResponseError):
            await client.async_set("outputLimit", 500)
        assert device.writes == []

        device.report_raw = None
        await client.async_set("outputLimit", 500)
        assert len(device.writes) == 1
        assert device.writes[0]["properties"] == {"outputLimit": 500}


async def test_ambiguous_acknowledgement_never_retries_a_write(
    server: TestServer, session: aiohttp.ClientSession, device: FakeDevice
) -> None:
    device.report["properties"] = {"inverseMaxPower": 800, "outputLimit": 500}
    device.write_reply = (
        b'{"success":false,"success":true,"code":200,"sn":"TESTDEV00000001"}'
    )
    async with _client(server, session) as client:
        with pytest.raises(MalformedResponseError):
            await client.async_set("outputLimit", 500)
        assert len(device.writes) == 1
        assert device.report_calls == 1


async def test_recovery_ignores_bad_timestamp(
    server: TestServer, session: aiohttp.ClientSession, device: FakeDevice
) -> None:
    async with _client(server, session, offline_threshold=1) as client:
        await client.async_refresh()
        device.report["sn"] = "OTHERDEV0000001"
        with pytest.raises(DeviceMismatchError):
            await client.async_refresh()
        assert client.availability is Availability.OFFLINE

        device.report["sn"] = SERIAL
        device.report["timestamp"] = 1_791_959_594_000  # milliseconds, not seconds
        del device.report["properties"]
        device.report["packData"] = [{"sn": "TESTBAT00000001", "socLevel": 0}]
        snapshot = await client.async_refresh()
        assert snapshot.availability is Availability.ONLINE
        assert snapshot.updated_at is None
        assert snapshot.batteries[0].properties["socLevel"] == 0
        assert client.snapshot == snapshot


async def test_concurrent_failures_count_once(
    server: TestServer, session: aiohttp.ClientSession, device: FakeDevice
) -> None:
    async with _client(server, session) as client:
        await client.async_refresh()
        device.report_status = 503
        device.delay = 0.05
        results = await asyncio.gather(
            *(client.async_refresh() for _ in range(5)), return_exceptions=True
        )
        assert all(isinstance(r, ZendureProtocolError) for r in results)
        # Five callers, one request, one failure: still below the threshold.
        assert client.availability is Availability.ONLINE


async def test_timeout_counts_as_failure(
    server: TestServer, session: aiohttp.ClientSession, device: FakeDevice
) -> None:
    async with _client(server, session, timeout=0.05, offline_threshold=1) as client:
        await client.async_refresh()
        device.delay = 0.5
        with pytest.raises(ZendureConnectionError):
            await client.async_refresh()
        assert client.availability is Availability.OFFLINE


async def test_unsupported_model_not_counted(
    server: TestServer, session: aiohttp.ClientSession, device: FakeDevice
) -> None:
    async with _client(server, session, offline_threshold=1) as client:
        await client.async_refresh()
        device.report["product"] = "solarFlow800Pro"
        with pytest.raises(UnsupportedDeviceError):
            await client.async_refresh()
        assert client.availability is Availability.ONLINE


async def test_configured_serial_takes_priority_over_unknown_product(
    server: TestServer, session: aiohttp.ClientSession, device: FakeDevice
) -> None:
    async with _client(server, session, expected_serial_number=SERIAL) as client:
        device.report.update(sn="OTHERDEV0000001", product="solarFlow800Pro")
        with pytest.raises(DeviceMismatchError) as exc:
            await client.async_set("outputLimit", 500)
        assert device.writes == []
        assert SERIAL not in str(exc.value)
        assert "OTHERDEV0000001" not in str(exc.value)
        assert client.snapshot is None


async def test_poller_recovers_after_foreign_unsupported_model(
    server: TestServer, session: aiohttp.ClientSession, device: FakeDevice
) -> None:
    """A router can temporarily put another product at the bound address."""
    offline, online = asyncio.Event(), asyncio.Event()

    def changed(event: ZendureEvent) -> None:
        if isinstance(event, DeviceAvailabilityChanged):
            if event.current is Availability.OFFLINE:
                offline.set()
            elif event.current is Availability.ONLINE:
                online.set()

    async with _client(
        server, session, offline_threshold=2, scan_interval=0.01, max_backoff=0.05
    ) as client:
        await client.async_refresh()
        client.subscribe(changed)
        original = device.report
        device.report = {
            "sn": "OTHERDEV0000001",
            "product": "solarFlow800Pro",
            "properties": {"electricLevel": 99},
        }
        client.start()
        await asyncio.wait_for(offline.wait(), timeout=2)
        assert client.snapshot is not None
        assert client.snapshot.serial_number == SERIAL
        assert client.snapshot.properties["electricLevel"] == 10

        original["properties"]["electricLevel"] = 23
        device.report = original
        await asyncio.wait_for(online.wait(), timeout=2)
        assert client.snapshot.properties["electricLevel"] == 23
        assert device.writes == []


async def test_different_device_on_host_is_failure(
    server: TestServer, session: aiohttp.ClientSession, device: FakeDevice
) -> None:
    async with _client(server, session, offline_threshold=1) as client:
        await client.async_refresh()
        device.report["sn"] = "OTHERDEV0000001"
        with pytest.raises(DeviceMismatchError):
            await client.async_refresh()
        assert client.availability is Availability.OFFLINE
        assert client.snapshot is not None
        assert client.snapshot.serial_number == SERIAL


async def test_expected_serial_number_enforced(
    server: TestServer, session: aiohttp.ClientSession
) -> None:
    async with _client(
        server, session, expected_serial_number="OTHERDEV0000001"
    ) as client:
        with pytest.raises(DeviceMismatchError):
            await client.async_refresh()
        assert client.snapshot is None


async def test_listener_error_does_not_block_others(
    server: TestServer, session: aiohttp.ClientSession
) -> None:
    received: list[ZendureEvent] = []

    def broken(_event: ZendureEvent) -> None:
        raise RuntimeError("listener bug")

    async with _client(server, session) as client:
        client.subscribe(broken)
        client.subscribe(received.append)
        await client.async_refresh()
    assert any(isinstance(e, DevicePropertiesChanged) for e in received)


async def test_unsubscribe(server: TestServer, session: aiohttp.ClientSession) -> None:
    received: list[ZendureEvent] = []
    async with _client(server, session) as client:
        unsubscribe = client.subscribe(received.append)
        unsubscribe()
        unsubscribe()
        await client.async_refresh()
    assert received == []


async def test_closed_client_rejects_use(
    server: TestServer, session: aiohttp.ClientSession
) -> None:
    client = _client(server, session)
    await client.close()
    await client.close()
    with pytest.raises(ClientClosedError):
        await client.async_refresh()
    with pytest.raises(ClientClosedError):
        client.start()
    assert not session.closed


async def test_close_cancels_inflight_read(
    server: TestServer, session: aiohttp.ClientSession, device: FakeDevice
) -> None:
    device.delay = 1.0
    client = _client(server, session, timeout=5.0)
    refresh = asyncio.create_task(client.async_refresh())
    await asyncio.sleep(0.05)
    await client.close()
    with pytest.raises(asyncio.CancelledError):
        await refresh


async def test_poller_drives_refreshes(
    server: TestServer, session: aiohttp.ClientSession, device: FakeDevice
) -> None:
    async with _client(server, session, scan_interval=0.02, max_backoff=0.1) as client:
        client.start()
        for _ in range(100):
            if device.report_calls >= 3:
                break
            await asyncio.sleep(0.02)
        assert device.report_calls >= 3
        assert client.availability is Availability.ONLINE
