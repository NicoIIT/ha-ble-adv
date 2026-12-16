"""BLE ADV Adapters."""

import asyncio
import contextlib
import logging
import socket
import struct
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, MutableMapping
from dataclasses import dataclass
from datetime import datetime
from math import floor
from typing import Any, Self

from btsocket.btmgmt_protocol import reader as btmgmt_reader

from ..async_socket import AsyncSocketBase, SocketErrorCallback, create_async_socket  # noqa: TID252

_LOGGER = logging.getLogger(__name__)


class AdapterError(Exception):
    """Adapter Exception."""


@dataclass
class BleAdvAdapterAdvItem:
    """Item to be used for Adapter Advertising."""

    interval: int
    repeat: int
    data: bytes
    ign_duration: int

    def __repr__(self) -> str:
        return f"duration: {self.interval}ms, repeat: {self.repeat}, {self.data.hex().upper()}"


class BleAdvQueueItem:
    """MultiQueue Item."""

    def __init__(self, key: int | None, repeat: int, delay_after: int, interval: int, data: list[bytes], ign_duration: int) -> None:
        """Init MultiQueue Item."""
        self.key: int | None = key
        self.delay_after: int = delay_after
        self.data: list[bytes] = data
        self.ign_duration = ign_duration
        self._repeat: int = repeat if len(data) == 1 else 1
        self._interval: int = interval
        self._adv_items: list[BleAdvAdapterAdvItem] = []

    def split_repeat(self, adapter_bunch_time: int) -> None:
        """Split the initial repeat based on adapter capacity."""
        adapter_max_repeat = max(1, int(adapter_bunch_time / self._interval))
        repeats = [adapter_max_repeat] * floor(self._repeat / adapter_max_repeat)
        if (rem_repeats := self._repeat % adapter_max_repeat) > 0:
            repeats.append(rem_repeats)
        self._adv_items = [BleAdvAdapterAdvItem(self._interval, rep, data, self.ign_duration) for data in self.data for rep in repeats]

    def has_next(self) -> bool:
        """Return True if some items remains."""
        return bool(self._adv_items)

    def get_next(self) -> BleAdvAdapterAdvItem | None:
        """Get the next item to be advertised directly by the adapter."""
        if not self._adv_items:
            return None
        return self._adv_items.pop(0)

    def __hash__(self) -> int:
        """Hash."""
        return hash((self.key, *self.data))

    def __eq__(self, comp: Self) -> bool:
        """Equality."""
        return (self.key == comp.key) and (self.data == comp.data)


type AdvRecvCallback = Callable[[str, str, bytes], Coroutine[Any, Any, None]]
type AdapterErrorCallback = SocketErrorCallback
type MgmtSendCallback = Callable[[int, int, bytes], Coroutine[Any, Any, Any]]


class _AdapterLoggingAdapter(logging.LoggerAdapter):
    def process(self, msg: str, kwargs: MutableMapping[str, Any]) -> tuple[str, MutableMapping[str, Any]]:
        return (f"[{self.extra['name']}] {msg}", kwargs) if self.extra is not None else (msg, kwargs)


