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

Check that you can log in and that the upload folder (`remote_root`) exists:

```console
imageryupload check
```

### Checking for earlier uploads

Once the cluster provides a catalogue check command, set it so that missions
already in the catalogue are not uploaded again:

```console
imageryupload config --catalogue-command "/path/on/cluster/to/check-command"
```

Use `--catalogue-command ""` to turn the check off again. Until it is set, no
check is made. See [docs/catalogue-check.md](docs/catalogue-check.md) for what
the cluster side must provide.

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
| `--metadata FILE.yaml` | Read field values from a file, e.g. a team template |
| `--timezone ZONE` | Time zone of the flights, e.g. `Australia/Brisbane`, if it cannot be found from the images' GPS positions or is wrong |
| `--add-to-mission MISSION_ID` | Upload a forgotten flight folder as an addition to an earlier mission. It is uploaded as `<MISSION_ID>_add_<first flight start time>` |
| `--dry-run` | Show the missions and `mission.yaml` without uploading |
| `--verify checksum` | Recompute checksums on the cluster after uploading (slower; the default only compares file sizes) |
| `--to-folder PATH` | Upload to a local or mapped-drive folder instead of the cluster |
| `--max-gap-hours N` | Change how far apart same-named flights can be and still form one mission |
| `--skip-catalogue-check` | Upload even if the flights are already in the cluster catalogue |

Purposes are `inundation`, `waterbirds`, `vegetation` and `general`.

### Graphical interface

To work in a web browser instead, start the graphical interface:

```console
imageryupload gui E:\DCIM
```

The page lists the missions found and shows every image on a map of satellite
imagery or streets, using the GPS positions in the images. The map needs
internet access to Esri (`server.arcgisonline.com`) for satellite imagery and to
OpenStreetMap (`tile.openstreetmap.org`) for streets. Enter details shared by
every mission, then add or override details per mission. The status column
shows which missions still need details, and "Preview mission.yaml" shows the
file that will be uploaded. Upload to the cluster, using the settings from
`imageryupload config`, or to a folder.

Each mission's images are listed with their time, position, height, gimbal
angle and RTK status. To leave images out of the upload, such as those taken
while climbing after take-off, either:

- click them on the map, or use "Exclude area" on the map and drag a rectangle;
- or untick them in the mission's image list.

Click an image again, use "Include area", or tick it again to put it back. A
flight left without any images is not uploaded at all, including its other
files such as the MRK and RTK files. Excluding images changes the mission's
`mission_uid`, which depends on the files uploaded.

Details and excluded images are kept while the page is open. Use "Save details"
to keep them in a file you can load again later. A team template made for
`--metadata` can be loaded too.

### Flights without a mission name

Manually flown flights produce folders without a mission name, such as
`DJI_202611201300_003`. They are listed and skipped. Add a name to the end of
the folder name (for example `DJI_202611201300_003_LakeX`) to include them.

## How it works

### From flight folders to missions

