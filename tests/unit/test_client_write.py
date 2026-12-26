"""Write validation and read-back confirmation through a fake protocol."""

import asyncio
from collections.abc import Mapping

import pytest

from zendure import ZendureClient
from zendure.exceptions import (
    ClientClosedError,
    ValidationError,
    WriteNotConfirmedError,
    ZendureConnectionError,
)
from zendure.protocols.base import DeviceProtocol
from zendure.state.report import DeviceReport


class MemoryProtocol(DeviceProtocol):
    def __init__(self) -> None:
        self.values = {"outputLimit": 200, "inverseMaxPower": 800, "socSet": 100}
        self.writes: list[dict[str, int | float]] = []
        self.apply = True
        self.fail_write = False

    async def async_read(self) -> DeviceReport:
        return DeviceReport(
            serial_number="TESTDEV",
            model_key="solarflow_5000_max_pro",
            product_raw="SolarFlow5000MaxPro",
            properties=self.values,
        )

    async def async_write(
        self, serial_number: str, values: Mapping[str, int | float]
    ) -> None:
        self.writes.append(dict(values))
        if self.fail_write:
            raise ZendureConnectionError("timeout")
        if self.apply:
            self.values.update(values)  # type: ignore[arg-type]


class DelayedApplyProtocol(MemoryProtocol):
    def __init__(self) -> None:
        super().__init__()
        self.apply = False
        self._pending: dict[str, int | float] = {}
        self.reads_after_write = 0

    async def async_write(
        self, serial_number: str, values: Mapping[str, int | float]
    ) -> None:
        await super().async_write(serial_number, values)
        self._pending = dict(values)
        self.reads_after_write = 0

    async def async_read(self) -> DeviceReport:
        report = await super().async_read()
        if self._pending:
            self.reads_after_write += 1
            if self.reads_after_write >= 3:
                self.values.update(self._pending)
                self._pending = {}
                return await super().async_read()
        return report


async def test_write_reads_back_actual_state() -> None:
    protocol = MemoryProtocol()
    async with ZendureClient(protocol) as client:
        snapshot = await client.async_set("outputLimit", 500)
        assert snapshot.properties["outputLimit"] == 500
        assert protocol.writes == [{"outputLimit": 500}]


async def test_invalid_write_sends_nothing() -> None:
    protocol = MemoryProtocol()
    async with ZendureClient(protocol) as client:
        with pytest.raises(ValidationError):
            await client.async_set("outputLimit", 900)
        assert protocol.writes == []


async def test_read_only_sends_nothing() -> None:
    protocol = MemoryProtocol()
    async with ZendureClient(protocol) as client:
        with pytest.raises(ValidationError):
            await client.async_set("inverseMaxPower", 1000)
        assert protocol.writes == []


async def test_unconfirmed_write_does_not_optimistically_change_snapshot() -> None:
    protocol = MemoryProtocol()
    protocol.apply = False
    async with ZendureClient(protocol) as client:
        with pytest.raises(WriteNotConfirmedError, match="not confirmed"):
            await client.async_set("outputLimit", 500)
        assert client.snapshot is not None
        assert client.snapshot.properties["outputLimit"] == 200


async def test_write_confirms_after_device_catches_up() -> None:
    protocol = DelayedApplyProtocol()
    async with ZendureClient(protocol) as client:
        snapshot = await client.async_set("outputLimit", 500)
    assert snapshot.properties["outputLimit"] == 500
    assert len(protocol.writes) == 1
    assert protocol.reads_after_write >= 3


async def test_write_timeout_is_not_retried_or_counted_as_read_failure() -> None:
    protocol = MemoryProtocol()
    protocol.fail_write = True
    async with ZendureClient(protocol, offline_threshold=1) as client:
        with pytest.raises(ZendureConnectionError):
            await client.async_set("outputLimit", 500)
        assert len(protocol.writes) == 1
        assert client.availability.value == "online"


async def test_missing_dynamic_bound_sends_nothing() -> None:
    protocol = MemoryProtocol()
    del protocol.values["inverseMaxPower"]
    async with ZendureClient(protocol) as client:
        with pytest.raises(ValidationError, match="upper bound"):
            await client.async_set("outputLimit", 500)
    assert protocol.writes == []


