"""Optics as a Robot library: what Robot itself records (output.xml, log.html) of the secrets Optics knows."""
import io

import pytest

from optics_framework.common.logging_config import register_config_secret

TOKEN = "orange-kite-41"
SUITE = f"""\
*** Settings ***
Library    optics_framework.optics.Optics

*** Test Cases ***
An Optics Failure
    ${{name}}=    Set Variable    {TOKEN}
    Run And Store    ${{name}}    store_as=copy

A Fatal Error
    Fatal Error    stopped at {TOKEN}

After The Fatal Error
    No Operation
"""


def test_robot_masks_a_secret_and_a_fatal_error_still_stops_the_run(tmp_path):
    robot = pytest.importorskip("robot")
    from robot.api import ExecutionResult

    register_config_secret("api_token", TOKEN)
    suite, out = tmp_path / "secrets.robot", tmp_path / "out"
    suite.write_text(SUITE, encoding="utf-8")
    robot.run(str(suite), outputdir=str(out), loglevel="TRACE", stdout=io.StringIO(), stderr=io.StringIO())
    tests = {test.name: test for test in ExecutionResult(str(out / "output.xml")).suite.tests}
    steps = tests["An Optics Failure"].body
    # What Robot records of a step: its status message and its log messages (the assigned value, TRACE arguments).
    records = [tests["An Optics Failure"].message, *(step.message for step in steps),
               *(message.message for step in steps for message in step.body.filter(messages=True))]

    assert [record for record in records if "****" in record]
    assert not [record for record in records if TOKEN in record]
    assert tests["A Fatal Error"].message == "stopped at ****"
    assert tests["After The Fatal Error"].message == "Test execution stopped due to a fatal error."
