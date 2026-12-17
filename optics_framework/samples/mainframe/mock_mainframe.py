"""Standalone dual-mode RFC 2355 (TN3270E) / RFC 1576 (TN3270) mock banking server."""

from __future__ import annotations

import argparse
import asyncio
import threading
from typing import Any, Optional

IAC = 0xFF
DONT, DO, WONT, WILL = 0xFE, 0xFD, 0xFC, 0xFB
SB, SE, EOR = 0xFA, 0xF0, 0xEF

OPT_BINARY, OPT_TTYPE, OPT_EOR, OPT_TN3270E = 0x00, 0x18, 0x19, 0x28
TTYPE_IS, TTYPE_SEND = 0x00, 0x01
TN3270E_DEVICE_TYPE, TN3270E_FUNCTIONS = 0x02, 0x03
TN3270E_REQUEST, TN3270E_IS, TN3270E_SEND = 0x07, 0x04, 0x08

CMD_EW, WCC = 0xF5, 0xC3
WCC_KEEP_LOCKED = 0xC1
ORDER_SBA, ORDER_IC, ORDER_SF = 0x11, 0x13, 0x1D
ORDER_BYTES = frozenset({0x11, 0x1D, 0x13, 0x3C, 0x05, 0x12, 0x28, 0x29, 0x2C, 0x08})

ATTR_PROT = 0xE0
ATTR_PROT_BRIGHT = 0xE8
ATTR_UNPROT = 0xC0
ATTR_HIDDEN = 0xCC

AID_ENTER, AID_CLEAR, AID_PF1, AID_PF3 = 0x7D, 0x6D, 0xF1, 0xF3

ADDR_CODE = [
    0x40, 0xC1, 0xC2, 0xC3, 0xC4, 0xC5, 0xC6, 0xC7, 0xC8, 0xC9, 0x4A, 0x4B, 0x4C, 0x4D, 0x4E, 0x4F,
    0x50, 0xD1, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8, 0xD9, 0x5A, 0x5B, 0x5C, 0x5D, 0x5E, 0x5F,
    0x60, 0x61, 0xE2, 0xE3, 0xE4, 0xE5, 0xE6, 0xE7, 0xE8, 0xE9, 0x6A, 0x6B, 0x6C, 0x6D, 0x6E, 0x6F,
    0xF0, 0xF1, 0xF2, 0xF3, 0xF4, 0xF5, 0xF6, 0xF7, 0xF8, 0xF9, 0x7A, 0x7B, 0x7C, 0x7D, 0x7E, 0x7F,
]
ADDR_DECODE = {b: i for i, b in enumerate(ADDR_CODE)}
COLS = 80


def _encode_addr(addr: int) -> bytes:
    return bytes([ADDR_CODE[(addr >> 6) & 0x3F], ADDR_CODE[addr & 0x3F]])


def _decode_addr(b1: int, b2: int) -> int:
    if (b1 & 0xC0) == 0x00:
        return ((b1 & 0x3F) << 8) | b2
    return (ADDR_DECODE.get(b1, 0) << 6) | ADDR_DECODE.get(b2, 0)


class _ScreenBuilder:
    def __init__(self) -> None:
        self._orders = bytearray()
        self.inputs: dict[int, str] = {}
        self._cursor: Optional[int] = None

    def label(self, row: int, col: int, text: str, attr: int = ATTR_PROT) -> "_ScreenBuilder":
        addr = (row - 1) * COLS + (col - 1)
        self._orders += bytes([ORDER_SBA]) + _encode_addr(addr)
        self._orders += bytes([ORDER_SF, attr]) + text.encode("cp037")
        end = addr + 1 + len(text)
        self._orders += bytes([ORDER_SBA]) + _encode_addr(end) + bytes([ORDER_SF, ATTR_PROT])
        return self

    def field(self, name: str, row: int, col: int, length: int, attr: int = ATTR_UNPROT) -> "_ScreenBuilder":
        addr = (row - 1) * COLS + (col - 1)
        self._orders += bytes([ORDER_SBA]) + _encode_addr(addr) + bytes([ORDER_SF, attr])
        self._orders += bytes([ORDER_SBA]) + _encode_addr(addr + 1 + length) + bytes([ORDER_SF, ATTR_PROT])
        data_addr = addr + 1
        self.inputs[data_addr] = name
        if self._cursor is None:
            self._cursor = data_addr
        return self

    def build(self, wcc: int = WCC) -> bytes:
        rec = bytes([CMD_EW, wcc]) + bytes(self._orders)
        if self._cursor is not None:
            rec += bytes([ORDER_SBA]) + _encode_addr(self._cursor) + bytes([ORDER_IC])
        return rec


