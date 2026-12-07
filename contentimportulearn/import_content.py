from collective.exportimport.import_content import filesystem_walker
from Acquisition import aq_base
from Acquisition import aq_parent
from App.config import getConfiguration
from DateTime import DateTime
from Products.CMFPlone.utils import _createObjectByType
from ZPublisher.HTTPRequest import FileUpload
from collective.exportimport import _
from collective.exportimport.import_content import ImportContent
from collective.exportimport.import_content import fix_portal_type
from datetime import datetime
from datetime import timedelta
from plone import api
from plone.base.interfaces import IPloneSiteRoot
from plone.app.textfield.interfaces import IRichText
from plone.app.textfield.value import RichTextValue
from plone.dexterity.interfaces import IDexterityFTI
from plone.dexterity.utils import iterSchemata
from plone.restapi.interfaces import IDeserializeFromJson
from six.moves.urllib.parse import unquote
from six.moves.urllib.parse import urlparse
from zope.annotation.interfaces import IAnnotations
from zope.component import getMultiAdapter
from zope.component import getUtility
from zope.schema import getFields
from plone.memoize import ram
from time import time

import base64
import dateutil
import ijson
import json
import logging
import os
import random
import transaction
import datetime

from contentimportulearn.migrate_blocks import import_preview_image
from ushare6_core.adapters.favorites import IFavorite
from ushare6_core.content.community.import_acl import apply_community_acl_from_export
from ushare6_core.usharelayout.interfaces import COMMUNITY_PORTAL_TYPE
from ushare6_core.max import max_sync_suppressed, set_max_sync_suppressed

logger = logging.getLogger(__name__)


def is_exported_blob(value):
    """True for the ``{"content-type", "data", ...}`` dict collective.exportimport
    writes for rich text and file/image fields."""
    return (
        isinstance(value, dict)
        and "data" in value
        and "content-type" in value
    )


def coerce_exported_value(obj, name, value):
    """Turn an exported rich text dict into a ``RichTextValue``.

    The restapi deserializer does this for each field, but the recovery paths
    assign values with ``setattr``. A raw dict left in a rich text field breaks
    the SearchableText indexer ("Can not convert {...} to an IRichTextValue")
    and aborts the whole import. Anything else is returned unchanged.
    """
    if not is_exported_blob(value) or not str(value["content-type"]).startswith(
        "text/"
    ):
        return value
    output_mime_type = None
    for schema in iterSchemata(obj):
        field = schema.get(name)
        if IRichText.providedBy(field):
            output_mime_type = field.output_mime_type
            break
    if output_mime_type is None and name != "text":
        return value
    return RichTextValue(
        raw=value["data"],
        mimeType=value["content-type"],
        outputMimeType=output_mime_type or "text/x-html-safe",
        encoding=value.get("encoding") or "utf-8",
    )


def fallback_title(content_id):
    """Readable title from an id: ``actes-de-reunions`` -> ``Actes de reunions``."""
    text = (content_id or "").replace("-", " ").replace("_", " ").strip()
    return text[:1].upper() + text[1:]


def drop_empty_attendees(item):
    """Remove blank entries from an Event's ``attendees``.

    uLearn5 kept a trailing ``""`` from its textarea widget; in plone.app.event
    each attendee is a required ``TextLine``, so one blank entry made the whole
    item fail to deserialize (enginyersbcn ``viatge-a-croacia``).
    """
    attendees = item.get("attendees")
    if isinstance(attendees, (list, tuple)):
        item["attendees"] = [
            a for a in attendees if not isinstance(a, str) or a.strip()
        ]
    return item


# map old to new views
VIEW_MAPPING = {}

PORTAL_TYPE_MAPPING = {
    "Topic": "Collection",
    "Window": "Document",
}

REVIEW_STATE_MAPPING = {}

TFE_STATE_MAPPING = []

VERSIONED_TYPES = [
    "Document",
    "News Item",
    "Event",
    "Link",
]

IMPORTED_TYPES = [
    "ContentPanels",
    "Banner",
    "packet",
    "Window",
    "Folder",
    "Document",
    "Event",
    "File",
    "Image",
    "Link",
    "News Item",
    "Discussion Item",
    "Topic",
    "Collection",
    "EasyForm",
    "ulearn.community",
    "ulearn.banner",
    "ulearn.video",
    "ulearn.video_embed",
    "BannerContainer",
    "BannerItem",
    "LIF",
    "LRF",
    "Logos_Container",
    "Logos_Footer",
    "privateFolder",
    "AppFile",
    "AppImage",
    "Interaccio",
    "Services",
    "Flash_informativo",
    "Link_Communities",
    "Event_Communities",
]

ALLOWED_TYPES = [
    "Folder",
    "Document",
    "Event",
    "File",
    "Image",
    "Link",
    "News Item",
    "Discussion Item",
    "Topic",
    "Collection",
    "EasyForm",
    "ulearn.community",
    "ulearn.banner",
    "ulearn.video",
    "ulearn.video_embed",
    "BannerContainer",
    "BannerItem",
    "LIF",
    "LRF",
    "Logos_Container",
    "Logos_Footer",
    "privateFolder",
    "AppFile",
    "AppImage",
    "Interaccio",
    "ulearn.affiliate",
    "CholPeptide",
    "CholPeptideShipment",
    "EntrapmentEfficiencyDeterminationTechnique",
    "GLA",
    "GLAShipment",
    "Ingredient",
    "InnactiveIngredient",
    "Nanoformula",
    "NanoformulaShipment",
    "Operator",
    "ReactorReference",
    "ResearchGroup",
    "Services",
    "Flash_informativo",
    "Link_Communities",
    "Event_Communities",
]

CUSTOMVIEWFIELDS_MAPPING = {
    "warnings": None,
}

