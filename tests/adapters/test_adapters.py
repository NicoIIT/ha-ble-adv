"""Test adapters module."""

# ruff: noqa: SLF001, S101, D103
import asyncio
from unittest import mock

import pytest
from ble_adv.adapters import AdapterError, BleAdvAdapterAdvItem, BleAdvBtHciManager, BleAdvQueueItem, BluetoothHCIAdapter

from .conftest import HCI_NAME, INIT_CALLS, MGMT_OPEN_CALLS, _AsyncSocketMock


def op_call(opcode: int, data: bytes) -> tuple[str, int, bytes]:
    return ("op_call", opcode, data)


def adv_params(interval: int, adv_type: int) -> tuple[str, int, bytes]:
    inter = int(interval * 1.6).to_bytes(2, "little")
    return op_call(0x06, inter + inter + bytes([adv_type, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x07, 0x00]))


def adv_data(data: bytes) -> tuple[str, int, bytes]:
    return op_call(0x08, len(data).to_bytes(1) + data + bytes([0] * (31 - len(data))))


ADV_NO_DATA = op_call(0x08, bytes([0x1F, 0x1D, 0xFF, 0xFF, 0xFF] + [0] * 27))
ADV_ENABLE = op_call(0x0A, bytes([0x01]))
ADV_DISABLE = op_call(0x0A, bytes([0x00]))


def adv_msg(interval: int, data: bytes, adv_type: int = 0x00) -> list[tuple[str, int, bytes]]:
    return [ADV_DISABLE, adv_params(interval, adv_type), adv_data(data), ADV_ENABLE, ADV_DISABLE, ADV_NO_DATA]


def adv_ext_params(interval: int, adv_type: int) -> tuple[str, int, bytes]:
    inter = int(interval * 1.6).to_bytes(2, "little")
    header = [0x01, adv_type, 0x00, *inter, 0x00, *inter, 0x00]
    return op_call(0x36, bytes([*header, 0x07, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x7F, 0x01, 0x00, 0x01, 0x00, 0x00]))


def adv_ext_data(data: bytes) -> tuple[str, int, bytes]:
    return op_call(0x37, b"\x01\x03\x01" + len(data).to_bytes(1) + data)


ADV_EXT_NO_DATA = op_call(0x37, bytes([0x01, 0x03, 0x01, 0x1F, 0x1D, 0xFF, 0xFF, 0xFF] + [0] * 27))
ADV_EXT_ENABLE = op_call(0x39, bytes([0x01, 0x01, 0x01, 0x00, 0x00, 0x00]))
ADV_EXT_DISABLE = op_call(0x39, bytes([0x00, 0x01, 0x01, 0x00, 0x00, 0x00]))


def adv_ext_msg(interval: int, data: bytes, adv_type: int = 0x13) -> list[tuple[str, int, bytes]]:
    return [ADV_EXT_DISABLE, adv_ext_params(interval, adv_type), adv_ext_data(data), ADV_EXT_ENABLE, ADV_EXT_DISABLE, ADV_EXT_NO_DATA]


def adv_mgmt_msg(data: bytes) -> list[mock._Call]:
    return [
        mock.call(0, 0x3E, b"\x01\x00\x00\x00\x00\x00\x00\x00\x00" + len(data).to_bytes(1) + b"\x00" + data),
        mock.call(0, 0x3F, b"\x01"),
    ]


DEVICE_MAC_STR = "AA:BB:CC:DD:EE:FF"
DEVICE_MAC_INT = list(reversed(bytes.fromhex(DEVICE_MAC_STR.replace(":", ""))))


