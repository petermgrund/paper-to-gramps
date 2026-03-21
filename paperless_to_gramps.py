#!/usr/bin/env python3
"""
paperless_to_gramps.py

Syncs Paperless-ngx documents (tagged ancestry-doc or ancestry-img)
into Gramps Web as Media objects. Idempotent -- safe to re-run.

Tracking is done via a Paperless custom field that stores the Gramps ID
assigned to each synced document. Documents with that field already
populated are skipped.

Usage:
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


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def load_config(path: str) -> dict:
    with open(path) as f:
        return yaml.safe_load(f)


# ---------------------------------------------------------------------------
# Paperless-ngx client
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
        """Follow pagination links and return all results."""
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
        """Look up numeric tag IDs by exact name."""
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
            log.info("Resolved tag '%s' -> ID %d", name, tag_map[name])
        return tag_map

    def get_tagged_documents(self, tag_ids: list[int]) -> list[dict]:
        """Fetch all documents that have any of the given tags."""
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

    def write_back_fields(self, doc_id: int, doc: dict, gramps_id: str, gramps_url_field_id: int) -> None:
        """Write gramps_id and gramps_url back to Paperless custom fields,
        preserving all other custom fields."""
        existing = list(doc.get("custom_fields", []))
        updates = {
            self.gramps_id_field_id: gramps_id,
            gramps_url_field_id: f"https://gda.petermgrund.com/media/{gramps_id}",
        }
        # Update existing fields or append new ones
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
# Gramps Web client
# ---------------------------------------------------------------------------

class GrampsClient:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})

    def authenticate(self, username: str, password: str) -> None:
        """Obtain a JWT token via the Gramps token endpoint."""
        resp = self.session.post(
            f"{self.base_url}/token/",
            json={"username": username, "password": password},
        )
        resp.raise_for_status()
        data = resp.json()
        token = data.get("access_token") or data.get("access")
        if not token:
            raise RuntimeError(
                f"Could not extract token from response: {data}"
            )
        self.session.headers.update({"Authorization": f"Bearer {token}"})
        log.info("Authenticated with Gramps Web")

    def get_existing_gramps_ids(self) -> set[str]:
        """Fetch all existing media gramps_ids for collision avoidance."""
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
        """Create a new Media object in Gramps Web via the /objects endpoint."""
        resp = self.session.post(
            f"{self.base_url}/objects",
            json=[media_obj],
            headers={"Content-Type": "application/json"},
        )
        resp.raise_for_status()
        return resp.json()

    def get_media_by_gramps_id(self, gramps_id: str) -> dict | None:
        """Fetch a single media object by its gramps_id."""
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
        """Create a new Note object in Gramps Web."""
        resp = self.session.post(
            f"{self.base_url}/objects",
            json=[note_obj],
            headers={"Content-Type": "application/json"},
        )
        resp.raise_for_status()
        return resp.json()

    def update_note(self, handle: str, note_obj: dict) -> dict:
        """Update an existing Note in Gramps Web."""
        resp = self.session.put(
            f"{self.base_url}/notes/{handle}",
            json=note_obj,
            headers={"Content-Type": "application/json"},
        )
        resp.raise_for_status()
        return resp.json()

    def update_media(self, handle: str, media_obj: dict) -> dict:
        """Update an existing Media object in Gramps Web."""
        resp = self.session.put(
            f"{self.base_url}/media/{handle}",
            json=media_obj,
            headers={"Content-Type": "application/json"},
        )
        resp.raise_for_status()
        return resp.json()


# ---------------------------------------------------------------------------
# ID generation
# ---------------------------------------------------------------------------

# Unambiguous characters: removed 0/O, 1/I/L
CHARSET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def generate_gramps_id(existing: set[str], length: int = 6) -> str:
    """Generate a random ID that does not collide with existing ones."""
    for _ in range(1000):
        candidate = "".join(secrets.choice(CHARSET) for _ in range(length))
        if candidate not in existing:
            existing.add(candidate)
            return candidate
    raise RuntimeError("Failed to generate a unique gramps_id after 1000 attempts")


def generate_handle() -> str:
    """Generate a 16-char alphanumeric handle for Gramps internal use."""
    return "".join(secrets.choice(CHARSET) for _ in range(16))


# ---------------------------------------------------------------------------
# Sync logic
# ---------------------------------------------------------------------------

MINT_CSV = "minted.csv"
MINT_FIELDS = ["gramps_id", "minted_at", "paperless_id", "title"]


def _append_mint_record(gramps_id: str, paperless_id: int, title: str) -> None:
    """Append a row to the minted CSV log."""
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


def run_sync(config: dict, dry_run: bool = False) -> tuple[PaperlessClient, GrampsClient]:
    pc_cfg = config["paperless"]
    gr_cfg = config["gramps"]

    paperless = PaperlessClient(
        base_url=pc_cfg["base_url"],
        api_token=pc_cfg["api_token"],
        gramps_id_field_id=pc_cfg["gramps_id_field_id"],
    )
    gramps = GrampsClient(base_url=gr_cfg["base_url"])

    # --- Authenticate with Gramps Web ---
    gramps.authenticate(gr_cfg["username"], gr_cfg["password"])

    # --- Resolve Paperless tag IDs ---
    tag_map = paperless.resolve_tag_ids(pc_cfg["sync_tags"])
    if not tag_map:
        log.error("No sync tags found in Paperless -- nothing to do")
        return

    # --- Fetch tagged documents ---
    tag_ids = list(tag_map.values())
    documents = paperless.get_tagged_documents(tag_ids)
    log.info("Found %d documents with sync tags", len(documents))

    if not documents:
        return

    # --- Load existing Gramps IDs for collision avoidance ---
    existing_ids = gramps.get_existing_gramps_ids()
    log.info("Loaded %d existing Gramps media IDs", len(existing_ids))

    # --- Process each document ---
    synced = 0
    skipped = 0
    errors = 0

    for doc in documents:
        doc_id = doc["id"]
        title = doc.get("title", f"Untitled (Paperless #{doc_id})")

        # Check if already synced
        existing_gid = paperless.get_gramps_id(doc)
        if existing_gid:
            log.info(
                "SKIP  Paperless #%d '%s' (%s)",
                doc_id, title, existing_gid,
            )
            skipped += 1
            continue

        # Generate unique gramps_id and handle
        gramps_id = generate_gramps_id(existing_ids)
        handle = generate_handle()

        # Build local file path (Paperless originals mounted at /app/media/paperless/)
        # Paperless stores files as zero-padded 7-digit IDs
        file_ext = doc.get("original_file_name", "").rsplit(".", 1)[-1] or "pdf"
        gramps_path = f"paperless/{doc_id:07d}.{file_ext}"

        # Public URL for the Paperless document details page
        paperless_public_url = pc_cfg.get("public_url", pc_cfg["base_url"]).rstrip("/")
        details_url = f"{paperless_public_url}/documents/{doc_id}/details"

        # Build Gramps Media object matching the structure that works in gdam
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
            log.info(
                "DRY   Would create Media '%s' (Paperless #%d -> Gramps %s)",
                title, doc_id, gramps_id,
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
            errors += 1
            continue

        # Write gramps_id back to Paperless for idempotency tracking
        try:
            paperless.write_back_fields(doc_id, doc, gramps_id, pc_cfg["gramps_url_field_id"])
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
        log.info(
            "OK    Paperless #%d '%s' -> Gramps %s",
            doc_id, title, gramps_id,
        )
        synced += 1

    # --- Summary ---
    log.info("---")
    log.info(
        "Done. Synced: %d | Skipped: %d | Errors: %d",
        synced, skipped, errors,
    )

    return paperless, gramps


# ---------------------------------------------------------------------------
# Transcription sync
# ---------------------------------------------------------------------------

TRANSCRIPTION_TRACKING_FILE = "transcriptions.json"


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


def sync_transcriptions(
    config: dict,
    paperless: PaperlessClient,
    gramps: GrampsClient,
    dry_run: bool = False,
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
        log.info("No transcription tag_id configured -- skipping transcription sync")
        return

    # Fetch documents with the transcription tag
    documents = paperless.get_documents_by_tag_id(tag_id)
    log.info("Transcription sync: found %d documents with tag %d", len(documents), tag_id)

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
                "SKIP  Paperless #%d '%s' -- not yet synced to Gramps (no gramps_id)",
                doc_id, title,
            )
            skipped += 1
            continue

        # Get the document content (OCR/text)
        content = doc.get("content", "")
        if not content or not content.strip():
            log.info(
                "SKIP  Paperless #%d '%s' -- no text content available",
                doc_id, title,
            )
            skipped += 1
            continue

        content = content.strip()
        c_hash = _content_hash(content)

        # Check tracking: is this new or updated?
        tracked = tracking.get(doc_id_str)
        if tracked and tracked.get("content_hash") == c_hash:
            log.debug(
                "SKIP  Paperless #%d '%s' -- transcription unchanged",
                doc_id, title,
            )
            skipped += 1
            continue

        is_update = tracked is not None

        if dry_run:
            action = "update" if is_update else "create"
            log.info(
                "DRY   Would %s transcription note for Paperless #%d '%s' (Gramps %s)",
                action, doc_id, title, gramps_id,
            )
            if is_update:
                updated += 1
            else:
                created += 1
            continue

        try:
            if is_update:
                # Update existing note
                note_handle = tracked["note_handle"]
                note_obj = {
                    "_class": "Note",
                    "handle": note_handle,
                    "gramps_id": tracked["gramps_note_id"],
                    "text": {
                        "_class": "StyledText",
                        "string": content,
                        "tags": [],
                    },
                    "type": "Transcription",
                    "format": 0,
                    "change": int(datetime.utcnow().timestamp()),
                    "tag_list": [],
                    "private": False,
                }
                gramps.update_note(note_handle, note_obj)
                tracking[doc_id_str]["content_hash"] = c_hash
                log.info(
                    "UPD   Paperless #%d '%s' -- transcription note updated",
                    doc_id, title,
                )
                updated += 1

            else:
                # Create new note
                note_handle = generate_handle()
                note_gramps_id = "N_" + generate_gramps_id(existing_ids)

                note_obj = {
                    "_class": "Note",
                    "handle": note_handle,
                    "gramps_id": note_gramps_id,
                    "text": {
                        "_class": "StyledText",
                        "string": content,
                        "tags": [],
                    },
                    "type": "Transcription",
                    "format": 0,
                    "change": int(datetime.utcnow().timestamp()),
                    "tag_list": [],
                    "private": False,
                }
                gramps.create_note(note_obj)

                # Link note to the media object
                media = gramps.get_media_by_gramps_id(gramps_id)
                if media:
                    note_list = media.get("note_list", [])
                    if note_handle not in note_list:
                        note_list.append(note_handle)
                        media["note_list"] = note_list
                        gramps.update_media(media["handle"], media)
                else:
                    log.warning(
                        "WARN  Could not find Gramps media %s to link note for Paperless #%d",
                        gramps_id, doc_id,
                    )

                # Save to tracking
                tracking[doc_id_str] = {
                    "note_handle": note_handle,
                    "gramps_note_id": note_gramps_id,
                    "content_hash": c_hash,
                    "gramps_media_id": gramps_id,
                }
                log.info(
                    "OK    Paperless #%d '%s' -> Note %s linked to Media %s",
                    doc_id, title, note_gramps_id, gramps_id,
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

    log.info("---")
    log.info(
        "Transcriptions: Created: %d | Updated: %d | Skipped: %d | Errors: %d",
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
    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    try:
        config = load_config(args.config)
    except FileNotFoundError:
        log.error("Config file not found: %s", args.config)
        log.error("Copy config.example.yaml to config.yaml and fill in your values.")
        sys.exit(1)

    paperless, gramps = run_sync(config, dry_run=args.dry_run)
    sync_transcriptions(config, paperless, gramps, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
