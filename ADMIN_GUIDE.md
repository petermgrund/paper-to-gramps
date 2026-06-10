# paper-to-gramps Admin Guide

A one-way sync from **Paperless-ngx** (document management) to **Gramps Web**
(genealogy). Tagged Paperless documents become Gramps **Media** objects, with
optional **Transcription**/**Translation** notes attached. The script is
idempotent: a custom field on the Paperless side records the assigned Gramps ID
so re-runs skip already-synced documents.

---

## What gets synced

The script runs three phases in order on every invocation:

1. **Media sync** — Paperless documents tagged for sync that don't yet have a
   `gramps_id` are created as new Gramps Media objects. The Gramps ID is
   written back to Paperless so the doc is skipped next time.
2. **Version sync** — For already-synced documents, compares the current
   Paperless `original_checksum` against a stored baseline. If the file
   changed, the Gramps Media `path` and `mime` are refreshed. For images
   (`img` tag), face-rect annotations on backlinks are cleared because the
   new file may have different dimensions.
3. **Transcription sync** — For documents tagged with the transcription tag,
   the Paperless `content` field (OCR or pasted text) is pushed as a Gramps
   `Transcription` Note linked to the Media object. If the content contains
   the delimiter `======== ENGLISH TRANSLATION ========`, the second half is
   pushed as a separate `Translation` Note.

---

## Prerequisites

### On Paperless-ngx

1. **An API token** — Settings → Administration → Auth Tokens.
2. **Two custom fields**, both of type *Text*. Note their numeric IDs (visible
   in the URL when editing, or via `GET /api/custom_fields/`):
   - `gramps_id` — stores the assigned Gramps ID after sync.
   - `gramps_url` — stores the public Gramps Web URL for the asset.
3. **Sync tags** — any tag names you want included (e.g. `doc`, `img`).
   Documents need at least one of these tags to be considered.
4. **Optional transcription tag** — a tag whose ID is set in
   `transcription.tag_id`. Documents with this tag will have their text
   content synced as Gramps notes.

### On Gramps Web

1. A user account with API access.
2. Files referenced from Paperless must be reachable from Gramps. The script
   sets `media.path = paperless/<filename>`; that means Gramps must have its
   media base directory configured so this relative path resolves to the
   actual Paperless storage. The current setup mounts Paperless's
   `originals/` directory into Gramps's media root under a `paperless/`
   subdirectory.

---

## Configuration

Copy `config.example.yaml` to `config.yaml` and fill in:

```yaml
paperless:
  base_url: "http://host:8010"            # internal/private URL the script uses
  api_token: "..."                        # from Paperless admin
  public_url: "https://docs.example.com"  # public URL embedded in Gramps attributes
  sync_tags: ["doc", "img"]               # tag names to include
  gramps_id_field_id: 12                  # custom field numeric IDs
  gramps_url_field_id: 14

gramps:
  base_url: "http://host:81/api"
  username: "peter"
  password: "..."

transcription:
  tag_id: 43   # numeric ID; null/omit to disable transcription phase
```

`config.yaml` is gitignored — keep credentials out of version control.

---

## Running

```bash
# install deps once
pip install -r requirements.txt

# normal run
python paperless_to_gramps.py

# preview without writing anything
python paperless_to_gramps.py --dry-run

# debug logging
python paperless_to_gramps.py --verbose

# re-write all transcription notes (ignores stored content hashes)
python paperless_to_gramps.py --force-transcriptions

# alternate config
python paperless_to_gramps.py --config /path/to/other.yaml
```

The script is safe to run repeatedly. There is no built-in scheduler — wire it
into cron / systemd timer / your scheduler of choice.

---

## State files

All written to the working directory:

| File | Purpose | Safe to delete? |
|---|---|---|
| `minted.csv` | Append-only audit log of every Media created (gramps_id, timestamp, paperless_id, title). | Yes — purely informational. |
| `versions.json` | Per-document Paperless checksum baseline. Drives the version-sync phase. | No — deleting will cause every doc to re-baseline (no updates pushed) on the next run. |
| `transcriptions.json` | Per-document note handles + content hash. Drives create-vs-update decisions in the transcription phase. | No — deleting would cause duplicate notes to be created on the next run. |

Back these up alongside `config.yaml`. They are the only local state; losing
them does not corrupt Gramps but disrupts idempotency.

---

## How idempotency works

**Media phase:** the gramps_id custom field on the Paperless document is the
source of truth. If it's set, the doc is skipped. The script writes it back
*after* successfully creating the Media object in Gramps.

**Failure window:** if the Gramps create succeeds but the Paperless write-back
fails, the next run will create a duplicate Media object. The script logs this
case loudly (`WARN  Created Media in Gramps for #N but failed to write
gramps_id back to Paperless`). If you see this, manually set the `gramps_id`
field on the Paperless doc to the value from the WARN log before re-running.

**Version phase:** baselines silently on first sight (no Gramps writes). Only
documents whose checksum has changed *since the baseline* trigger updates.

**Transcription phase:** content is SHA-256 hashed; the hash is stored in
`transcriptions.json` alongside the note handle. Skips when the hash matches.
`--force-transcriptions` ignores the hash and re-pushes everything.

---

## Reading the logs

```
OK    Paperless #642 'Photo of Peter L. Grund' <-> Gramps XU2BHS
SKIP  Paperless #584 'Letter from Svein-Erik' (NUBADK +transcript)
DRY   Would create Media 'Foo' (Paperless #999 <-> Gramps ABC123)
VCHG  Paperless #641 '...' (77N7CS) -- version changed
UPD   Media 77N7CS path/mime updated for Paperless #641
CLR   Cleared 3 face rect(s) on Media 77N7CS
WARN  Created Media in Gramps for #N but failed to write gramps_id back
FAIL  Paperless #N '...': Gramps API returned 500
```

`+transcript` indicates the doc carries the transcription tag;
`+transcript(pending)` means it has the tag but isn't yet in
`transcriptions.json` (the transcription phase will pick it up later in the
same run).

---

## Common operations

**Add a new sync tag.** Add the tag name to `sync_tags` in `config.yaml`. Tag
documents in Paperless. Run the script.

**Re-sync a single document.** Clear the `gramps_id` field on the Paperless
doc, delete the corresponding Media from Gramps, and re-run. The doc will be
treated as new and minted a new Gramps ID.

**Re-write all transcriptions** (e.g. after editing the delimiter or fixing a
formatting bug): `python paperless_to_gramps.py --force-transcriptions`.

**Disable transcription sync temporarily.** Set `transcription.tag_id: null` or
remove the section.

**Check what the next run would do.** `--dry-run` walks every phase without
writing to Paperless or Gramps. Tracking files are not modified.

---

## Troubleshooting

**"No sync tags found on your Paperless server."** The names in `sync_tags`
don't match any Paperless tag exactly (case-insensitive, but exact
otherwise). Check the Paperless tag list.

**"Could not find Gramps media `<id>` for Paperless #N"** during version sync.
`versions.json` references a `gramps_id` that no longer exists in Gramps —
likely the Media was deleted by hand. Either restore it, or delete the entry
from `versions.json` and clear the corresponding `gramps_id` field on the
Paperless doc to let it re-mint.

**Duplicate Media in Gramps.** Caused by the failure window described under
"How idempotency works." Find the duplicate, delete the newer one in Gramps,
and ensure the Paperless `gramps_id` field points at the survivor.

**Transcription content shows a stray translation header.** The delimiter is
matched as the literal string `======== ENGLISH TRANSLATION ========`. Any
deviation (different equals-count, missing spaces) and the entire content is
treated as one transcription with no translation. Fix the doc in Paperless
and re-run with `--force-transcriptions` (or just for that doc by editing
its hash out of `transcriptions.json`).

**Files not viewable in Gramps after sync.** The Media object exists but
points at `paperless/<filename>`. Verify Gramps's media base directory
includes that path and that file permissions allow Gramps to read it.

---

## Files in this repo

- `paperless_to_gramps.py` — the script.
- `config.example.yaml` / `config.yaml` — config template / live config.
- `requirements.txt` — Python deps (`requests`, `pyyaml`).
- `paperless-api.yaml` / `gramps-api.yaml` — vendored OpenAPI specs for
  reference; not used at runtime.
- `minted.csv`, `versions.json`, `transcriptions.json` — local state (see
  above).