async def test_split_queue() -> None:
    qi = BleAdvQueueItem(0, 10, 0, 10, [b"qi"], 2)
    assert hash(qi) != 0
    qi.split_repeat(60)
    assert qi._adv_items == [
        BleAdvAdapterAdvItem(interval=10, repeat=6, data=b"qi", ign_duration=2),
        BleAdvAdapterAdvItem(interval=10, repeat=4, data=b"qi", ign_duration=2),
    ]
    qi = BleAdvQueueItem(0, 10, 0, 10, [b"qi"], 2)
    qi.split_repeat(150)
    assert qi._adv_items == [BleAdvAdapterAdvItem(interval=10, repeat=10, data=b"qi", ign_duration=2)]
    qi = BleAdvQueueItem(0, 10, 0, 10, [b"qi"], 2)
    qi.split_repeat(5)
    assert qi._adv_items == [BleAdvAdapterAdvItem(interval=10, repeat=1, data=b"qi", ign_duration=2)] * 10
    qi = BleAdvQueueItem(0, 10, 0, 10, [b"qi1", b"qi2", b"qi3"], 2)
    qi.split_repeat(60)
    assert qi._adv_items == [
        BleAdvAdapterAdvItem(interval=10, repeat=1, data=b"qi1", ign_duration=2),
        BleAdvAdapterAdvItem(interval=10, repeat=1, data=b"qi2", ign_duration=2),
        BleAdvAdapterAdvItem(interval=10, repeat=1, data=b"qi3", ign_duration=2),
    ]
    qi = BleAdvQueueItem(0, 10, 0, 100, [b"qi1", b"qi2", b"qi3"], 2)
    qi.split_repeat(60)
    assert qi._adv_items == [
        BleAdvAdapterAdvItem(interval=100, repeat=1, data=b"qi1", ign_duration=2),
        BleAdvAdapterAdvItem(interval=100, repeat=1, data=b"qi2", ign_duration=2),
        BleAdvAdapterAdvItem(interval=100, repeat=1, data=b"qi3", ign_duration=2),
    ]


async def test_adapter(mock_socket: _AsyncSocketMock, hci_adapter: BluetoothHCIAdapter) -> None:
    assert hci_adapter.available, "HCI Adapter available"
    await hci_adapter.open()  # already opened, ignored
    assert mock_socket.get_calls() == []
    mock_socket.simulate_recv(bytes([0x00]))  # invalid message, ignored
    await asyncio.sleep(0.1)
    hci_adapter._on_adv_recv.assert_not_called()
    mock_socket.simulate_recv(bytes([0x04, 0x3E, 0x00, 0x02, 0x01, 0x03, 0x01] + DEVICE_MAC_INT + [0x10] * 50))
    await asyncio.sleep(0.1)
    hci_adapter._on_adv_recv.assert_called_once_with("hci0", DEVICE_MAC_STR, bytearray([0x10] * 0x10))
    hci_adapter._on_adv_recv.reset_mock()
    mock_socket.simulate_recv(bytes([0x04, 0x3E, 0x00, 0x0D, 0x01, 0x03, 0x00, 0x01] + DEVICE_MAC_INT + [0x10] * 50))
    await asyncio.sleep(0.1)
    hci_adapter._on_adv_recv.assert_called_once_with("hci0", DEVICE_MAC_STR, bytearray([0x10] * 0x10))
    await hci_adapter.enqueue("q1", BleAdvQueueItem(20, 1, 150, 60, [b"msg01"], 2))
    await hci_adapter.enqueue("q1", BleAdvQueueItem(30, 2, 100, 60, [b"msg02"], 2))
    await hci_adapter.drain()
    assert mock_socket.get_calls() == [*adv_msg(60, b"msg01"), *adv_msg(60, b"msg02"), *adv_msg(60, b"msg02")]
    await hci_adapter.async_final()
    with pytest.raises(AdapterError):
        await hci_adapter._advertise(BleAdvAdapterAdvItem(20, 3, b"", 2))


async def test_adapter_nonconn(mock_socket: _AsyncSocketMock, hci_adapter: BluetoothHCIAdapter) -> None:
    mock_socket.hci_adv_not_allowed = True
    mock_socket.hci_adv_not_allowed_auto_reset = True
    assert hci_adapter.available, "HCI Adapter available"
    await hci_adapter.enqueue("q1", BleAdvQueueItem(20, 1, 150, 60, [b"msg01"], 2))
    await hci_adapter.enqueue("q1", BleAdvQueueItem(30, 1, 100, 60, [b"msg02"], 2))
    await hci_adapter.drain()
    assert mock_socket.get_calls() == [
        # First ADV "msg01"
        ADV_DISABLE,
        adv_params(60, 0x00),
        adv_data(b"msg01"),
        ADV_ENABLE,  # This one is failing
        adv_params(100, 0x03),  # retry with nonconn adv type, with then interval min 100 (= 0xA0 / 16)
        ADV_ENABLE,  # This one is OK
        ADV_DISABLE,
        ADV_NO_DATA,
        # Second ADV "msg02"
        ADV_DISABLE,
        adv_params(100, 0x03),
        adv_data(b"msg02"),
        ADV_ENABLE,  # This one is OK
        ADV_DISABLE,
        ADV_NO_DATA,
    ]


