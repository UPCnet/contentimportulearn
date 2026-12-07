"""``drop_empty_attendees``: blank attendees break Event deserialization."""

from contentimportulearn.import_content import drop_empty_attendees


def test_drops_blank_entries():
    item = {"attendees": ["ANTONIO PEREZ", "PERE JORI", "", "  "]}
    assert drop_empty_attendees(item)["attendees"] == ["ANTONIO PEREZ", "PERE JORI"]


def test_keeps_items_without_attendees():
    assert drop_empty_attendees({"title": "x"}) == {"title": "x"}
    assert drop_empty_attendees({"attendees": None}) == {"attendees": None}


def test_all_blank_becomes_empty_list():
    assert drop_empty_attendees({"attendees": ("",)})["attendees"] == []
