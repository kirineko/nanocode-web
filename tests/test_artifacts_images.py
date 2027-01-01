"""工具输出落盘(artifacts)与图片存储(images)。"""

import struct

import pytest

from graphcode.common import artifacts, images


# ---------------------------------------------------------------- artifacts
def test_save_writes_content_addressed_file(isolated, sid):
    path1 = artifacts.save("hello", "bash", sid)
    path2 = artifacts.save("hello", "bash", sid)
    assert path1 == path2  # 内容寻址:同内容同文件,重复落盘幂等
    from pathlib import Path

    assert Path(path1).read_text(encoding="utf-8") == "hello"


def test_save_ref_returns_virtual_reference(isolated, sid):
    ref = artifacts.save_ref("data", "grep", sid)
    assert ref.startswith("/artifacts/")
    assert artifacts.load_output(ref, sid) == "data"


def test_load_output_rejects_other_session_and_traversal(isolated, sid):
    ref = artifacts.save_ref("secret", "bash", sid)
    name = ref.rsplit("/", 1)[1]
    with pytest.raises(ValueError):
        artifacts.load_output(name, sid + "-other")
    # 非工具返回的 artifact_id(路径、遍历)在格式校验就被拒
    with pytest.raises(ValueError):
        artifacts.load_output("../config.json", sid)
    with pytest.raises(ValueError):
        artifacts.load_output("/artifacts/missing-file.txt", sid)


def test_load_output_missing_registered_file_raises(isolated, sid):
    ref = artifacts.save_ref("x", "bash", sid)
    path = isolated["data"] / "artifacts" / sid / ref.rsplit("/", 1)[1]
    path.unlink()
    with pytest.raises(FileNotFoundError):
        artifacts.load_output(ref, sid)


def test_load_output_rejects_modified_file(isolated, sid):
    ref = artifacts.save_ref("original", "bash", sid)
    path = isolated["data"] / "artifacts" / sid / ref.rsplit("/", 1)[1]
    path.write_text("tampered", encoding="utf-8")
    with pytest.raises(ValueError):
        artifacts.load_output(ref, sid)


def test_save_rejects_symlinked_session_dir(isolated, tmp_path, sid):
    target = tmp_path / "evil"
    target.mkdir()
    artifacts_root = isolated["data"] / "artifacts"
    artifacts_root.mkdir(parents=True, exist_ok=True)
    (artifacts_root / sid).symlink_to(target)
    with pytest.raises(ValueError):
        artifacts.save("x", "bash", sid)


def test_session_dir_sanitizes_id(isolated):
    assert artifacts.session_dir("a/b c").endswith("a_b_c")
    assert artifacts.session_dir("").endswith("cli")


def test_append_history_writes_header_once_and_appends(isolated, sid):
    path = artifacts.append_history(sid, "第一段\n")
    path2 = artifacts.append_history(sid, "第二段\n")
    assert path == path2
    from pathlib import Path

    content = Path(path).read_text(encoding="utf-8")
    assert content.count("# Compacted conversation history") == 1
    assert content.index("第一段") < content.index("第二段")


def test_clear_session_removes_output_dir(isolated, sid):
    artifacts.save("x", "bash", sid)
    directory = isolated["data"] / "artifacts" / sid
    assert directory.is_dir()
    artifacts.clear_session(sid)
    assert not directory.exists()


def test_clear_session_ignores_symlinked_dir(isolated, tmp_path, sid):
    target = tmp_path / "keepme"
    target.mkdir()
    (target / "file.txt").write_text("x")
    artifacts_root = isolated["data"] / "artifacts"
    artifacts_root.mkdir(parents=True, exist_ok=True)
    (artifacts_root / sid).symlink_to(target)
    artifacts.clear_session(sid)
    assert (target / "file.txt").exists()  # 不跟随符号链接删外面的文件


# ---------------------------------------------------------------- images(探测文件头)
def png_bytes(width=10, height=20):
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", width, height) + b"\x00" * 20