ANNOTATIONS_KEY = "exportimport.annotations"

# Choice fields bound to catalog vocabularies: REST deserialize validates against
# terms that may not exist yet during bulk import. Stash and setattr after create.
DEFERRED_FIELDS_KEY = "exportimportulearn.deferred_fields"

NANOMOL_DEFERRED_FIELDS = {
    "NanoformulaShipment": ("sponsor_address", "recipient_address"),
    "CholPeptideShipment": ("sponsor_address", "recipient_address"),
    "GLAShipment": ("sponsor_address", "recipient_address"),
    "Nanoformula": (
        "reactor_reference",
        "diafiltration_process",
        "operator",
        "final_physical_form",
        "api_loading",
        "gla",
        "cholpeptide",
        "entrapment_technique",
        "addressee",
        "innactive_ingredients",
        "ingredients",
    ),
    "CholPeptide": ("operator", "ingredients", "addressee"),
    "GLA": (
        "preparation_method",
        "operator",
        "physical_form",
        "ingredients",
        "addressee",
    ),
}

# Blanquerna: typeService is bound to the services_catalog_blanquerna soup,
# empty until the catalog is synced from the Blanquerna API. faculty and
# collective are required in ushare6 but some exported items have them empty.
BLANQUERNA_DEFERRED_FIELDS = {
    "Services": ("typeService",),
    "News Item": ("faculty", "collective"),
    "Event": ("faculty", "collective"),
    "Link": ("collective",),
}

DEFERRED_VOCABULARY_FIELDS = dict(NANOMOL_DEFERRED_FIELDS)
DEFERRED_VOCABULARY_FIELDS.update(BLANQUERNA_DEFERRED_FIELDS)

IMPORT_PAYLOAD_SKIP_KEYS = frozenset(
    {
        "@id",
        "@type",
        "parent",
        "UID",
        "id",
        "review_state",
        "workflow_history",
        "exportimport.constrains",
        "exportimport.versions",
        ANNOTATIONS_KEY,
        DEFERRED_FIELDS_KEY,
        "favoritedBy",
        "factory_kwargs",
        "is_folderish",
        "layout",
        "modified",
        "created",
        "modification_date",
        "creation_date",
        "allow_discussion",
        "exclude_from_nav",
        "comments",
        "creators",
        "contributors",
        "effective",
        "expires",
        "subject",
        "language",
        "relatedItems",
        "nextPreviousEnabled",
        "slblocks",
        "slblocks_layout",
        "version",
        "changeNote",
    }
)

# uLearn5 multi-site exports use /{mount}/{site_id}/… in @id paths (e.g. /22/enginyersbcn/).
# collective.exportimport only strips the Zope mountpoint and would create a spurious
# ``enginyersbcn`` folder under the destination Plone site.
#
# Configure per migration (no hardcoded client):
#   ULEARN_LEGACY_MOUNTPOINT  e.g. 16 or 22 (optional if auto-detect works)
#   ULEARN_LEGACY_SITE_ID     e.g. nanomol (defaults: registry domain, CLIENT env)
# Auto-detect: first path like /16/nanomol/… in the export when mount is unset.


