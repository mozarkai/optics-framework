import pandas as pd
import pytest

from optics_framework.common.error import OpticsError
from optics_framework.common.expression import filter_rows

pytestmark = pytest.mark.white_box

_PEOPLE = pd.DataFrame({"user": ["asha", "ravi", "meera"], "referrer": ["ravi", "asha", "asha"]})
_NULLABLE = pd.DataFrame({
    "amount": pd.array([1, 2, None], dtype="Int64"),
    "other": pd.array([2, 5, 1], dtype="Int64"),
})


@pytest.mark.parametrize(
    "frame, condition",
    [
        (_PEOPLE, "user in ['asha', 'ravi']"),
        (_PEOPLE, "user not in ['asha']"),
        (_PEOPLE, "['asha', 'meera'] in user"),
        (_PEOPLE, "('asha',) not in user"),
        (_PEOPLE, "'ravi' in user"),
        (_PEOPLE, "'ravi' not in user"),
        (_PEOPLE, "user in referrer"),
        (_PEOPLE, "user not in referrer"),
        (_PEOPLE, "referrer in user and user != 'ravi'"),
        (_NULLABLE, "amount in [1]"),
        (_NULLABLE, "amount not in [1]"),
        (_NULLABLE, "amount in other"),
        (_NULLABLE, "[2, 5] in other"),
    ],
)
def test_a_membership_filter_keeps_the_rows_pandas_query_keeps(frame, condition):
    assert filter_rows(frame, [condition]).index.tolist() == frame.query(condition).index.tolist()


def test_a_membership_filter_against_a_bare_text_is_refused():
    with pytest.raises(OpticsError, match="'value in column'"):
        filter_rows(_PEOPLE, ["user in 'asha'"])
