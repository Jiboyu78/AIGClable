import subprocess

import pytest

from aigclabel.cli import main
from aigclabel.explicit.video import executable
from aigclabel.writers.video import _read_udta_payload


@pytest.mark.parametrize("duration", [1, 3])
def test_real_video(tmp_path, duration):
    try:
        ffmpeg = executable()
    except ValueError:
        pytest.skip("install the video extra")
    src = tmp_path / "clip.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:size=640x360:rate=12",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440",
            "-t",
            str(duration),
            "-metadata",
            "title=TestTitle",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(src),
        ],
        check=True,
    )
    original = src.read_bytes()
    dest = tmp_path / "out" / src.name
    manifest = dest.parent / "manifest.json"
    rc = main(
        [
            "stamp",
            str(src),
            "--out",
            str(dest.parent),
            "--producer-code",
            "Demo",
            "--explicit",
            "video",
            "--manifest",
            str(manifest),
        ]
    )
    assert src.read_bytes() == original
    if duration == 1:
        assert rc == 3 and not dest.exists()
        return
    assert rc == 0
    assert main(["verify", str(manifest)]) == 0
    data = dest.read_bytes()
    assert b"TestTitle" in data and "Demo" in _read_udta_payload(data)
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-xerror",
            "-i",
            str(dest),
            "-map",
            "0:v",
            "-map",
            "0:a",
            "-f",
            "null",
            "-",
        ],
        check=True,
    )