A flight folder name such as `DJI_202611201030_001_LakeX` gives the flight's
start time (`2026-11-20 10:30`, in the drone's local time), its number (`001`)
and the mission name (`LakeX`). The tool searches the source folder and its
subfolders for these names. It does not look inside a flight folder for more
flights. Operating system files such as `Thumbs.db` are ignored.

Flights with the same mission name form one mission, unless consecutive
flights start more than 12 hours apart (`--max-gap-hours`), in which case a new
mission starts. Each mission gets an ID made from its first flight's date and
its name, for example `2026-11-20_LakeX`. In the unlikely case of two
same-named missions on the same day, the start time is added
(`2026-11-20_LakeX_0700`).

### What happens during an upload

For each mission, `imageryupload upload`:

1. **Checks whether the mission is already there.** If `<mission_id>` exists
   at the destination with a `READY` file and the same files, the mission is
   skipped. If it holds different files, the mission is reported as a clash and
   not uploaded; the other missions carry on.
2. **Checksums every local file** (SHA-256) to build the manifest, and
   computes a fingerprint for each flight folder from its file checksums.
   - **Checks the cluster catalogue**, if a catalogue command is set. If all of
     the mission's flights are already in the catalogue, the mission is
     skipped. If only some are, you are offered to upload just the new flights
     as an addition to the existing mission. Flights from a mission that was
     rejected can be uploaded again. If the catalogue can't be reached, you
     get a warning and the upload goes ahead.
3. **Uploads into a staging folder**, `<mission_id>.partial`. Files already
   there at the right size, from an earlier interrupted attempt, are skipped.
   Files there that are not part of the mission are removed.
4. **Writes `manifest.sha256` and `mission.yaml`.**
5. **Verifies the upload**, by comparing file sizes (default), by recomputing
   checksums on the cluster (`--verify checksum`), or not at all
   (`--verify none`). Files that fail are deleted so the next run sends them
   again.
6. **Renames** `<mission_id>.partial` to `<mission_id>`.
7. **Writes an empty `READY` file.** This is always the last step, so the
   ingest watcher never sees a mission that is incomplete or unverified.

Because of this order, running the same command again after any failure
continues where it stopped: finished missions are skipped, and only missing or
damaged files are sent. If the connection drops, the tool says so and stops.

### How files are transferred

Uploads to the cluster use **SFTP over SSH**, implemented by the
[Paramiko](https://www.paramiko.org/) Python library. No external programs such
as `ssh`, `scp` or `rsync` are needed, so it works the same on Windows, macOS
and Linux. Everything is encrypted by SSH.

- **Connecting.** One SSH connection, with one SFTP session on it, is opened
  for the whole run and shared by all missions. The cluster's host key must
  already be in `~/.ssh/known_hosts`; unknown hosts are refused. Login is tried
  with a running SSH agent, then keys in `~/.ssh`, then the `key_filename`
  setting, and finally a password prompt.
- **Sending files.** Files are sent one at a time with SFTP `put`, which
  streams each file in chunks and reports progress for the progress bar
  ([tqdm](https://tqdm.github.io/)). After each file, its size on the cluster
  is checked against the original. File modification times are not copied.
- **Other operations.** Folders are created, listed (to find files already
  uploaded) and renamed, and the small files (`manifest.sha256`,
  `mission.yaml`, `READY`) written, through the same SFTP session. Renaming a
  folder within the incoming folder is a single, instant step on the cluster.
- **Checksums.** Local checksums are computed in Python (`hashlib`, SHA-256).
  With `--verify checksum`, the tool runs `sha256sum --check manifest.sha256`
  on the cluster over the same SSH connection, so files are checked where they
  are rather than downloaded again. This needs an account that can run
  commands, not an SFTP-only account.

With `--to-folder`, files are copied with ordinary Python file operations
instead, in 4 MB chunks, and their modification times are kept.

### `mission.yaml`

The details you provide come first:

| Field | Required | Meaning |
| --- | --- | --- |
| `mission_name` | yes | Descriptive name; defaults to the DJI mission name |
| `site` | yes | Monitoring site |
| `project` | no | Project the survey belongs to |
| `purpose` | yes | `inundation`, `waterbirds`, `vegetation` or `general` |
| `operator` | yes | Drone pilot; defaults to the operator in your settings |
| `recipe` | no | Processing recipe; `default` if not given |
| `add_to_mission` | no | The earlier mission these flights belong to, when using `--add-to-mission` |

Values come from your settings, then a `--metadata` file, then command-line
options, each overriding the one before; anything required that is still
missing is asked for. Any other fields in a `--metadata` file are written as
they are.

An `upload` section is added automatically. It records the mission ID, a
`mission_uid` (a UUID worked out from the contents of the mission's files, so
the same images always get the same `mission_uid` and different images a
different one; see [docs/catalogue-check.md](docs/catalogue-check.md)), who uploaded it (their login name on the uploading computer), when
it was packaged, the tool version, the time zone, the first and last flight
start times, file counts and sizes, and for each flight its folder name,
number, start time, latitude and longitude, file count, size and fingerprint.

### Time zones

DJI drones record local time without a time zone. The drone's clock is assumed
to show the correct local time, and the time zone is worked out from where the
flights were flown:

1. The GPS position is read from the first image in each flight that has one.
   DJI writes it into the XMP metadata of its JPG, DNG and TIFF images.
2. The time zone at that position is looked up, for example
   `Australia/Sydney` (AEST/AEDT, with daylight saving) or
   `Australia/Brisbane` (AEST all year).
3. Every flight time is written with its UTC offset, for example
   `2026-11-20T10:30:00+11:00`. `timezone` and `timezone_abbreviation` (such
   as `AEDT`) are recorded in the `upload` section.

If no image has a GPS position, the times are written without an offset and
you get a warning. Use `--timezone Australia/Sydney` (or another IANA time zone
name) to set it yourself; this also overrides the time zone found from the
images.

A flight's fingerprint is a checksum of its files' checksums. It identifies the
flight by its contents, so the same flight is recognised even if it is packaged
under a different name. See [docs/catalogue-check.md](docs/catalogue-check.md)
for the exact definition.

### Package layout

| Module | Responsibility |
| --- | --- |
| `discovery.py` | Finds flight folders and groups them into missions |
| `metadata.py` | Builds and validates `mission.yaml` |
| `location.py` | Reads GPS positions from images and finds the time zone there |
| `manifest.py` | Computes checksums and flight fingerprints, and reads and writes `manifest.sha256` |
| `destinations.py` | Where missions are uploaded: `LocalDestination` (a folder) or `SFTPDestination` (the cluster, including the catalogue check) |
| `upload.py` | Runs the upload steps above for one mission |
| `config.py` | Reads and writes your settings file |
| `cli.py` | The `imageryupload` command |
| `errors.py` | Errors reported to the user as plain messages |

Settings are stored in `%APPDATA%\imageryupload\config.toml` on Windows and
`~/.config/imageryupload/config.toml` elsewhere. Set the `IMAGERYUPLOAD_CONFIG`
environment variable to use a different file.

## Python API

```python
from imageryupload import LocalDestination, find_flights, group_flights

missions, unnamed = group_flights(find_flights(r"E:\DCIM"))
mission = missions[0]
metadata = mission.build_metadata(
    {"mission_name": "Lake X survey", "site": "Lake X",
     "purpose": "inundation", "operator": "J. Smith"},
)
print(mission.uid)  # checksums the files; the upload reuses the checksums
mission.upload(metadata, LocalDestination(r"D:\incoming"))
```

Use `SFTPDestination(host, root, username=...)` to upload to the cluster.
`mission.uid` and `mission.fingerprints` identify the mission and each flight
by their files' contents. The methods are shortcuts to the functions
`build_mission_metadata` and `upload_mission`, which can be used directly.

[examples/copy_mission_to_local_folder.ipynb](examples/copy_mission_to_local_folder.ipynb)
walks through these steps and copies a mission to a local folder, so you can
see exactly what the cluster would receive. It can create small demo flight
folders if you have no drone data to hand.
[examples/minimal_upload.ipynb](examples/minimal_upload.ipynb) shows the least
code needed to upload every mission in a folder to the cluster, with the Python
API and with the `imageryupload` command.

## Development

```console
python -m pip install -e ".[test]"
python -m pytest
```
