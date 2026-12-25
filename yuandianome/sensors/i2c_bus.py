"""Minimal Linux i2c-dev transport using I2C_RDWR (repeated START supported).

This is deliberately limited to the operations used by VL53L1X:
write bytes, read bytes, or write-then-read in one atomic transfer.
"""

from __future__ import annotations

import ctypes
import os

try:  # Linux runtime only; keeping discovery importable on Windows hosts.
    import fcntl
except ImportError:  # pragma: no cover - depends on host OS
    fcntl = None

I2C_M_RD = 0x0001
I2C_RDWR = 0x0707


class I2CMessage(ctypes.Structure):
    _fields_ = [
        ("addr", ctypes.c_uint16),
        ("flags", ctypes.c_uint16),
        ("len", ctypes.c_uint16),
        ("buf", ctypes.POINTER(ctypes.c_uint8)),
    ]


class I2CRdwrData(ctypes.Structure):
    _fields_ = [
        ("msgs", ctypes.POINTER(I2CMessage)),
        ("nmsgs", ctypes.c_uint32),
    ]


class I2CBus:
    """Small wrapper around an i2c-dev character device."""

    def __init__(self, path: str = "/dev/i2c-2"):
        self.path = path
        self._fd = os.open(path, os.O_RDWR)

    def close(self) -> None:
        if getattr(self, "_fd", -1) >= 0:
            os.close(self._fd)
            self._fd = -1

    def __enter__(self) -> "I2CBus":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    @staticmethod
    def _make_buf(data: bytes | bytearray):
        arr = (ctypes.c_uint8 * len(data))()
        for i, value in enumerate(data):
            arr[i] = value
        return arr

    def transfer(self, address: int, messages: list[tuple[bool, bytes]]) -> list[bytes]:
        """Run messages as one I2C_RDWR transaction.

        messages: list of (is_read, payload). For reads, payload is a dummy
        bytes object of the desired length. Only the final read is supported
        as the common write-pointer-then-read pattern.
        """
        if fcntl is None:
            raise OSError("i2c-dev is only available on Linux")
        if getattr(self, "_fd", -1) < 0:
            raise OSError("I2C bus is closed")
        keepalive = []
        cmsgs = (I2CMessage * len(messages))()
        for i, (is_read, payload) in enumerate(messages):
            buf = self._make_buf(payload if not is_read else b"\x00" * len(payload))
            keepalive.append(buf)
            cmsgs[i].addr = address
            cmsgs[i].flags = I2C_M_RD if is_read else 0
            cmsgs[i].len = len(payload)
            cmsgs[i].buf = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8))
        data = I2CRdwrData(ctypes.cast(cmsgs, ctypes.POINTER(I2CMessage)), len(messages))
        # Python's fcntl wrapper on this 32-bit uclibc build does not accept
        # ctypes.byref() directly; pass the structure address as an integer.
        address = ctypes.addressof(data)
        # fcntl.ioctl accepts a C long on this 32-bit build; normalize the
        # unsigned ctypes address into the signed 32-bit range.
        if address > 0x7FFFFFFF:
            address -= 0x100000000
        fcntl.ioctl(self._fd, I2C_RDWR, address)
        return [bytes(buf) for buf, (is_read, _p) in zip(keepalive, messages) if is_read]

    def write(self, address: int, data: bytes) -> None:
        self.transfer(address, [(False, data)])

    def read(self, address: int, length: int) -> bytes:
        return self.transfer(address, [(True, b"\x00" * length)])[0]

    def write_read(self, address: int, data: bytes, read_length: int) -> bytes:
        return self.transfer(address, [(False, data), (True, b"\x00" * read_length)])[0]
