#!/usr/bin/env python3
"""
paperless_to_gramps.py

Syncs Paperless-ngx documents into Gramps Web as Media objects. 

Idempotent via a Paperless custom field that stores the Gramps ID
assigned to each synced document. Documents with that field are skipped.

Use:
    python paperless_to_gramps.py                # run
    python paperless_to_gramps.py --dry-run      # preview 
    python paperless_to_gramps.py --config path  # custom config
"""

import argparse
import csv
import hashlib
import json
import logging
import os
import secrets
import string
import sys
from datetime import datetime

import requests
import yaml

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("paperless_to_gramps")

# Populated by run_sync when running with --single-doc-id + --json-output.
# Keys: paperless_id, gramps_id, gramps_handle, gramps_url, status, warnings.
_JSON_RESULT: dict | None = None


# ---------------------------------------------------------------------------
# Load vars from config
# ---------------------------------------------------------------------------

def load_config(path: str) -> dict:
    with open(path) as f:
        return yaml.safe_load(f)


# ---------------------------------------------------------------------------
# Paperless-ngx
# ---------------------------------------------------------------------------

class PaperlessClient:
    def __init__(self, base_url: str, api_token: str, gramps_id_field_id: int):
        self.base_url = base_url.rstrip("/")
        self.gramps_id_field_id = gramps_id_field_id
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Token {api_token}",
            "Accept": "application/json",
        })

    def _get_paginated(self, url: str, params: dict = None) -> list:
        """Return all results"""
        results = []
        while url:
            resp = self.session.get(url, params=params)
            resp.raise_for_status()
            data = resp.json()
            results.extend(data.get("results", []))
            url = data.get("next")
            params = None  # params are baked into the 'next' URL
        return results

    def resolve_tag_ids(self, tag_names: list[str]) -> dict[str, int]:
        """Look up numeric tag IDs"""
        tag_map = {}
        for name in tag_names:
            resp = self.session.get(
                f"{self.base_url}/api/tags/",
                params={"name__iexact": name},
            )
            resp.raise_for_status()
            results = resp.json().get("results", [])
            if not results:
                log.warning("Tag '%s' not found in Paperless -- skipping", name)
                continue
            tag_map[name] = results[0]["id"]
            log.info("Resolved tag '%s' <-> ID %d", name, tag_map[name])
        return tag_map

    def get_tagged_documents(self, tag_ids: list[int]) -> list[dict]:
        """Fetch all docs with any given tags."""
        if not tag_ids:
            return []
        id_str = ",".join(str(t) for t in tag_ids)
        return self._get_paginated(
            f"{self.base_url}/api/documents/",
            params={"tags__id__in": id_str},
        )

    def get_documents_by_tag_id(self, tag_id: int) -> list[dict]:
        """Fetch all documents that have a specific tag ID."""
        return self._get_paginated(
            f"{self.base_url}/api/documents/",
            params={"tags__id": tag_id},
        )

    def get_gramps_id(self, doc: dict) -> str | None:
        """Extract the gramps_id custom field value if it exists."""
        for cf in doc.get("custom_fields", []):
            if cf["field"] == self.gramps_id_field_id:
                val = cf.get("value")
                if val and str(val).strip():
                    return str(val).strip()
        return None

    def get_document_metadata(self, doc_id: int) -> dict:
        """Fetch document metadata (checksums, file info)."""
        resp = self.session.get(f"{self.base_url}/api/documents/{doc_id}/metadata/")
        resp.raise_for_status()
        return resp.json()

    def resolve_custom_field_options(self, field_id: int) -> dict[str, str]:
        """Return {option_id: label} for a select custom field.

        Paperless stores select values as the option's stable id string, not
        the label. We resolve both directions once at startup so a label rename
        in Paperless doesn't silently break date routing.
        """
        resp = self.session.get(f"{self.base_url}/api/custom_fields/{field_id}/")
        resp.raise_for_status()
        data = resp.json()
        opts = data.get("extra_data", {}).get("select_options") or []
        return {o["id"]: o["label"] for o in opts if "id" in o and "label" in o}

    @staticmethod
    def get_custom_field_value(doc: dict, field_id: int) -> str | None:
        """Return raw value of a custom field on a doc (option id for selects)."""
        for cf in doc.get("custom_fields", []):
            if cf["field"] == field_id:
                val = cf.get("value")
                if val is None or (isinstance(val, str) and not val.strip()):
                    return None
                return val
        return None

    def write_back_fields(self, doc_id: int, doc: dict, gramps_id: str, gramps_url_field_id: int) -> None:
        """Write gramps_id and gramps_url back to Paperless"""
        existing = list(doc.get("custom_fields", []))
        updates = {
            self.gramps_id_field_id: gramps_id,
            gramps_url_field_id: f"https://gda.petermgrund.com/media/{gramps_id}",
        }
        # Update existing or append new ones
        seen = set()
        for cf in existing:
            if cf["field"] in updates:
                cf["value"] = updates[cf["field"]]
                seen.add(cf["field"])
        for field_id, value in updates.items():
            if field_id not in seen:
                existing.append({"field": field_id, "value": value})
        resp = self.session.patch(
            f"{self.base_url}/api/documents/{doc_id}/",
            json={"custom_fields": existing},
        )
        resp.raise_for_status()


# ---------------------------------------------------------------------------
# Gramps Web
# ---------------------------------------------------------------------------