class CustomImportContent(ImportContent):

    DROP_PATHS = []

    DROP_UIDS = []

    def __call__(
        self,
        jsonfile=None,
        return_json=False,
        limit=None,
        server_file=None,
        iterator=None,
        server_directory=False,
    ):
        request = self.request
        self.limit = limit
        self.commit = int(request["commit"]) if request.get("commit") else None
        self.import_to_current_folder = request.get("import_to_current_folder", False)

        self.handle_existing_content = int(request.get("handle_existing_content", 2))
        self.handle_existing_content_options = (
            ("0", _("Skip: Don't import at all")),
            ("1", _("Replace: Delete item and create new")),
            ("2", _("Update: Reuse and only overwrite imported data")),
            ("3", _("Ignore: Create with a new id")),
        )
        self.import_old_revisions = request.get("import_old_revisions", False)

        if not self.request.form.get("form.submitted", False):
            return self.template()

        owned_max_skip = False
        if not max_sync_suppressed():
            set_max_sync_suppressed(request, True)
            owned_max_skip = True
            logger.info(
                "import_content: MAX community sync disabled (use changeurlcommunities "
                "after import to rewrite Mongo context URLs)."
            )

        try:
            return self._run_import_content(
                request,
                jsonfile=jsonfile,
                return_json=return_json,
                server_file=server_file,
                iterator=iterator,
                server_directory=server_directory,
            )
        finally:
            if owned_max_skip:
                set_max_sync_suppressed(request, False)

    def _run_import_content(
        self,
        request,
        *,
        jsonfile=None,
        return_json=False,
        server_file=None,
        iterator=None,
        server_directory=False,
    ):
        # If we open a server file, we should close it at the end.
        close_file = False
        status = "success"
        msg = ""
        if server_file and jsonfile:
            # This is an error.  But when you upload 10 GB AND select a server file,
            # it is a pity when you would have to upload again.
            api.portal.show_message(
                _(u"json file was uploaded, so the selected server file was ignored."),
                request=self.request,
                type="warn",
            )
            server_file = None
            status = "error"
        if server_file and not jsonfile:
            if server_file in self.server_files:
                for path in self.import_paths:
                    full_path = os.path.join(path, server_file)
                    if os.path.exists(full_path):
                        logger.info("Using server file %s", full_path)
                        # Open the file in binary mode and use it as jsonfile.
                        jsonfile = open(full_path, "rb")
                        close_file = True
                        break
            else:
                msg = _("File '{}' not found on server.").format(server_file)
                api.portal.show_message(msg, request=self.request, type="warn")
                server_file = None
                status = "error"
        if jsonfile:
            self.portal = api.portal.get()
            try:
                if isinstance(jsonfile, str):
                    return_json = True
                    data = ijson.items(jsonfile, "item")
                elif isinstance(jsonfile, FileUpload) or hasattr(jsonfile, "read"):
                    data = ijson.items(jsonfile, "item")
                else:
                    raise RuntimeError("Data is neither text, file nor upload.")
            except Exception as e:
                logger.error(str(e))
                status = "error"
                msg = str(e)
                api.portal.show_message(
                    _(u"Exception during upload: {}").format(e),
                    request=self.request,
                )
            else:
                self.start()
                msg = self.do_import(data)
                api.portal.show_message(msg, self.request)

        if close_file:
            jsonfile.close()

        if not jsonfile and iterator:
            self.start()
            msg = self.do_import(iterator)
            api.portal.show_message(msg, self.request)

        if server_directory:
            self.start()
            msg = self.do_import(filesystem_walker(server_directory))
            api.portal.show_message(msg, self.request)

        self.finish()

        if return_json:
            msg = {"state": status, "msg": msg}
            return json.dumps(msg)
        return self.template()

    def _try_detect_legacy_segments(self, path_parts):
        if getattr(self, "_detected_legacy_segments", None):
            return
        if len(path_parts) < 2 or not str(path_parts[0]).isdigit():
            return
        mount, site_id = str(path_parts[0]), str(path_parts[1])
        self._detected_legacy_segments = (mount, site_id)
        logger.info(
            "Auto-detected uLearn export path prefix /%s/%s/ "
            "(override with ULEARN_LEGACY_MOUNTPOINT / ULEARN_LEGACY_SITE_ID)",
            mount,
            site_id,
        )

    def _legacy_site_segments(self):
        mount = (os.environ.get("ULEARN_LEGACY_MOUNTPOINT") or "").strip()
        site_id = (os.environ.get("ULEARN_LEGACY_SITE_ID") or "").strip()
        if not site_id:
            try:
                site_id = (
                    api.portal.get_registry_record(
                        "ushare6_core.controlpanel.max.IMaxUISettings.domain"
                    )
                    or ""
                ).strip()
            except Exception:
                site_id = ""
        if not site_id:
            site_id = (os.environ.get("CLIENT") or "").strip().lower()
        detected = getattr(self, "_detected_legacy_segments", None)
        if detected:
            d_mount, d_site = detected
            if not mount:
                mount = d_mount
            if not site_id:
                site_id = d_site
        return mount, site_id

    def _strip_legacy_path_segments(self, path_parts):
        """Remove uLearn mountpoint + legacy site id from a URL path segment list."""
        parts = list(path_parts)
        if not (os.environ.get("ULEARN_LEGACY_MOUNTPOINT") or "").strip():
            self._try_detect_legacy_segments(parts)
        mount, site_id = self._legacy_site_segments()
        if mount and parts and parts[0] == mount:
            parts = parts[1:]
        if site_id and parts and parts[0] == site_id:
            parts = parts[1:]
        return parts

    def _rewrite_legacy_url(self, url):
        """Map ``…/22/enginyersbcn/foo`` to ``{portal}/foo`` for local import."""
        if not url:
            return url
        url = unquote(url)
        parsed = urlparse(url)
        path_parts = [segment for segment in parsed.path.split("/") if segment]
        path_parts = self._strip_legacy_path_segments(path_parts)
        portal = getattr(self, "portal", None) or api.portal.get()
        portal_url = portal.absolute_url().rstrip("/")
        suffix = "/" + "/".join(path_parts) if path_parts else ""
        return f"{portal_url}{suffix}"

    def _rewrite_item_legacy_urls(self, item):
        if item.get("@id"):
            item["@id"] = self._rewrite_legacy_url(item["@id"])
        parent = item.get("parent")
        if parent and parent.get("@id"):
            parent["@id"] = self._rewrite_legacy_url(parent["@id"])
        return item

    def create_container(self, item):
        """Create container for item.

        See remarks in get_parent_as_container for some corner cases.
        """
        folder = self.context
        parent_url = unquote(item["parent"]["@id"])
        parent_url_parsed = urlparse(parent_url)
        # Get the path part, split it, remove the always empty first element.
        parent_path = parent_url_parsed.path.split("/")[1:]
        if (
            len(parent_url_parsed.netloc.split(":")) > 1
            or parent_url_parsed.netloc == "nohost"
        ):
            # For example localhost:8080, or nohost when running tests.
            # First element will then be a Plone Site id.
            # Get rid of it.
            parent_path = parent_path[1:]

        parent_path = self._strip_legacy_path_segments(parent_path)
        if not parent_path:
            portal = getattr(self, "portal", None) or api.portal.get()
            return portal

        # Handle folderish Documents provided by plone.volto
        fti = getUtility(IDexterityFTI, name="Document")
        parent_type = "Document" if fti.klass.endswith(
            "FolderishDocument") else "Folder"
        # create original structure for imported content
        for element in parent_path:
            # Migration genweb
            try:
                if element not in folder:
                    folder = api.content.create(
                        container=folder,
                        type=parent_type,
                        id=element,
                        title=element,
                    )
                    logger.info(u"Created container %s to hold %s",
                                folder.absolute_url(), item["@id"])
                else:
                    folder = folder[element]
            except:
                logger.error(u"NOT Created container %s to hold %s",
                             folder.absolute_url(), item["@id"])

        return folder

    def global_obj_hook(self, obj, item):
        self._restore_readonly_fields(obj, item)
        item = self.import_annotations(obj, item)
        self._apply_deferred_fields(obj, item)
        self._import_preview_image(obj, item)
        self._restore_parent_title(obj, item)
        self._import_favorites(obj, item)
        return item

    def _restore_readonly_fields(self, obj, item):
        """Set the exported value of schema fields declared ``readonly=True``.

        The plone.restapi deserializer skips readonly fields, so e.g. the
        ``title`` of GLA / Nanoformula / CholPeptide (``readonly=True`` in their
        schema) would stay empty whenever the item deserializes without errors.
        Only plain values of fields that are still empty are restored.
        """
        for schema in iterSchemata(obj):
            for name, field in getFields(schema).items():
                if not field.readonly or name not in item:
                    continue
                if name in IMPORT_PAYLOAD_SKIP_KEYS or name.startswith("@"):
                    continue
                value = item[name]
                if not isinstance(value, (str, int, float)) or isinstance(value, bool):
                    continue
                if value == "" or getattr(aq_base(obj), name, None):
                    continue
                try:
                    setattr(obj, name, value)
                except Exception:
                    logger.warning(
                        "Could not restore readonly field %s on %s",
                        name,
                        item.get("@id"),
                        exc_info=True,
                    )

    def _import_favorites(self, obj, item):
        """Restore the users who starred a community (``_favoritedBy``).

        uLearn5 keeps them as a plain attribute that the exporter emits as
        ``favoritedBy``; the same attribute drives ``scope=userfav``.
        """
        usernames = item.get("favoritedBy")
        if obj.portal_type != COMMUNITY_PORTAL_TYPE or not usernames:
            return
        favorite = IFavorite(obj)
        for username in usernames:
            favorite.add(username)

    def _restore_parent_title(self, obj, item):
        """Set the parent's title from the ``parent`` summary exported with ``item``.

        uLearn5 exports Folders without their schema fields, but each child
        carries its parent's real title and description.
        """
        summary = item.get("parent") or {}
        title = (summary.get("title") or "").strip()
        parent = aq_parent(obj)
        if not title or parent is None or IPloneSiteRoot.providedBy(parent):
            return
        parent_id = (summary.get("@id") or "").rstrip("/").rsplit("/", 1)[-1]
        if parent.getId() != parent_id:
            return
        # Only replace placeholders: empty, the bare id (create_container) or
        # the id-derived fallback (global_dict_hook)
        current = (parent.title or "").strip()
        if current not in ("", parent.getId(), fallback_title(parent.getId())):
            return
        parent.title = title
        if not (parent.description or "").strip() and summary.get("description"):
            parent.description = summary["description"]

    def _import_preview_image(self, obj, item):
        """Keep the exported lead image, which the Volto News Item has no field for."""
        try:
            import_preview_image(obj, item)
        except Exception:
            logger.warning(
                "Could not import lead image of %s %s",
                item.get("@type"),
                item.get("@id"),
                exc_info=True,
            )

    def _defer_nanomol_vocabulary_fields(self, item):
        portal_type = fix_portal_type(item.get("@type", ""))
        field_names = DEFERRED_VOCABULARY_FIELDS.get(portal_type)
        if not field_names:
            return item
        deferred = dict(item.get(DEFERRED_FIELDS_KEY, {}))
        for name in field_names:
            if name not in item:
                continue
            value = item.pop(name)
            if value is None or value == "":
                continue
            deferred[name] = value
        if deferred:
            item[DEFERRED_FIELDS_KEY] = deferred
        return item

    def _apply_deferred_fields(self, obj, item):
        deferred = item.pop(DEFERRED_FIELDS_KEY, None)
        if not deferred:
            return
        for name, value in deferred.items():
            try:
                setattr(obj, name, coerce_exported_value(obj, name, value))
            except Exception:
                logger.warning(
                    "Could not set deferred field %s on %s",
                    name,
                    item.get("@id"),
                    exc_info=True,
                )

    def _try_set_image_from_item(self, obj, item):
        image = item.get("image")
        if not isinstance(image, dict):
            return False
        data = image.get("data")
        if data is None:
            return False
        from plone.namedfile.file import NamedBlobImage

        filename = image.get("filename") or image.get("content-type") or "image"
        try:
            if image.get("encoding") == "base64":
                data = base64.b64decode(data)
            obj.image = NamedBlobImage(data=data, filename=filename)
            return True
        except Exception:
            logger.warning(
                "Could not set image blob on %s %s",
                item.get("@type"),
                item.get("@id"),
                exc_info=True,
            )
            return False

    def _apply_item_payload_direct(self, obj, item):
        """Set exported fields without REST validation (import recovery)."""
        for key, value in item.items():
            if key in IMPORT_PAYLOAD_SKIP_KEYS or key.startswith("@"):
                continue
            if key in ("image", "file", "financial_entity") and isinstance(value, dict):
                continue
            value = coerce_exported_value(obj, key, value)
            if is_exported_blob(value):
                # file/image dict (e.g. thumbnail_image): a raw dict is not a
                # NamedBlob and would corrupt the field
                continue
            try:
                setattr(obj, key, value)
            except Exception:
                continue
        self._try_set_image_from_item(obj, item)

    def _recover_deserialize_failure(self, obj, item, error):
        err = str(error)
        portal_type = fix_portal_type(item.get("@type", ""))
        if portal_type in NANOMOL_DEFERRED_FIELDS or "Constraint not satisfied" in err:
            logger.warning(
                "Deserialize failed for %s %s — applying exported fields directly: %s",
                item.get("@type"),
                item.get("@id"),
                err,
            )
            self._defer_nanomol_vocabulary_fields(item)
            self._apply_item_payload_direct(obj, item)
            self._apply_deferred_fields(obj, item)
            return
        if "image" in err.lower() or item.get("@type") in ("Image", "ulearn.banner"):
            if self._try_set_image_from_item(obj, item):
                logger.warning(
                    "Recovered image for %s %s after: %s",
                    item.get("@type"),
                    item.get("@id"),
                    err,
                )
                return
        logger.error("Deserialize failure: %s", err)

    # @ram.cache(lambda *args: time() // (24 * 60 * 60))
    # def dict_hook_tfe_offer(self, item):
    #     from genweb6.tfemarket.utils import genwebTfemarketConfig
    #     tfe_tool = genwebTfemarketConfig()
    #     titulacions = []
    #     for item in tfe_tool.titulacions_table:
    #         titulacions.append(item['codi_mec'])
    #     if tfe_tool.topics:
    #         topics = tfe_tool.topics.split("\r\n")
    #     else:
    #         topics = []
    #     if tfe_tool.tags:
    #         tags = tfe_tool.tags.split("\r\n")
    #     else:
    #         tags = []
    #     logger.info(f"Titulacions {titulacions}.")
    #     logger.info(f"Topics {topics}.")
    #     logger.info(f"Tags {tags}.")
    #     return titulacions, topics, tags

    def global_obj_hook_before_deserializing(self, obj, item):
        """Hook to modify the created obj before deserializing the data.
        Example that applies marker-interfaces:

        for iface_name in item.pop("marker_interfaces", []):
            iface = resolveDottedName(iface_name)
            if not iface.providedBy(obj):
                alsoProvides(obj, iface)
        return obj, item
        """
        # Community ACL is applied in handle_new_object after UID / gwuuid exist.

        # if item['@type'] == 'genweb.tfemarket.offer':
        #     titulacions, topics, tags = self.dict_hook_tfe_offer(item)

        #     remove_degree = []
        #     for value in item['degree']:
        #         if value not in titulacions:
        #             remove_degree.append(value)
        #     for value in remove_degree:
        #         item['degree'].remove(value)
        #         logger.info(f"Remove degree {value}.")

        #     remove_tags = []
        #     for value in item['keys']:
        #         if value not in tags:
        #             remove_tags.append(value)
        #     for value in remove_tags:
        #         item['keys'].remove(value)
        #         logger.info(f"Remove keys {value}.")

        # if item['@type'] == 'serveitic':
        #     allfacetes = ['ambit', 'tipologia', 'ubicacio', 'ca_faceta_1',
        #                   'ca_faceta_2', 'ca_faceta_3', 'ca_faceta_4', 'ca_faceta_5',
        #                   'ca_faceta_6', 'ca_faceta_7', 'ca_faceta_8', 'es_faceta_1',
        #                   'es_faceta_2', 'es_faceta_3', 'es_faceta_4', 'es_faceta_5',
        #                   'es_faceta_6', 'es_faceta_7', 'es_faceta_8', 'en_faceta_1',
        #                   'en_faceta_2', 'en_faceta_3', 'en_faceta_4', 'en_faceta_5',
        #                   'en_faceta_6', 'en_faceta_7', 'en_faceta_8']

        #     for faceta in allfacetes:
        #         values_remove = []
        #         if item[faceta] != None:
        #             for value in item[faceta]:
        #                 if value in FACETES_MAPPING:
        #                     values_remove.append(value)
        #                     item[faceta].append(FACETES_MAPPING[value])
        #             facetes_correctas = set(item[faceta]) - set(values_remove)
        #             item[faceta] = list(facetes_correctas)
        #             for value in item[faceta]:
        #                 if value in FACETES_MAPPING:
        #                     values_remove.append(value)
        #                     item[faceta].append(FACETES_MAPPING[value])
        #             facetes_correctas = set(item[faceta]) - set(values_remove)
        #             item[faceta] = list(facetes_correctas)

        return obj, item

    def import_annotations(self, obj, item):
        annotations = IAnnotations(obj)
        for key in item.get(ANNOTATIONS_KEY, []):
            annotations[key] = item[ANNOTATIONS_KEY][key]
        return item

    def set_uuid(self, item, obj):
        uuid = item.get("UID")
        if '-ca' in uuid or '-es' in uuid or '-en' in uuid:
            uuid = '-'.join(uuid.split('-')[:-1])
        if not uuid:
            return obj.UID()
        if not self.update_existing and api.content.find(UID=uuid):
            # this should only happen if you run import multiple times
            # without updating existing content
            uuid = obj.UID()
            logger.info(
                "UID {} of {} already in use by {}. Using {}".format(
                    item["UID"],
                    item["@id"],
                    api.content.get(UID=item["UID"]).absolute_url(),
                    uuid,
                ),
            )
        else:
            setattr(obj, "_plone.uuid", uuid)
            obj.reindexObject(idxs=["UID"])
        return uuid

    def global_dict_hook(self, item):
        # _createObjectByType runs outside the per-item try in
        # import_new_content: an unknown type would abort the whole import.
        portal_type = PORTAL_TYPE_MAPPING.get(item["@type"], item["@type"])
        if api.portal.get_tool("portal_types").getTypeInfo(portal_type) is None:
            logger.warning(
                "Skipping %s %s: type not installed", item["@type"], item["@id"]
            )
            return
        item = self._rewrite_item_legacy_urls(item)

        # update constraints
        if item.get("exportimport.constrains"):
            types_fixed = []
            for portal_type in item["exportimport.constrains"]["locally_allowed_types"]:
                if portal_type in PORTAL_TYPE_MAPPING:
                    types_fixed.append(PORTAL_TYPE_MAPPING[portal_type])
                elif portal_type in ALLOWED_TYPES:
                    types_fixed.append(portal_type)
            item["exportimport.constrains"]["locally_allowed_types"] = list(
                set(types_fixed))

            types_fixed = []
            for portal_type in item["exportimport.constrains"][
                    "immediately_addable_types"]:
                if portal_type in PORTAL_TYPE_MAPPING:
                    types_fixed.append(PORTAL_TYPE_MAPPING[portal_type])
                elif portal_type in ALLOWED_TYPES:
                    types_fixed.append(portal_type)
            item["exportimport.constrains"]["immediately_addable_types"] = list(
                set(types_fixed))

        # Layouts...
        if item.get("layout") in VIEW_MAPPING:
            new_view = VIEW_MAPPING[item["layout"]]
            if new_view:
                item["layout"] = new_view
            else:
                # drop unsupported views
                item.pop("layout")

        # Workflows...
        if item.get("review_state") in REVIEW_STATE_MAPPING:
            item["review_state"] = REVIEW_STATE_MAPPING[item["review_state"]]

        item = self._defer_nanomol_vocabulary_fields(item)

        # # Expires before effective
        effective = item.get('effective', None)
        expires = item.get('expires', None)
        if effective and expires and expires <= effective:
            item.pop('expires')

        # # drop empty creator
        item["creators"] = [i for i in item.get("creators", []) if i]
        item = drop_empty_attendees(item)

        # uLearn5 exports Folders without title: provisional one from the id,
        # replaced by the real title when a child arrives (_restore_parent_title)
        if item.get("@type") == "Folder" and not item.get("title"):
            item["title"] = fallback_title(item.get("id"))

        return item

    def dict_hook_topic(self, item):
        item["@type"] = "Collection"
        if item["parent"]["@type"] == "Topic":
            logger.info(f"Skipping Subtopic {item['@id']}.")
            return

        old_fields = item.get("customViewFields", [])
        fixed_fields = []
        for field in old_fields:
            if field in CUSTOMVIEWFIELDS_MAPPING:
                if CUSTOMVIEWFIELDS_MAPPING.get(field):
                    fixed_fields.append(CUSTOMVIEWFIELDS_MAPPING.get(field))
            else:
                fixed_fields.append(field)
        if fixed_fields:
            item["customViewFields"] = fixed_fields
        try:
            item["query"] = fix_collection_query(item.pop("query", []), item)
        except:
            logger.info(f"Drop collection: {item['@id']}")
            return

        if not item["query"]:
            logger.info(f"Create collection without query: {item['@id']}")

        return item

    def dict_hook_window(self, item):
        # Migrar los contenidos Products.windowZ a un Iframe dentro de una página
        if item["@type"] == "Window":
            item["@type"] = "Document"
            remoteURL = item["remoteUrl"].replace('http://', 'https://')
            if item["page_height"] != '' or item["page_width"] != '':
                item["text"] = '<iframe loading="lazy" height="' + item["page_height"] + \
                    '" width="' + item["page_width"] + '" src=' + remoteURL + '></iframe>'
            else:
                item["text"] = '<div class="responsive-iframe-container"><iframe class="responsive-iframe" loading="lazy" src=' + remoteURL + '></iframe></div>'
            item.pop('layout', None)

        return item

    def dict_hook_collection(self, item):
        old_fields = item.get("customViewFields", [])
        fixed_fields = []
        for field in old_fields:
            if field in CUSTOMVIEWFIELDS_MAPPING:
                if CUSTOMVIEWFIELDS_MAPPING.get(field):
                    fixed_fields.append(CUSTOMVIEWFIELDS_MAPPING.get(field))
            else:
                fixed_fields.append(field)
        if fixed_fields:
            item["customViewFields"] = fixed_fields
        try:
            item["query"] = fix_collection_query(item.pop("query", []), item)
        except:
            logger.info(f"Drop collection: {item['@id']}")
            return

        if not item["query"]:
            logger.info(f"Drop collection without query: {item['@id']}")
            return

        return item

    def import_new_content(self, data):  # noqa: C901
        added = []

        if getattr(data, "len", None):
            logger.info(u"Importing {} items".format(len(data)))
        else:
            logger.info(u"Importing data")
        for index, item in enumerate(data, start=1):
            if self.limit and len(added) >= self.limit:
                break

            uuid = item.get("UID")
            if uuid and uuid in self.DROP_UIDS:
                continue

            if not self.must_process(item["@id"]):
                continue

            if not index % 100:
                logger.info("Imported {} items...".format(index))
                transaction.savepoint()

            new_id = unquote(item["@id"]).split("/")[-1]
            if new_id != item["id"]:
                logger.info(
                    u"Conflicting ids in url ({}) and id ({}). Using {}".format(
                        new_id, item["id"], new_id
                    )
                )
                item["id"] = new_id

            self.safe_portal_type = fix_portal_type(item["@type"])
            item = self.handle_broken(item)
            if not item:
                continue
            item = self.handle_dropped(item)
            if not item:
                continue
            item = self.global_dict_hook(item)
            if not item:
                continue

            # portal_type might change during a hook
            self.safe_portal_type = fix_portal_type(item["@type"])
            item = self.custom_dict_hook(item)
            if not item:
                continue

            self.safe_portal_type = fix_portal_type(item["@type"])
            container = self.handle_container(item)

            if not container:
                logger.warning(
                    u"No container (parent was {}) found for {} {}".format(
                        item["parent"]["@type"], item["@type"], item["@id"]
                    )
                )
                continue

            if not getattr(aq_base(container), "isPrincipiaFolderish", False):
                logger.warning(
                    u"Container {} for {} is not folderish".format(
                        container.absolute_url(), item["@id"]
                    )
                )
                continue

            factory_kwargs = item.get("factory_kwargs", {})

            # Handle existing content
            self.update_existing = False
            if item["id"] in container:
                if self.handle_existing_content == 0:
                    # Skip
                    logger.info(
                        u"{} ({}) already exists. Skipping it.".format(
                            item["id"], item["@id"]
                        )
                    )
                    continue

                elif self.handle_existing_content == 1:
                    # Replace content before creating it new
                    logger.info(
                        u"{} ({}) already exists. Replacing it.".format(
                            item["id"], item["@id"]
                        )
                    )
                    api.content.delete(container[item["id"]], check_linkintegrity=False)

                elif self.handle_existing_content == 2:
                    # Update existing item
                    logger.info(
                        u"{} ({}) already exists. Updating it.".format(
                            item["id"], item["@id"]
                        )
                    )
                    self.update_existing = True
                    new = container[item["id"]]

                else:
                    # Create with new id. Speed up by using random id.
                    duplicate = item["id"]
                    item["id"] = "{}-{}".format(item["id"], random.randint(1000, 9999))
                    logger.info(
                        u"{} ({}) already exists. Created as {}".format(
                            duplicate, item["@id"], item["id"]
                        )
                    )

            if self.import_old_revisions and item.get("exportimport.versions"):
                # TODO: refactor into import_item to prevent duplicattion
                new = self.import_versions(container, item, index)
                if new:
                    added.append(new.absolute_url())
                if self.commit and not len(added) % self.commit:
                    self.commit_hook(added, index)
                continue

            if not self.update_existing:
                # create without checking constrains and permissions
                new = _createObjectByType(
                    item["@type"], container, item["id"], **factory_kwargs
                )

            try:
                new = self.handle_new_object(item, index, new)

                added.append(new.absolute_url())

                if self.commit and not len(added) % self.commit:
                    self.commit_hook(added, index)
            except Exception as e:
                item_id = item['@id'].split('/')[-1]
                # Genweb6 comentamos que no borre el item asi no borra imagen rota
                # container.manage_delObjects(item_id)
                logger.warning(e)
                logger.warning(
                    "Didn't add %s %s", item["@type"],
                    item["@id"],
                    exc_info=True)
                continue

        return added

    def handle_new_object(self, item, index, new):
        new, item = self.global_obj_hook_before_deserializing(new, item)

        # import using plone.restapi deserializers
        deserializer = getMultiAdapter((new, self.request), IDeserializeFromJson)
        self.request["BODY"] = json.dumps(item)
        try:
            try:
                new = deserializer(validate_all=False, data=item)
            except TypeError as error:
                if 'unexpected keyword argument' in str(error):
                    self.request["BODY"] = json.dumps(item)
                    new = deserializer(validate_all=False)
                else:
                    raise error
        except Exception as e:
            # Ulearn añadimos titulo aunque no tenga
            if str(e) == "[{'message': 'Required input is missing.', 'field': 'title', 'error': 'ValidationError'}]":
                new.title = item["id"]
                logger.warning(
                    "Required input is missing - Cannot title %s", item["@id"])
            elif "{'message': 'Object is of wrong type.', 'field': 'mails_users_community_black_lists', 'error': 'ValidationError'}" in str(e):
                new.mails_users_community_black_lists = item["mails_users_community_black_lists"]
            elif "{'message': 'Constraint not satisfied', 'field': 'offer_type', 'error': 'ValidationError'}" in str(e):
                new.offer_type = item["offer_type"]
            elif "{'message': 'Constraint not satisfied', 'field': 'modality', 'error': 'ValidationError'}" in str(e):
                new.modality = item["modality"]
            elif "{'message': 'Constraint not satisfied', 'field': 'carrec', 'error': 'ValidationError'}" in str(e):
                new.carrec = item["carrec"]
            elif "{'message': 'Constraint not satisfied', 'field': 'title', 'error': 'ValidationError'}" in str(e):
                new.title = item["title"]
            elif "{'message': 'Constraint not satisfied', 'field': 'estat', 'error': 'ValidationError'}" in str(e):
                new.estat = item["estat"]
            elif "{'message': 'Constraint not satisfied', 'field': 'institution_type', 'error': 'ValidationError'}" in str(e):
                new.institution_type = item["institution_type"]
            elif "[{'message': 'Constraint not satisfied', 'field': 'type_codirector', 'error': 'ValidationError'}]" in str(e):
                logger.error("TODO ERROR type_codirector: %s review_state %s",
                             item["id"], item["review_state"])

                # Como ahora trato el error ya no hace falta pero si he migrado algun TFE antes de controlar esto puedo mirar si hay cosas mal

                # # Cargar los datos existentes del archivo
                # try:
                #     with open('output.json', 'r') as f:
                #         data = json.load(f)
                # except FileNotFoundError:
                #     data = []

                # data.append(
                #     dict(
                #         id=item["id"],
                #         review_state=item["review_state"],
                #         workflow_history=item["workflow_history"]))

                # # Escribir la lista actualizada en el archivo
                # with open('output.json', 'w') as f:
                #     json.dump(data, f)

                # logger.error("TODO ERROR TFE_STATE: %s ", json.dumps(TFE_STATE_MAPPING))
                new.type_codirector = item["type_codirector"]
            elif (
                "Constraint not satisfied', 'field': 'sponsor_address'" in str(e)
                or "Constraint not satisfied', 'field': 'recipient_address'" in str(e)
            ):
                for field in ("sponsor_address", "recipient_address"):
                    if field in item:
                        setattr(
                            new, field, coerce_exported_value(new, field, item[field])
                        )
            else:
                self._recover_deserialize_failure(new, item, e)

        # Blobs can be exported as only a path in the blob storage.
        # It seems difficult to dynamically use a different deserializer,
        # based on whether or not there is a blob_path somewhere in the item.
        # So handle this case with a separate method.
        self.import_blob_paths(new, item)
        self.import_constrains(new, item)

        uuid = self.set_uuid(item, new)

        if fix_portal_type(item.get("@type")) == "ulearn.community" and item.get("acl"):
            apply_community_acl_from_export(new, item)

        if uuid != item.get("UID"):
            # Happens only when we import content that doesn't have a UID
            # for instance when importing from non Plone systems.
            logger.info(
                "Created new UID for item %s with type %s.",
                item["@id"],
                item["@type"]
            )
            item["UID"] = uuid

        self.global_obj_hook(new, item)
        self.custom_obj_hook(new, item)

        # Try to set the original review_state
        self.import_review_state(new, item)

        # Import workflow_history last to drop entries created during import
        self.import_workflow_history(new, item)

        # Set modification and creation-date as a custom attribute as last step.
        # These are reused and dropped in ResetModifiedAndCreatedDate
        modified = item.get("modified", item.get("modification_date", None))
        if modified:
            modification_date = DateTime(dateutil.parser.parse(modified))
            new.modification_date = modification_date
            new.aq_base.modification_date_migrated = modification_date
        created = item.get("created", item.get("creation_date", None))
        if created:
            creation_date = DateTime(dateutil.parser.parse(created))
            new.creation_date = creation_date
            new.aq_base.creation_date_migrated = creation_date
        logger.info(
            "Created item #{}: {} {}".format(
                index, item["@type"], new.absolute_url()
            )
        )
        return new


