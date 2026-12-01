# imageryupload

`imageryupload` packages drone imagery into missions and uploads them to the
cluster's incoming folder (`/mnt/load/aerial/drone_uav/Wetlands` by default),
ready for the ingest watcher to archive and process.

It only handles uploading. Archiving and processing happen on the cluster.

## What it does

1. **Finds flight folders** in a download folder, an SD card or a single flight
   folder. DJI drones write one folder per flight (battery), such as
   `DJI_202611201030_001_LakeX`.
2. **Groups flights into missions** by the mission name at the end of the folder
   name. Flights with the same name more than 12 hours apart (by default) become
   separate missions, so repeat surveys of the same site stay separate.
3. **Packages each mission** without changing your originals: the flight folders
   exactly as the drone wrote them, plus:
   - `mission.yaml`, with details you provide (site, purpose, operator and so
     on) and flight information gathered automatically;
   - `manifest.sha256`, a checksum for every file so the cluster can confirm
     nothing was damaged in transit.
4. **Uploads over SFTP** to `<mission_id>.partial`, verifies the files, renames
   the folder to `<mission_id>` and writes an empty `READY` file last. The
   ingest watcher only picks up folders containing `READY`, so it never sees a
   half-finished upload.

If an upload is interrupted, run the same command again: missions that finished
and files already uploaded are skipped.

Resulting layout on the cluster:

```text
/mnt/load/aerial/drone_uav/Wetlands/
  2026-11-20_LakeX/
    DJI_202611201030_001_LakeX/   flight 1, unchanged
    DJI_202611201105_002_LakeX/   flight 2, unchanged
    manifest.sha256
    mission.yaml
    READY
```

## Install

Requires Python 3.11 or newer.

```console
python -m pip install .
```

## First-time setup

Save your cluster login details once:

```console
imageryupload config --host CLUSTER_HOST --username YOUR_USERNAME --operator "J. Smith"
```

Run `imageryupload config` with no options to see the current settings.

Log in once with `ssh YOUR_USERNAME@CLUSTER_HOST` so the cluster's host key is
added to your `~/.ssh/known_hosts`. `imageryupload` refuses unknown hosts. If
you use SSH keys or an SSH agent, they are used automatically. Otherwise you
are asked for your password.

## Uploading

See which missions are in a folder:

```console
imageryupload scan E:\DCIM
```

Upload them. You are asked for any details not given as options:

```console
imageryupload upload E:\DCIM
```

Or give the details up front:

```console
imageryupload upload E:\DCIM --mission LakeX --site "Lake X" --purpose inundation --project "Wetland monitoring 2026"
```

Useful options:

| Option | Purpose |
| --- | --- |
| `--mission NAME_OR_ID` | Upload only this mission; repeat for several |
| `--metadata FILE.yaml` | Read field values from a file, e.g. a team template. Extra fields such as `water_level` are kept |
| `--add-to-mission MISSION_ID` | Upload a forgotten flight folder as an addition to an earlier mission. It is uploaded as `<MISSION_ID>_add_<first flight start time>` |
| `--dry-run` | Show the missions and `mission.yaml` without uploading |
| `--verify checksum` | Recompute checksums on the cluster after uploading (slower; the default only compares file sizes) |
| `--to-folder PATH` | Upload to a local or mapped-drive folder instead of the cluster |
| `--max-gap-hours N` | Change how far apart same-named flights can be and still form one mission |

Purposes are `inundation`, `waterbirds`, `vegetation` and `general`.

### Flights without a mission name

Manually flown flights produce folders without a mission name, such as
`DJI_202611201300_003`. They are listed and skipped. Add a name to the end of
the folder name (for example `DJI_202611201300_003_LakeX`) to include them.

## Python API

```python
from imageryupload import (
    LocalDestination, build_mission_metadata, find_flights, group_flights, upload_mission,
)

missions, unnamed = group_flights(find_flights(r"E:\DCIM"))
mission = missions[0]
metadata = build_mission_metadata(
    mission,
    {"mission_name": "Lake X survey", "site": "Lake X",
     "purpose": "inundation", "operator": "J. Smith"},
)
upload_mission(mission, metadata, LocalDestination(r"D:\incoming"))
```

Use `SFTPDestination(host, root, username=...)` to upload to the cluster.

## Development

```console
python -m pip install -e ".[test]"
python -m pytest
```
