# SPDX-License-Identifier: Apache-2.0
"""Authenticated queue API for the Cycles standalone XML renderer."""
from __future__ import annotations

import json
import os
import queue
import secrets
import shutil
import sqlite3
import stat
import subprocess
import threading
import time
import uuid
import zipfile
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

DATA = Path(os.getenv("ERIMAR_CYCLES_DATA_DIR", "/var/lib/erimar-cycles")).resolve()
JOBS = DATA / "jobs"
DB = DATA / "jobs.sqlite3"
BIN = os.getenv("ERIMAR_CYCLES_BIN", "/opt/cycles-src/install/cycles")
TOKEN = os.getenv("ERIMAR_CYCLES_API_TOKEN", "")
DEVICE = os.getenv("ERIMAR_CYCLES_DEVICE", "CPU").upper()
TIMEOUT = int(os.getenv("ERIMAR_CYCLES_JOB_TIMEOUT_SECONDS", "3600"))
MAX_UPLOAD = int(os.getenv("ERIMAR_CYCLES_MAX_UPLOAD_BYTES", str(25 * 1024 * 1024)))
MAX_UNPACKED = int(os.getenv("ERIMAR_CYCLES_MAX_UNPACKED_BYTES", str(250 * 1024 * 1024)))
MAX_QUEUE = int(os.getenv("ERIMAR_CYCLES_MAX_QUEUE", "12"))
MAX_SAMPLES = int(os.getenv("ERIMAR_CYCLES_MAX_SAMPLES", "512"))
MAX_WIDTH = int(os.getenv("ERIMAR_CYCLES_MAX_WIDTH", "3840"))
MAX_HEIGHT = int(os.getenv("ERIMAR_CYCLES_MAX_HEIGHT", "2160"))
MAX_PIXELS = int(os.getenv("ERIMAR_CYCLES_MAX_PIXELS", str(3840 * 2160)))
MAX_THREADS = int(os.getenv("ERIMAR_CYCLES_MAX_THREADS", "32"))
if len(TOKEN) < 32:
    raise RuntimeError("ERIMAR_CYCLES_API_TOKEN must contain at least 32 random characters.")
if DEVICE not in {"CPU", "CUDA", "OPTIX", "HIP"}:
    raise RuntimeError("ERIMAR_CYCLES_DEVICE must be CPU, CUDA, OPTIX or HIP.")

security = HTTPBearer(auto_error=False)
work: queue.Queue[str] = queue.Queue()
stopping = threading.Event()
worker: threading.Thread | None = None


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def db():
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def get_job(job_id: str):
    with db() as conn:
        return conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()


def set_job(job_id: str, **fields):
    allowed = {"status", "updated_at", "duration_seconds", "error"}
    if not fields or not set(fields).issubset(allowed):
        raise ValueError("Invalid job update fields.")
    columns = list(fields)
    sql = "UPDATE jobs SET " + ", ".join(f"{key}=?" for key in columns) + " WHERE id=?"
    with db() as conn:
        conn.execute(sql, (*[fields[key] for key in columns], job_id))


def within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def validate_asset(value: str, job_dir: Path):
    rel = PurePosixPath(value.replace("\\", "/"))
    if rel.is_absolute() or any(part in {"..", ""} for part in rel.parts):
        raise ValueError("Scene contains an absolute or traversing asset path.")
    asset = (job_dir / Path(*rel.parts)).resolve()
    if not within(asset, job_dir) or not asset.is_file():
        raise ValueError(f"Scene asset is missing or outside the package: {value}")


def validate_xml(scene: Path, job_dir: Path):
    raw = scene.read_bytes()
    if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise ValueError("DOCTYPE and ENTITY declarations are not accepted.")
    root = ElementTree.fromstring(raw)
    path_attrs = {"src", "filename", "filepath", "file_path", "file"}
    for node in root.iter():
        for key, value in node.attrib.items():
            if key.lower() in path_attrs and value.strip():
                validate_asset(value.strip(), job_dir)


