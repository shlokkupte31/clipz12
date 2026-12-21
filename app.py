import os, uuid, json, shutil, subprocess, tempfile, re
from pathlib import Path
from typing import Optional, List
import requests
from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, HttpUrl

APP_DIR = Path(os.getenv("WORK_DIR", "/tmp/clipz12"))
APP_DIR.mkdir(parents=True, exist_ok=True)
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
MAX_MB = int(os.getenv("MAX_VIDEO_MB", "1500"))
app = FastAPI(title="Clipz12 FFmpeg Worker", version="1.0.0")

def run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode:
        raise RuntimeError((p.stderr or p.stdout)[-4000:])
    return p.stdout


def download_video(url: str, dest: Path):
    if not url.startswith(("https://", "http://")):
        raise ValueError("Invalid video URL")

    import yt_dlp

    with tempfile.TemporaryDirectory(dir=str(dest.parent)) as temp_dir:
        opts = {
            "format": "bv*+ba/b",
            "outtmpl": os.path.join(temp_dir, "source.%(ext)s"),
            "merge_output_format": "mp4",
            "noplaylist": True,
            "quiet": True,
            "postprocessors": [{
                "key": "FFmpegVideoRemuxer",
                "preferedformat": "mp4"
            }]
        }

        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])

        files = [
            f for f in Path(temp_dir).glob("source.*")
            if f.is_file() and f.suffix not in (
                ".json", ".part", ".jpg", ".webp"
            )
        ]

        if not files:
            raise ValueError("Video download failed")

        shutil.move(str(files[0]), str(dest))

    # Only allow public HTTP(S) URLs. Production deployments should add host allowlists
    # or a trusted object-storage signed URL policy to mitigate SSRF.
    if not url.startswith(("https://", "http://")):
        raise ValueError("video_url must start with http:// or https://")
    with requests.get(url, stream=True, timeout=(20, 300), allow_redirects=True) as r:
        r.raise_for_status()
        total = 0
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1024*1024):
                if chunk:
                    total += len(chunk)
                    if total > MAX_MB*1024*1024:
                        raise ValueError(f"Video exceeds MAX_VIDEO_MB={MAX_MB}")
                    f.write(chunk)

def probe(path: Path):
    raw = run(["ffprobe","-v","error","-show_entries","format=duration:stream=codec_type,width,height","-of","json",str(path)])
    d=json.loads(raw)
    duration=float(d.get("format",{}).get("duration",0))
    if duration <= 0: raise ValueError("Could not read video duration")
    streams=d.get("streams",[])
    video=next((s for s in streams if s.get("codec_type")=="video"),{})
    return {"duration_seconds":duration,"width":video.get("width"),"height":video.get("height")}

def transcribe(path: Path):
    if not OPENAI_API_KEY:
        raise ValueError("Set OPENAI_API_KEY on the worker to enable transcription.")
    # OpenAI transcription endpoint; split large audio into <= 24 MB chunks if needed.
    audio=path.with_suffix(".mp3")
    run(["ffmpeg","-y","-i",str(path),"-vn","-ac","1","-ar","16000","-b:a","64k",str(audio)])
    chunks=[]
    with open(audio,"rb") as f:
        data=f.read()
    max_bytes=24*1024*1024
    parts=[data[i:i+max_bytes] for i in range(0,len(data),max_bytes)]
    # Keep this starter worker conservative: reject very long audio rather than silently lose timestamps.
    if len(parts)>1:
        raise ValueError("Audio exceeds 24 MB. Configure chunked transcription before processing this long video.")
    resp=requests.post(
        "https://api.openai.com/v1/audio/transcriptions",
        headers={"Authorization":f"Bearer {OPENAI_API_KEY}"},
        files={"file":("audio.mp3",data,"audio/mpeg")},
        data={"model":"whisper-1","response_format":"verbose_json","timestamp_granularities[]":"segment"},
        timeout=600
    )
    if not resp.ok: raise RuntimeError(f"Transcription API {resp.status_code}: {resp.text[:1000]}")
    result=resp.json()
    return {"text":result.get("text",""),"segments":result.get("segments",[])}

def save_upload(upload: UploadFile, dest: Path):
    total=0
    with open(dest,"wb") as f:
        while True:
            chunk=upload.file.read(1024*1024)
            if not chunk: break
            total += len(chunk)
            if total > MAX_MB*1024*1024: raise ValueError(f"Video exceeds MAX_VIDEO_MB={MAX_MB}")
            f.write(chunk)

def source_from(video_url, upload):
    path=APP_DIR/f"{uuid.uuid4().hex}.mp4"
    if upload is not None: save_upload(upload,path)
    elif video_url: download_video(video_url,path)
    else: raise ValueError("Provide video_url or video_file.")
    return path

@app.get("/health")
def health():
    return {"ok":True,"service":"clipz12-ffmpeg-worker","ffmpeg":shutil.which("ffmpeg") is not None,"ffprobe":shutil.which("ffprobe") is not None,"transcription_configured":bool(OPENAI_API_KEY)}

@app.post("/analyze")
def analyze(video_url: Optional[str]=Form(None), video_file: Optional[UploadFile]=File(None)):
    path=None
    try:
        path=source_from(video_url,video_file)
        meta=probe(path)
        transcript=transcribe(path)
        return {"status":"analyzed","duration_seconds":meta["duration_seconds"],"width":meta["width"],"height":meta["height"],"transcript":transcript["text"],"segments":transcript["segments"]}
    except Exception as e:
        raise HTTPException(status_code=422,detail=str(e))
    finally:
        if path and path.exists(): path.unlink(missing_ok=True)

class Clip(BaseModel):
    clip_number: int
    start_seconds: float
    end_seconds: float
    hook: str=""
    title: str=""
    caption_text: str=""
    editing_notes: str=""

@app.post("/render")
def render(video_url: str=Form(...), clips_json: str=Form(...), caption_style: str=Form("Clean subtitles")):
    src=None
    job_id=uuid.uuid4().hex
    outdir=APP_DIR/job_id
    outdir.mkdir(parents=True,exist_ok=True)
    try:
        src=outdir/"source.mp4"
        download_video(video_url,src)
        meta=probe(src)
        clips=[Clip(**x) for x in json.loads(clips_json)]
        results=[]
        for c in clips:
            start=max(0,float(c.start_seconds)); end=min(meta["duration_seconds"],float(c.end_seconds))
            if end<=start: raise ValueError(f"Invalid timestamps for clip {c.clip_number}")
            target=outdir/f"clip-{c.clip_number}.mp4"
            vf="scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920"
            # Subtitles require an SRT file; this starter emits a clean vertical cut.
            # Caption burn-in is deliberately not faked; caption pipeline can be added next.
            run(["ffmpeg","-y","-ss",str(start),"-i",str(src),"-t",str(end-start),"-vf",vf,"-c:v","libx264","-preset","veryfast","-crf","23","-c:a","aac","-movflags","+faststart",str(target)])
            results.append({"clip_number":c.clip_number,"title":c.title,"hook":c.hook,"file_path":str(target),"status":"rendered"})
        return {"status":"rendered","jobId":job_id,"clips":results,"note":"Files are stored on worker disk. Add object storage and public signed URLs for downloadable delivery."}
    except Exception as e:
        shutil.rmtree(outdir,ignore_errors=True)
        raise HTTPException(status_code=422,detail=str(e))