class BleAdvAdapter(ABC):
    """Base BLE ADV Adapter including multi Advertising sequencing queues."""

    MAX_ADV_WAIT: float = 3.0

    def __init__(
        self,
        name: str,
        mac: str,
        on_error: AdapterErrorCallback,
        bunch_adv_time: int,
    ) -> None:
        """Init with name."""
        self.name: str = name
        self.mac: str = mac
        self._bunch_adv_time = bunch_adv_time
        self._on_error: AdapterErrorCallback = on_error
        self._qlen: int = 0
        self._queues_index: dict[str, int] = {}
        self._queues: list[list[BleAdvQueueItem]] = []
        self._locked_tasks: list[asyncio.Task | None] = []
        self._add_event: asyncio.Event = asyncio.Event()
        self._cur_ind: int | None = None
        self._lock: asyncio.Lock = asyncio.Lock()
        self._processing: bool = False
        self._dequeue_task: asyncio.Task | None = None
        self._opened: bool = False
        self._advertise_on_going: bool = False
        self.logger = _AdapterLoggingAdapter(_LOGGER, {"name": self.name})
        self._diags: deque[str] = deque(maxlen=30)

    def _add_diag(self, msg: str, log_level: int = logging.DEBUG) -> None:
        """Add a diagnostic log."""
        self.logger.log(log_level, msg)
        self._diags.append(f"{datetime.now()} - {msg}")

    @property
    def available(self) -> bool:
        """Available."""
        return self._opened

    def diagnostic_dump(self) -> dict[str, Any]:
        """Diagnostic dump."""
        dequeueing = self._dequeue_task is not None and not self._dequeue_task.done() and self._processing
        return {
            "type": type(self).__name__,
            "mac": self.mac,
            "available": self.available,
            "queue": self._qlen,
            "dequeueing": dequeueing,
            "logs": list(self._diags),
        }

    async def async_init(self) -> None:
        """Async Init."""
        await self.open()
        self._processing = True
        self._dequeue_task = asyncio.create_task(self._dequeue())

    async def drain(self) -> None:
        """Wait for all queued messages to be processed."""
        while any(len(queue) > 0 for queue in self._queues) or self._advertise_on_going or any(task is not None for task in self._locked_tasks):
            await asyncio.sleep(0.1)

    async def async_final(self) -> None:
        """Async Final: clean-up to be ready for another init."""
        async with self._lock:
            self._processing = False
            for task in [ts for ts in self._locked_tasks if ts is not None]:
                task.cancel()
            self._qlen = 0
            self._cur_ind = None
            self._queues.clear()
            self._queues_index.clear()
            self._locked_tasks.clear()
            self._add_event.set()
        self.close()

    @abstractmethod
    async def open(self) -> None:
        """Try to open the adapter, may throw Exceptions."""

    @abstractmethod
    def close(self) -> None:
        """Close the adapter."""

    @abstractmethod
    async def _advertise(self, item: BleAdvAdapterAdvItem) -> None:
        """Advertise the msg."""

    async def enqueue(self, queue_id: str, item: BleAdvQueueItem) -> None:
        """Enqueue an Adv in the queue_id."""
        item.split_repeat(self._bunch_adv_time)
        async with self._lock:
            tq_ind = self._queues_index.get(queue_id, None)
            if tq_ind is None:
                self._queues_index[queue_id] = self._qlen
                self._queues.append([item])
                self._locked_tasks.append(None)
                self._qlen += 1
            else:
                if item.key is not None:
                    self._queues[tq_ind] = [x for x in self._queues[tq_ind] if x.key != item.key]
                self._queues[tq_ind].append(item)
            self._add_event.set()

    async def _unlock_queue(self, qind: int, delay: int) -> None:
        try:
            await asyncio.sleep(delay / 1000.0)
            if self._qlen > 0:
                self._locked_tasks[qind] = None
            self._add_event.set()
        except asyncio.CancelledError:
            self.logger.debug(f"Unlock queue {qind} task cancelled.")

    async def _lock_queue_for(self, qind: int | None, delay: int) -> None:
        if not delay or qind is None:
            return
        self._locked_tasks[qind] = asyncio.create_task(self._unlock_queue(qind, delay))

    async def _dequeue(self) -> None:
        while self._processing:
            try:
                item: BleAdvAdapterAdvItem | None = None
                lock_delay = 0
                self._advertise_on_going = False
                await self._add_event.wait()
                async with self._lock:
                    for _ in range(self._qlen):
                        self._cur_ind = (self._cur_ind + 1) % self._qlen if self._cur_ind is not None else 0
                        if self._locked_tasks[self._cur_ind] is not None:
                            continue
                        tq = self._queues[self._cur_ind]
                        if len(tq) > 0:
                            self._advertise_on_going = True
                            qi = tq[0]
                            item = qi.get_next()
                            if not qi.has_next():
                                tq.pop(0)
                                lock_delay = qi.delay_after
                            break
                    self._add_event.clear()
                if item is not None:
                    self._add_diag(f"Advertising - {item}")
                    await asyncio.wait_for(self._advertise(item), self.MAX_ADV_WAIT)
                    await self._lock_queue_for(self._cur_ind, lock_delay)
                    self._add_event.set()
            except Exception:
                self.logger.exception("Exception in dequeue")
                await self._on_error("Exception in Adapter Dequeue")