class GrampsClient:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})

    def authenticate(self, username: str, password: str) -> None:
        """Obtain token"""
        resp = self.session.post(
            f"{self.base_url}/token/",
            json={"username": username, "password": password},
        )
        resp.raise_for_status()
        data = resp.json()
        token = data.get("access_token") or data.get("access")
        if not token:
            raise RuntimeError(
                f"Could not get token: {data}"
            )
        self.session.headers.update({"Authorization": f"Bearer {token}"})
        log.info("Authenticated with Gramps")

    def get_existing_gramps_ids(self) -> set[str]:
        """Fetch existing media gramps_ids"""
        all_ids = set()
        page = 1
        page_size = 200
        while True:
            resp = self.session.get(
                f"{self.base_url}/media/",
                params={"keys": "gramps_id", "pagesize": page_size, "page": page},
            )
            resp.raise_for_status()
            items = resp.json()
            if not items or not isinstance(items, list):
                break
            for m in items:
                gid = m.get("gramps_id")
                if gid:
                    all_ids.add(gid)
            if len(items) < page_size:
                break
            page += 1
        return all_ids

    def create_media(self, media_obj: dict) -> dict:
        """Create a new media object"""
        resp = self.session.post(
            f"{self.base_url}/objects",
            json=[media_obj],
            headers={"Content-Type": "application/json"},
        )
        resp.raise_for_status()
        return resp.json()

    def get_media_by_gramps_id(self, gramps_id: str) -> dict | None:
        """Fetch single media object"""
        resp = self.session.get(
            f"{self.base_url}/media/",
            params={"gramps_id": gramps_id},
        )
        resp.raise_for_status()
        items = resp.json()
        if items and isinstance(items, list):
            for m in items:
                if m.get("gramps_id") == gramps_id:
                    return m
        return None

    def create_note(self, note_obj: dict) -> dict:
        """Create a new note object"""
        resp = self.session.post(
            f"{self.base_url}/objects",
            json=[note_obj],
            headers={"Content-Type": "application/json"},
        )
        resp.raise_for_status()
        return resp.json()

    def update_note(self, handle: str, note_obj: dict) -> dict:
        """Update existing note"""
        resp = self.session.put(
            f"{self.base_url}/notes/{handle}",
            json=note_obj,
            headers={"Content-Type": "application/json"},
        )
        resp.raise_for_status()
        return resp.json()

    def update_media(self, handle: str, media_obj: dict) -> dict:
        """Update existing media object"""
        resp = self.session.put(
            f"{self.base_url}/media/{handle}",
            json=media_obj,
            headers={"Content-Type": "application/json"},
        )
        resp.raise_for_status()
        return resp.json()

    def get_media_backlinks(self, handle: str) -> dict:
        """Get all objects referencing a media object, keyed by type."""
        resp = self.session.get(
            f"{self.base_url}/media/{handle}",
            params={"backlinks": "true"},
        )
        resp.raise_for_status()
        data = resp.json()
        return data.get("backlinks", {})

    def get_object(self, obj_type: str, handle: str) -> dict:
        """Fetch a Gramps object by type and handle."""
        resp = self.session.get(f"{self.base_url}/{obj_type}/{handle}")
        resp.raise_for_status()
        return resp.json()

    def update_object(self, obj_type: str, handle: str, obj: dict) -> dict:
        """Update a Gramps object by type and handle."""
        resp = self.session.put(
            f"{self.base_url}/{obj_type}/{handle}",
            json=obj,
            headers={"Content-Type": "application/json"},
        )
        resp.raise_for_status()
        return resp.json()

    def get_media_handle_for_gramps_id(self, gramps_id: str) -> str | None:
        """Find the handle of the media object with the given gramps_id."""
        resp = self.session.get(
            f"{self.base_url}/media/",
            params={"gramps_id": gramps_id},
        )
        resp.raise_for_status()
        rows = resp.json()
        if not rows:
            return None
        return rows[0].get("handle")

    def get_tag_handle(self, name: str) -> str | None:
        """Return the handle of a Gramps tag by name, or None if it doesn't exist."""
        resp = self.session.get(
            f"{self.base_url}/tags/",
            params={"keys": "handle,name"},
        )
        resp.raise_for_status()
        for t in resp.json() or []:
            if t.get("name") == name:
                return t.get("handle")
        return None


# ---------------------------------------------------------------------------
# ID gen
# ---------------------------------------------------------------------------

CHARSET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"

def generate_gramps_id(existing: set[str], length: int = 6) -> str:
    """Generate new random ID"""
    for _ in range(1000):
        candidate = "".join(secrets.choice(CHARSET) for _ in range(length))
        if candidate not in existing:
            existing.add(candidate)
            return candidate
    raise RuntimeError("Failed to generate gramps_id. Something is seriously wrong!")


def generate_handle() -> str:
    """Generate 16-char alphanumeric handle, only for Gramps internal use"""
    return "".join(secrets.choice(CHARSET) for _ in range(16))


# ---------------------------------------------------------------------------
# Gramps Date / routing constants
# ---------------------------------------------------------------------------

# Gramps Date modifier values (see gen.lib.date.Date)
GRAMPS_DATE_MOD_REGULAR = 0
GRAMPS_DATE_MOD_BEFORE = 1
GRAMPS_DATE_MOD_AFTER = 2
GRAMPS_DATE_MOD_ABOUT = 3
GRAMPS_DATE_MOD_RANGE = 4
GRAMPS_DATE_MOD_SPAN = 5

# Gramps Date quality values
GRAMPS_DATE_QUAL_REGULAR = 0
GRAMPS_DATE_QUAL_ESTIMATED = 1
GRAMPS_DATE_QUAL_CALCULATED = 2

# Paperless Date qualifier labels (custom field 20)
QUAL_EXACT = "Exact"
QUAL_CIRCA = "Circa"
QUAL_BEFORE = "Before"
QUAL_AFTER = "After"
QUAL_YEAR = "Year only"
QUAL_DECADE = "Decade only"
QUAL_TO_FROM = "To/from"

# Gramps tag name that opts a Media object out of Paperless→Gramps title sync
SKIP_TITLE_SYNC_TAG = "skip-title-sync"


# ---------------------------------------------------------------------------
# Sync logic
# ---------------------------------------------------------------------------