async def test_adapter_race(mock_socket: _AsyncSocketMock) -> None:
    """Test race condition when final is called while advertising."""
    # setup an asyncio event loop with custom exception handler to catch errors in background tasks
    loop = asyncio.get_running_loop()
    errors = []

    def _exception_handler(_: asyncio.AbstractEventLoop, context: dict[str, object]) -> None:
        errors.append(context["exception"])

    loop.set_exception_handler(_exception_handler)

    # Run the test
    adapter = BluetoothHCIAdapter("hci0", 0, "mac", mock.AsyncMock(), mock.AsyncMock(), mock.AsyncMock())
    adapter._async_socket = mock_socket
    await adapter.async_init()
    await adapter.enqueue("q1", BleAdvQueueItem(21, 1, 100, 60, [b"msg01"], 2))
    await asyncio.sleep(0.1)  # ensure the item is advertised once and lock created
    await adapter.async_final()
    await asyncio.sleep(0.1)  # wait for lock to expire after async_final called
    assert not errors


async def test_adapter_ext_adv(mock_socket: _AsyncSocketMock, hci_ext_adapter: BluetoothHCIAdapter) -> None:
    assert hci_ext_adapter.available, "HCI Adapter available"
    await hci_ext_adapter.enqueue("q1", BleAdvQueueItem(20, 1, 150, 60, [b"msg01"], 2))
    await hci_ext_adapter.enqueue("q1", BleAdvQueueItem(30, 2, 100, 60, [b"msg02"], 2))
    await hci_ext_adapter.drain()
    assert mock_socket.get_calls() == [*adv_ext_msg(60, b"msg01"), *adv_ext_msg(60, b"msg02"), *adv_ext_msg(60, b"msg02")]


async def test_adapter_ext_adv_nonconn(mock_socket: _AsyncSocketMock, hci_ext_adapter: BluetoothHCIAdapter) -> None:
    mock_socket.hci_adv_not_allowed = True
    mock_socket.hci_adv_not_allowed_auto_reset = True
    assert hci_ext_adapter.available, "HCI Adapter available"
    await hci_ext_adapter.enqueue("q1", BleAdvQueueItem(20, 1, 150, 60, [b"msg01"], 2))
    await hci_ext_adapter.enqueue("q1", BleAdvQueueItem(30, 1, 100, 60, [b"msg02"], 2))
    await hci_ext_adapter.drain()
    assert mock_socket.get_calls() == [
        # First ADV "msg01"
        ADV_EXT_DISABLE,
        adv_ext_params(60, 0x13),
        adv_ext_data(b"msg01"),
        ADV_EXT_ENABLE,  # This one is failing
        adv_ext_params(60, 0x10),  # retry with nonconn adv type
        ADV_EXT_ENABLE,  # This one is OK
        ADV_EXT_DISABLE,
        ADV_EXT_NO_DATA,
        # Second ADV "msg02"
        ADV_EXT_DISABLE,
        adv_ext_params(60, 0x10),
        adv_ext_data(b"msg02"),
        ADV_EXT_ENABLE,  # This one is OK
        ADV_EXT_DISABLE,
        ADV_EXT_NO_DATA,
    ]


async def test_adapter_mgmt_adv(mock_socket: _AsyncSocketMock, hci_mgmt_adapter: BluetoothHCIAdapter) -> None:
    hci_mgmt_adapter._mgmt_send = mock.AsyncMock()
    assert hci_mgmt_adapter.available, "HCI Adapter available"
    await hci_mgmt_adapter.open()  # already opened, ignored
    assert mock_socket.get_calls() == []
    await hci_mgmt_adapter.enqueue("q1", BleAdvQueueItem(20, 1, 150, 60, [b"msg01"], 2))
    await hci_mgmt_adapter.enqueue("q1", BleAdvQueueItem(30, 2, 100, 60, [b"msg02"], 2))
    await hci_mgmt_adapter.drain()
    hci_mgmt_adapter._mgmt_send.assert_has_calls([*adv_mgmt_msg(b"msg01"), *adv_mgmt_msg(b"msg02"), *adv_mgmt_msg(b"msg02")])