SOCK_AF_BLUETOOTH = socket.AF_BLUETOOTH if hasattr(socket, "AF_BLUETOOTH") else 31  # type: ignore[none]
SOCK_BTPROTO_HCI = socket.BTPROTO_HCI if hasattr(socket, "BTPROTO_HCI") else 1  # type: ignore[none]
SOCK_HCI_FILTER = socket.HCI_FILTER if hasattr(socket, "HCI_FILTER") else 2  # type: ignore[none]
SOCK_SOL_HCI = socket.SOL_HCI if hasattr(socket, "SOL_HCI") else 0  # type: ignore[none]


class BluetoothHCIAdapter(BleAdvAdapter):
    """BLE ADV direct HCI Adapter."""

    CMD_RTO: float = 1.0
    ADV_INST: int = 1
    FAKE_ADV: bytes = bytes([0x1D, 0xFF, 0xFF, 0xFF] + [0x00] * 27)

    HCI_SUCCESS = 0x00
    HCI_DISALLOWED = 0x0C
    HCI_COMMAND_PKT = 0x01
    HCI_EVENT_PKT = 0x04

    EVT_CMD_COMPLETE = 0x0E
    EVT_LE_META_EVENT = 0x3E

    EVT_LE_ADVERTISING_REPORT = 0x02
    EVT_LE_EXTENDED_ADVERTISING_REPORT = 0x0D

    OGF_LE_CTL = 0x08
    OCF_LE_READ_LOCAL_SUPPORTED_FEATURES = 0x03
    OCF_LE_SET_ADVERTISING_PARAMETERS = 0x06
    OCF_LE_SET_ADVERTISING_DATA = 0x08
    OCF_LE_SET_ADVERTISE_ENABLE = 0x0A
    OCF_LE_SET_SCAN_PARAMETERS = 0x0B
    OCF_LE_SET_SCAN_ENABLE = 0x0C
    OCF_LE_SET_EXT_ADVERTISING_PARAMETERS = 0x36
    OCF_LE_SET_EXT_ADVERTISING_DATA = 0x37
    OCF_LE_SET_EXT_ADVERTISE_ENABLE = 0x39
    OCF_LE_SET_EXT_SCAN_PARAMETERS = 0x41
    OCF_LE_SET_EXT_SCAN_ENABLE = 0x42
    ADV_FILTER = struct.pack(
        "<LLLHxx",
        1 << HCI_EVENT_PKT,
        1 << EVT_CMD_COMPLETE,
        1 << (EVT_LE_META_EVENT - 0x20),
        0,
    )

    def __init__(
        self,
        name: str,
        device_id: int,
        mac: str,
        mgmt_send: MgmtSendCallback,
        on_adv_recv: AdvRecvCallback,
        on_error: AdapterErrorCallback,
    ) -> None:
        """Create Adapter."""
        super().__init__(name, mac, on_error, 60)
        self.device_id: int = device_id
        self._mgmt_send: MgmtSendCallback = mgmt_send
        self._on_adv_recv: AdvRecvCallback = on_adv_recv
        self._async_socket: AsyncSocketBase = create_async_socket()
        self._cmd_event: asyncio.Event = asyncio.Event()
        self._on_going_cmd: int | None = None
        self._adv_lock: asyncio.Lock = asyncio.Lock()
        self._cmd_lock: asyncio.Lock = asyncio.Lock()
        self._use_ext_adv = False
        self._use_mgmt_adv = False
        self._use_nonconn_adv_type = False

    def diagnostic_dump(self) -> dict[str, Any]:
        """Diagnostic dump."""
        return {
            **super().diagnostic_dump(),
            "extended_adv": self._use_ext_adv,
            "mgmt_adv": self._use_mgmt_adv,
            "use_nonconn_adv_type": self._use_nonconn_adv_type,
        }

    async def open(self) -> None:
        """Open the adapters. Can throw exception if invalid."""
        if self._opened:
            return
        fileno = await self._async_socket.async_init(
            self.name,
            self._recv,
            self._on_error,
            False,
            SOCK_AF_BLUETOOTH,
            socket.SOCK_RAW,
            SOCK_BTPROTO_HCI,
        )
        await self._async_socket.async_bind((self.device_id,))
        await self._async_socket.async_setsockopt(SOCK_SOL_HCI, SOCK_HCI_FILTER, self.ADV_FILTER)
        await self._async_socket.async_start_recv()
        self._opened = True
        self._add_diag(f"Connected - fileno: {fileno}", logging.INFO)

        # Get LE Features to check if extended advertising is supported / needed
        ret_code, data = await self._send_hci_cmd(self.OCF_LE_READ_LOCAL_SUPPORTED_FEATURES, b"")
        if ret_code == self.HCI_SUCCESS and data is not None:
            features = int.from_bytes(data, "little")
            self._use_ext_adv = bool(features & (1 << 12))
            self._add_diag(f"Extended Adv Available: {self._use_ext_adv}")

        if not self._use_ext_adv:
            # Check if the HCI Raw advertising is possible or if we need to use mgmt:
            await self._set_advertising_data(self.FAKE_ADV)  # just in case a previous one exists
            ret_enable = await self._set_advertise_enable(enabled=True)
            ret_disable = await self._set_advertise_enable(enabled=False)
            self._use_mgmt_adv = (ret_enable == self.HCI_DISALLOWED) and (ret_disable == self.HCI_DISALLOWED)
            self._add_diag(f"Forced MGMT for ADV: {self._use_mgmt_adv}")

        # Start Scan
        await self._start_scan()

    def close(self) -> None:
        """Close Adapter."""
        self._opened = False
        self._async_socket.close()

    async def _recv(self, data: bytes) -> None:
        if data[0] != self.HCI_EVENT_PKT:
            return
        if (data[1] == self.EVT_LE_META_EVENT) and self._on_adv_recv is not None:
            if data[3] == self.EVT_LE_ADVERTISING_REPORT:
                orig = ":".join([f"{x:02X}" for x in reversed(data[7:13])])
                await self._on_adv_recv(self.name, orig, data[14 : 14 + data[13]])
            if data[3] == self.EVT_LE_EXTENDED_ADVERTISING_REPORT:
                orig = ":".join([f"{x:02X}" for x in reversed(data[8:14])])
                await self._on_adv_recv(self.name, orig, data[29 : 29 + data[28]])
        elif (data[1] == self.EVT_CMD_COMPLETE) and (int.from_bytes(data[4:6], "little") == self._on_going_cmd):
            self._ret_code = data[6]
            self._ret_data = data[7:]
            self._cmd_event.set()

    async def _send_hci_cmd(self, cmd_type: int, cmd_data: bytes | bytearray, *, log_on_error: bool = True) -> tuple[int, bytes | None]:
        if not self._opened:
            raise AdapterError("Adapter not available")
        data_len = len(cmd_data)
        op_code = cmd_type + (self.OGF_LE_CTL << 10)  # OCF on 10 bits, OGF on 6 bits
        cmd = struct.pack(f"<BHB{data_len}B", self.HCI_COMMAND_PKT, op_code, data_len, *cmd_data)
        async with self._cmd_lock:
            self._cmd_event.clear()
            self._on_going_cmd = op_code
            self._ret_code = 0
            self._ret_data = None
            await self._async_socket.async_sendall(cmd)
            await asyncio.wait_for(self._cmd_event.wait(), self.CMD_RTO)
            if self._ret_code != self.HCI_SUCCESS and log_on_error:
                self._add_diag(f"HCI command {hex(op_code).upper()} failed with return code {hex(self._ret_code).upper()}")
            return self._ret_code, self._ret_data

    async def _set_scan_parameters(self, scan_type: int = 0x00, interval: int = 0x10, window: int = 0x10) -> None:
        cmd = bytearray([scan_type]) + interval.to_bytes(2, "little") + window.to_bytes(2, "little")
        if self._use_ext_adv:
            await self._send_hci_cmd(self.OCF_LE_SET_EXT_SCAN_PARAMETERS, bytearray([0x00, 0x00, 0x01]) + cmd)
        else:
            await self._send_hci_cmd(self.OCF_LE_SET_SCAN_PARAMETERS, cmd + bytearray([0x00, 0x00]))

    async def _set_scan_enable(self, *, enabled: bool = True) -> None:
        en_int = 0x01 if enabled else 0x00
        if self._use_ext_adv:
            await self._send_hci_cmd(self.OCF_LE_SET_EXT_SCAN_ENABLE, bytearray([en_int, 0x00, 0x00, 0x00, 0x00, 0x00]))
        else:
            await self._send_hci_cmd(self.OCF_LE_SET_SCAN_ENABLE, bytearray([en_int, 0x00]))

    async def _advertise(self, item: BleAdvAdapterAdvItem) -> None:
        """Advertise the 'data' for the given interval."""
        async with self._adv_lock:
            min_adv = max(0x20, int(item.interval * 1.6))
            duration = float(0.0009 * item.repeat * item.interval)
            if self._use_ext_adv:
                await self._hci_ext_advertise(min_adv, duration, item.data)
            elif self._use_mgmt_adv:
                await self._mgmt_advertise(duration, item.data)
            else:
                await self._hci_advertise(min_adv, duration, item.data)

    async def _set_advertise_enable(self, *, enabled: bool = True) -> int:
        ret, _ = await self._send_hci_cmd(self.OCF_LE_SET_ADVERTISE_ENABLE, bytearray([0x01 if enabled else 0x00]), log_on_error=enabled)
        return ret

    async def _set_advertising_parameter(self, min_interval: int = 0xA0, max_interval: int = 0xA0) -> None:
        cmd = struct.pack(
            "<HHB10B",
            max(0xA0, min_interval) if self._use_nonconn_adv_type else min_interval,
            max(0xA0, max_interval) if self._use_nonconn_adv_type else max_interval,
            0x03 if self._use_nonconn_adv_type else 0x00,
            *[0, 0, 0, 0, 0, 0, 0, 0, 0x07, 0],
        )
        await self._send_hci_cmd(self.OCF_LE_SET_ADVERTISING_PARAMETERS, cmd)

    async def _set_advertising_data(self, data: bytes) -> None:
        # The full packet size must be 32 bytes (len on one byte, data on 31 bytes even if shorter), so if needed we pad with 0x00
        await self._send_hci_cmd(self.OCF_LE_SET_ADVERTISING_DATA, bytearray([len(data), *data.ljust(31, b"\x00")]))

    async def _hci_advertise(self, min_adv: int, duration: float, data: bytes) -> None:
        await self._set_advertise_enable(enabled=False)
        await self._set_advertising_parameter(min_adv, min_adv)
        await self._set_advertising_data(data)
        ret = await self._set_advertise_enable()
        if ret != self.HCI_SUCCESS:
            # Command Not successful: try the other adv_type (ADV_IND vs ADV_NONCONN_IND)
            self._add_diag(f"Failed to advertise - nonconn = {self._use_nonconn_adv_type} - trying the other type")
            self._use_nonconn_adv_type = not self._use_nonconn_adv_type
            await self._set_advertising_parameter(min_adv, min_adv)
            await self._set_advertise_enable()

        await asyncio.sleep(duration)
        await self._set_advertise_enable(enabled=False)
        # Set a fake advertisement, just in case it would be re-enabled.
        await self._set_advertising_data(self.FAKE_ADV)

    async def _set_ext_advertise_enable(self, *, enabled: bool = True) -> int:
        cmd = bytearray([0x01 if enabled else 0x00, 0x01, self.ADV_INST, 0x00, 0x00, 0x00])
        ret, _ = await self._send_hci_cmd(self.OCF_LE_SET_EXT_ADVERTISE_ENABLE, cmd, log_on_error=enabled)
        return ret

    async def _set_ext_advertising_parameter(self, min_interval: int = 0xA0, max_interval: int = 0xA0) -> None:
        btaddr = [0x00] * 6
        cmd = struct.pack(
            "<BHHBHBBBB6BBBBBBBB",
            self.ADV_INST,
            0x10 if self._use_nonconn_adv_type else 0x13,  # Advertising properties
            min_interval,  # Min advertising interval
            0x00,
            max_interval,  # Max advertising interval
            0x00,
            0x07,  # Channel map: 37, 38, 39
            0x00,  # Own address type: Public
            0x00,  # Peer address type: Public
            *btaddr,  # Peer address: 00:00:00:00:00:00
            0x00,  # Filter policy: Allow Scan Request from Any, Allow Connect Request from Any
            0x7F,  # TX power: Host has no preference
            0x01,  # Primary PHY: LE 1M
            0x00,  # Secondary max skip
            0x01,  # Secondary PHY: LE 1M
            0x00,  # SID
            0x00,  # Scan request notifications: Disabled
        )
        await self._send_hci_cmd(self.OCF_LE_SET_EXT_ADVERTISING_PARAMETERS, cmd)

    async def _set_ext_advertising_data(self, data: bytes) -> None:
        data_len = len(data)
        cmd = struct.pack(f"<BBBB{data_len}B", self.ADV_INST, 0x03, 0x01, data_len, *data)
        await self._send_hci_cmd(self.OCF_LE_SET_EXT_ADVERTISING_DATA, cmd)

    async def _hci_ext_advertise(self, min_adv: int, duration: float, data: bytes) -> None:
        await self._set_ext_advertise_enable(enabled=False)
        await self._set_ext_advertising_parameter(min_adv, min_adv)
        await self._set_ext_advertising_data(data)
        ret = await self._set_ext_advertise_enable()
        if ret != self.HCI_SUCCESS:
            # Command Not successful: try the other adv_type (ADV_IND vs ADV_NONCONN_IND)
            self._add_diag(f"Failed to advertise - nonconn = {self._use_nonconn_adv_type} - trying the other type")
            self._use_nonconn_adv_type = not self._use_nonconn_adv_type
            await self._set_ext_advertising_parameter(min_adv, min_adv)
            await self._set_ext_advertise_enable()

        await asyncio.sleep(duration)
        await self._set_ext_advertise_enable(enabled=False)
        # Set a fake advertisement, just in case it would be re-enabled.
        await self._set_ext_advertising_data(self.FAKE_ADV)

    async def _mgmt_advertise(self, duration: float, data: bytes) -> None:
        data_len = len(data)
        await self._mgmt_send(self.device_id, 0x003E, struct.pack(f"<BIHHBB{data_len}B", self.ADV_INST, 0, 0, 0, data_len, 0, *data))
        await asyncio.sleep(duration)
        await self._mgmt_send(self.device_id, 0x003F, bytes([self.ADV_INST]))

    async def _start_scan(self) -> None:
        await self._set_scan_enable(enabled=False)
        await self._set_scan_parameters()
        await self._set_scan_enable()


