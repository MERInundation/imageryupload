import pathlib as pl

import pytest


def make_flight(parent: pl.Path, folder_name: str, files: dict[str, bytes] | None = None) -> pl.Path:
    """Create a fake DJI flight folder containing the given files."""
    folder = parent / folder_name
    folder.mkdir(parents=True)
    if files is None:
        files = {"DJI_0001.JPG": b"image one", "DJI_0002.JPG": b"image two"}
    for name, content in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return folder


@pytest.fixture
def source(tmp_path: pl.Path) -> pl.Path:
    """A download folder with a two-flight mission, a single-flight mission and an unnamed flight."""
    root = tmp_path / "source"
    make_flight(root, "DJI_202611201030_001_LakeX")
    make_flight(
        root,
        "DJI_202611201105_002_LakeX",
        {"DJI_0001.JPG": b"different image", "sub/DJI_0003.MRK": b"rtk"},
    )
    make_flight(root, "DJI_202611211400_003_RiverY")
    make_flight(root, "DJI_202611211500_004")
    (root / "notes.txt").write_text("not a flight")
    return root


@pytest.fixture
def fields() -> dict:
    return {"site": "Lake X", "purpose": "inundation", "operator": "J. Smith"}
