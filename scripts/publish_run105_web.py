#!/usr/bin/env python3
"""Install a verified Godot Web export into the existing DROPZONE Xbox shell."""
from __future__ import annotations
import argparse, hashlib, json, re, shutil
from pathlib import Path

PCK_LIMIT = 95 * 1024 * 1024
CHUNK_SIZE = 50 * 1024 * 1024
SERVICE_WORKER_REVISION = "run105-publisher-v2"
CONFIG_RE = re.compile(r"const\s+GODOT_CONFIG\s*=\s*(\{.*?\});", re.S)
ENGINE = "const engine = new Engine(GODOT_CONFIG);"
LAUNCH = "launchGodotEngine(); // Start Godot after a WebGL 2 compatibility check."
GATED_LAUNCH = "Promise.resolve(window.DZ_PCK_READY).then(() => launchGodotEngine()).catch(err => { console.error(err); alert('Game-data loader failed. Refresh and try again.'); });"
READY_START = "window.DZ_PCK_READY = (async () => {"
READY_END = "})();"
REQUIRED = ("index.html", "index.js", "index.wasm", "index.pck",
            "index.audio.worklet.js", "index.audio.position.worklet.js", "build-info.txt")

RUN105_SOURCE_ARCHIVE_SHA256 = "d1c63d1250fe2bcb3807b8e2ad9763ea211443161ecf3554f6708f14055c0c27"
RUN105_SOURCE_MANIFEST_SHA256 = "a41f4e57bedb61ace4a41aaaf9be467e54deb34ec855553f94101abaee3039f3"
GODOT_VERSION_PREFIX = "4.7.2.stable"
RENDERER_LINE = "Renderer: GL Compatibility (WebGL2)"
WORKLETS_LINE = "Required audio worklets: index.audio.worklet.js, index.audio.position.worklet.js"

def _validate_build_info(path: Path) -> None:
    info = path.read_text(encoding="utf-8")
    lines = set(info.splitlines())
    expected = {
        "DROPZONE Run105 WebGL2 build",
        f"Source archive SHA-256: {RUN105_SOURCE_ARCHIVE_SHA256}",
        f"Source manifest SHA-256: {RUN105_SOURCE_MANIFEST_SHA256}",
        RENDERER_LINE,
        WORKLETS_LINE,
    }
    missing = sorted(expected - lines)
    version = re.search(r"^Godot:\s*(\S+)\s*$", info, re.M)
    if not version or not version.group(1).startswith(GODOT_VERSION_PREFIX):
        missing.append("Godot: 4.7.2.stable.*")
    if missing:
        raise SystemExit("Build provenance mismatch; missing or incorrect: " + "; ".join(missing))

def _version(source: Path) -> str:
    digest = hashlib.sha256()
    for name in ("index.pck", "index.js", "index.wasm", "index.audio.worklet.js", "index.audio.position.worklet.js"):
        digest.update(name.encode("utf-8") + b"\0")
        with (source/name).open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
    return digest.hexdigest()

def _service_worker(parts: list[str], split: bool) -> str:
    return f"""const PARTS = {json.dumps(parts)};
const USE_SPLIT = {str(split).lower()};
self.addEventListener('install', event => event.waitUntil(self.skipWaiting()));
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));
self.addEventListener('fetch', event => {{
  const request = event.request;
  if (request.method !== 'GET') return;
  const requested = new URL(request.url);
  const pck = new URL('index.pck', self.registration.scope);
  if (requested.pathname !== pck.pathname) return;
  if (!USE_SPLIT) {{ event.respondWith(fetch(request, {{cache:'no-store'}})); return; }}
  event.respondWith(new Response(new ReadableStream({{
    async start(controller) {{
      try {{
        for (const part of PARTS) {{
          const response = await fetch(new URL(part, self.registration.scope), {{cache:'no-store'}});
          if (!response.ok || !response.body) throw new Error('Missing game-data chunk: ' + part);
          const reader = response.body.getReader();
          while (true) {{
            const chunk = await reader.read();
            if (chunk.done) break;
            controller.enqueue(chunk.value);
          }}
        }}
        controller.close();
      }} catch (error) {{ controller.error(error); }}
    }}
  }}), {{headers:{{'Content-Type':'application/octet-stream','Cache-Control':'no-store'}}}}));
}});
"""

def _ready_code(worker_url: str) -> str:
    return """window.DZ_PCK_READY = (async () => {
  if (!('serviceWorker' in navigator)) throw new Error('This browser needs service-worker support for the game data.');
  const workerUrl = new URL('{WORKER_URL}', location.href).href;
  await navigator.serviceWorker.register(workerUrl);
  await navigator.serviceWorker.ready;
  const controlsCurrentBuild = () => navigator.serviceWorker.controller && navigator.serviceWorker.controller.scriptURL === workerUrl;
  if (!controlsCurrentBuild()) {
    await new Promise((resolve, reject) => {
      const onChange = () => {
        if (!controlsCurrentBuild()) return;
        clearTimeout(timer);
        navigator.serviceWorker.removeEventListener('controllerchange', onChange);
        resolve();
      };
      const timer = setTimeout(() => {
        navigator.serviceWorker.removeEventListener('controllerchange', onChange);
        reject(new Error('Game-data loader did not activate. Refresh the page.'));
      }, 15000);
      navigator.serviceWorker.addEventListener('controllerchange', onChange);
      onChange();
    });
  }
})();""".replace("{WORKER_URL}", worker_url)

