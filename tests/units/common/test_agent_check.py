import pytest

from optics_framework.common.agent_core import AgentSession, Fail


@pytest.fixture
def agent_session():
    async def read(png=None):
        return [{"text": "Welcome", "bounds": [0, 0, 10, 10], "extra": {"class": "label"}}]

    async def run(keyword, params):
        pytest.fail(f"Text checks should not dispatch a keyword: {keyword}")

    return AgentSession(read, run, {})


@pytest.mark.parametrize(
    ("present", "absent"),
    [(["text="], []), (["Welcome", "text=   "], []), ([], ["text="])],
)
async def test_agent_check_rejects_an_empty_explicit_text_expectation(agent_session, present, absent):
    with pytest.raises(Fail, match="non-empty text"):
        await agent_session.check(present, absent, timeout_s=0)
    assert agent_session.steps == []


@pytest.mark.parametrize("expectation", ["Welcome", "text=Welcome"])
async def test_agent_check_cannot_verify_absence_of_visible_text(agent_session, expectation):
    step = await agent_session.check([], [expectation], timeout_s=0)
    assert not step.ok
    assert [(item.text, item.met) for item in step.verdict.checks] == [("Welcome", False)]


async def test_agent_check_accepts_explicit_present_and_absent_text(agent_session):
    step = await agent_session.check(["text=Welcome"], ["text=Sign in"], timeout_s=0)
    assert step.ok
    assert [(item.text, item.met) for item in step.verdict.checks] == [("Welcome", True), ("Sign in", True)]
