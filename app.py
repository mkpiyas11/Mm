import os, time, json, base64, hmac, logging, mimetypes, threading, io, zipfile, subprocess, sys, signal, shutil
from pathlib import Path
from urllib.parse import unquote
from wsgiref.simple_server import make_server

ROOT = Path(__file__).resolve().parent
LOG_FILE = Path(os.environ.get("APP_LOG_FILE", str(ROOT / "app.log")))
STARTED = time.time()
UPLOAD_ROOT = ROOT / "uploaded_python"
UPLOAD_ROOT.mkdir(exist_ok=True)
MAX_UPLOAD = 20 * 1024 * 1024
MAX_EXTRACTED = 100 * 1024 * 1024
MAX_FILES = 150
_run_lock = threading.Lock()
_run_process = None
_run_log_path = ROOT / "python_run.log"
_run_script = ""
_run_started = 0.0

logging.basicConfig(filename=str(LOG_FILE), level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("pu-dashboard")

_worker_lock = threading.Lock()
_worker_running = True
_worker_last_beat = time.time()
_worker_stop = threading.Event()

def _worker_loop():
    global _worker_last_beat, _worker_running
    logger.info("PU background monitor started")
    while not _worker_stop.wait(5):
        with _worker_lock:
            _worker_last_beat = time.time()
    with _worker_lock:
        _worker_running = False
    logger.info("PU background monitor stopped")

_worker_thread = threading.Thread(target=_worker_loop, name="pu-background-monitor", daemon=True)
_worker_thread.start()

def response(start_response, status, body, content_type="application/json; charset=utf-8", headers=None):
    data = body.encode("utf-8") if isinstance(body, str) else body
    hdrs = [("Content-Type", content_type), ("Content-Length", str(len(data))), ("Cache-Control", "no-store")]
    if headers: hdrs.extend(headers)
    start_response(status, hdrs)
    return [data]

def authorized(environ):
    expected = os.environ.get("DASHBOARD_PASSWORD", "")
    if not expected: return False
    auth = environ.get("HTTP_AUTHORIZATION", "")
    if not auth.startswith("Basic "): return False
    try:
        raw = base64.b64decode(auth[6:]).decode("utf-8")
        _, supplied = raw.split(":", 1)
        return hmac.compare_digest(supplied, expected)
    except Exception:
        return False

def read_body(environ, limit):
    try: length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError: length = 0
    if length <= 0 or length > limit: raise ValueError("invalid_or_too_large_body")
    return environ["wsgi.input"].read(length)

def safe_extract_zip(raw):
    if len(raw) > MAX_UPLOAD: raise ValueError("ZIP exceeds 20 MB limit")
    target = UPLOAD_ROOT / ("package_" + str(time.time_ns()))
    target.mkdir(parents=True, exist_ok=False)
    total = 0; count = 0
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            for info in zf.infolist():
                if info.is_dir(): continue
                count += 1; total += info.file_size
                if count > MAX_FILES or total > MAX_EXTRACTED: raise ValueError("ZIP contains too many or too-large files")
                name = info.filename.replace("\\", "/")
                parts = Path(name).parts
                if name.startswith("/") or ".." in parts or not parts or info.flag_bits & 1:
                    raise ValueError("ZIP contains an unsafe path or encrypted file")
                # Accept only Python source and plain-text dependency declarations.
                if Path(name).suffix.lower() not in (".py", ".txt", ".md", ".json", ".toml", ".ini", ".cfg"):
                    continue
                dest = target.joinpath(*parts)
                dest.parent.mkdir(parents=True, exist_ok=True)
                data = zf.read(info)
                dest.write_bytes(data)
        scripts = [str(p.relative_to(target)) for p in target.rglob("*.py") if p.is_file()]
        if not scripts: raise ValueError("ZIP contains no Python (.py) files")
        return target, scripts
    except Exception:
        shutil.rmtree(target, ignore_errors=True)
        raise

def get_run_status():
    global _run_process
    with _run_lock:
        p = _run_process
        running = bool(p and p.poll() is None)
        return {"running": running, "script": _run_script,
                "pid": p.pid if running else None,
                "exit_code": None if running else (p.returncode if p else None)}

def stop_python_process():
    global _run_process
    with _run_lock:
        p = _run_process
        if p and p.poll() is None:
            p.terminate()
            try: p.wait(timeout=3)
            except subprocess.TimeoutExpired: p.kill()
            return True
    return False

def application(environ, start_response):
    path = environ.get("PATH_INFO", "/")
    method = environ.get("REQUEST_METHOD", "GET").upper()
    # Public health check and landing page: EthioDeploy probes GET / by default.
    # Keep these routes public so deployment health checks receive HTTP 200.
    if path in ("/health", "/healthz") and method == "GET":
        return response(start_response, "200 OK", json.dumps({"ok": True, "service": "PU Dashboard", "status": "online"}))
    if path == "/" and method == "GET":
        p = ROOT / "templates" / "index.html"
        return response(start_response, "200 OK", p.read_text(encoding="utf-8"), "text/html; charset=utf-8")
    if path.startswith("/static/") and method == "GET":
        rel = path[len("/static/"):]
        if ".." in rel or "/" in rel:
            return response(start_response, "404 Not Found", "Not found", "text/plain")
        p = ROOT / "static" / rel
        if not p.is_file(): return response(start_response, "404 Not Found", "Not found", "text/plain")
        ctype = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
        return response(start_response, "200 OK", p.read_bytes(), ctype)
    if not authorized(environ):
        return response(start_response, "401 Unauthorized",
                        json.dumps({"ok": False, "error": "authentication_required"}),
                        headers=[("WWW-Authenticate", 'Basic realm="PU Dashboard"')])
    if path == "/api/python/upload" and method == "POST":
        try:
            raw = read_body(environ, MAX_UPLOAD)
            folder, scripts = safe_extract_zip(raw)
            logger.info("Python ZIP uploaded: %s (%d scripts)", folder.name, len(scripts))
            return response(start_response, "201 Created", json.dumps({"ok": True, "package": folder.name, "scripts": scripts}))
        except Exception as e:
            return response(start_response, "400 Bad Request", json.dumps({"ok": False, "error": str(e)[:240]}))
    if path == "/api/python/packages" and method == "GET":
        packages = []
        for folder in sorted(UPLOAD_ROOT.glob("package_*"), reverse=True):
            if folder.is_dir():
                scripts = [str(p.relative_to(folder)) for p in folder.rglob("*.py") if p.is_file()]
                if scripts: packages.append({"name": folder.name, "scripts": scripts})
        return response(start_response, "200 OK", json.dumps({"ok": True, "packages": packages}))
    if path == "/api/python/run" and method == "POST":
        global _run_process, _run_script, _run_started
        try:
            payload = json.loads(read_body(environ, 4096) or b"{}")
            package = str(payload.get("package", "")); script = str(payload.get("script", ""))
            folder = (UPLOAD_ROOT / package).resolve()
            if folder.parent != UPLOAD_ROOT.resolve() or not folder.is_dir(): raise ValueError("Unknown package")
            if not script:
                available = [p for p in folder.rglob("*.py") if p.is_file()]
                preferred = ("main.py", "app.py", "bot.py", "run.py", "start.py")
                chosen = next((p for name in preferred for p in available if p.name.lower() == name), None)
                if chosen is None and len(available) == 1: chosen = available[0]
                if chosen is None:
                    raise ValueError("ZIP has multiple Python files and no main.py/app.py/bot.py/run.py/start.py. Set one as the entry file.")
                script = str(chosen.relative_to(folder))
            target = (folder / script).resolve()
            if folder not in target.parents or target.suffix != ".py" or not target.is_file(): raise ValueError("Invalid Python script")
            with _run_lock:
                if _run_process and _run_process.poll() is None: raise ValueError("A Python script is already running. Stop it first.")
                # Run only user-supplied, trusted scripts. This is process isolation, not a secure sandbox.
                log = open(_run_log_path, "w", encoding="utf-8")
                env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONIOENCODING": "utf-8", "HOME": str(folder)}
                _run_process = subprocess.Popen([sys.executable, str(target)], cwd=str(folder), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env, start_new_session=True)
                _run_script = package + "/" + script; _run_started = time.time()
            logger.info("Started uploaded Python script: %s", _run_script)
            return response(start_response, "200 OK", json.dumps({"ok": True, "message": "Python script started", "script": _run_script}))
        except Exception as e:
            return response(start_response, "400 Bad Request", json.dumps({"ok": False, "error": str(e)[:240]}))
    if path == "/api/python/stop" and method == "POST":
        stopped = stop_python_process()
        return response(start_response, "200 OK", json.dumps({"ok": True, "stopped": stopped}))
    if path == "/api/python/status" and method == "GET":
        return response(start_response, "200 OK", json.dumps({"ok": True, **get_run_status()}))
    if path == "/api/python/logs" and method == "GET":
        try: lines = _run_log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-150:] if _run_log_path.exists() else ["No Python run yet."]
        except OSError: lines = ["Unable to read Python output."]
        return response(start_response, "200 OK", json.dumps({"ok": True, "lines": lines}))
    if path == "/api/status" and method == "GET":
        with _worker_lock:
            beat = _worker_last_beat
            running = _worker_running and _worker_thread.is_alive()
        connected = running and (time.time() - beat < 16)
        data = {"ok": True, "service": "PU Dashboard",
                "status": "online" if connected else "disconnected",
                "backend_connection": "connected" if connected else "disconnected",
                "last_heartbeat_seconds_ago": round(time.time()-beat, 1),
                "uptime_seconds": int(time.time()-STARTED),
                "python": os.sys.version.split()[0],
                "backend_type": "built-in safe Python heartbeat monitor",
                "original_game_scripts_connected": False}
        return response(start_response, "200 OK", json.dumps(data))
    if path == "/api/logs" and method == "GET":
        try:
            lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-100:] if LOG_FILE.exists() else ["PU monitor is running."]
            return response(start_response, "200 OK", json.dumps({"ok": True, "lines": lines}))
        except OSError:
            return response(start_response, "500 Internal Server Error", json.dumps({"ok": False, "lines": ["Unable to read log file."]}))
    if path == "/api/log" and method == "POST":
        try:
            length = min(int(environ.get("CONTENT_LENGTH") or 0), 4096)
            payload = json.loads(environ["wsgi.input"].read(length) or b"{}")
            message = str(payload.get("message", "")).strip()[:500]
            if not message: raise ValueError()
            logger.info("%s", message)
            return response(start_response, "200 OK", json.dumps({"ok": True}))
        except Exception:
            return response(start_response, "400 Bad Request", json.dumps({"ok": False, "error": "valid_message_required"}))
    return response(start_response, "404 Not Found", json.dumps({"ok": False, "error": "not_found"}))

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    with make_server("0.0.0.0", port, application) as server:
        print(f"PU Dashboard listening on 0.0.0.0:{port}")
        server.serve_forever()