def gif_bytes(width=3, height=4):
    return b"GIF89a" + struct.pack("<HH", width, height) + b"\x00\x00;"


def jpeg_bytes(width=640, height=480):
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 17, 8, height, width, 3) + b"\x00" * 9
    return b"\xff\xd8" + sof + b"\xff\xd9"


def webp_bytes(width=5, height=6):
    payload = b"VP8X" + struct.pack("<I", 10) + b"\x00\x00\x00\x00"
    payload += (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    return b"RIFF" + struct.pack("<I", 4 + len(payload)) + b"WEBP" + payload


def test_probe_png_gif_jpeg_webp():
    assert images._probe(png_bytes(11, 22)) == ("png", 11, 22)
    assert images._probe(gif_bytes(3, 4)) == ("gif", 3, 4)
    assert images._probe(jpeg_bytes(640, 480)) == ("jpg", 640, 480)
    assert images._probe(webp_bytes(5, 6)) == ("webp", 5, 6)


def test_probe_rejects_non_image():
    assert images._probe(b"not an image") is None
    assert images._probe(b"") is None


def test_read_image_returns_metadata(tmp_path):
    file = tmp_path / "pic.png"
    file.write_bytes(png_bytes(7, 8))
    image = images.read_image(file)
    assert image.suffix == "png"
    assert (image.width, image.height) == (7, 8)
    assert len(image.digest) == 64


def test_read_image_rejects_invalid_or_missing(tmp_path):
    bad = tmp_path / "bad.png"
    bad.write_bytes(b"nope")
    with pytest.raises(ValueError):
        images.read_image(bad)
    with pytest.raises(ValueError):
        images.read_image(tmp_path / "missing.png")


def _store_png(sid, tmp_path):
    file = tmp_path / "shot.png"
    file.write_bytes(png_bytes(12, 34))
    return images.store_image(sid, images.read_image(file), caption="截图")


def test_store_and_resolve_image_roundtrip(isolated, tmp_path, sid):
    meta = _store_png(sid, tmp_path)
    assert meta["width"] == 12 and meta["height"] == 34
    assert meta["caption"] == "截图"
    assert meta["src"] == f"/api/sessions/{sid}/images/{meta['id']}.png"
    name = f"{meta['id']}.png"
    path, mime = images.resolve_image(sid, name)
    assert path.is_file()
    assert mime == "image/png"


def test_resolve_image_is_session_scoped(isolated, tmp_path, sid):
    meta = _store_png(sid, tmp_path)
    name = f"{meta['id']}.png"
    with pytest.raises(ValueError):
        images.resolve_image(sid + "-other", name)


def test_resolve_image_rejects_unregistered_and_bad_suffix(isolated, tmp_path, sid):
    _store_png(sid, tmp_path)
    with pytest.raises(ValueError):
        images.resolve_image(sid, "deadbeef.png")
    with pytest.raises(ValueError):
        images.resolve_image(sid, "../../etc/passwd")


def test_store_image_dedupes_by_content(isolated, tmp_path, sid):
    first = _store_png(sid, tmp_path)
    second = _store_png(sid, tmp_path)
    assert first["id"] == second["id"]
    directory = isolated["data"] / "artifacts" / sid / "images"
    assert len(list(directory.iterdir())) == 1


def test_is_complete_for_png_and_gif():
    assert images.is_complete(images.read_image(_write(tmp_path_png())))
    gif = gif_bytes(2, 2)
    assert images.is_complete(images.ImageFile(
        source=__import__("pathlib").Path("x"), data=gif, suffix="gif", width=2, height=2, digest="d"
    ))


def tmp_path_png():
    import tempfile
    from pathlib import Path

    path = Path(tempfile.mkdtemp()) / "p.png"
    path.write_bytes(png_bytes(2, 2) + b"\x00\x00\x00\x00IEND\xaeB`\x82")
    return path


def _write(path):
    return path
