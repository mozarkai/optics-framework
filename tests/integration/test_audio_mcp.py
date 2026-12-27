"""An agent hears and speaks to a device over MCP, on airhand's fake board, and the steps it recorded replay as a suite."""
import asyncio
import csv
import io
import json
import re
import sys
import threading
import time

import numpy as np
import pytest

pytest.importorskip("fastmcp")
pytest.importorskip("airhand")
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the fake dongle runs on a pty")

from airhand import _dongle  # noqa: E402
from airhand.testing import FakeDongle  # noqa: E402
from fastmcp import Client  # noqa: E402

from optics_framework.common import expose_api  # noqa: E402
from optics_framework.common.speech_match import holds  # noqa: E402
from optics_framework.helper import mcp_server  # noqa: E402
from optics_framework.helper.execute import run_project  # noqa: E402
from tests.integration.test_audio_journey import RATE, chime, play, project  # noqa: E402
from tests.integration.test_audio_journey import engines as speech_engines  # noqa: E402, F401


@pytest.fixture
def board(monkeypatch):
    """A fake board, opened by a stdio MCP server: its caller is on this machine."""
    monkeypatch.setattr(_dongle, "REPLY_WAIT_S", 0.3)
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    fake = FakeDongle(hfp_state="audio")
    yield fake
    fake.unplug()
    expose_api.session_manager.terminate_all()
    mcp_server._STATES.clear()


def _start(fake: FakeDongle, **more) -> dict:
    caps = {"port": fake.port, "platform": "ios", "brightness": None, "frame": {"width": 1080, "height": 2340}}
    return {"driver": "ble", "capabilities": caps, "elements_sources": [], **more}


async def _call(client: Client, tool: str, **args) -> str:
    return (await client.call_tool(tool, args, raise_on_error=False)).content[0].text


def answer(fake: FakeDongle, voice, reply: str) -> None:
    """The phone says ``reply`` once the speech it hears stops."""
    def phone() -> None:
        got = 0
        while got == 0 or got != len(fake.tx_audio):
            if not fake.plugged:
                return
            got = len(fake.tx_audio)
            time.sleep(0.4)
        samples, rate = voice.synthesize(reply)
        play(fake, (np.interp(np.arange(0, len(samples), rate / RATE), np.arange(len(samples)), samples) * 32767).astype("<i2"))

    threading.Thread(target=phone, daemon=True).start()


def test_each_device_hears_and_shows_the_sound_keywords_only_when_it_has_a_sound_source(board):
    other = FakeDongle(hfp_state="audio")

    async def go():
        async with Client(mcp_server.build_server("core")) as client:
            deaf = {"capabilities": _start(other)["capabilities"], "audio_sources": []}
            started = await _call(client, "start_session", **_start(board, audio_sources=["airhand"]), devices={"PH1": {}, "PH2": deaf})
            sids = dict(re.findall(r"^session (\S+) \((PH\d)", started, re.MULTILINE))
            hearing, quiet = (next(sid for sid, name in sids.items() if name == want) for want in ("PH1", "PH2"))
            play(board, chime())
            observed = await _call(client, "observe", session_id=hearing)
            refused = await _call(client, "run_keyword", session_id=quiet, keyword="assert_silence", params={"duration": "0.5"})
            await _call(client, "terminate_session", session_id=hearing)
            catalog = json.loads((await client.read_resource("optics://keywords"))[0].text)
            await _call(client, "terminate_session", session_id=quiet)
        return started, observed, refused, {row["keyword"] for row in catalog}

    try:
        started, observed, refused, catalog = asyncio.run(go())
    finally:
        other.unplug()

    first, second = started.split("\nsession ", 1)
    assert "sound through airhand: run_keyword answer_call, assert_silence" in first
    assert "sound through" not in second
    assert "assert_silence" not in started.partition("sound through")[0]
    assert observed.startswith("heard since the last action: ")
    assert "s of sound, and get_speech gives the words in it" in observed.splitlines()[0]
    assert "assert_silence is not supported in this session" in refused
    assert not {"speak", "get_speech", "assert_silence"} & catalog


