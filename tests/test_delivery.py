import json

from aigclabel.cli import main
from aigclabel.writers.text import sidecar_path
from tests.fixtures import make_png


def test_bundle(tmp_path, capsys):
    out = tmp_path / "delivery"
    text = tmp_path / "post.txt"
    text.write_text("hello")
    pic = make_png(tmp_path / "pic.png")
    cmd = ["stamp", str(text), str(pic), "--producer-code", "Studio", "--format", "json",
           "--out", str(out), "--manifest", str(out / "manifest.json")]
    assert main(cmd) == 0
    assert json.loads(capsys.readouterr().out)
    root = out.rename(tmp_path / "moved")
    verify = ["verify", str(root / "manifest.json"), "--format", "json"]
    assert main(verify) == 0
    capsys.readouterr()
    (root / pic.name).unlink()
    (root / text.name).write_text("changed")
    assert main(verify) == 1
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["issues"] == ["content_changed", "embedded_label_missing"]
    assert rows[1]["issues"] == ["missing"]
    sidecar_path(root / text.name).unlink()
    assert main(verify) == 1
    assert "sidecar_changed" in capsys.readouterr().out


def test_conflicts(tmp_path):
    src = make_png(tmp_path / "pic.png")
    other = tmp_path / "other"
    other.mkdir()
    twin = make_png(other / src.name)
    args = ["stamp", str(src), "--producer-code", "Demo", "--out", str(tmp_path / "out")]
    assert main([*args, "--manifest", str(src)]) == 3
    assert main(["stamp", str(twin), *args[1:]]) == 3
    assert not (tmp_path / "out").exists()


def test_failure_preserves_source(tmp_path, monkeypatch):
    def fail(*args):
        raise RuntimeError("failed")

    src = make_png(tmp_path / "pic.png")
    before = src.read_bytes()
    monkeypatch.setattr("aigclabel.pipeline.write_label", fail)
    assert main(["stamp", str(src), "--producer-code", "Demo", "--explicit", "badge", "--in-place"]) == 1
    assert src.read_bytes() == before


def test_missing_font_never_publishes_tofu(tmp_path):
    src = make_png(tmp_path / "pic.png")
    out = tmp_path / "out"
    assert main(["stamp", str(src), "--producer-code", "Demo", "--explicit", "badge", "--out", str(out), "--font", str(tmp_path / "absent.ttf")]) == 1
    assert not (out / src.name).exists()