def fix_collection_query(query, item):
    fixed_query = []

    indexes_to_fix = [
        u'portal_type',
        u'review_state',
        u'Creator'
    ]

    indexes_to_fix_subject = [
        u'Subject'
    ]

    operator_mapping = {
        "plone.app.querystring.operation.selection.is":
        "plone.app.querystring.operation.selection.any",
        # old -> new
        "plone.app.querystring.operation.string.is":
        "plone.app.querystring.operation.selection.any",
    }

    operator_mapping_or = {
        # old -> new
        u"plone.app.querystring.operation.selection.is":
            u"plone.app.querystring.operation.selection.any",
        u"plone.app.querystring.operation.string.is":
            u"plone.app.querystring.operation.selection.any",
    }

    operator_mapping_and = {
        # old -> new
        u"plone.app.querystring.operation.selection.is":
            u"plone.app.querystring.operation.selection.all",
        u"plone.app.querystring.operation.string.is":
            u"plone.app.querystring.operation.selection.all",
    }

    for crit in query:
        if crit["i"] == "portal_type" and len(crit["v"]) > 30:
            # Criterion is all types
            continue

        if crit["o"].endswith("relativePath") and crit["v"] == "..":
            # relativePath no longer accepts ..
            crit["v"] = "..::1"

        if crit["i"] in indexes_to_fix:
            for old_operator, new_operator in operator_mapping.items():
                if crit["o"] == old_operator:
                    crit["o"] = new_operator

        if crit["i"] in indexes_to_fix_subject:
            if item["logical_op"] == "or":
                for old_operator, new_operator in operator_mapping_or.items():
                    if crit["o"] == old_operator:
                        crit["o"] = new_operator
            if item["logical_op"] == "and":
                for old_operator, new_operator in operator_mapping_and.items():
                    if crit["o"] == old_operator:
                        crit["o"] = new_operator

        if crit["i"] == "portal_type":
            # Some types may have changed their names
            fixed_types = []
            for portal_type in crit["v"]:
                fixed_type = PORTAL_TYPE_MAPPING.get(portal_type, portal_type)
                fixed_types.append(fixed_type)
            crit["v"] = list(set(fixed_types))

        if crit["i"] == "review_state":
            # Review states may have changed their names
            fixed_states = []
            for review_state in crit["v"]:
                fixed_state = REVIEW_STATE_MAPPING.get(review_state, review_state)
                fixed_states.append(fixed_state)
            crit["v"] = list(set(fixed_states))

        if crit["o"] == "plone.app.querystring.operation.string.currentUser":
            crit["v"] = ""

        fixed_query.append(crit)

    return fixed_query