def test_a_device_with_no_sound_link_is_not_called_silent(board):
    async def go():
        async with Client(mcp_server.build_server("core")) as client:
            await _call(client, "start_session", **_start(board, audio_sources=["airhand"]))
            board.say_event("a2dp=idle")
            board.say_event("hfp=idle")
            silent = await _call(client, "run_keyword", keyword="assert_silence", params={"duration": "0.5", "timeout": "2"})
            deadline = time.monotonic() + 5
            observed = await _call(client, "observe")
            while not observed.startswith("heard") and time.monotonic() < deadline:
                await asyncio.sleep(0.2)
                observed = await _call(client, "observe")
            await _call(client, "terminate_session")
        return silent, observed

    silent, observed = asyncio.run(go())

    assert "[E0109]" in silent
    assert "Next: Nothing was heard, so this is not silence." in silent
    assert re.match(r"heard since the last action: no sound link for \d+\.\d s, so nothing is known of that time", observed)


def _replayed(modules_csv: str) -> str:
    """The recorded module as the rows of the journey's project, whose module is named Listen and has three params."""
    rows = list(csv.reader(io.StringIO(modules_csv)))[1:]
    lines = io.StringIO()
    csv.writer(lines, lineterminator="\n").writerows(["Listen", *row[1:], *[""] * (5 - len(row))] for row in rows)
    return lines.getvalue()


def test_an_agent_talks_to_the_device_and_its_steps_replay_as_a_suite(board, speech_engines, tmp_path):  # noqa: F811
    recogniser, voice = speech_engines
    answer(board, voice, "Your balance is five hundred rupees.")

    async def go():
        async with Client(mcp_server.build_server("core")) as client:
            sid = (await _call(client, "start_session", **_start(board, audio_sources=["airhand"]))).split()[1]
            await _call(client, "run_keyword", keyword="speak", params={"speech": "What is my balance?"})
            reply = await _call(client, "run_keyword", keyword="get_speech", params={"timeout": "20", "store_as": "reply"})
            observed = await _call(client, "observe")
            missed = await _call(client, "run_keyword", keyword="assert_speech", params={"phrases": "nine hundred", "timeout": "1"})
            await _call(client, "run_keyword", keyword="speak", params={"speech": "${reply}"})
            tones = [await _call(client, "run_keyword", keyword="send_tones", params={"digits": "1"}) for _ in range(4)]
            steps = json.loads((await client.read_resource(f"optics://session/{sid}/steps"))[0].text)
            await _call(client, "terminate_session")
        return reply, observed, missed, tones, steps

    reply, observed, missed, tones, steps = asyncio.run(go())
    said = recogniser.transcribe(np.frombuffer(bytes(board.tx_audio), dtype="<i2") / 32768, board.hfp_rate)

    assert holds(reply.split("result: ", 1)[-1], "your balance is five hundred rupees")
    assert observed.startswith("heard since the last action: ")
    assert "[E0207] Did not hear 'nine hundred'; the device said: " in missed
    assert "Next: Listen longer" in missed
    assert all(tone.startswith("run_keyword send_tones -> ok") for tone in tones)
    assert holds(said, "your balance is five hundred rupees")

    replay = FakeDongle(hfp_state="audio")
    answer(replay, voice, "Your balance is five hundred rupees.")
    try:
        passed = run_project(project(tmp_path, replay.port, _replayed(steps["modules_csv"])), use_printer=False)
        replayed = recogniser.transcribe(np.frombuffer(bytes(replay.tx_audio), dtype="<i2") / 32768, replay.hfp_rate)
    finally:
        replay.unplug()

    assert [step["keyword"] for step in steps["steps"] if step["ok"]] == ["Speak", "Get Speech", "Speak", *["Send Tones"] * 4]
    assert passed
    assert holds(replayed, "your balance is five hundred rupees")