def _build_screen(
    labels: list[tuple[int, int, str, int]],
    fields: list[tuple[str, int, int, int, int]] = (),  # type: ignore[assignment]
    error: str = "",
) -> _ScreenBuilder:
    scr = _ScreenBuilder()
    for row, col, text, attr in labels:
        scr.label(row, col, text, attr)
    for name, row, col, length, attr in fields:
        scr.field(name, row, col, length, attr)
    if error:
        scr.label(20, 10, error, ATTR_PROT_BRIGHT)
    return scr


def _logon_screen(error: str = "") -> _ScreenBuilder:
    return _build_screen(
        [
            (1, 24, "FIRST NATIONAL BANK", ATTR_PROT_BRIGHT),
            (2, 22, "MAINFRAME BANKING SYSTEM", ATTR_PROT),
            (8, 10, "USERID   ===>", ATTR_PROT),
            (10, 10, "PASSWORD ===>", ATTR_PROT),
        ],
        [("userid", 8, 24, 8, ATTR_UNPROT), ("password", 10, 24, 8, ATTR_HIDDEN)],
        error=error,
    )


def _menu_screen(error: str = "") -> _ScreenBuilder:
    return _build_screen(
        [
            (1, 28, "SIMBANK MAIN MENU", ATTR_PROT_BRIGHT),
            (5, 12, "1.  ACCOUNT INQUIRY", ATTR_PROT),
            (10, 10, "OPTION ===>", ATTR_PROT),
            (24, 10, "F1=Inquiry  F3=Exit  PF7=Back  PF8=Fwd", ATTR_PROT),
        ],
        [("option", 10, 22, 8, ATTR_UNPROT)],
        error=error,
    )


def _broadcast_screen() -> _ScreenBuilder:
    return _build_screen([
        (6, 10, "BROADCAST MESSAGE - SCHEDULED MAINTENANCE", ATTR_PROT_BRIGHT),
        (10, 10, "PRESS ENTER TO CONTINUE", ATTR_PROT),
        (22, 10, "***", ATTR_PROT),
    ])


def _inquiry_screen(account: str = "", balance: str = "", error: str = "") -> _ScreenBuilder:
    labels = [
        (1, 26, "ACCOUNT BALANCE INQUIRY", ATTR_PROT_BRIGHT),
        (5, 10, "ACCOUNT NUMBER ===>", ATTR_PROT),
        (24, 10, "ENTER=Inquire   PF3=Main Menu", ATTR_PROT),
    ]
    if account:
        labels.extend([
            (8, 10, "ACCOUNT:", ATTR_PROT),
            (8, 26, account, ATTR_PROT_BRIGHT),
            (9, 10, "BALANCE:", ATTR_PROT),
            (9, 26, balance, ATTR_PROT_BRIGHT),
        ])
    return _build_screen(labels, [("account", 5, 30, 8, ATTR_UNPROT)], error=error)


_DEMO_LOGONS = {"IBMUSER": "SYS1"}


