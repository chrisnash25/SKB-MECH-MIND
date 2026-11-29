#!/usr/bin/env python3
"""Regression tests for the Run105 WebGL2-to-Xbox-shell publisher."""
from __future__ import annotations
import hashlib, json, re, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/"scripts"))
from publish_run105_web import prepare, _version, SERVICE_WORKER_REVISION

WRAPPER = '''<!doctype html>
<script>
if ('serviceWorker' in navigator) navigator.serviceWorker.getRegistrations().then(rs=>rs.filter(r=>r.scope.includes('/dropzone/')).forEach(r=>r.unregister())).catch(()=>{});
</script>
<script src="index.js"></script>
<script>
const GODOT_CONFIG = {"args":[],"executable":"index","fileSizes":{"index.pck":10,"index.wasm":20}};
const GODOT_THREADS_ENABLED = false;
const engine = new Engine(GODOT_CONFIG);
function launchGodotEngine() { engine.startGame(); }
function start() { launchGodotEngine(); // Start Godot after a WebGL 2 compatibility check. }
</script>
'''

def valid_build_info() -> bytes:
    return (
        "DROPZONE Run105 WebGL2 build\n"
        "Source archive SHA-256: d1c63d1250fe2bcb3807b8e2ad9763ea211443161ecf3554f6708f14055c0c27\n"
        "Source manifest SHA-256: a41f4e57bedb61ace4a41aaaf9be467e54deb34ec855553f94101abaee3039f3\n"
        "Godot: 4.7.2.stable.official\n"
        "Renderer: GL Compatibility (WebGL2)\n"
        "Required audio worklets: index.audio.worklet.js, index.audio.position.worklet.js\n"
    ).encode("utf-8")

def make_fixture(root: Path, pck: bytes):
    src, dst = root/"source", root/"dropzone"
    src.mkdir(); dst.mkdir()
    cfg = {"args": [], "executable": "index", "fileSizes": {"index.pck": len(pck), "index.wasm": 20}}
    (src/"index.html").write_text("<script>const GODOT_CONFIG = "+json.dumps(cfg)+";</script>")
    for name, data in {
        "index.js": b"engine-js", "index.wasm": b"wasm", "index.pck": pck,
        "index.audio.worklet.js": b"audio-worklet",
        "index.audio.position.worklet.js": b"position-worklet",
        "build-info.txt": valid_build_info()
    }.items(): (src/name).write_bytes(data)
    (dst/"index.html").write_text(WRAPPER)
    return src, dst