MINT_CSV = "minted.csv"
MINT_FIELDS = ["gramps_id", "minted_at", "paperless_id", "title"]

def _append_mint_record(gramps_id: str, paperless_id: int, title: str) -> None:
    """Append row to CSV log"""
    file_exists = os.path.isfile(MINT_CSV)
    with open(MINT_CSV, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=MINT_FIELDS)
        if not file_exists:
            writer.writeheader()
        writer.writerow({
            "gramps_id": gramps_id,
            "minted_at": datetime.utcnow().isoformat(timespec="seconds"),
            "paperless_id": paperless_id,
            "title": title,
        })


# ---------------------------------------------------------------------------
# Date / title sync helpers
# ---------------------------------------------------------------------------

def build_gramps_date_from_paperless(
    doc: dict, qualifier_label: str | None,
) -> dict | None:
    """Build a Gramps Date dict from doc['created'] + Paperless qualifier label.

    Modeled after immich_to_gramps.build_gramps_date(). Returns None when:
      - 'created' is missing or unparseable
      - qualifier is 'To/from' (logged; range needs a second date Paperless lacks)
      - qualifier is unset (date sync is opt-in per doc -- the qualifier IS the
        per-doc enable switch, parallel to immich's Sync/Date tag)
    """
    if not qualifier_label:
        return None

    created = doc.get("created") or doc.get("created_date")
    if not created:
        return None
    try:
        dt = datetime.fromisoformat(str(created))
    except (ValueError, TypeError):
        return None

    if qualifier_label == QUAL_TO_FROM:
        log.warning(
            "Paperless #%d '%s': Date qualifier 'To/from' has no Gramps equivalent "
            "without an end date -- skipping date sync",
            doc.get("id", 0), doc.get("title", "?"),
        )
        return None

    day, month, year = dt.day, dt.month, dt.year
    modifier = GRAMPS_DATE_MOD_REGULAR
    quality = GRAMPS_DATE_QUAL_REGULAR

    if qualifier_label == QUAL_EXACT:
        pass
    elif qualifier_label == QUAL_CIRCA:
        modifier = GRAMPS_DATE_MOD_ABOUT
    elif qualifier_label == QUAL_BEFORE:
        modifier = GRAMPS_DATE_MOD_BEFORE
    elif qualifier_label == QUAL_AFTER:
        modifier = GRAMPS_DATE_MOD_AFTER
    elif qualifier_label == QUAL_YEAR:
        day, month = 0, 0
    elif qualifier_label == QUAL_DECADE:
        day, month = 0, 0
        year = (year // 10) * 10
        quality = GRAMPS_DATE_QUAL_ESTIMATED
    else:
        log.warning(
            "Paperless #%d '%s': unknown Date qualifier '%s' -- skipping",
            doc.get("id", 0), doc.get("title", "?"), qualifier_label,
        )
        return None

    return {
        "_class": "Date",
        "dateval": [day, month, year, False],
        "modifier": modifier,
        "quality": quality,
        "text": "",
    }


def format_gramps_date(date_obj: dict | None) -> str:
    """Human-readable rendering of a Gramps Date dict for logs."""
    if not date_obj:
        return "(none)"
    dv = date_obj.get("dateval") or []
    if len(dv) < 3:
        return "(none)"
    day, month, year = dv[0], dv[1], dv[2]
    if year == 0 and month == 0 and day == 0:
        return "(none)"
    if day == 0 and month == 0:
        date_str = f"{year}"
    elif day == 0:
        date_str = f"{year}-{month:02d}"
    else:
        date_str = f"{year}-{month:02d}-{day:02d}"
    mod_prefix = {1: "Before ", 2: "After ", 3: "About ",
                  4: "Range ", 5: "Span "}.get(date_obj.get("modifier", 0), "")
    qual_prefix = {1: "Est. ", 2: "Calc. "}.get(date_obj.get("quality", 0), "")
    return f"{qual_prefix}{mod_prefix}{date_str}"


def dates_equal(a: dict | None, b: dict | None) -> bool:
    """True iff two Gramps Date dicts have the same dateval/modifier/quality."""
    if not a and not b:
        return True
    if not a or not b:
        return False
    return (
        (a.get("dateval") or []) == (b.get("dateval") or [])
        and a.get("modifier", 0) == b.get("modifier", 0)
        and a.get("quality", 0) == b.get("quality", 0)
    )


def run_sync(
    config: dict, dry_run: bool = False, single_doc_id: int | None = None,
) -> tuple[PaperlessClient, GrampsClient, dict, list]:
    pc_cfg = config["paperless"]
    gr_cfg = config["gramps"]

    paperless = PaperlessClient(
        base_url=pc_cfg["base_url"],
        api_token=pc_cfg["api_token"],
        gramps_id_field_id=pc_cfg["gramps_id_field_id"],
    )
    log.info("Authenticated with Paperless")
    gramps = GrampsClient(base_url=gr_cfg["base_url"])

    # --- Authenticate Gramps ---
    gramps.authenticate(gr_cfg["username"], gr_cfg["password"])

    # --- Resolve tag IDs ---
    tag_map = paperless.resolve_tag_ids(pc_cfg["sync_tags"])
    if not tag_map:
        log.error("No sync tags found on your Paperless server ... nothing to do!")
        return paperless, gramps, {}, []

    # --- Get tagged files from paperless ---
    tag_ids = list(tag_map.values())
    documents = paperless.get_tagged_documents(tag_ids)
    if single_doc_id is not None:
        documents = [d for d in documents if d["id"] == single_doc_id]
        log.info("--single-doc-id %d -> %d doc(s) match", single_doc_id, len(documents))
    log.info("Found %d files with sync tags", len(documents))

    if not documents:
        return paperless, gramps, tag_map, []

    # --- Load existing Gramps IDs for collision avoidance ---
    existing_ids = gramps.get_existing_gramps_ids()
    log.info("Found %d existing media objects in Gramps with appropriate IDs", len(existing_ids))

    # --- Load transcription state for status display ---
    tx_tag_id = config.get("transcription", {}).get("tag_id")
    tx_tracking = _load_transcription_tracking() if tx_tag_id else {}

    # --- Process each document ---
    global _JSON_RESULT
    log.info("--- Media sync start ---")
    synced = 0
    skipped = 0
    errors = 0

    for doc in documents:
        doc_id = doc["id"]
        title = doc.get("title", f"Untitled (Paperless #{doc_id})")
        has_tx_tag = tx_tag_id and tx_tag_id in doc.get("tags", [])

        # Check if already synced
        existing_gid = paperless.get_gramps_id(doc)
        if existing_gid:
            tx_status = ""
            if has_tx_tag:
                tx_status = " +transcript" if str(doc_id) in tx_tracking else " +transcript(pending)"
            log.info(
                "SKIP  Paperless #%d '%s' (%s%s)",
                doc_id, title, existing_gid, tx_status,
            )
            if single_doc_id is not None and doc["id"] == single_doc_id:
                try:
                    handle = gramps.get_media_handle_for_gramps_id(existing_gid)
                except Exception:
                    handle = None
                _JSON_RESULT = {
                    "paperless_id": doc["id"],
                    "gramps_id": existing_gid,
                    "gramps_handle": handle,
                    "gramps_url": None,
                    "status": "skipped_already_synced",
                    "warnings": [],
                }
            skipped += 1
            continue

        # Generate unique gramps_id and handle
        gramps_id = generate_gramps_id(existing_ids)
        handle = generate_handle()

        # Paperless's on-disk filename may differ from the upload name
        # (e.g. .jpeg uploads land as .jpg). Ask Paperless for the truth.
        try:
            metadata = paperless.get_document_metadata(doc_id)
        except requests.HTTPError as e:
            log.error("FAIL  Paperless #%d '%s': metadata fetch failed: %s", doc_id, title, e)
            errors += 1
            continue
        gramps_path = f"paperless/{metadata['media_filename']}"

        # Public URL for the Paperless document details page
        paperless_public_url = pc_cfg.get("public_url", pc_cfg["base_url"]).rstrip("/")
        details_url = f"{paperless_public_url}/documents/{doc_id}/details"

        # Build Gramps Media object
        media_obj = {
            "_class": "Media",
            "handle": handle,
            "gramps_id": gramps_id,
            "desc": title,
            "path": gramps_path,
            "mime": doc.get("mime_type", "application/octet-stream"),
            "private": False,
            "change": int(datetime.utcnow().timestamp()),
            "attribute_list": [
                {
                    "_class": "Attribute",
                    "type": "Paperless URL",
                    "value": details_url,
                    "private": False,
                    "citation_list": [],
                    "note_list": [],
                },
                {
                    "_class": "Attribute",
                    "type": "Paperless ID",
                    "value": str(doc_id),
                    "private": False,
                    "citation_list": [],
                    "note_list": [],
                },
            ],
        }

        if dry_run:
            tx_note = " +transcript" if has_tx_tag else ""
            log.info(
                "DRY   Would create Media '%s' (Paperless #%d <-> Gramps %s%s)",
                title, doc_id, gramps_id, tx_note,
            )
            synced += 1
            continue

        # Create in Gramps
        try:
            gramps.create_media(media_obj)
        except requests.HTTPError as e:
            log.error(
                "FAIL  Paperless #%d '%s': Gramps API returned %s",
                doc_id, title, e.response.status_code if e.response else str(e),
            )
            if e.response is not None:
                log.error("       Response: %s", e.response.text[:500])
            if single_doc_id is not None and doc["id"] == single_doc_id:
                _JSON_RESULT = {
                    "paperless_id": doc["id"],
                    "gramps_id": None,
                    "gramps_handle": None,
                    "gramps_url": None,
                    "status": "error",
                    "warnings": [str(e)],
                }
            errors += 1
            continue

        # Write gramps_id back to Paperless for idempotency tracking
        try:
            paperless.write_back_fields(doc_id, doc, gramps_id, pc_cfg["gramps_url_field_id"])
            # Mirror the write-back into the in-memory doc so subsequent phases
            # (sync_dates_and_titles) recognize this doc as already-synced.
            cfs = list(doc.get("custom_fields", []))
            saw_gid = False
            for cf in cfs:
                if cf["field"] == pc_cfg["gramps_id_field_id"]:
                    cf["value"] = gramps_id
                    saw_gid = True
                    break
            if not saw_gid:
                cfs.append({"field": pc_cfg["gramps_id_field_id"], "value": gramps_id})
            doc["custom_fields"] = cfs
        except requests.HTTPError as e:
            log.error(
                "WARN  Created Media in Gramps for #%d but failed to write "
                "gramps_id back to Paperless: %s",
                doc_id, e,
            )
            # Don't count as error -- the Gramps side succeeded.
            # Next run will skip this doc only if the write-back succeeded,
            # so it may create a duplicate. Log loudly.

        _append_mint_record(gramps_id, doc_id, title)
        if single_doc_id is not None and doc["id"] == single_doc_id:
            # Best-effort lookup of handle; we already have gramps_id.
            try:
                handle = gramps.get_media_handle_for_gramps_id(gramps_id)
            except Exception:
                handle = None
            gramps_url = config.get("paperless", {}).get("public_url", "") and \
                         f"{config['paperless'].get('public_url', '')}/?doc={doc['id']}"
            _JSON_RESULT = {
                "paperless_id": doc["id"],
                "gramps_id": gramps_id,
                "gramps_handle": handle,
                "gramps_url": gramps_url,
                "status": "ok",
                "warnings": [],
            }
        tx_note = " +transcript" if has_tx_tag else ""
        log.info(
            "OK    Paperless #%d '%s' <-> Gramps %s%s",
            doc_id, title, gramps_id, tx_note,
        )
        synced += 1

    # --- Summary ---
    log.info(
        "--- Media sync done. Synced: %d | Skipped: %d | Errors: %d ---",
        synced, skipped, errors,
    )

    return paperless, gramps, tag_map, documents


# ---------------------------------------------------------------------------
# Version sync
# ---------------------------------------------------------------------------

VERSION_TRACKING_FILE = "versions.json"

# Gramps object types that can have media_list with rect annotations
BACKLINK_OBJ_TYPES = {
    "person": "people",
    "family": "families",
    "event": "events",
    "citation": "citations",
    "source": "sources",
    "place": "places",
}


def _load_version_tracking() -> dict:
    """Load the version tracking file. Returns {paperless_id_str: {...}}."""
    if os.path.isfile(VERSION_TRACKING_FILE):
        with open(VERSION_TRACKING_FILE) as f:
            return json.load(f)
    return {}


def _save_version_tracking(data: dict) -> None:
    """Save the version tracking file."""
    with open(VERSION_TRACKING_FILE, "w") as f:
        json.dump(data, f, indent=2)


def _clear_face_rects(
    gramps: 'GrampsClient',
    media_handle: str,
    dry_run: bool = False,
) -> int:
    """Clear rect annotations on all objects referencing a media handle.

    Returns the number of rects cleared.
    """
    backlinks = gramps.get_media_backlinks(media_handle)
    cleared = 0

    for bl_type, api_path in BACKLINK_OBJ_TYPES.items():
        handles = backlinks.get(bl_type, [])
        for obj_handle in handles:
            obj = gramps.get_object(api_path, obj_handle)
            media_list = obj.get("media_list", [])
            modified = False
            for mref in media_list:
                if mref.get("ref") == media_handle and mref.get("rect"):
                    if dry_run:
                        cleared += 1
                    else:
                        mref["rect"] = None
                        modified = True
                        cleared += 1
            if modified:
                gramps.update_object(api_path, obj_handle, obj)

    return cleared


def sync_versions(
    config: dict,
    paperless: 'PaperlessClient',
    gramps: 'GrampsClient',
    tag_map: dict[str, int],
    documents: list[dict],
    dry_run: bool = False,
    single_doc_id: int | None = None,
) -> None:
    """Check for new document versions and update Gramps media accordingly.

    For each already-synced document:
    - Fetch checksum from Paperless metadata endpoint
    - Compare against stored checksum in versions.json
    - If changed: update Gramps media path/mime if needed
    - If img-tagged: clear face rects (new version may have different dimensions)
    """
    log.info("--- Version sync start ---")

    if single_doc_id is not None:
        documents = [d for d in documents if d["id"] == single_doc_id]

    tracking = _load_version_tracking()
    img_tag_id = tag_map.get("img")

    updated = 0
    skipped = 0
    errors = 0
    baselined = 0

    for doc in documents:
        doc_id = doc["id"]
        doc_id_str = str(doc_id)
        title = doc.get("title", f"Untitled (Paperless #{doc_id})")

        # Only process already-synced documents
        gramps_id = paperless.get_gramps_id(doc)
        if not gramps_id:
            continue

        # Fetch current checksum from Paperless
        try:
            metadata = paperless.get_document_metadata(doc_id)
        except requests.HTTPError as e:
            log.error(
                "FAIL  Version check for Paperless #%d '%s': %s",
                doc_id, title, e,
            )
            errors += 1
            continue

        current_checksum = metadata.get("original_checksum", "")

        tracked = tracking.get(doc_id_str)
        if not tracked:
            # First time seeing this doc in version tracking -- baseline it
            if dry_run:
                log.debug(
                    "BASE  Would baseline Paperless #%d '%s' (%s)",
                    doc_id, title, gramps_id,
                )
            else:
                tracking[doc_id_str] = {
                    "checksum": current_checksum,
                    "gramps_id": gramps_id,
                }
            baselined += 1
            continue

        stored_checksum = tracked.get("checksum", "")
        if current_checksum == stored_checksum:
            skipped += 1
            continue

        # --- Version has changed! ---
        log.info(
            "VCHG  Paperless #%d '%s' (%s) -- version changed",
            doc_id, title, gramps_id,
        )

        new_path = f"paperless/{metadata['media_filename']}"
        new_mime = doc.get("mime_type", "application/octet-stream")

        # Update Gramps media object path/mime
        media = gramps.get_media_by_gramps_id(gramps_id)
        if not media:
            log.error(
                "FAIL  Could not find Gramps media %s for Paperless #%d",
                gramps_id, doc_id,
            )
            errors += 1
            continue

        needs_media_update = (
            media.get("path") != new_path or media.get("mime") != new_mime
        )

        if dry_run:
            if needs_media_update:
                log.info(
                    "DRY   Would update Media %s path/mime for Paperless #%d '%s'",
                    gramps_id, doc_id, title,
                )
        else:
            if needs_media_update:
                media["path"] = new_path
                media["mime"] = new_mime
                media["change"] = int(datetime.utcnow().timestamp())
                gramps.update_media(media["handle"], media)
                log.info(
                    "UPD   Media %s path/mime updated for Paperless #%d '%s'",
                    gramps_id, doc_id, title,
                )

        # Clear face rects on img-tagged documents with version changes
        has_img_tag = img_tag_id and img_tag_id in doc.get("tags", [])
        if has_img_tag:
            if dry_run:
                rects = _clear_face_rects(gramps, media["handle"], dry_run=True)
                if rects:
                    log.info(
                        "DRY   Would clear %d face rect(s) on Media %s",
                        rects, gramps_id,
                    )
            else:
                rects = _clear_face_rects(gramps, media["handle"])
                if rects:
                    log.info(
                        "CLR   Cleared %d face rect(s) on Media %s",
                        rects, gramps_id,
                    )

        # Update tracking
        if not dry_run:
            tracking[doc_id_str] = {
                "checksum": current_checksum,
                "gramps_id": gramps_id,
            }

        updated += 1

    if not dry_run:
        _save_version_tracking(tracking)

    log.info(
        "--- Version sync done. Updated: %d | Skipped: %d | Baselined: %d | Errors: %d ---",
        updated, skipped, baselined, errors,
    )


# ---------------------------------------------------------------------------
# Date / title sync
# ---------------------------------------------------------------------------

def sync_dates_and_titles(
    config: dict,
    paperless: PaperlessClient,
    gramps: GrampsClient,
    documents: list[dict],
    dry_run: bool = False,
    single_doc_id: int | None = None,
) -> None:
    """Refresh Media.date and Media.desc for already-synced docs.

    Mirrors immich_to_gramps.sync_dates_and_places. For each doc that already
    has a gramps_id in Paperless:
      - Title sync: align Media.desc with Paperless title, unless Media has
        the `skip-title-sync` Gramps tag.
      - Date sync (opt-in per doc via the Date qualifier custom field):
        the date is always set on Media.date. The Date meaning field is read
        for log context only.

    Idempotent: no diffs means no writes.
    """
    pc_cfg = config["paperless"]
    q_field_id = pc_cfg.get("date_qualifier_field_id")
    m_field_id = pc_cfg.get("date_meaning_field_id")

    # Resolve select-option label maps once
    q_options: dict[str, str] = {}
    m_options: dict[str, str] = {}
    if q_field_id:
        try:
            q_options = paperless.resolve_custom_field_options(q_field_id)
            log.info("Resolved %d options for Date qualifier field %d",
                     len(q_options), q_field_id)
        except requests.HTTPError as e:
            log.error("Could not resolve Date qualifier field %d options: %s",
                      q_field_id, e)
            q_field_id = None
    if m_field_id:
        try:
            m_options = paperless.resolve_custom_field_options(m_field_id)
            log.info("Resolved %d options for Date meaning field %d",
                     len(m_options), m_field_id)
        except requests.HTTPError as e:
            log.error("Could not resolve Date meaning field %d options: %s",
                      m_field_id, e)
            m_field_id = None

    # Resolve skip-title-sync tag handle (may not exist yet)
    try:
        skip_tag_handle = gramps.get_tag_handle(SKIP_TITLE_SYNC_TAG)
    except requests.HTTPError as e:
        log.warning("Could not look up '%s' tag: %s", SKIP_TITLE_SYNC_TAG, e)
        skip_tag_handle = None
    if skip_tag_handle:
        log.info("Found '%s' tag (handle %s) -- will respect on title sync",
                 SKIP_TITLE_SYNC_TAG, skip_tag_handle)

    log.info("--- Date/title sync start ---")

    if single_doc_id is not None:
        documents = [d for d in documents if d["id"] == single_doc_id]

    titles_updated = 0
    media_dates_updated = 0
    errors = 0

    for doc in documents:
        doc_id = doc["id"]
        title = doc.get("title", f"Untitled (Paperless #{doc_id})")

        gramps_id = paperless.get_gramps_id(doc)
        if not gramps_id:
            # Not yet synced as Media -- nothing to refresh
            continue

        try:
            media = gramps.get_media_by_gramps_id(gramps_id)
        except requests.HTTPError as e:
            log.error(
                "FAIL  Fetch Gramps media %s for Paperless #%d: %s",
                gramps_id, doc_id, e,
            )
            errors += 1
            continue
        if not media:
            log.warning(
                "WARN  No Gramps media for %s (Paperless #%d) -- skipping",
                gramps_id, doc_id,
            )
            continue

        media_dirty = False

        # ---- Title sync ----
        skip_title = bool(
            skip_tag_handle and skip_tag_handle in (media.get("tag_list") or [])
        )
        if not skip_title and media.get("desc") != title:
            old_desc = media.get("desc") or ""
            if dry_run:
                log.info(
                    "DRY   Would update title for Gramps %s: %r -> %r",
                    gramps_id, old_desc, title,
                )
            else:
                media["desc"] = title
                media_dirty = True
                log.info(
                    "OK    Title updated for Gramps %s: %r -> %r",
                    gramps_id, old_desc, title,
                )
            titles_updated += 1

        # ---- Date sync ----
        q_label = m_label = None
        if q_field_id:
            q_val = paperless.get_custom_field_value(doc, q_field_id)
            q_label = q_options.get(q_val) if q_val else None
        if m_field_id:
            m_val = paperless.get_custom_field_value(doc, m_field_id)
            m_label = m_options.get(m_val) if m_val else None

        date_obj = build_gramps_date_from_paperless(doc, q_label)
        # date_obj is None when:
        #   - qualifier unset (per-doc opt-in)
        #   - 'created' missing/unparseable
        #   - qualifier == To/from (warning already logged)
        # In all those cases we leave existing Gramps date alone.

        if date_obj is not None:
            cur_date = media.get("date") or {}
            if not dates_equal(cur_date, date_obj):
                meaning_tag = f" [{m_label}]" if m_label else ""
                if dry_run:
                    log.info(
                        "DRY   Would set Media date for Gramps %s%s: %s -> %s",
                        gramps_id, meaning_tag,
                        format_gramps_date(cur_date),
                        format_gramps_date(date_obj),
                    )
                else:
                    media["date"] = date_obj
                    media_dirty = True
                    log.info(
                        "OK    Media date for Gramps %s%s: %s -> %s",
                        gramps_id, meaning_tag,
                        format_gramps_date(cur_date),
                        format_gramps_date(date_obj),
                    )
                media_dates_updated += 1

        # ---- PUT media once if dirty ----
        if media_dirty and not dry_run:
            try:
                media["change"] = int(datetime.utcnow().timestamp())
                gramps.update_media(media["handle"], media)
            except requests.HTTPError as e:
                log.error(
                    "FAIL  Media update for Gramps %s: %s", gramps_id, e,
                )
                if e.response is not None:
                    log.error("       Response: %s", e.response.text[:500])
                errors += 1

    log.info(
        "--- Date/title sync done. Titles: %d | Media dates: %d | Errors: %d ---",
        titles_updated, media_dates_updated, errors,
    )


# ---------------------------------------------------------------------------
# Transcription sync
# ---------------------------------------------------------------------------

TRANSCRIPTION_TRACKING_FILE = "transcriptions.json"
TRANSLATION_DELIMITER = "======== ENGLISH TRANSLATION ========"


def _load_transcription_tracking() -> dict:
    """Load the transcription tracking file. Returns {paperless_id_str: {...}}."""
    if os.path.isfile(TRANSCRIPTION_TRACKING_FILE):
        with open(TRANSCRIPTION_TRACKING_FILE) as f:
            return json.load(f)
    return {}


def _save_transcription_tracking(data: dict) -> None:
    """Save the transcription tracking file."""
    with open(TRANSCRIPTION_TRACKING_FILE, "w") as f:
        json.dump(data, f, indent=2)


def _content_hash(content: str) -> str:
    """SHA-256 hash of the content string."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _split_transcription(content: str) -> tuple[str, str | None]:
    """Split content at the translation delimiter.

    Returns (transcription_text, translation_text_or_None).
    """
    if TRANSLATION_DELIMITER in content:
        parts = content.split(TRANSLATION_DELIMITER, 1)
        transcription = parts[0].strip()
        translation = parts[1].strip()
        return transcription, translation or None
    return content, None


def _build_note_obj(handle: str, gramps_id: str, text: str, note_type: str) -> dict:
    """Build a Gramps Note object."""
    return {
        "_class": "Note",
        "handle": handle,
        "gramps_id": gramps_id,
        "text": {
            "_class": "StyledText",
            "string": text,
            "tags": [],
        },
        "type": note_type,
        "format": 0,
        "change": int(datetime.utcnow().timestamp()),
        "tag_list": [],
        "private": False,
    }


def sync_transcriptions(
    config: dict,
    paperless: PaperlessClient,
    gramps: GrampsClient,
    dry_run: bool = False,
    force: bool = False,
    single_doc_id: int | None = None,
) -> None:
    """Sync Paperless document content as Gramps Transcription notes.

    Checks all documents with the configured transcription tag. For each:
    - If the document has no gramps_id yet, skip (not synced as media).
    - If new: create a Note and link it to the media object.
    - If content changed: update the existing Note.
    - If the tag is removed from a document, the existing note is NOT deleted.
    """
    tx_cfg = config.get("transcription", {})

    tag_id = tx_cfg.get("tag_id")
    if not tag_id:
        log.info("No transcription tag_id configured -- skipping")
        return

    # Fetch documents with the transcription tag
    documents = paperless.get_documents_by_tag_id(tag_id)
    if single_doc_id is not None:
        documents = [d for d in documents if d["id"] == single_doc_id]
    log.info("--- Transcription sync start: found %d documents with tag %d ---", len(documents), tag_id)
    if force:
        log.info("FORCE mode -- all transcription notes will be re-written")

    if not documents:
        return

    # Load existing tracking data
    tracking = _load_transcription_tracking()

    # Load existing Gramps IDs for note ID generation
    existing_ids = gramps.get_existing_gramps_ids()

    created = 0
    updated = 0
    skipped = 0
    errors = 0

    for doc in documents:
        doc_id = doc["id"]
        doc_id_str = str(doc_id)
        title = doc.get("title", f"Untitled (Paperless #{doc_id})")

        # Check if this document has been synced to Gramps as media
        gramps_id = paperless.get_gramps_id(doc)
        if not gramps_id:
            log.info(
                "SKIP  Paperless #%d '%s' -- not yet synced",
                doc_id, title,
            )
            skipped += 1
            continue

        # Get transcript
        content = doc.get("content", "")
        if not content or not content.strip():
            log.info(
                "SKIP  Paperless #%d '%s' -- no text content",
                doc_id, title,
            )
            skipped += 1
            continue

        content = content.strip()
        c_hash = _content_hash(content)

        # Check tracking is this new or updated?
        tracked = tracking.get(doc_id_str)
        if not force and tracked and tracked.get("content_hash") == c_hash:
            log.info(
                "SKIP  Paperless #%d '%s'",
                doc_id, title,
            )
            skipped += 1
            continue

        is_update = tracked is not None
        tx_text, tl_text = _split_transcription(content)
        has_translation = tl_text is not None
        had_translation = tracked.get("translation_handle") is not None if tracked else False

        if dry_run:
            action = "update" if is_update else "create"
            tx_label = "transcription"
            if has_translation:
                tx_label = "transcription + translation"
            elif had_translation:
                tx_label = "transcription (translation removed)"
            log.info(
                "DRY   Would %s %s note(s) for Paperless #%d '%s' (Gramps %s)",
                action, tx_label, doc_id, title, gramps_id,
            )
            if is_update:
                updated += 1
            else:
                created += 1
            continue

        try:
            # -- Fetch the media object once (needed for linking new notes) --
            media = gramps.get_media_by_gramps_id(gramps_id)
            if not media:
                log.warning(
                    "WARN  Could not find Gramps media %s for Paperless #%d",
                    gramps_id, doc_id,
                )

            if is_update:
                # Update existing transcription note
                note_handle = tracked["note_handle"]
                gramps.update_note(
                    note_handle,
                    _build_note_obj(note_handle, tracked["gramps_note_id"],
                                    tx_text, "Transcription"),
                )
                tracking[doc_id_str]["content_hash"] = c_hash

                if has_translation and had_translation:
                    # Update existing translation note
                    tl_handle = tracked["translation_handle"]
                    gramps.update_note(
                        tl_handle,
                        _build_note_obj(tl_handle, tracked["translation_note_id"],
                                        tl_text, "Translation"),
                    )
                    log.info(
                        "UPD   Paperless #%d '%s' -- transcription + translation updated",
                        doc_id, title,
                    )
                elif has_translation and not had_translation:
                    # Create new translation note
                    tl_handle = generate_handle()
                    tl_gramps_id = "N_" + generate_gramps_id(existing_ids)
                    gramps.create_note(
                        _build_note_obj(tl_handle, tl_gramps_id,
                                        tl_text, "Translation"),
                    )
                    if media:
                        note_list = media.get("note_list", [])
                        if tl_handle not in note_list:
                            note_list.append(tl_handle)
                            media["note_list"] = note_list
                            gramps.update_media(media["handle"], media)
                    tracking[doc_id_str]["translation_handle"] = tl_handle
                    tracking[doc_id_str]["translation_note_id"] = tl_gramps_id
                    log.info(
                        "UPD   Paperless #%d '%s' -- transcription updated, translation created (%s)",
                        doc_id, title, tl_gramps_id,
                    )
                else:
                    log.info(
                        "UPD   Paperless #%d '%s' -- transcription updated",
                        doc_id, title,
                    )
                updated += 1

            else:
                # Create new transcription note
                note_handle = generate_handle()
                note_gramps_id = "N_" + generate_gramps_id(existing_ids)
                gramps.create_note(
                    _build_note_obj(note_handle, note_gramps_id,
                                    tx_text, "Transcription"),
                )

                # Track handles to link to media in one update
                new_handles = [note_handle]

                tracking[doc_id_str] = {
                    "note_handle": note_handle,
                    "gramps_note_id": note_gramps_id,
                    "content_hash": c_hash,
                    "gramps_media_id": gramps_id,
                }

                # Create translation note if delimiter present
                if has_translation:
                    tl_handle = generate_handle()
                    tl_gramps_id = "N_" + generate_gramps_id(existing_ids)
                    gramps.create_note(
                        _build_note_obj(tl_handle, tl_gramps_id,
                                        tl_text, "Translation"),
                    )
                    new_handles.append(tl_handle)
                    tracking[doc_id_str]["translation_handle"] = tl_handle
                    tracking[doc_id_str]["translation_note_id"] = tl_gramps_id

                # Link all new notes to the media object
                if media:
                    note_list = media.get("note_list", [])
                    for h in new_handles:
                        if h not in note_list:
                            note_list.append(h)
                    media["note_list"] = note_list
                    gramps.update_media(media["handle"], media)

                label = "Transcription + Translation" if has_translation else "Transcription"
                log.info(
                    "OK    Paperless #%d '%s' -> %s linked to Media %s",
                    doc_id, title, label, gramps_id,
                )
                created += 1

        except requests.HTTPError as e:
            log.error(
                "FAIL  Paperless #%d '%s': %s",
                doc_id, title, e.response.status_code if e.response else str(e),
            )
            if e.response is not None:
                log.error("       Response: %s", e.response.text[:500])
            errors += 1
            continue

    # Save tracking file
    if not dry_run:
        _save_transcription_tracking(tracking)

    log.info(
        "--- Transcription sync done. Created: %d | Updated: %d | Skipped: %d | Errors: %d ---",
        created, updated, skipped, errors,
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Sync Paperless-ngx documents into Gramps Web as Media objects.",
    )
    parser.add_argument(
        "--config",
        default="config.yaml",
        help="Path to config file (default: config.yaml)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview what would be synced without making changes",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging",
    )
    parser.add_argument(
        "--force-transcriptions",
        action="store_true",
        help="Re-write all transcription notes to Gramps, ignoring stored hashes",
    )
    parser.add_argument(
        "--single-doc-id",
        type=int,
        default=None,
        help="If set, sync only this Paperless document ID. "
             "Version and transcription phases still run but only for this doc.",
    )
    parser.add_argument(
        "--json-output",
        action="store_true",
        help="Emit a single JSON object on stdout at completion. Suppresses normal log output to stderr.",
    )
    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    if args.json_output:
        # Suppress normal logs from going to stdout; route to stderr only.
        for h in logging.getLogger().handlers:
            h.stream = sys.stderr

    try:
        config = load_config(args.config)
    except FileNotFoundError:
        log.error("Config file not found: %s", args.config)
        log.error("Copy config.example.yaml to config.yaml and fill in your values.")
        if args.json_output:
            print(json.dumps({"status": "error", "warnings": ["config not found"]}))
        sys.exit(1)

    paperless, gramps, tag_map, documents = run_sync(
        config, dry_run=args.dry_run, single_doc_id=args.single_doc_id,
    )
    sync_versions(
        config, paperless, gramps, tag_map, documents,
        dry_run=args.dry_run, single_doc_id=args.single_doc_id,
    )
    sync_dates_and_titles(
        config, paperless, gramps, documents,
        dry_run=args.dry_run, single_doc_id=args.single_doc_id,
    )
    sync_transcriptions(
        config, paperless, gramps,
        dry_run=args.dry_run, force=args.force_transcriptions,
        single_doc_id=args.single_doc_id,
    )

    if args.json_output:
        result = _JSON_RESULT or {
            "paperless_id": args.single_doc_id,
            "gramps_id": None,
            "gramps_handle": None,
            "gramps_url": None,
            "status": "not_found",
            "warnings": ["no document matched --single-doc-id"],
        }
        print(json.dumps(result))


if __name__ == "__main__":
    main()
