# Clipz12 FFmpeg Worker (starter)

Deploy this Docker service to a container host (for example Railway, Render, or Google Cloud Run). n8n Cloud calls it over HTTPS.

## Endpoints
- `GET /health`
- `POST /analyze` as multipart form: `video_url` OR `video_file`
- `POST /render` as multipart form: `video_url`, `clips_json`, optional `caption_style`

## Environment
- `OPENAI_API_KEY`: required for transcription
- `MAX_VIDEO_MB`: default 1500
- `WORK_DIR`: default `/tmp/clipz12`

## Important limitations of this starter
- `/analyze` transcribes audio and returns timestamped segments, then deletes the temporary source.
- `/render` downloads the source URL again and renders vertical 9:16 MP4 clips.
- `/render` currently returns worker-local file paths, NOT public download URLs. Add S3-compatible object storage (S3, Cloudflare R2, etc.) and signed URL generation before using this for customer delivery.
- This starter's renderer does not yet burn in captions. Caption styles are accepted as input but caption rendering must be added (SRT/ASS generation and FFmpeg subtitles filter) before claiming captions are implemented.
- Uploaded-file mode requires n8n to send the actual binary as multipart `video_file` to BOTH endpoints. The existing starter workflow currently sends only a binary property name, so its HTTP nodes must be changed.
- Add authentication (shared bearer token), request-size limits, URL allowlisting, persistent job storage, and cleanup policies before public production use.

## Local test
```bash
docker build -t clipz12-worker .
docker run --rm -p 8080:8080 -e OPENAI_API_KEY=YOUR_KEY clipz12-worker
curl http://localhost:8080/health
```
