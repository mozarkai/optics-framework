"""Every way to call Optics reads each setting of ``Config``, or says here why it does not."""
import asyncio

import pytest

from optics_framework.common.config_handler import RUN_ONLY_SETTINGS, Config
from optics_framework.common.expose_api import SessionConfig
from optics_framework.helper import generate

SERVER_WRITES = "the server decides where it writes and what it logs"
RUN_REPORT = "belongs to the report of a run of test cases"
UNREAD = "nothing reads it"
LIVE_ONLY = "only optics live reads it"
SERVER_SETS = "set by the server, never by the caller"
KNOWN_GAP = "a known gap: the default is used"

NOT_READ = {
    "serve": {
        **dict.fromkeys(RUN_ONLY_SETTINGS, "a session runs no test cases"),
        **dict.fromkeys(("execution_output_path", "file_log", "log_level", "log_path", "json_log", "json_path"), SERVER_WRITES),
        "console": UNREAD, "name": RUN_REPORT, "nl_agent": LIVE_ONLY, "remote_caller": SERVER_SETS, "save_captures": SERVER_SETS,
        "event_attributes_json": "a path on the server's disk", "llm_models": "llm_provider and llm_model name the engine",
    },
    "mcp": {
        **dict.fromkeys(("audio_buffer_s", "permissions", "popup_rules", "speech_audio_to_llm", "speech_match", "strict_xpath_match"),
                        KNOWN_GAP),
    },
    "generate": {
        **dict.fromkeys(RUN_ONLY_SETTINGS, "pytest and Robot choose and separate the tests"),
        **dict.fromkeys(("file_log", "log_level", "log_path", "json_log", "json_path"), "pytest and Robot write their own logs"),
        "console": UNREAD, "name": RUN_REPORT, "nl_agent": LIVE_ONLY, "remote_caller": SERVER_SETS,
        **dict.fromkeys(("strict_element_match", "strict_xpath_match"), "a known gap, #2513"),
        **dict.fromkeys(("ai_self_heal", "decision_models", "fallbacks_while_waiting", "ocr_while_waiting", "save_captures"),
                        KNOWN_GAP),
    },
    "sdk": {
        **RUN_ONLY_SETTINGS,
        "console": UNREAD, "name": RUN_REPORT, "json_log": RUN_REPORT, "json_path": RUN_REPORT, "nl_agent": LIVE_ONLY,
        "remote_caller": SERVER_SETS,
    },
}
NOT_READ["mcp"] |= NOT_READ["serve"]

HOW_TO_READ = {
    "serve": "add it to SessionConfig and to what start_session passes on, both in common/expose_api.py",
    "mcp": "add it to start_session in helper/mcp_server.py",
    "generate": "add it to _KEPT_SETTINGS in helper/generate.py",
    "sdk": "a script gets the whole Config, so check that the code behind a keyword reads it, then add it to SDK_READS here",
}
# A script passes every setting on, so only a person can say which of them something reads.
SDK_READS = {
    "ai_self_heal", "audio_buffer_s", "audio_sources", "decision_models", "devices", "driver_sources", "elements_sources",
    "event_attributes_json", "execution_output_path", "fallbacks_while_waiting", "file_log", "image_detection", "llm_models",
    "log_level", "log_path", "ocr_while_waiting", "permissions", "popup_rules", "project_path", "save_captures",
    "speech_audio_to_llm", "speech_match", "speech_to_text", "strict_element_match", "strict_xpath_match", "text_detection",
    "text_to_speech",
}


def _mcp_reads() -> set[str]:
    pytest.importorskip("fastmcp")
    from fastmcp import Client

    from optics_framework.helper import mcp_server

    async def params() -> set[str]:
        async with Client(mcp_server.build_server("core")) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
        return set(tools["start_session"].input_schema["properties"])

    return asyncio.run(params()) | {"driver_sources"}  # from driver, url and capabilities


READS = {
    "serve": lambda: set(SessionConfig.model_fields),
    "mcp": _mcp_reads,
    "generate": lambda: {*generate._CONFIG_SECTIONS, *generate._KEPT_SETTINGS, "devices", "event_attributes_json",
                         "execution_output_path", "project_path"},
    "sdk": lambda: SDK_READS,
}


@pytest.mark.parametrize("surface", READS)
def test_each_surface_reads_every_setting_or_says_why_not(surface):
    reads, not_read = READS[surface]() & set(Config.model_fields), set(NOT_READ[surface])
    forgotten = sorted(set(Config.model_fields) - reads - not_read)
    assert not forgotten, (
        f"A user who sets {', '.join(forgotten)} gets no effect from {surface}, and no word. To read it there: "
        f"{HOW_TO_READ[surface]}. If it has no use there, add it to NOT_READ['{surface}'] in this file with the reason."
    )
    outdated = sorted(not_read & reads | not_read - set(Config.model_fields))
    assert not outdated, f"{', '.join(outdated)}: read by {surface} now, or no longer a setting. Remove it from NOT_READ['{surface}']."