# No lo utilizo son ejemplos de Philip Bauer
#     def start(self):
#         self.items_without_parent = []
#         portal_types = api.portal.get_tool("portal_types")
#         for portal_type in VERSIONED_TYPES:
#             fti = portal_types.get(portal_type)
#             behaviors = list(fti.behaviors)
#             if 'plone.versioning' in behaviors:
#                 logger.info(f"Disable versioning for {portal_type}")
#                 behaviors.remove('plone.versioning')
#             fti.behaviors = behaviors

#     def finish(self):
#         # export content without parents
#         if self.items_without_parent:
#             data = json.dumps(self.items_without_parent, sort_keys=True, indent=4)
#             number = len(self.items_without_parent)
#             cfg = getConfiguration()
#             filename = 'content_without_parent.json'
#             filepath = os.path.join(cfg.clienthome, filename)
#             with open(filepath, 'w') as f:
#                 f.write(data)
#             msg = u"Saved {} items without parent to {}".format(number, filepath)
#             logger.info(msg)
#             api.portal.show_message(msg, self.request)

#     def commit_hook(self, added, index):
#         msg = u"Committing after {} created items...".format(len(added))
#         logger.info(msg)
#         transaction.get().note(msg)
#         transaction.commit()
#         if self.items_without_parent:
#             data = json.dumps(self.items_without_parent, sort_keys=True, indent=4)
#             number = len(self.items_without_parent)
#             cfg = getConfiguration()
#             filename = f'content_without_parent_{index}.json'
#             filepath = os.path.join(cfg.clienthome, filename)
#             with open(filepath, 'w') as f:
#                 f.write(data)
#             msg = u"Saved {} items without parent to {}".format(number, filepath)
#             logger.info(msg)

#     def create_container(self, item):
#         """Override create_container to never create parents"""
#         # Indead of creating a folder we save all items where this happens in a new json-file
#         self.items_without_parent.append(item)

#     def dict_hook_folder(self, item):
#         return item

#     def dict_hook_event(self, item):
#         # drop empty strings as event_url
#         if item.get("event_url", None) == "":
#             item.pop("event_url")
#         return item
