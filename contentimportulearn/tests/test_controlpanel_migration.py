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


# --- Paneles de cliente que el legacy exporta solo si existen (Medichem) ---

from contentimportulearn import controlpanel_migration  # noqa: E402
from plone.registry import Registry  # noqa: E402
from unittest import mock  # noqa: E402


@pytest.fixture
def registry_zcml():
    """Persistent field factories of plone.registry (registerInterface needs them)."""
    import plone.registry
    from zope.configuration import xmlconfig
    from zope.testing.cleanup import cleanUp

    import zope.component

    context = xmlconfig.file("meta.zcml", zope.component)
    xmlconfig.file("configure.zcml", plone.registry, context=context)
    yield
    cleanUp()


def test_msal_and_medichem_panels_keep_legacy_values(registry_zcml):
    registry = Registry()
    data = {
        "controlpanel": {
            controlpanel_migration.LEGACY_MSAL: {
                "name_id_tokens_claims": "upn",
                "is_email": True,
            },
            controlpanel_migration.LEGACY_MEDICHEM: {
                "url_cornestone": "https://medichem.csod.com",
                "cookie": "ASP.NET_SessionId=x",
                "clientId": "id",
                "clientSecret": "secret",
            },
        },
    }
    with mock.patch.object(controlpanel_migration, "queryUtility", return_value=registry):
        summary = controlpanel_migration.import_legacy_controlpanels(data)

    msal = "ushare6_collectivemsal.controlpanel.ICollectiveMsalSettings"
    medichem = "ushare6_medichem.controlpanel.IMedichemSettings"
    assert registry[f"{msal}.name_id_tokens_claims"] == "upn"
    assert registry[f"{msal}.is_email"] is True
    assert registry[f"{medichem}.url_cornestone"] == "https://medichem.csod.com"
    assert registry[f"{medichem}.clientSecret"] == "secret"
    assert summary["msal"]["skipped"] == []
    assert summary["medichem"]["skipped"] == []


def test_msal_plugin_properties_are_copied():
    plugin = mock.Mock()
    portal = mock.Mock()
    portal.acl_users.get.return_value = plugin
    values = {
        "CLIENT_ID": "client",
        "AUTHORITY": "https://login.microsoftonline.com/tenant",
        "REDIRECT_PATH": "/collective.msal.getAToken",
        "AUTOGROUPS": ["Member"],
        "OTHER": "x",
    }
    with mock.patch.object(controlpanel_migration.api.portal, "get", return_value=portal):
        summary = controlpanel_migration._import_msal_plugin(values)

    plugin.manage_changeProperties.assert_any_call(CLIENT_ID="client")
    plugin.manage_changeProperties.assert_any_call(AUTOGROUPS=["Member"])
    assert summary["skipped"] == ["OTHER"]


def test_msal_plugin_missing_skips_everything():
    portal = mock.Mock()
    portal.acl_users.get.return_value = None
    with mock.patch.object(controlpanel_migration.api.portal, "get", return_value=portal):
        summary = controlpanel_migration._import_msal_plugin({"CLIENT_ID": "c"})
    assert summary == {"imported": [], "skipped": ["CLIENT_ID"]}