def extract_zip(payload: bytes, job_dir: Path) -> Path:
    total = 0
    file_count = 0
    with zipfile.ZipFile(__import__("io").BytesIO(payload)) as archive:
        members = archive.infolist()
        if len(members) > 300:
            raise ValueError("Archive contains too many entries.")
        for item in members:
            rel = PurePosixPath(item.filename.replace("\\", "/"))
            if rel.is_absolute() or any(part in {"..", ""} for part in rel.parts):
                raise ValueError("Archive contains an unsafe path.")
            if stat.S_ISLNK(item.external_attr >> 16):
                raise ValueError("Symbolic links are not allowed.")
            total += item.file_size
            if total > MAX_UNPACKED:
                raise ValueError("Unpacked archive exceeds the configured size limit.")
            target = (job_dir / Path(*rel.parts)).resolve()
            if not within(target, job_dir):
                raise ValueError("Archive entry escapes the job directory.")
            if item.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(item) as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst)
            file_count += 1
    scenes = list(job_dir.rglob("*.xml"))
    if len(scenes) != 1 or file_count == 0:
        raise ValueError("Package must contain files and exactly one .xml scene.")
    return scenes[0]


def save_scene_upload(filename: str, payload: bytes, job_dir: Path) -> Path:
    if not payload or len(payload) > MAX_UPLOAD:
        raise ValueError("Scene is empty or exceeds the upload size limit.")
    suffix = Path(filename).suffix.lower()
    if suffix == ".xml":
        scene = job_dir / "scene.xml"
        scene.write_bytes(payload)
    elif suffix == ".zip":
        scene = extract_zip(payload, job_dir)
    else:
        raise ValueError("Only .xml and .zip are supported; .blend files are not supported.")
    validate_xml(scene, job_dir)
    return scene


def run_job(job_id: str):
    row = get_job(job_id)
    if row is None:
        return
    job_dir = Path(row["job_dir"]).resolve()
    scene = Path(row["scene_path"]).resolve()
    output = Path(row["output_path"]).resolve()
    if not within(job_dir, JOBS) or not within(scene, job_dir) or not within(output, job_dir):
        set_job(job_id, status="failed", updated_at=now(), error="Stored job paths failed validation.")
        return
    if not Path(BIN).is_file():
        set_job(job_id, status="failed", updated_at=now(), error="Cycles standalone binary is not installed.")
        return
    opts = json.loads(row["options_json"])
    set_job(job_id, status="running", updated_at=now(), error=None)
    started = time.monotonic()
    command = [BIN, "--background", "--quiet", "--device", DEVICE,
               "--samples", str(opts["samples"]), "--width", str(opts["width"]),
               "--height", str(opts["height"]), "--threads", str(opts["threads"]),
               "--output", str(output), str(scene)]
    try:
        result = subprocess.run(command, cwd=job_dir, capture_output=True, text=True,
                                timeout=TIMEOUT, check=False,
                                env={**os.environ, "OMP_NUM_THREADS": str(opts["threads"])})
        duration = round(time.monotonic() - started, 3)
        if result.returncode or not output.is_file() or not output.stat().st_size:
            error = (result.stderr or result.stdout or "Cycles exited without output.")[-1500:]
            set_job(job_id, status="failed", updated_at=now(), duration_seconds=duration, error=error)
        else:
            set_job(job_id, status="completed", updated_at=now(), duration_seconds=duration, error=None)
    except subprocess.TimeoutExpired:
        set_job(job_id, status="failed", updated_at=now(), duration_seconds=round(time.monotonic() - started, 3), error="Render exceeded configured timeout.")
    except Exception as exc:
        set_job(job_id, status="failed", updated_at=now(), duration_seconds=round(time.monotonic() - started, 3), error=str(exc)[:1500])


