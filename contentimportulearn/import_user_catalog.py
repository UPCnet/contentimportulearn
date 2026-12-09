# -*- coding: utf-8 -*-
"""Import ``export_user_catalog.json`` (Mariona / @@export_all on uLearn5)."""

import json
import logging
import transaction

from plone import api
from Products.Five import BrowserView
from ZPublisher.HTTPRequest import FileUpload

logger = logging.getLogger(__name__)


def member_for_import(portal, user_id):
    """Member for ``user_id`` without asking the user sources (LDAP).

    ``api.user.get`` enumerates every PAS plugin, so with ``ldapexterns`` each
    user costs ~3 LDAP searches over the VPN (~0.4 s, 45 min for 5,600
    users). The exported users already exist in the legacy site, and profile
    properties are written to ``mutable_properties`` anyway (it is the first
    writable sheet), so the user is built from the PAS user factory plus that
    sheet only: same stored data, no LDAP.
    """
    acl = portal.acl_users
    user = acl._createUser(acl._getOb("plugins"), user_id, user_id)
    user.addPropertysheet(
        "mutable_properties", acl.mutable_properties.getPropertiesForUser(user)
    )
    return api.portal.get_tool("portal_membership").wrapUser(user)


# Users per transaction. RelStorage locks every modified object at commit and
# PostgreSQL only has ``max_locks_per_transaction`` (64) x ``max_connections``
# (100) ~ 6,400 lock slots: re-importing a user that is already in the soups
# touches ~290 stored objects (one node per property in each soup record plus
# index buckets), so more than ~20 users per commit fails with "out of shared
# memory" and nothing is saved.
COMMIT_EVERY = 20


def import_user_catalog_entries(
    users, portal=None, commit_every=COMMIT_EVERY, progress=None
):
    """Apply migration user properties to PAS + ``user_properties`` soup.

    ``users`` is a list of ``{"id": "<username>", "properties": {...}}``.
    Commits every ``commit_every`` users (``None`` or 0: caller commits).
    ``progress(done, total)`` is called every 500 users (Zope's console log
    hides INFO, so scripts pass a ``print``).
    """
    from ushare6_core.utils import add_user_to_catalog
    from ushare6_core.utils import normalize_migration_user_properties

    portal = portal or api.portal.get()
    migrated = 0
    skipped = 0
    total = len(users or [])
    for position, user in enumerate(users or [], start=1):
        if commit_every and position > 1 and (position - 1) % commit_every == 0:
            transaction.commit()
            if (position - 1) % 500 == 0:
                logger.info("User catalog import: %s/%s", position - 1, total)
                if progress:
                    progress(position - 1, total)
        user_id = user.get("id")
        if not user_id:
            skipped += 1
            continue
        try:
            props = normalize_migration_user_properties(
                user.get("properties") or {}, portal=portal
            )
            if not props:
                skipped += 1
                continue
            existing = member_for_import(portal, user_id)
            existing.setMemberProperties(props)
            add_user_to_catalog(existing, props, overwrite=True)
            migrated += 1
        except Exception:
            logger.exception("User catalog import failed for %s", user_id)
            skipped += 1
    return {
        "ok": True,
        "migrated": migrated,
        "skipped": skipped,
        "total": total,
    }


class ImportUserCatalog(BrowserView):
    """Import ``export_user_catalog.json``."""

    def __call__(self, jsonfile=None, return_json=False):
        if jsonfile:
            self.portal = api.portal.get()
            status = "success"
            msg = ""
            try:
                if isinstance(jsonfile, str):
                    return_json = True
                    data = json.loads(jsonfile)
                elif isinstance(jsonfile, FileUpload):
                    data = json.loads(jsonfile.read())
                else:
                    raise ValueError("Data is neither text nor upload.")
            except Exception as exc:
                status = "error"
                logger.error(exc)
                api.portal.show_message(
                    "Failure while uploading user catalog: {}".format(exc),
                    request=self.request,
                )
            else:
                if isinstance(data, dict):
                    users = data.get("users") or data.get("items") or []
                else:
                    users = data
                stats = import_user_catalog_entries(users, portal=self.portal)
                msg = (
                    "Imported user catalog: {migrated} ok, {skipped} skipped "
                    "(of {total})".format(**stats)
                )
                logger.info(msg)
                api.portal.show_message(msg, self.request)
            if return_json:
                payload = {"state": status, "msg": msg}
                return json.dumps(payload)

        return self.index()