def lb(buf: bytes) -> int:
    """Help convert from little indian byte."""
    return int.from_bytes(buf, "little")


type AdapterEventCallback = Callable[[str, bool], Awaitable[None]]


class BleAdvBtManager:
    """Base Bluetooth Manager."""

    def __init__(self, name: str, adv_recv_callback: AdvRecvCallback, adapter_event_callback: AdapterEventCallback, ign_adapters: list[str]) -> None:
        self.name = name
        self._adapters: dict[str, BleAdvAdapter] = {}
        self._id_to_name: dict[str, str] = {}
        self._diags: deque[str] = deque(maxlen=30)
        self._adv_recv: AdvRecvCallback = adv_recv_callback
        self._adapter_event_callback: AdapterEventCallback = adapter_event_callback
        self._ign_adapters = ign_adapters
        self.logger = _AdapterLoggingAdapter(_LOGGER, {"name": self.name})

    @property
    def disabled(self) -> bool:
        """Is BT manager disabled."""
        return any(nm in self._ign_adapters for nm in (self.name, f"{self.name}/"))

    @property
    def adapters(self) -> dict[str, BleAdvAdapter]:
        """Get adapters dict."""
        return self._adapters

    def _name_from_id(self, adapter_id: str) -> str:
        """Return the adapter name from the id. Defaults to "no_adapter."""
        return self._id_to_name.get(adapter_id, "no_adapter")

    def _add_diag(self, msg: str, log_level: int = logging.DEBUG) -> None:
        """Add a diagnostic log."""
        self.logger.log(log_level, msg)
        self._diags.append(f"{datetime.now()} - {msg}")

    def _full_adapter_name(self, min_adapter_name: str) -> str:
        return f"{self.name}/{min_adapter_name}"

    def _ignored_adapter(self, adapter_name: str) -> bool:
        return any(adapter_name.startswith(ign_adp) for ign_adp in self._ign_adapters)

    def diagnostic_dump(self) -> dict[str, Any]:
        """Diagnostic dump."""
        return {
            "adapters": {name: adapt.diagnostic_dump() for name, adapt in self.adapters.items()},
            "ids": self._id_to_name,
            "logs": list(self._diags),
        }

    async def _clean(self) -> None:
        self._add_diag("Clean all adapters")
        for adapter in self._adapters.values():
            await adapter.async_final()
        self._adapters.clear()
        self._id_to_name.clear()

    async def _add_adapter(self, adapter_name: str, adapter_id: str, adapter: BleAdvAdapter) -> bool:
        if self._ignored_adapter(adapter_name):
            self._add_diag(f"Ignored adapter '{adapter_name}' per configuration")
            return False
        self._add_diag(f"Adding adapter '{adapter_name}'/'{adapter_id}' of type {type(adapter).__name__}")
        await adapter.async_init()
        self._id_to_name[adapter_id] = adapter_name
        self._adapters[adapter_name] = adapter
        await self._adapter_event_callback(adapter_name, True)
        return True

    async def _remove_adapter(self, adapter_name: str) -> None:
        self._add_diag(f"Removing adapter '{adapter_name}'")
        if (adapter := self._adapters.pop(adapter_name, None)) is not None:
            await self._adapter_event_callback(adapter_name, False)
            await adapter.async_final()
            self._id_to_name = {k: v for k, v in self._id_to_name.items() if v != adapter_name}