class PublisherTests(unittest.TestCase):
    def test_small_pck_copies_worklets_and_installs_passthrough_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = make_fixture(Path(tmp), b"small-pck")
            result = prepare(src, dst, pck_limit=100, chunk_size=5)
            html = (dst/"index.html").read_text()
            worker = (dst/"split-pck-sw.js").read_text()
            self.assertFalse(result["split"])
            self.assertEqual((dst/"index.pck").read_bytes(), b"small-pck")
            self.assertTrue((dst/"index.audio.worklet.js").is_file())
            self.assertTrue((dst/"index.audio.position.worklet.js").is_file())
            self.assertIn("split-pck-sw.js?v=" + SERVICE_WORKER_REVISION + "-" + _version(src), html)
            self.assertIn("controller.scriptURL === workerUrl", html)
            self.assertIn("Promise.resolve(window.DZ_PCK_READY).then(() => launchGodotEngine())", html)
            self.assertNotIn("getRegistrations()", html)
            self.assertIn("const USE_SPLIT = false", worker)
            self.assertIn("event.respondWith(fetch(request, {cache:'no-store'}))", worker)

    def test_large_pck_chunks_reassemble_and_controller_wait_is_race_safe(self):
        payload = bytes(range(64))
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = make_fixture(Path(tmp), payload)
            result = prepare(src, dst, pck_limit=8, chunk_size=7)
            self.assertTrue(result["split"])
            self.assertFalse((dst/"index.pck").exists())
            self.assertEqual(b"".join((dst/n).read_bytes() for n in result["parts"]), payload)
            worker = (dst/"split-pck-sw.js").read_text()
            self.assertIn("new URL('index.pck', self.registration.scope)", worker)
            self.assertIn("const USE_SPLIT = true", worker)
            self.assertIn("Cache-Control", worker)
            html = (dst/"index.html").read_text()
            self.assertIn("split-pck-sw.js?v=" + SERVICE_WORKER_REVISION + "-" + _version(src), html)
            self.assertIn("controller.scriptURL === workerUrl", html)
            self.assertIn("addEventListener('controllerchange', onChange)", html)
            self.assertIn("      onChange();", html)
            self.assertNotIn("getRegistrations()", html)

    def test_missing_worklet_fails_closed_without_changing_shell(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = make_fixture(Path(tmp), b"pck")
            (src/"index.audio.worklet.js").unlink()
            before = (dst/"index.html").read_bytes()
            with self.assertRaises(SystemExit): prepare(src, dst)
            self.assertEqual((dst/"index.html").read_bytes(), before)

    def test_missing_launch_marker_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = make_fixture(Path(tmp), b"pck")
            (dst/"index.html").write_text("<script>const GODOT_CONFIG = {}; const engine = new Engine(GODOT_CONFIG);</script>")
            before = (dst/"index.html").read_bytes()
            with self.assertRaises(SystemExit): prepare(src, dst)
            self.assertEqual((dst/"index.html").read_bytes(), before)

    def test_duplicate_cleanup_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = make_fixture(Path(tmp), b"pck")
            html = (dst/"index.html").read_text()
            line = next(x for x in html.splitlines() if "getRegistrations()" in x)
            (dst/"index.html").write_text(html.replace("</script>", line+"\\n</script>", 1))
            before = (dst/"index.html").read_bytes()
            with self.assertRaises(SystemExit): prepare(src, dst)
            self.assertEqual((dst/"index.html").read_bytes(), before)

    def test_build_provenance_rejects_wrong_source_manifest_engine_and_renderer(self):
        mutations = [
            ("source archive", lambda x: x.replace(
                "d1c63d1250fe2bcb3807b8e2ad9763ea211443161ecf3554f6708f14055c0c27",
                "0" * 64)),
            ("source manifest", lambda x: x.replace(
                "a41f4e57bedb61ace4a41aaaf9be467e54deb34ec855553f94101abaee3039f3",
                "0" * 64)),
            ("engine", lambda x: x.replace("4.7.2.stable.official", "4.6.3.stable.official")),
            ("renderer", lambda x: x.replace("GL Compatibility (WebGL2)", "Forward+")),
        ]
        for label, mutate in mutations:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                src, dst = make_fixture(Path(tmp), b"pck")
                info = (src/"build-info.txt").read_text(encoding="utf-8")
                (src/"build-info.txt").write_text(mutate(info), encoding="utf-8")
                before = (dst/"index.html").read_bytes()
                with self.assertRaisesRegex(SystemExit, "Build provenance mismatch"):
                    prepare(src, dst)
                self.assertEqual((dst/"index.html").read_bytes(), before)

    def test_large_to_small_transition_removes_stale_chunks_and_copies_worklets_exactly(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = make_fixture(Path(tmp), bytes(range(64)))
            first = prepare(src, dst, pck_limit=8, chunk_size=7)
            self.assertTrue(first["split"])
            self.assertTrue(list(dst.glob("index.pck.part*")))
            (src/"index.pck").write_bytes(b"small-pck")
            generated = (src/"index.html").read_text()
            prefix = "const GODOT_CONFIG = "
            start = generated.index(prefix) + len(prefix)
            end = generated.index(";", start)
            config = json.loads(generated[start:end])
            config["fileSizes"]["index.pck"] = len(b"small-pck")
            (src/"index.html").write_text("<script>const GODOT_CONFIG = " + json.dumps(config) + ";</script>")
            second = prepare(src, dst, pck_limit=100, chunk_size=7)
            self.assertFalse(second["split"])
            self.assertEqual((dst/"index.pck").read_bytes(), b"small-pck")
            self.assertEqual(list(dst.glob("index.pck.part*")), [])
            html = (dst/"index.html").read_text()
            self.assertIn("split-pck-sw.js?v=" + SERVICE_WORKER_REVISION + "-" + _version(src), html)
            self.assertEqual(html.count("window.DZ_PCK_READY = (async () => {"), 1)
            self.assertEqual(html.count("Promise.resolve(window.DZ_PCK_READY).then(() => launchGodotEngine())"), 1)
            for name in ("index.audio.worklet.js", "index.audio.position.worklet.js"):
                self.assertEqual((dst/name).read_bytes(), (src/name).read_bytes())

    def test_generated_javascript_parses_with_node(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js is not installed")
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = make_fixture(Path(tmp), bytes(range(64)))
            prepare(src, dst, pck_limit=8, chunk_size=7)
            html = (dst/"index.html").read_text()
            inline = "\n".join(re.findall(r"<script>(.*?)</script>", html, re.S))
            inline_path = dst/"inline-check.js"
            inline_path.write_text(inline)
            subprocess.run([node, "--check", str(dst/"split-pck-sw.js")], check=True, capture_output=True, text=True)
            subprocess.run([node, "--check", str(inline_path)], check=True, capture_output=True, text=True)

if __name__ == "__main__":
    unittest.main(verbosity=2)
