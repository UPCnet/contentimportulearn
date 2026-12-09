"""``import_user_catalog_entries`` builds members without the LDAP lookup."""

from contentimportulearn import import_user_catalog as module
from types import SimpleNamespace

import pytest


class FakeUser:
    def __init__(self, user_id):
        self.user_id = user_id
        self.sheets = {}

    def addPropertysheet(self, name, sheet):
        self.sheets[name] = sheet


class FakeMember:
    def __init__(self, user):
        self.user = user
        self.saved = None

    def setMemberProperties(self, props):
        self.saved = props


@pytest.fixture
def portal(monkeypatch):
    created = []

    def create_user(plugins, user_id, name):
        assert plugins == "plugins"
        assert name == user_id
        created.append(user_id)
        return FakeUser(user_id)

    acl = SimpleNamespace(
        _createUser=create_user,
        _getOb=lambda name: name,
        mutable_properties=SimpleNamespace(
            getPropertiesForUser=lambda user: {"sheet_for": user.user_id}
        ),
    )
    members = []

    def wrap(user):
        members.append(FakeMember(user))
        return members[-1]

    tools = {"portal_membership": SimpleNamespace(wrapUser=wrap)}
    monkeypatch.setattr(module.api.portal, "get_tool", lambda name: tools[name])
    monkeypatch.setattr(
        module.api.user,
        "get",
        lambda *a, **k: pytest.fail("api.user.get asks LDAP: must not be used"),
    )
    catalog = []
    import ushare6_core.utils as core_utils

    monkeypatch.setattr(
        core_utils,
        "normalize_migration_user_properties",
        lambda props, portal=None: dict(props),
    )
    monkeypatch.setattr(
        core_utils,
        "add_user_to_catalog",
        lambda member, props, overwrite=False: catalog.append((member, props)),
    )
    return SimpleNamespace(
        acl_users=acl, created=created, members=members, catalog=catalog
    )


def test_member_for_import_uses_only_mutable_properties(portal):
    member = module.member_for_import(portal, "17882")
    assert portal.created == ["17882"]
    assert member.user.sheets == {"mutable_properties": {"sheet_for": "17882"}}


def test_import_entries_without_ldap(portal):
    stats = module.import_user_catalog_entries(
        [
            {"id": "17882", "properties": {"fullname": "Jordi"}},
            {"id": "", "properties": {"fullname": "sense id"}},
            {"id": "5627", "properties": {}},
        ],
        portal=portal,
    )
    assert stats == {"ok": True, "migrated": 1, "skipped": 2, "total": 3}
    assert portal.members[0].saved == {"fullname": "Jordi"}
    assert portal.catalog == [(portal.members[0], {"fullname": "Jordi"})]


def test_import_entry_failure_is_skipped(portal, monkeypatch):
    monkeypatch.setattr(
        module,
        "member_for_import",
        lambda portal, user_id: (_ for _ in ()).throw(ValueError("boom")),
    )
    stats = module.import_user_catalog_entries(
        [{"id": "1", "properties": {"fullname": "x"}}], portal=portal
    )
    assert stats["migrated"] == 0
    assert stats["skipped"] == 1


def test_import_commits_in_batches(portal, monkeypatch):
    commits = []
    monkeypatch.setattr(module.transaction, "commit", lambda: commits.append(1))
    users = [{"id": str(i), "properties": {"fullname": "x"}} for i in range(1, 1201)]
    stats = module.import_user_catalog_entries(users, portal=portal, commit_every=500)
    assert stats["migrated"] == 1200
    # after users 500 and 1000; the caller commits the last batch
    assert len(commits) == 2


def test_import_without_batches(portal, monkeypatch):
    commits = []
    monkeypatch.setattr(module.transaction, "commit", lambda: commits.append(1))
    users = [{"id": str(i), "properties": {"fullname": "x"}} for i in range(1, 1001)]
    module.import_user_catalog_entries(users, portal=portal, commit_every=None)
    assert commits == []


def test_import_reports_progress(portal, monkeypatch):
    monkeypatch.setattr(module.transaction, "commit", lambda: None)
    seen = []
    users = [{"id": str(i), "properties": {"fullname": "x"}} for i in range(1, 1101)]
    module.import_user_catalog_entries(
        users, portal=portal, progress=lambda done, total: seen.append((done, total))
    )
    assert seen == [(500, 1100), (1000, 1100)]