class BleAdvBtHciManager(BleAdvBtManager):
    """Manage the bluetooth Adapters using MGMT api.

    Bluez mgmt-api: https://web.git.kernel.org/pub/scm/bluetooth/bluez.git/tree/doc/mgmt-protocol.rst
    """

    MGMT_CMD_RTO: float = 3.0
    RECONNECT_RTO: float = 1.0
    NB_INIT_RETRY: int = 8
    NAME: str = "hci"

    def __init__(self, adv_recv_callback: AdvRecvCallback, adapter_event_callback: AdapterEventCallback, ign_adapters: list[str]) -> None:
        super().__init__(BleAdvBtHciManager.NAME, adv_recv_callback, adapter_event_callback, ign_adapters)
        self._mgmt_sock: AsyncSocketBase | None = None
        self._mgmt_cmd_event = asyncio.Event()
        self._og_mgmt_cmd = None
        self._og_mgmt_dev_id = None
        self._mgmt_cmd_lock = asyncio.Lock()
        self._adv_lock = asyncio.Lock()
        self._mgmt_opened = False
        self._reconnecting: bool = False

    @property
    def supported_by_host(self) -> bool:
        """Is Bluetooth Socket supported."""
        return hasattr(socket, "AF_BLUETOOTH")

    def diagnostic_dump(self) -> dict[str, Any]:
        """Diagnostic dump."""
        return {**super().diagnostic_dump(), "supported_by_host": self.supported_by_host}

    async def _init_mgmt(self) -> list[tuple[int, str]]:
        if self._mgmt_sock is None:
            self._mgmt_sock = create_async_socket()
        fileno = await self._mgmt_sock.async_init("mgmt", self._mgmt_recv, self._mgmt_close, True)
        await self._mgmt_sock.async_start_recv()
        self._add_diag(f"MGMT Connected - fileno: {fileno}", logging.INFO)
        self._mgmt_opened = True
        # Controller Index List
        adapt_info: list[tuple[int, str]] = []
        _, index_resp = await self.send_mgmt_cmd(0xFFFF, 0x03, b"")
        nb = lb(index_resp[0:2])
        self._add_diag(f"MGMT Nb HCI Adapters: {nb}")
        for i in range(nb):
            dev_id = lb(index_resp[2 * (i + 1) : 2 * (i + 2)])
            _, info_resp = await self.send_mgmt_cmd(dev_id, 0x04, b"")
            btaddr = ":".join([f"{x:02X}" for x in reversed(info_resp[0:6])])
            adapt_info.append((dev_id, btaddr))
        return adapt_info

    async def async_init(self) -> None:
        """Init the handler: init the MGMT Socket and the discovered adapters, with fixed retry (8)."""
        await self._async_init_retry(self.NB_INIT_RETRY, self.RECONNECT_RTO)

    async def _async_init_retry(self, nb_retry: int = 1, wait_retry: float = 1.0) -> None:
        """Init the handler: init the MGMT Socket and the discovered adapters, with retry."""
        # Acquire MGMT connection and get adapter infos, with retry
        nb_retry_mgmt = nb_retry
        adapt_info: list[tuple[int, str]] | None = None
        while adapt_info is None and nb_retry_mgmt > 0:
            nb_retry_mgmt -= 1
            try:
                adapt_info = await self._init_mgmt()
            except BaseException as exc:
                self._add_diag(f"Failed MGMT connection - {exc}. {nb_retry_mgmt} remaining retries, waiting {wait_retry}s before next try")
                await self.async_final()
                await asyncio.sleep(wait_retry)

        if adapt_info is None:
            self._add_diag("MGMT - Failed to connect.", logging.ERROR)
            return

        self._add_diag(f"MGMT - HCI Adapters: {adapt_info}")

        # Try to connect to each adapter one after the other, and retry until OK
        nb_retry_adapt = nb_retry
        failed_adapt: list[tuple[int, str]] = adapt_info
        while len(failed_adapt) > 0 and nb_retry_adapt > 0:
            nb_retry_adapt -= 1
            rem_failed_adapt: list[tuple[int, str]] = []
            for dev_id, btaddr in failed_adapt:
                adapter_name = self._full_adapter_name(btaddr)
                adapter = BluetoothHCIAdapter(adapter_name, dev_id, btaddr, self.send_mgmt_cmd, self._adv_recv, self._hci_adapter_error)
                try:
                    await self._add_adapter(adapter_name, str(dev_id), adapter)
                except BaseException as exc:
                    self._add_diag(f"Failed HCI Adapter init - {exc}. {nb_retry_adapt} remaining retries, waiting {wait_retry}s before next try.")
                    await adapter.async_final()
                    rem_failed_adapt.append((dev_id, btaddr))
            failed_adapt = rem_failed_adapt
            if len(failed_adapt) > 0:
                await asyncio.sleep(wait_retry)

        if len(failed_adapt) > 0:
            self._add_diag(f"Failed to init HCI Adapters: {failed_adapt}", logging.ERROR)

    async def async_final(self) -> None:
        """Finalize: Stop Discovery and clean adapters."""
        await self._clean()
        self._mgmt_opened = False
        if self._mgmt_sock is not None:
            self._mgmt_sock.close()
            self._mgmt_sock = None

    async def _mgmt_recv(self, data: bytes) -> None:
        cmd_type = lb(data[0:2])
        dev_id = lb(data[2:4])
        if cmd_type == 0x0001 and dev_id == self._og_mgmt_dev_id and lb(data[6:8]) == self._og_cmd:
            # Command Complete on relevant controller and relevant pending command
            self._ret_code = data[8]
            self._ret_data = data[9:]
            self._mgmt_cmd_event.set()
        elif cmd_type in [0x12, 0x13]:
            # discovery events, ignore
            pass
        elif cmd_type in [0x03, 0x04, 0x05, 0x06]:
            # Adapter error / addition / removal / setting change: trigger refresh
            self._launch_refresh(f"Event: 0x{cmd_type:04X}")
        else:
            with contextlib.suppress(Exception):
                _LOGGER.debug(f"Unhandled Event: {btmgmt_reader(data)}")

    async def _hci_adapter_error(self, message: str) -> None:
        self._launch_refresh(f"HCI Adapter error: {message}")

    async def _mgmt_close(self, message: str) -> None:
        self._launch_refresh(f"MGMT Closure: {message}")

    def _launch_refresh(self, reason: str) -> None:
        self._add_diag(f"Manager Refresh - {reason}", logging.WARNING)
        if self._reconnecting:
            return
        self._reconnecting = True
        self._reset_task = asyncio.create_task(self._reacquire_connection())

    async def _reacquire_connection(self) -> None:
        """Securely reacquire connection."""
        await self.async_final()
        await asyncio.sleep(self.RECONNECT_RTO)
        await self._async_init_retry(300, self.RECONNECT_RTO)
        self._reconnecting = False

    async def send_mgmt_cmd(self, device_id: int, cmd_type: int, cmd_data: bytes) -> tuple[int, bytes]:
        """Send a MGMT command."""
        if not self._mgmt_opened or self._mgmt_sock is None:
            raise AdapterError("Adapter not available")
        data_len = len(cmd_data)
        cmd = struct.pack(f"<HHH{data_len}B", cmd_type, device_id, data_len, *cmd_data)
        async with self._mgmt_cmd_lock:
            self._mgmt_cmd_event.clear()
            self._og_cmd = cmd_type
            self._og_mgmt_dev_id = device_id
            self._ret_code = 0
            self._ret_data = b""
            await self._mgmt_sock.async_sendall(cmd)
            await asyncio.wait_for(self._mgmt_cmd_event.wait(), self.MGMT_CMD_RTO)
            return self._ret_code, self._ret_data