class _MockClientSession:
    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        tn3270e: bool,
        *,
        broadcast_on_logon: bool = False,
    ) -> None:
        self.reader = reader
        self.writer = writer
        self.tn3270e = tn3270e
        self.broadcast_on_logon = broadcast_on_logon
        self.state = "LOGON"
        self.inputs: dict[int, str] = {}
        self.screen_sent = False
        self.accounts = {"1001": "1250.00", "1002": "9900.50"}
        self._buf = bytearray()
        self._rec = bytearray()

    async def _send_iac(self, *raw: int) -> None:
        self.writer.write(bytes(raw))
        await self.writer.drain()

    async def _send_screen(self, builder: _ScreenBuilder, wcc: int = WCC) -> None:
        self.inputs = builder.inputs
        payload = builder.build(wcc)
        if self.tn3270e:
            payload = b"\x00\x00\x00\x00\x00" + payload
        self.writer.write(payload.replace(b"\xff", b"\xff\xff") + bytes([IAC, EOR]))
        await self.writer.drain()
        self.screen_sent = True

    async def _send_blank(self) -> None:
        self.inputs = {}
        payload = bytes([CMD_EW, WCC])
        if self.tn3270e:
            payload = b"\x00\x00\x00\x00\x00" + payload
        self.writer.write(payload + bytes([IAC, EOR]))
        await self.writer.drain()

    @staticmethod
    def _consume_subneg(data: bytes, i: int, events: list[tuple]) -> Optional[int]:
        end = data.find(bytes([IAC, SE]), i + 2)
        if end == -1:
            return None
        if end > i + 2:
            events.append(("sb", data[i + 2], bytes(data[i + 3 : end])))
        return end + 2

    def _consume_iac(self, data: bytes, i: int, events: list[tuple]) -> Optional[int]:
        if i + 1 >= len(data):
            return None
        cmd = data[i + 1]
        if cmd == IAC:
            self._rec.append(IAC)
            return i + 2
        if cmd == EOR:
            events.append(("rec", bytes(self._rec)))
            self._rec = bytearray()
            return i + 2
        if cmd in (DO, DONT, WILL, WONT):
            if i + 2 >= len(data):
                return None
            events.append((cmd, data[i + 2]))
            return i + 3
        return self._consume_subneg(data, i, events) if cmd == SB else i + 2

    def _next_events(self, chunk: bytes) -> list[tuple]:
        events: list[tuple] = []
        data = self._buf + chunk
        self._buf = bytearray()
        i, n = 0, len(data)
        while i < n:
            if data[i] != IAC:
                self._rec.append(data[i])
                i += 1
                continue
            nxt = self._consume_iac(data, i, events)
            if nxt is None:
                self._buf = bytearray(data[i:])
                break
            i = nxt
        return events

    async def run(self) -> None:
        if self.tn3270e:
            await self._send_iac(IAC, DO, OPT_TN3270E)
        else:
            await self._send_iac(IAC, DO, OPT_TTYPE, IAC, DO, OPT_EOR, IAC, DO, OPT_BINARY, IAC, WILL, OPT_EOR, IAC, WILL, OPT_BINARY)
        try:
            while chunk := await self.reader.read(4096):
                for ev in self._next_events(chunk):
                    await self._handle_event(ev)
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            self.writer.close()

    async def _handle_event(self, ev: tuple) -> None:
        kind = ev[0]
        if kind == WILL:
            await self._handle_will(ev[1])
        elif kind == "sb":
            await self._handle_sb(ev[1], ev[2])
        elif kind == "rec":
            await self._handle_record(ev[1])

    async def _handle_will(self, opt: int) -> None:
        if opt == OPT_TN3270E and self.tn3270e:
            await self._send_iac(IAC, SB, OPT_TN3270E, TN3270E_SEND, TN3270E_DEVICE_TYPE, IAC, SE)
        elif opt == OPT_TN3270E and not self.tn3270e:
            await self._send_iac(IAC, DONT, OPT_TN3270E)
        elif opt == OPT_TTYPE and not self.tn3270e:
            await self._send_iac(IAC, SB, OPT_TTYPE, TTYPE_SEND, IAC, SE)

    async def _handle_tn3270e_sb(self, op: int, sub: int) -> None:
        if op == TN3270E_DEVICE_TYPE and sub == TN3270E_REQUEST:
            resp = bytes([IAC, SB, OPT_TN3270E, TN3270E_DEVICE_TYPE, TN3270E_IS]) + b"IBM-3278-2-E" + bytes([0x01]) + b"SIMLU01" + bytes([IAC, SE])
            await self._send_iac(*resp)
        elif op == TN3270E_FUNCTIONS and sub == TN3270E_REQUEST and not self.screen_sent:
            await self._send_iac(IAC, SB, OPT_TN3270E, TN3270E_FUNCTIONS, TN3270E_IS, 0x02, IAC, SE)
            await self._send_screen(_logon_screen())

    async def _handle_sb(self, opt: int, payload: bytes) -> None:
        if opt == OPT_TTYPE and not self.screen_sent:
            await self._send_screen(_logon_screen())
            return
        if opt == OPT_TN3270E and len(payload) >= 2:
            await self._handle_tn3270e_sb(payload[0], payload[1])

    @staticmethod
    def _read_field_run(body: bytes, pos: int) -> tuple[str, int]:
        run = bytearray()
        while pos < len(body) and body[pos] not in ORDER_BYTES:
            run.append(body[pos])
            pos += 1
        return bytes(b for b in run if b != 0).decode("cp037", "replace").strip(), pos

    def _parse_record(self, rec: bytes) -> tuple[int, dict[str, str]]:
        body = rec[5:] if (self.tn3270e and len(rec) >= 5) else rec
        if not body:
            return 0, {}
        fields: dict[str, str] = {}
        i = 3
        while i < len(body):
            if body[i] == ORDER_SBA and i + 2 < len(body):
                addr = _decode_addr(body[i + 1], body[i + 2])
                text, i = self._read_field_run(body, i + 3)
                if name := self.inputs.get(addr):
                    fields[name] = text
            else:
                i += 1
        return body[0], fields

    async def _handle_logon(self, fields: dict[str, str]) -> None:
        uid = fields.get("userid", "").upper()
        entry = fields.get("password", "").upper()
        if entry and _DEMO_LOGONS.get(uid) == entry:
            if self.broadcast_on_logon:
                self.state = "BROADCAST"
                await self._send_screen(_broadcast_screen())
                return
            self.state = "MENU"
            await self._send_screen(_menu_screen())
            return
        await self._send_screen(_logon_screen("INVALID USERID OR PASSWORD"))

    async def _handle_menu(self, aid: int, fields: dict[str, str]) -> None:
        opt = fields.get("option", "").strip().upper()
        if opt == "DROP":
            self.writer.close()
        elif opt == "HOLD":
            # A busy host answers but leaves the keyboard locked.
            await self._send_screen(_menu_screen("PLEASE WAIT"), wcc=WCC_KEEP_LOCKED)
        elif aid == AID_PF1 or opt == "1":
            self.state = "INQUIRY"
            await self._send_screen(_inquiry_screen())
        elif aid == AID_PF3:
            await self._send_screen(_ScreenBuilder().label(10, 20, "GOODBYE", ATTR_PROT_BRIGHT))
        else:
            await self._send_screen(_menu_screen("INVALID OPTION"))

    async def _handle_inquiry(self, aid: int, fields: dict[str, str]) -> None:
        if aid == AID_PF3:
            self.state = "MENU"
            await self._send_screen(_menu_screen())
            return
        acct = fields.get("account", "").strip()
        if acct in self.accounts:
            await self._send_screen(_inquiry_screen(account=acct, balance=self.accounts[acct]))
            return
        await self._send_screen(_inquiry_screen(error="ACCOUNT NOT FOUND"))

    async def _handle_record(self, rec: bytes) -> None:
        aid, fields = self._parse_record(rec)
        if aid == AID_CLEAR:
            self.state = "CLEAR"
            await self._send_blank()
        elif self.state == "CLEAR":
            self.state = "MENU"
            await self._send_screen(_menu_screen())
        elif self.state == "LOGON":
            await self._handle_logon(fields)
        elif self.state == "BROADCAST":
            self.state = "MENU"
            await self._send_screen(_menu_screen())
        elif self.state == "MENU":
            await self._handle_menu(aid, fields)
        elif self.state == "INQUIRY":
            await self._handle_inquiry(aid, fields)