async def test_closed_client_cannot_write() -> None:
    protocol = MemoryProtocol()
    client = ZendureClient(protocol)
    await client.close()
    with pytest.raises(ClientClosedError):
        await client.async_set("outputLimit", 500)
    assert protocol.writes == []


async def test_cached_bound_cannot_authorize_write() -> None:
    protocol = MemoryProtocol()
    async with ZendureClient(protocol) as client:
        await client.async_refresh()
        del protocol.values["inverseMaxPower"]
        with pytest.raises(ValidationError, match="upper bound"):
            await client.async_set("outputLimit", 500)
        assert protocol.writes == []
        assert client.snapshot is not None
        assert client.snapshot.properties["inverseMaxPower"] == 800


class PartialReadbackProtocol(MemoryProtocol):
    """Only some post-write reports include the requested property."""

    def __init__(self, missing_reads: int) -> None:
        super().__init__()
        self.values["outputLimit"] = 0
        self.missing_reads = missing_reads
        self.reads_after_write = 0

    async def async_read(self) -> DeviceReport:
        if self.writes:
            self.reads_after_write += 1
            if self.reads_after_write <= self.missing_reads:
                self.values.pop("outputLimit", None)
            else:
                self.values["outputLimit"] = 0
        return await super().async_read()


async def test_cached_zero_cannot_confirm_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("zendure.client._CONFIRM_DELAY_S", 0)
    protocol = PartialReadbackProtocol(missing_reads=100)
    async with ZendureClient(protocol) as client:
        with pytest.raises(WriteNotConfirmedError, match="not confirmed"):
            await client.async_set("outputLimit", 0)
        assert protocol.writes == [{"outputLimit": 0}]
        assert client.snapshot is not None
        assert client.snapshot.properties["outputLimit"] == 0


async def test_waits_for_explicit_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("zendure.client._CONFIRM_DELAY_S", 0)
    protocol = PartialReadbackProtocol(missing_reads=2)
    async with ZendureClient(protocol) as client:
        snapshot = await client.async_set("outputLimit", 0)
        assert snapshot.properties["outputLimit"] == 0
        assert protocol.writes == [{"outputLimit": 0}]
        assert protocol.reads_after_write == 3


@pytest.mark.parametrize("cancel_reader", [False, True])
async def test_inflight_poll_cannot_authorize_write(cancel_reader: bool) -> None:
    """A slow GET captured the old limit before the write was requested."""
    captured = asyncio.Event()
    release = asyncio.Event()

    class SlowPoll(MemoryProtocol):
        async def async_read(self) -> DeviceReport:
            report = await super().async_read()
            captured.set()
            await release.wait()
            return report

    protocol = SlowPoll()
    async with ZendureClient(protocol) as client:
        poll = asyncio.create_task(client.async_refresh())
        await captured.wait()
        if cancel_reader:
            # The underlying shared GET is shielded from reader cancellation.
            poll.cancel()
            with pytest.raises(asyncio.CancelledError):
                await poll
        protocol.values["inverseMaxPower"] = 300
        asyncio.get_running_loop().call_soon(release.set)
        with pytest.raises(ValidationError, match="above maximum"):
            await client.async_set("outputLimit", 500)
        assert protocol.writes == []
        if not cancel_reader:
            assert (await poll).properties["inverseMaxPower"] == 800
        assert client.snapshot is not None
        assert client.snapshot.properties["inverseMaxPower"] == 300


async def test_close_at_end_of_preflight_prevents_write() -> None:
    """A report can trigger shutdown before the waiting writer resumes."""
    close_tasks: list[asyncio.Task[None]] = []

    class CloseOnRead(MemoryProtocol):
        async def async_read(self) -> DeviceReport:
            report = await super().async_read()
            close_tasks.append(asyncio.create_task(client.close()))
            return report

    protocol = CloseOnRead()
    async with ZendureClient(protocol) as client:
        with pytest.raises(ClientClosedError):
            await client.async_set("outputLimit", 500)
        await asyncio.gather(*close_tasks)
        assert protocol.writes == []