async def test_btmanager(bt_manager: BleAdvBtHciManager) -> None:
    bt_manager._mgmt_sock.simulate_recv(b"\x12\x00\x00\x00")  # type: ignore[none]
    bt_manager._mgmt_sock.simulate_recv(b"\x14\x00\x00\x00")  # type: ignore[none]


async def test_btmanager_error(bt_manager: BleAdvBtHciManager) -> None:
    with pytest.raises(TimeoutError):
        await bt_manager.send_mgmt_cmd(0, 0x14, b"")
    await bt_manager.async_final()
    with pytest.raises(AdapterError):
        await bt_manager.send_mgmt_cmd(0, 0x12, b"")


async def test_btmanager_mgmt_close(bt_manager: BleAdvBtHciManager) -> None:
    _AsyncSocketMock.fail_open_nb = 1  # type: ignore[none]
    bt_manager._mgmt_sock._close()  # simulate MGMT closure from remote # type: ignore[none]
    await asyncio.sleep(0.2)  # wait for first reconnection (forced failed)
    assert bt_manager._mgmt_sock is None
    await asyncio.sleep(1.0)  # wait for second reconnection
    assert bt_manager._mgmt_sock.get_calls() == MGMT_OPEN_CALLS  # type: ignore[none]


async def test_btmanager_hci_adapter_close(bt_manager: BleAdvBtHciManager) -> None:
    bt_manager.adapters[HCI_NAME]._async_socket._close()  # simulate HCI Adapter closure from remote # type: ignore[none]
    await asyncio.sleep(0.2)  # wait for reconnection
    assert bt_manager._mgmt_sock.get_calls() == MGMT_OPEN_CALLS  # type: ignore[none]


async def test_btmanager_hci_and_mgmt_close(bt_manager: BleAdvBtHciManager) -> None:
    bt_manager._mgmt_sock._close()  # simulate MGMT closure from remote # type: ignore[none]
    bt_manager.adapters[HCI_NAME]._async_socket._close()  # simulate HCI Adapter closure from remote # type: ignore[none]
    await asyncio.sleep(0.2)  # wait for reconnection
    assert bt_manager._mgmt_sock.get_calls() == MGMT_OPEN_CALLS  # type: ignore[none]
    assert bt_manager.adapters[HCI_NAME]._async_socket.get_calls() == INIT_CALLS  # type: ignore[none]


async def test_btmanager_mgmt_adapter_change(bt_manager: BleAdvBtHciManager) -> None:
    bt_manager._mgmt_sock.simulate_recv(b"\x06\x00\x00\x00")  # simulate change on adapters # type: ignore[none]
    await asyncio.sleep(0.2)  # wait for final / init
    assert bt_manager._mgmt_sock.get_calls() == MGMT_OPEN_CALLS  # type: ignore[none]
    assert bt_manager.adapters[HCI_NAME]._async_socket.get_calls() == INIT_CALLS  # type: ignore[none]


async def test_btmanager_hci_error(bt_manager: BleAdvBtHciManager) -> None:
    # simulate rto by adapter on advertising
    await bt_manager.adapters[HCI_NAME].enqueue("q1", BleAdvQueueItem(30, 2, 100, 20, [b"force_rto"], 2))
    await asyncio.sleep(0.4)  # wait for final / init
    assert bt_manager._mgmt_sock.get_calls() == MGMT_OPEN_CALLS  # type: ignore[none]
    assert bt_manager.adapters[HCI_NAME]._async_socket.get_calls() == INIT_CALLS  # type: ignore[none]


async def test_ignored_hci() -> None:
    bt_manager = BleAdvBtHciManager(mock.AsyncMock(), mock.AsyncMock(), ["hci"])
    assert bt_manager.disabled
    bt_manager = BleAdvBtHciManager(mock.AsyncMock(), mock.AsyncMock(), ["hci/"])
    assert bt_manager.disabled
