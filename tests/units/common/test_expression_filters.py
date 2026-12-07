import pandas as pd
import pytest

from optics_framework.common.error import OpticsError
from optics_framework.common.expression import filter_rows

pytestmark = pytest.mark.white_box


@pytest.fixture
def people():
    return pd.DataFrame({"user": ["asha", "ravi", "meera"], "referrer": ["ravi", "asha", "asha"]})


@pytest.mark.parametrize(
    "condition",
    [
        "user in ['asha', 'ravi']",
        "user not in ['asha']",
        "['asha', 'meera'] in user",
        "('asha',) not in user",
        "'ravi' in user",
        "'ravi' not in user",
        "user in referrer",
        "user not in referrer",
        "referrer in user and user != 'ravi'",
    ],
)
def test_a_membership_filter_keeps_the_rows_pandas_query_keeps(people, condition):
    assert filter_rows(people, [condition]).index.tolist() == people.query(condition).index.tolist()


def test_a_membership_filter_against_a_bare_text_is_refused(people):
    with pytest.raises(OpticsError, match="'value in column'"):
        filter_rows(people, ["user in 'asha'"])
