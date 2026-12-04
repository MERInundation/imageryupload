# Catalogue check: what the cluster must provide

Before uploading a mission, `imageryupload` can ask the cluster whether any of
its flight folders are already in the drone catalogue, so users do not upload
the same data twice. This document describes what the cluster side must
provide for that check. Until it exists, leave the `catalogue_command` setting
unset and no check is made.

## How the check is made

The upload manager is configured with a command to run on the cluster:

```console
imageryupload config --catalogue-command "/opt/drone/bin/drone-catalogue check"
```

For each mission, after computing checksums and before uploading anything, the
upload manager runs this command over the user's existing SSH connection, as
the user's own cluster account. It writes a JSON request to the command's
standard input, closes it, and reads a JSON reply from standard output.

The command only reads the catalogue. It must not change the database; the
ingest watcher remains responsible for all writes.

## Flight fingerprints

Flights are matched on their contents, not on names or IDs, so the same SD card
packaged twice is recognised even if it gets a different mission name or ID.

A flight's **fingerprint** is computed from the SHA-256 checksums of all files
in the flight folder, including subfolders:

1. Take each file's SHA-256 checksum as 64 lower-case hex characters.
2. Sort the checksums.
3. Join them, each followed by a newline (`\n`), including the last one.
4. Compute the SHA-256 of that text, as lower-case hex.

File names and paths are not part of the fingerprint. The upload manager leaves
out operating-system files (`Thumbs.db`, `desktop.ini` and `.DS_Store`, in any
capitalisation), so the cluster must leave them out too.

In Python:

```python
import hashlib

def flight_fingerprint(checksums):
    text = "".join(f"{c}\n" for c in sorted(c.lower() for c in checksums))
    return hashlib.sha256(text.encode("ascii")).hexdigest()
```

In SQL (PostgreSQL), from a `files` table holding each file's checksum:

```sql
SELECT encode(sha256(convert_to(string_agg(sha256 || E'\n', '' ORDER BY sha256), 'UTF8')), 'hex')
FROM files
WHERE flight_id = $1;
```

Every uploaded `mission.yaml` already lists each flight's fingerprint under
`upload.flights[].fingerprint`. The ingest watcher should store it, for
example in a `fingerprint` column on the flights table, indexed. It should
recompute it from the received files and reject the mission if they differ.

Flight folders with no files are not sent, because every empty folder has the
same fingerprint.

## Mission UID

Each mission's `upload.mission_uid` is also worked out from its contents, so
the same images always get the same UID, whatever their file, folder or
mission names, and any change to the images gives a different one.

It deliberately does not depend on anything else in `mission.yaml`. A
mission's processing settings may be changed after it is uploaded (for
example, to make a DEM as well as an orthomosaic), but it is still the same
set of images, so it keeps the same UID. Such changes should be made in the
catalogue, against the `mission_uid`, rather than by uploading the mission
again.

The UID is computed as follows:

1. Compute the **mission fingerprint** exactly like a flight fingerprint, but
   from the checksums of every file in the mission (all its flights together).
2. The UID is the version 5 UUID of that fingerprint (as lower-case hex text)
   in the namespace `1167ee14-50dc-4354-b97c-c8af9f3efc8b`.

In Python:

```python
import uuid

NAMESPACE = uuid.UUID("1167ee14-50dc-4354-b97c-c8af9f3efc8b")
mission_uid = str(uuid.uuid5(NAMESPACE, flight_fingerprint(all_mission_checksums)))
```

Because of this, uploading the same files again, for example after the
mission was rejected and its details corrected, gives the same `mission_uid`.
The catalogue should not reject a mission just because a rejected mission had
the same `mission_uid`.

## Request

```json
{
  "version": 1,
  "mission_uid": "3f9c2e1a-6b7d-4c1e-9a2f-0d5e8b7c6a41",
  "flights": [
    {"folder": "DJI_202611201030_001_LakeX", "fingerprint": "9b1f...e2"},
    {"folder": "DJI_202611201105_002_LakeX", "fingerprint": "47ac...0d"}
  ]
}
```

- `version`: protocol version, currently `1`.
- `mission_uid`: the new mission's UUID (see above), as written in its `mission.yaml`.
  The upload manager does not currently use it in its decision; it is sent so
  that the command can log or match it if useful.
- `flights`: the flight folders the user is about to upload.

## Reply

The command prints a single JSON object and exits with status 0:

```json
{
  "flights": [
    {"fingerprint": "9b1f...e2", "mission_code": "20261120_lakex_01", "status": "ingested"}
  ]
}
```

- `flights` lists only the fingerprints that are already in the catalogue. An
  empty list means none of them are.
- `mission_code` is the human-readable code of the mission holding the flight.
  It must contain only letters, digits, `_` and `-`, because the upload
  manager may use it in a folder name.
- `status` is that mission's status.

The command should include missions still in progress (for example `received`
or `validating`), so that a mission being ingested is not uploaded again.

If the command exits with a non-zero status, prints something that is not a
valid reply, or takes longer than 60 seconds, the upload manager warns the
user and uploads anyway. The ingest watcher's own duplicate check on the
cluster remains the final safeguard.

## What the upload manager does with the reply

| Reply | Upload manager |
| --- | --- |
| No flights known | Uploads as normal |
| All flights known | Skips the mission and says which mission holds the flights, and its status |
| Some flights known, all in one mission | Offers to upload only the new flights as an addition to that mission (`add_to_mission` in `mission.yaml`, ID `<mission_code>_add_<first flight start>`). Without prompting (`--no-input`), it explains how instead |
| Some flights known, in several missions | Explains how to upload the new flights separately |
| A flight's mission has status `rejected` | That flight counts as new, so a corrected mission can be uploaded again |
| No reply (command missing, error, timeout) | Warns, then uploads |

Users can bypass the check with `imageryupload upload --skip-catalogue-check`.
