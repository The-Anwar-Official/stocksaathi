import json
import struct
from pathlib import Path

ROOT = Path(__file__).parent.parent
MODELS = ["warehouse", "analytics", "barcode", "expiry", "assistant", "cloud"]
HTML = (ROOT / "web" / "index.html").read_text(encoding="utf-8")


def test_glb_files_are_valid_glTF_binary():
    total = 0
    for name in MODELS:
        data = (ROOT / "web" / "models" / f"{name}.glb").read_bytes()
        total += len(data)
        magic, version, length = struct.unpack("<4sII", data[:12])
        assert magic == b"glTF" and version == 2 and length == len(data)
        jlen, jtype = struct.unpack("<I4s", data[12:20])
        assert jtype == b"JSON"
        gltf = json.loads(data[20:20 + jlen])
        assert gltf["asset"]["version"] == "2.0"
        assert gltf["meshes"][0]["primitives"], name
        assert gltf["buffers"][0]["byteLength"] > 0
        assert len(data) < 150_000, f"{name} too heavy: {len(data)}"
    assert total < 450_000, f"GLB total too heavy: {total}"


def test_glb_routes_mime_cache_and_whitelist(client):
    for name in MODELS:
        r = client.get(f"/models/{name}.glb")
        assert r.status_code == 200, name
        assert r.headers["content-type"].startswith("model/gltf-binary")
        assert "immutable" in r.headers.get("cache-control", "")
        assert r.content[:4] == b"glTF"
    assert client.get("/models/secret.glb").status_code == 404
    assert client.get("/models/..%2findex.glb").status_code in (404, 422)


def test_glb_bundle_served_and_lazy_loaded(client):
    r = client.get("/glb3d.min.js")
    assert r.status_code == 200
    assert "javascript" in r.headers["content-type"]
    assert len(r.content) > 100_000  # three + GLTFLoader + GSAP bundle
    # Landing hooks: hero + 6 feature visuals, lazy import, fallbacks kept
    assert HTML.count("data-glb=") == 7
    for name in MODELS:
        assert f'data-glb="{name}"' in HTML
    assert 'import("/glb3d.min.js?v=1")' in HTML
    assert "prefers-reduced-motion" in HTML
    assert "saveData" in HTML
    assert "feat-visual" in HTML and "<svg" in HTML  # SVG fallback remains
    assert "linear-gradient" not in HTML and "radial-gradient" not in HTML


def test_generated_glb_bytes_match_files():
    from app.glb_models import model_bytes
    for name in MODELS:
        assert model_bytes(name) == (ROOT / "web" / "models" / f"{name}.glb").read_bytes()