def _replace_ready_code(shell: str, worker_url: str) -> str:
    start = shell.find(READY_START)
    if start < 0 or shell.find(READY_START, start + len(READY_START)) >= 0:
        raise SystemExit("Expected exactly one existing game-data readiness block")
    end = shell.find(READY_END, start)
    if end < 0:
        raise SystemExit("Existing game-data readiness block is unterminated")
    end += len(READY_END)
    return shell[:start] + _ready_code(worker_url) + shell[end:]

def prepare(source: Path, destination: Path, *, pck_limit: int = PCK_LIMIT,
            chunk_size: int = CHUNK_SIZE) -> dict:
    source, destination = source.resolve(), destination.resolve()
    if pck_limit < 1 or chunk_size < 1: raise ValueError("PCK limit and chunk size must be positive")
    missing = [n for n in REQUIRED if not (source/n).is_file() or (source/n).stat().st_size == 0]
    if missing: raise SystemExit("Missing/empty Godot Web export files: " + ", ".join(missing))
    _validate_build_info(source/"build-info.txt")
    generated = (source/"index.html").read_text(encoding="utf-8")
    gm = list(CONFIG_RE.finditer(generated))
    if len(gm) != 1: raise SystemExit(f"Expected one generated GODOT_CONFIG, found {len(gm)}")
    try: config = json.loads(gm[0].group(1))
    except json.JSONDecodeError as exc: raise SystemExit(f"Generated GODOT_CONFIG is invalid JSON: {exc}") from exc
    if not isinstance(config, dict) or config.get("executable") != "index":
        raise SystemExit("Generated export must use executable=index")
    shell_path = destination/"index.html"
    if not shell_path.is_file(): raise SystemExit("Existing Xbox launch shell is missing")
    shell = shell_path.read_text(encoding="utf-8")
    has_original_launch = shell.count(LAUNCH) == 1
    has_gated_launch = shell.count(GATED_LAUNCH) == 1
    if (len(list(CONFIG_RE.finditer(shell))) != 1 or shell.count(ENGINE) != 1
            or has_original_launch == has_gated_launch):
        raise SystemExit("Xbox shell config/engine/launch markers are missing or ambiguous")
    lines = shell.splitlines(keepends=True)
    cleanup = [line for line in lines if "getRegistrations()" in line and "unregister()" in line and "/dropzone/" in line]
    if len(cleanup) > 1: raise SystemExit("Multiple legacy service-worker cleanup lines; refusing ambiguous edit")
    if cleanup: shell = "".join(line for line in lines if line not in cleanup)
    cfg = json.dumps(config, separators=(",", ":"))
    shell, count = CONFIG_RE.subn(lambda _m: "const GODOT_CONFIG = " + cfg + ";", shell, count=1)
    if count != 1: raise SystemExit("Failed to replace Godot configuration")
    destination.mkdir(parents=True, exist_ok=True)
    for stale in destination.glob("index.pck.part*"):
        if stale.is_file(): stale.unlink()
    sw = destination/"split-pck-sw.js"
    if sw.exists(): sw.unlink()
    old_pck = destination/"index.pck"
    if old_pck.exists(): old_pck.unlink()
    for name in ("index.js", "index.wasm", "index.audio.worklet.js", "index.audio.position.worklet.js"):
        shutil.copy2(source/name, destination/name)
    pck = source/"index.pck"
    size = pck.stat().st_size
    worker_url = "./split-pck-sw.js?v=" + SERVICE_WORKER_REVISION + "-" + _version(source)
    parts = []
    if size > pck_limit:
        with pck.open("rb") as stream:
            i = 0
            while True:
                data = stream.read(chunk_size)
                if not data: break
                name = f"index.pck.part{i}"
                (destination/name).write_bytes(data)
                parts.append(name)
                i += 1
        if not parts: raise SystemExit("Large PCK produced no chunks")
        sw.write_text(_service_worker(parts, True), encoding="utf-8")
    else:
        shutil.copy2(pck, destination/"index.pck")
        sw.write_text(_service_worker([], False), encoding="utf-8")
    if has_original_launch:
        if READY_START in shell:
            raise SystemExit("Unmarked game-data readiness block; refusing ambiguous shell edit")
        shell = shell.replace(ENGINE, ENGINE + "\n" + _ready_code(worker_url), 1)
        shell = shell.replace(LAUNCH, GATED_LAUNCH, 1)
    else:
        shell = _replace_ready_code(shell, worker_url)
    if (LAUNCH in shell or shell.count(GATED_LAUNCH) != 1
            or shell.count(READY_START) != 1 or shell.count(ENGINE) != 1):
        raise SystemExit("Godot launch is not gated on exactly one current game-data readiness block")
    if "getRegistrations()" in shell and "unregister()" in shell and "/dropzone/" in shell:
        raise SystemExit("Legacy service-worker cleanup remains in the Xbox shell")
    shell_path.write_text(shell, encoding="utf-8")
    for name in ("BUILD-INFO.txt", "BUILD_INFO.txt"):
        shutil.copy2(source/"build-info.txt", destination/name)
    installed = ["index.html", "index.js", "index.wasm", "index.audio.worklet.js",
                 "index.audio.position.worklet.js", "BUILD-INFO.txt", "BUILD_INFO.txt", "split-pck-sw.js"]
    installed += parts
    if not parts: installed.append("index.pck")
    for name in installed:
        if not (destination/name).is_file() or (destination/name).stat().st_size == 0:
            raise SystemExit("Installed web file missing/empty: " + name)
    return {"pck_size": size, "split": bool(parts), "parts": parts, "installed": installed, "service_worker_url": worker_url}

def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(prepare(args.source, args.destination), indent=2))

if __name__ == "__main__":
    main()
