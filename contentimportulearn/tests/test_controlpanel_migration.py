"""``people_literal`` del export legacy de uLearn5 → tokens del Choice de uShare6."""

from contentimportulearn.controlpanel_migration import _normalize_ulearn_legacy
from ushare6_core.controlpanel.ulearn import IUlearnControlPanelSettings

import pytest


@pytest.mark.parametrize(
    "legacy, expected",
    [
        ("persones", "persones"),
        ("personas", "persones"),  # demoupcnet
        ("people", "persones"),  # nanomol
        ("participantes", "participants"),
        ("thinnkers", "thinnkers"),
        ("thinkers", "thinnkers"),
        ("Col·legiats", "collegiates"),
        ("Quién es quién", "who_is_who"),
    ],
)
def test_people_literal_legacy_values_map_to_tokens(legacy, expected):
    out = _normalize_ulearn_legacy({"people_literal": legacy})
    assert out["people_literal"] == expected


def test_people_literal_tokens_are_valid_choices():
    field = IUlearnControlPanelSettings["people_literal"]
    for token in ("persones", "participants", "thinnkers", "collegiates", "who_is_who"):
        field.validate(token)


def test_people_literal_unknown_value_is_left_as_is():
    out = _normalize_ulearn_legacy({"people_literal": "algo"})
    assert out["people_literal"] == "algo"


def test_without_people_literal_nothing_is_added():
    assert "people_literal" not in _normalize_ulearn_legacy({"language": "ca"})
