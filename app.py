import json
import os
import pathlib
import shutil
import subprocess
import threading
import time
import uuid
from typing import Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import music as music_gen
import renderer

BASE_DIR = pathlib.Path(__file__).resolve().parent
PYTHON_BIN = str(BASE_DIR / ".venv" / "bin" / "python")
TILE_CACHE_DIR = BASE_DIR / "tile_cache"
JOBS_DIR = BASE_DIR / "jobs"
STATIC_DIR = BASE_DIR / "static"
SAMPLES_DIR = BASE_DIR / "samples"

TILE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
JOBS_DIR.mkdir(parents=True, exist_ok=True)
STATIC_DIR.mkdir(parents=True, exist_ok=True)
SAMPLES_DIR.mkdir(parents=True, exist_ok=True)

SAMPLE_CATALOG = {
	"korea": {
		"id": "korea",
		"label": "South Korea Journey (Seoul → Busan → Gangneung)",
		"file": "sample_korea_roadtrip_2026.json",
		"default_title": "South Korea 2026",
	},
	"usa": {
		"id": "usa",
		"label": "California Coast & Vegas (SF → LA → Tahoe)",
		"file": "sample_usa_westcoast_2026.json",
		"default_title": "West Coast 2026",
	},
	"europe": {
		"id": "europe",
		"label": "Europe Rail Loop (London → Paris → Milan → Rome)",
		"file": "sample_europe_rail_2026.json",
		"default_title": "Europe Rail 2026",
	},
}

app = FastAPI(title="Travel Timeline Reel Studio")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

JOBS = {}


def _job_dir(job_id: str) -> pathlib.Path:
	# Sanitize single-segment UUID job ID to prevent path traversal
	clean = "".join(c for c in job_id if c.isalnum() or c == "-")
	d = JOBS_DIR / clean
	if not d.exists():
		raise HTTPException(status_code=404, detail="Session/job not found")
	return d


@app.get("/", response_class=HTMLResponse)
def index():
	return (STATIC_DIR / "index.html").read_text(encoding="utf-8")


@app.get("/api/samples")
def list_samples():
	items = []
	for sid, meta in SAMPLE_CATALOG.items():
		p = SAMPLES_DIR / meta["file"]
		if p.exists():
			items.append({**meta, "download_url": f"/api/samples/{sid}/download"})
	return {"samples": items}


@app.get("/api/samples/{sample_id}/download")
def download_sample(sample_id: str):
	meta = SAMPLE_CATALOG.get(sample_id)
	if not meta:
		raise HTTPException(status_code=404, detail="Sample not found")
	p = SAMPLES_DIR / meta["file"]
	if not p.exists():
		raise HTTPException(status_code=404, detail="Sample file missing")
	return FileResponse(p, media_type="application/json", filename=meta["file"])


@app.post("/api/load-sample")
def load_sample(sample_id: str = Form("korea")):
	meta = SAMPLE_CATALOG.get(sample_id)
	if not meta:
		raise HTTPException(status_code=404, detail="Unknown sample ID")
	src = SAMPLES_DIR / meta["file"]
	if not src.exists():
		raise HTTPException(status_code=404, detail="Sample file missing")

	job_id = str(uuid.uuid4())[:12]
	jdir = JOBS_DIR / job_id
	jdir.mkdir(parents=True, exist_ok=True)
	tl_path = jdir / "Timeline.json"
	shutil.copy2(src, tl_path)

	years = renderer.list_years(str(tl_path))
	JOBS[job_id] = {
		"job_id": job_id,
		"timeline_path": str(tl_path),
		"avatar_path": "",
		"custom_music_path": "",
		"years": years,
		"status": "uploaded",
		"progress_pct": 0,
		"stage": "Ready",
		"message": f"Loaded sample: {meta['label']}",
		"previews": [],
		"video_path": "",
		"size_mb": 0.0,
	}
	return {
		"job_id": job_id,
		"filename": meta["file"],
		"default_title": meta["default_title"],
		"years": years,
		"avatar_url": "",
		"has_custom_music": False,
	}


@app.post("/api/upload")
async def upload_assets(
	timeline_json: UploadFile = File(...),
	avatar: Optional[UploadFile] = File(None),
	music_file: Optional[UploadFile] = File(None),
):
	job_id = str(uuid.uuid4())[:12]
	jdir = JOBS_DIR / job_id
	jdir.mkdir(parents=True, exist_ok=True)

	tl_path = jdir / "Timeline.json"
	tl_bytes = await timeline_json.read()
	tl_path.write_bytes(tl_bytes)

	try:
		years = renderer.list_years(str(tl_path))
	except Exception as exc:
		raise HTTPException(status_code=400, detail=f"Invalid Timeline JSON: {exc}")

	avatar_path = ""
	avatar_url = ""
	if avatar and avatar.filename:
		ext = pathlib.Path(avatar.filename).suffix.lower() or ".png"
		av_p = jdir / f"avatar{ext}"
		av_p.write_bytes(await avatar.read())
		avatar_path = str(av_p)
		avatar_url = f"/api/jobs/{job_id}/avatar"

	custom_music_path = ""
	if music_file and music_file.filename:
		m_ext = pathlib.Path(music_file.filename).suffix.lower() or ".mp3"
		mp = jdir / f"custom_music{m_ext}"
		mp.write_bytes(await music_file.read())
		custom_music_path = str(mp)

	JOBS[job_id] = {
		"job_id": job_id,
		"timeline_path": str(tl_path),
		"avatar_path": avatar_path,
		"custom_music_path": custom_music_path,
		"years": years,
		"status": "uploaded",
		"progress_pct": 0,
		"stage": "Ready",
		"message": "Timeline JSON uploaded.",
		"previews": [],
		"video_path": "",
		"size_mb": 0.0,
	}

	return {
		"job_id": job_id,
		"filename": timeline_json.filename,
		"years": years,
		"avatar_url": avatar_url,
		"has_custom_music": bool(custom_music_path),
	}