def work_loop():
    while not stopping.is_set():
        try:
            job_id = work.get(timeout=1)
        except queue.Empty:
            continue
        try:
            run_job(job_id)
        finally:
            work.task_done()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global worker
    DATA.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, status TEXT NOT NULL, job_dir TEXT NOT NULL,
            scene_path TEXT NOT NULL, output_path TEXT NOT NULL, options_json TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, duration_seconds REAL, error TEXT
        )""")
        conn.execute("UPDATE jobs SET status='queued', updated_at=? WHERE status='running'", (now(),))
        pending = conn.execute("SELECT id FROM jobs WHERE status='queued' ORDER BY created_at").fetchall()
    for row in pending:
        work.put(row["id"])
    stopping.clear()
    worker = threading.Thread(target=work_loop, name="erimar-cycles-worker", daemon=True)
    worker.start()
    yield
    stopping.set()
    if worker:
        worker.join(timeout=3)


app = FastAPI(title="ERIMAR Cycles Adapter", version="0.1.0", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)


def require_token(credentials: HTTPAuthorizationCredentials | None = Depends(security)):
    if credentials is None or credentials.scheme.lower() != "bearer" or not secrets.compare_digest(credentials.credentials, TOKEN):
        raise HTTPException(status_code=401, detail="A valid bearer token is required.", headers={"WWW-Authenticate": "Bearer"})


@app.get("/healthz")
def healthz():
    available = Path(BIN).is_file()
    return {"status": "ok" if available else "degraded", "service": "erimar-cycles-adapter", "renderer_available": available}


@app.get("/v1/capabilities", dependencies=[Depends(require_token)])
def capabilities():
    return {"engine": "Cycles standalone", "input_formats": ["xml", "zip"], "output_format": "png",
            "device": DEVICE, "engine_has_volume_closures": True, "vdb_xml_import_verified": False,
            "fog_smoke_end_to_end_verified": False, "blender_blend_files": False,
            "note": "VDB/fog/smoke ingestion is not yet verified; this is not a full Blender .blend renderer."}


@app.post("/v1/jobs", status_code=202, dependencies=[Depends(require_token)])
async def submit_job(scene: UploadFile = File(...), samples: int = Form(32), width: int = Form(1920),
                     height: int = Form(1080), threads: int = Form(min(os.cpu_count() or 1, 8))):
    if not 1 <= samples <= MAX_SAMPLES:
        raise HTTPException(422, f"samples must be between 1 and {MAX_SAMPLES}.")
    if not 16 <= width <= MAX_WIDTH or not 16 <= height <= MAX_HEIGHT or width * height > MAX_PIXELS:
        raise HTTPException(422, "Requested resolution exceeds the configured limits.")
    if not 1 <= threads <= MAX_THREADS:
        raise HTTPException(422, f"threads must be between 1 and {MAX_THREADS}.")
    with db() as conn:
        active = conn.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0]
    if active >= MAX_QUEUE:
        raise HTTPException(429, "Render queue is full.")
    job_id = uuid.uuid4().hex
    job_dir = (JOBS / job_id).resolve()
    job_dir.mkdir(parents=True, exist_ok=False)
    try:
        payload = await scene.read(MAX_UPLOAD + 1)
        scene_path = save_scene_upload(scene.filename or "scene.xml", payload, job_dir)
    except (ValueError, zipfile.BadZipFile, ElementTree.ParseError) as exc:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise HTTPException(422, str(exc)) from exc
    finally:
        await scene.close()
    output = job_dir / "output.png"
    options = {"samples": samples, "width": width, "height": height, "threads": threads}
    with db() as conn:
        conn.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,NULL,NULL)",
                     (job_id, "queued", str(job_dir), str(scene_path), str(output), json.dumps(options), now(), now()))
    work.put(job_id)
    return {"job_id": job_id, "status": "queued", "status_url": f"/v1/jobs/{job_id}", "result_url": f"/v1/jobs/{job_id}/result"}


@app.get("/v1/jobs/{job_id}", dependencies=[Depends(require_token)])
def job_status(job_id: str):
    row = get_job(job_id)
    if row is None:
        raise HTTPException(404, "Job not found.")
    result = {"job_id": row["id"], "status": row["status"], "created_at": row["created_at"],
              "updated_at": row["updated_at"], "duration_seconds": row["duration_seconds"]}
    if row["error"]:
        result["error"] = row["error"]
    if row["status"] == "completed":
        result["result_url"] = f"/v1/jobs/{job_id}/result"
    return result


@app.get("/v1/jobs/{job_id}/result", dependencies=[Depends(require_token)])
def job_result(job_id: str):
    row = get_job(job_id)
    if row is None:
        raise HTTPException(404, "Job not found.")
    if row["status"] != "completed":
        raise HTTPException(409, "Render is not complete.")
    output = Path(row["output_path"]).resolve()
    if not within(output, JOBS) or not output.is_file():
        raise HTTPException(404, "Render output is unavailable.")
    return FileResponse(output, media_type="image/png", filename=f"erimar-cycles-{job_id}.png")