class MockTn3270Server:
    """Thread-hosted loopback TN3270/TN3270E server for integration tests and demos."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        tn3270e: bool = True,
        broadcast_on_logon: bool = False,
        ssl_context: Any = None,
    ) -> None:
        self.tn3270e = tn3270e
        self.broadcast_on_logon = broadcast_on_logon
        self.host = host
        self.port = port
        self.ssl_context = ssl_context
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._server: Optional[asyncio.AbstractServer] = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._start_error: Optional[BaseException] = None

    @property
    def url(self) -> str:
        scheme = "tn3270s" if self.ssl_context is not None else "tn3270"
        return f"{scheme}://{self.host}:{self.port}"

    def __enter__(self) -> "MockTn3270Server":
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=5.0):
            raise TimeoutError(f"MockTn3270Server failed to start on {self.host}:{self.port} within 5s")
        if self._start_error is not None:
            raise self._start_error
        return self

    def __exit__(self, *_exc: object) -> None:
        loop, server = self._loop, self._server
        if loop and not loop.is_closed():
            def _shutdown() -> None:
                if server:
                    server.close()
                for task in asyncio.all_tasks(loop):
                    task.cancel()
                loop.call_soon(loop.stop)

            loop.call_soon_threadsafe(_shutdown)
        if self._thread:
            self._thread.join(timeout=3.0)

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)

        async def _client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await _MockClientSession(
                reader, writer, self.tn3270e, broadcast_on_logon=self.broadcast_on_logon
            ).run()

        async def _start() -> None:
            self._server = await asyncio.start_server(_client, self.host, self.port, ssl=self.ssl_context)
            self.port = self._server.sockets[0].getsockname()[1]
            self._ready.set()

        try:
            loop.run_until_complete(_start())
        except BaseException as exc:
            self._start_error = exc
            self._ready.set()
            loop.close()
            self._loop = None
            return
        try:
            loop.run_forever()
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the SimBank TN3270E mock mainframe demo host.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=3270, help="TCP listen port (default: 3270)")
    parser.add_argument("--basic", action="store_true", help="Disable TN3270E and speak basic RFC 1576 TN3270")
    parser.add_argument("--no-broadcast", action="store_true", help="Skip the post-logon broadcast interstitial")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, *, stop_event: threading.Event | None = None) -> None:
    args = _parse_args(argv)
    waiter = stop_event or threading.Event()
    with MockTn3270Server(
        host=args.host,
        port=args.port,
        tn3270e=not args.basic,
        broadcast_on_logon=not args.no_broadcast,
    ) as server:
        proto = "TN3270" if args.basic else "TN3270E"
        print(f"SimBank {proto} listening at {server.url} (demo creds: IBMUSER / SYS1)", flush=True)
        try:
            waiter.wait()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