@app.post("/api/update-media")
async def update_media(
	job_id: str = Form(...),
	avatar: Optional[UploadFile] = File(None),
	music_file: Optional[UploadFile] = File(None),
):
	jdir = _job_dir(job_id)
	state = JOBS.setdefault(job_id, {"job_id": job_id, "timeline_path": str(jdir / "Timeline.json")})
	avatar_url = ""
	if avatar and avatar.filename:
		for old in jdir.glob("avatar.*"):
			old.unlink(missing_ok=True)
		ext = pathlib.Path(avatar.filename).suffix.lower() or ".png"
		av_p = jdir / f"avatar{ext}"
		av_p.write_bytes(await avatar.read())
		state["avatar_path"] = str(av_p)
		avatar_url = f"/api/jobs/{job_id}/avatar?t={int(time.time())}"
	if music_file and music_file.filename:
		for old in jdir.glob("custom_music.*"):
			old.unlink(missing_ok=True)
		m_ext = pathlib.Path(music_file.filename).suffix.lower() or ".mp3"
		mp = jdir / f"custom_music{m_ext}"
		mp.write_bytes(await music_file.read())
		state["custom_music_path"] = str(mp)
	return {"ok": True, "avatar_url": avatar_url, "has_custom_music": bool(state.get("custom_music_path"))}


@app.post("/api/analyze")
def analyze_timeline(
	job_id: str = Form(...),
	year: int = Form(2026),
	min_trip_km: float = Form(5.0),
	home_radius_km: float = Form(5.0),
):
	jdir = _job_dir(job_id)
	tl_path = jdir / "Timeline.json"
	try:
		trips, _, stats = renderer.load_timeline_trips(
			str(tl_path), year, home_radius_km, min_trip_km, TILE_CACHE_DIR
		)
	except Exception as exc:
		raise HTTPException(status_code=400, detail=str(exc))

	trip_rows = [
		{
			"id": t["id"],
			"dest": t["dest"],
			"total_km": round(t["total_km"], 1),
			"max_from_home": round(t["max_from_home"], 1),
			"start_date": t["start_date"],
			"end_date": t["end_date"],
			"color": f"rgb({t['color'][0]},{t['color'][1]},{t['color'][2]})",
		}
		for t in trips
	]
	return {"stats": stats, "trips": trip_rows}


@app.post("/api/previews")
def generate_previews(
	job_id: str = Form(...),
	year: int = Form(2026),
	min_trip_km: float = Form(5.0),
	home_radius_km: float = Form(5.0),
	map_style: str = Form("sat_osm"),
	title: str = Form(""),
	subtitle: str = Form(""),
	duration: int = Form(48),
):
	jdir = _job_dir(job_id)
	state = JOBS.setdefault(job_id, {"job_id": job_id})
	prev_dir = jdir / "previews"
	for p in prev_dir.glob("*.png"):
		p.unlink(missing_ok=True)

	cmd = [
		PYTHON_BIN, str(BASE_DIR / "renderer.py"),
		"--mode", "previews",
		"--timeline", str(jdir / "Timeline.json"),
		"--avatar", state.get("avatar_path", ""),
		"--year", str(year),
		"--min-trip-km", str(min_trip_km),
		"--home-radius-km", str(home_radius_km),
		"--map-style", map_style,
		"--title", title or f"My Travel Timeline {year}",
		"--subtitle", subtitle,
		"--duration", str(duration),
		"--cache-dir", str(TILE_CACHE_DIR),
		"--preview-dir", str(prev_dir),
	]
	proc = subprocess.run(cmd, capture_output=True, text=True)
	if proc.returncode != 0:
		raise HTTPException(status_code=500, detail=proc.stderr or proc.stdout or "Preview generation failed.")

	ts = int(time.time())
	urls = [f"/api/jobs/{job_id}/previews/{p.name}?t={ts}" for p in sorted(prev_dir.glob("*.png"))]
	state["previews"] = urls
	return {"previews": urls}


def _run_render_worker(
	job_id: str,
	jdir: pathlib.Path,
	year: int,
	min_trip_km: float,
	home_radius_km: float,
	map_style: str,
	title: str,
	subtitle: str,
	duration: int,
	music_mode: str,
):
	state = JOBS[job_id]
	try:
		music_path = "none"
		if music_mode == "auto":
			state.update({"status": "running", "stage": "Music", "progress_pct": 5, "message": "Synthesizing & mastering travel soundtrack..."})
			m4a = jdir / f"auto_music_{duration}s.m4a"
			music_gen.generate_music(float(duration), m4a)
			music_path = str(m4a)
		elif music_mode == "custom" and state.get("custom_music_path"):
			music_path = state["custom_music_path"]

		out_mp4 = jdir / f"timeline_reel_{year}_{map_style}.mp4"
		state.update({"stage": "Preparing Map", "progress_pct": 12, "message": "Fetching & blending map tiles..."})

		cmd = [
			PYTHON_BIN, str(BASE_DIR / "renderer.py"),
			"--mode", "video",
			"--timeline", str(jdir / "Timeline.json"),
			"--avatar", state.get("avatar_path", ""),
			"--year", str(year),
			"--min-trip-km", str(min_trip_km),
			"--home-radius-km", str(home_radius_km),
			"--map-style", map_style,
			"--title", title or f"My Travel Timeline {year}",
			"--subtitle", subtitle,
			"--duration", str(duration),
			"--music", music_path,
			"--cache-dir", str(TILE_CACHE_DIR),
			"--out", str(out_mp4),
		]
		if os.environ.get("RENDER_WORKERS"):
			cmd += ["--workers", os.environ["RENDER_WORKERS"]]
		proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
		for line in proc.stdout:
			line = line.strip()
			if line.startswith("STAGE "):
				state["message"] = line[6:]
			elif line.startswith("Downloading "):
				state["message"] = line
			elif line.startswith("PROGRESS_FRAME "):
				parts = line.split()
				if len(parts) == 3:
					cur, tot = int(parts[1]), max(1, int(parts[2]))
					pct = min(98, 15 + int((cur / tot) * 83))
					state["stage"] = "Rendering Frames"
					state["progress_pct"] = pct
					state["message"] = f"Rendered & encoded {cur} / {tot} frames ({pct}%)"
		rc = proc.wait()
		if rc != 0 or not out_mp4.exists():
			state.update({"status": "error", "stage": "Failed", "message": "Video render exited with error."})
			return

		size_mb = round(out_mp4.stat().st_size / (1024 * 1024), 1)
		ts = int(time.time())
		state.update({
			"status": "done",
			"progress_pct": 100,
			"stage": "Completed",
			"message": f"Reel ready ({size_mb} MB)",
			"video_path": str(out_mp4),
			"video_url": f"/api/jobs/{job_id}/video?t={ts}",
			"download_url": f"/api/jobs/{job_id}/video?download=1",
			"size_mb": size_mb,
		})
	except Exception as exc:
		state.update({"status": "error", "stage": "Failed", "message": str(exc)})


@app.post("/api/render")
def start_render(
	job_id: str = Form(...),
	year: int = Form(2026),
	min_trip_km: float = Form(5.0),
	home_radius_km: float = Form(5.0),
	map_style: str = Form("sat_osm"),
	title: str = Form(""),
	subtitle: str = Form(""),
	duration: int = Form(48),
	music_mode: str = Form("auto"),
):
	jdir = _job_dir(job_id)
	state = JOBS.setdefault(job_id, {"job_id": job_id})
	if state.get("status") == "running":
		return {"status": "running", "job_id": job_id}

	state.update({"status": "running", "progress_pct": 2, "stage": "Queued", "message": "Starting render worker...", "video_url": "", "download_url": ""})
	th = threading.Thread(
		target=_run_render_worker,
		args=(job_id, jdir, year, min_trip_km, home_radius_km, map_style, title, subtitle, duration, music_mode),
		daemon=True,
	)
	th.start()
	return {"status": "running", "job_id": job_id}


@app.get("/api/status/{job_id}")
def render_status(job_id: str):
	if job_id not in JOBS:
		raise HTTPException(status_code=404, detail="Job not found")
	return JOBS[job_id]


@app.get("/api/jobs/{job_id}/avatar")
def get_avatar(job_id: str):
	jdir = _job_dir(job_id)
	for p in jdir.glob("avatar.*"):
		return FileResponse(p)
	raise HTTPException(status_code=404, detail="No avatar uploaded")


@app.get("/api/jobs/{job_id}/previews/{filename}")
def get_preview(job_id: str, filename: str):
	jdir = _job_dir(job_id)
	safe_name = pathlib.Path(filename).name
	p = jdir / "previews" / safe_name
	if not p.exists():
		raise HTTPException(status_code=404, detail="Preview not found")
	return FileResponse(p, media_type="image/png")


@app.get("/api/jobs/{job_id}/video")
def get_video(job_id: str, download: int = 0):
	state = JOBS.get(job_id)
	if not state or not state.get("video_path") or not os.path.exists(state["video_path"]):
		raise HTTPException(status_code=404, detail="Video not ready yet")
	vp = pathlib.Path(state["video_path"])
	if download:
		return FileResponse(vp, media_type="video/mp4", filename=vp.name)
	return FileResponse(vp, media_type="video/mp4")
