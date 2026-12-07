"""HTTP API for the web UI.

All endpoints operate on the project directory (see paths.py) so the CLI and
the UI read and write the same config.json / companies.json / resume / state.
"""
import json
import os
import queue
import subprocess
import sys
import time
from datetime import datetime
from importlib import resources
from typing import Any

from fastapi import APIRouter, Body, File, HTTPException, UploadFile
from fastapi.responses import StreamingResponse

from job_hunt import usage
from job_hunt.dedupe import backup_once, collapse_duplicates, find_job
from job_hunt.pay import pay_for
from job_hunt.web import paths
from job_hunt.web.job_runner import runner as jobs
from job_hunt.web.scan_runner import runner
from job_hunt.web.scheduler import read_schedule, scheduler, write_schedule

router = APIRouter(prefix="/api")

_REQUIRED_COMPANY_KEYS = ("name", "careers_url", "search_domain", "location", "region")


def _read_json(path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError as e:
        raise HTTPException(400, f"{path.name} is not valid JSON: {e}")


def _config_template() -> dict:
    """The shipped example config, used to seed the settings page on first run."""
    try:
        text = resources.files("job_hunt.data").joinpath("config.example.json").read_text()
        return json.loads(text)
    except Exception:
        return {"llm_provider": "openrouter", "candidate": {}}


# --- health -------------------------------------------------------------------

@router.get("/health")
def health() -> dict:
    try:
        from importlib.metadata import version
        ver = version("autopilot-jobhunt")
    except Exception:
        ver = "unknown"
    return {
        "status": "ok",
        "version": ver,
        "project_dir": str(paths.project_dir()),
        # The commit the image was built from, for the home dashboard's
        # updates, and whether a restart now would cut work off (ADR 0007).
        "revision": (os.environ.get("AUTOPILOT_REVISION") or "dev").strip()[:12] or "dev",
        "busy": bool(runner.running or jobs.running),
    }


# --- Claude usage ---------------------------------------------------------------

_last_prune = 0.0


@router.get("/usage")
def claude_usage(since: str | None = None) -> dict:
    """What this app has asked Claude for on the plan since `since` (an ISO
    time, default the last 7 days), by feature. Counts only, for the home
    dashboard's Claude card (ADR 0006)."""
    global _last_prune
    start = None
    if since:
        try:
            start = datetime.fromisoformat(since.replace("Z", "+00:00"))
        except ValueError as e:
            raise HTTPException(status_code=422, detail="since must be an ISO date and time") from e
        if start.tzinfo is not None:
            start = start.astimezone().replace(tzinfo=None)
    if time.time() - _last_prune > 24 * 3600:
        _last_prune = time.time()
        usage.prune()
    return usage.summary(since=start)


# --- config -------------------------------------------------------------------

# Secrets the settings page can set but never reads back in full. GET returns a
# masked placeholder; a PUT that sends the placeholder back keeps the stored key.
_MASKED_KEYS = ("claude_agent_sdk_api_key",)
_MASK_PREFIX = "••••••••"


def _mask(val: Any) -> Any:
    if not isinstance(val, str) or not val:
        return val
    return _MASK_PREFIX + (val[-4:] if len(val) > 8 else "")


def _masked(cfg: dict) -> dict:
    out = dict(cfg)
    for k in _MASKED_KEYS:
        if out.get(k):
            out[k] = _mask(out[k])
    return out


@router.get("/config")
def get_config() -> dict:
    cfg = _read_json(paths.config_path(), None)
    if cfg is None:
        return {"config": _config_template(), "exists": False}
    return {"config": _masked(cfg), "exists": True}


@router.put("/config")
def put_config(config: dict = Body(...)) -> dict:
    if not isinstance(config, dict):
        raise HTTPException(400, "config must be a JSON object")
    stored = _read_json(paths.config_path(), {}) or {}
    for k in _MASKED_KEYS:
        val = config.get(k)
        if isinstance(val, str) and val.startswith(_MASK_PREFIX):
            if stored.get(k):
                config[k] = stored[k]  # unchanged placeholder — keep the real key
            else:
                config.pop(k, None)
    paths.config_path().write_text(json.dumps(config, indent=2))
    return {"config": _masked(config), "exists": True}


@router.post("/ollama/test")
def ollama_test(base_url: str = Body("", embed=True)) -> dict:
    """Ping the Ollama server and list its installed models. Returns ok/error
    inline (200) so the settings page can show status without HTTP error handling."""
    from job_hunt.llm_utils import list_ollama_models

    cfg = _read_json(paths.config_path(), {}) or {}
    url = base_url or cfg.get("ollama_base_url") or "http://localhost:11434/v1"
    try:
        models = list_ollama_models(base_url=url, config=cfg)
    except Exception as e:
        return {"ok": False, "error": str(e), "base_url": url, "models": []}
    return {"ok": True, "models": models, "base_url": url}


# --- companies ----------------------------------------------------------------

@router.get("/companies")
def get_companies() -> dict:
    companies = _read_json(paths.companies_path(), [])
    return {"companies": companies, "count": len(companies)}


def _validate_company(c: Any) -> dict:
    if not isinstance(c, dict):
        raise HTTPException(400, "each company must be a JSON object")
    missing = [k for k in _REQUIRED_COMPANY_KEYS if not c.get(k)]
    if missing:
        raise HTTPException(400, f"company missing required fields: {', '.join(missing)}")
    cleaned = {k: c.get(k, "") for k in _REQUIRED_COMPANY_KEYS}
    # Preserve the disable toggle. Only persist it when a board is actually
    # disabled, so enabled companies.json entries stay clean (no "enabled": true).
    if c.get("enabled", True) is False:
        cleaned["enabled"] = False
    return cleaned


@router.put("/companies")
def put_companies(companies: list = Body(...)) -> dict:
    if not isinstance(companies, list):
        raise HTTPException(400, "companies must be a JSON array")
    cleaned = [_validate_company(c) for c in companies]
    paths.companies_path().write_text(json.dumps(cleaned, indent=2))
    return {"companies": cleaned, "count": len(cleaned)}


@router.post("/companies")
def add_company(company: dict = Body(...)) -> dict:
    cleaned = _validate_company(company)
    companies = _read_json(paths.companies_path(), [])
    if any(c.get("careers_url") == cleaned["careers_url"] for c in companies):
        raise HTTPException(409, "a company with that careers_url already exists")
    companies.append(cleaned)
    paths.companies_path().write_text(json.dumps(companies, indent=2))
    return {"companies": companies, "count": len(companies)}


def _resume_or_400(cfg: dict) -> str:
    rpath = paths.resume_path(cfg)
    resume = rpath.read_text(encoding="utf-8") if rpath.exists() else ""
    if not resume.strip():
        raise HTTPException(400, "No resume found — add one on the Resume tab first.")
    return resume


@router.post("/companies/suggest")
def suggest_start(count: int = Body(8, embed=True)) -> dict:
    """Start a background suggestion job. Poll /companies/jobs/result for the
    outcome and watch /companies/jobs/stream for the live log."""
    from job_hunt.suggester import suggest_companies

    cfg = _read_json(paths.config_path(), {})
    resume = _resume_or_400(cfg)
    existing = _read_json(paths.companies_path(), [])
    n = max(1, min(20, count))

    def job():
        return {"kind": "suggest",
                "suggestions": suggest_companies(cfg, resume, existing, n, on_token=jobs.emit_token)}

    try:
        jobs.start("suggest", job)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return jobs.status()


@router.post("/companies/review")
def review_start(include_disabled: bool = Body(True, embed=True)) -> dict:
    """Start a background review job (see /companies/jobs/* for stream + result).

    include_disabled=false reviews only enabled boards — the UI passes this so it
    only reviews what's currently visible (disabled boards are hidden by default).
    """
    from job_hunt.suggester import review_companies

    cfg = _read_json(paths.config_path(), {})
    resume = _resume_or_400(cfg)
    companies = _read_json(paths.companies_path(), [])
    if not include_disabled:
        companies = [c for c in companies if c.get("enabled", True)]

    def job():
        flagged = review_companies(cfg, resume, companies, on_token=jobs.emit_token) if companies else []
        return {"kind": "review", "flagged": flagged, "reviewed": len(companies)}

    try:
        jobs.start("review", job)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return jobs.status()


@router.post("/companies/reconsider")
def reconsider_start() -> dict:
    """Start a background reconsider job: look through the currently-disabled
    boards and recommend any that are actually a good fit and worth re-enabling.
    See /companies/jobs/* for the live stream + result.
    """
    from job_hunt.suggester import reconsider_companies

    cfg = _read_json(paths.config_path(), {})
    resume = _resume_or_400(cfg)
    companies = _read_json(paths.companies_path(), [])
    disabled = [c for c in companies if not c.get("enabled", True)]

    def job():
        recommended = reconsider_companies(cfg, resume, disabled, on_token=jobs.emit_token) if disabled else []
        return {"kind": "reconsider", "recommended": recommended, "reviewed": len(disabled)}

    try:
        jobs.start("reconsider", job)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return jobs.status()


@router.post("/candidate/search-terms/suggest")
def suggest_search_terms_start() -> dict:
    """Start a background job that suggests job-search keywords/seniority from the
    resume. Shares the same job runner + stream/result endpoints as the Boards
    suggest/review jobs (one at a time), so it survives navigating away."""
    from job_hunt.suggester import suggest_search_terms

    cfg = _read_json(paths.config_path(), {})
    resume = _resume_or_400(cfg)

    def job():
        return {"kind": "search_terms", **suggest_search_terms(cfg, resume, on_token=jobs.emit_token)}

    try:
        jobs.start("search-terms", job)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return jobs.status()


@router.get("/companies/jobs/result")
def jobs_result() -> dict:
    return {**jobs.status(), "result": jobs.result}


def _sse(item: dict) -> str:
    # Encode a job item as an SSE event. Multi-line values become multiple
    # `data:` lines (EventSource rejoins them with "\n"). Token chunks use a
    # distinct `token` event so the UI appends them inline; status lines are the
    # default `message` event and get their own row.
    body = "".join(f"data: {ln}\n" for ln in item["v"].split("\n"))
    prefix = "event: token\n" if item["t"] == "tok" else ""
    return f"{prefix}{body}\n"


@router.get("/companies/jobs/stream")
def jobs_stream() -> StreamingResponse:
    def event_stream():
        q = jobs.subscribe()
        try:
            while True:
                try:
                    item = q.get(timeout=1.0)
                except queue.Empty:
                    if not jobs.running:
                        yield "event: end\ndata: done\n\n"
                        break
                    yield ": keep-alive\n\n"
                    continue
                if item is None:
                    yield "event: end\ndata: done\n\n"
                    break
                yield _sse(item)
        finally:
            jobs.unsubscribe(q)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@router.delete("/companies/{index}")
def delete_company(index: int) -> dict:
    companies = _read_json(paths.companies_path(), [])
    if not 0 <= index < len(companies):
        raise HTTPException(404, f"no company at index {index}")
    removed = companies.pop(index)
    paths.companies_path().write_text(json.dumps(companies, indent=2))
    return {"removed": removed, "count": len(companies)}


# --- resume -------------------------------------------------------------------

@router.get("/resume")
def get_resume() -> dict:
    cfg = _read_json(paths.config_path(), {})
    path = paths.resume_path(cfg)
    if not path.exists():
        return {"content": "", "exists": False, "path": str(path)}
    return {"content": path.read_text(encoding="utf-8"), "exists": True, "path": str(path)}


@router.put("/resume")
def put_resume(content: str = Body(..., embed=True)) -> dict:
    cfg = _read_json(paths.config_path(), {})
    path = paths.resume_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return {"exists": True, "path": str(path), "bytes": len(content.encode("utf-8"))}


@router.post("/resume/upload")
async def upload_resume(file: UploadFile = File(...)) -> dict:
    data = await file.read()
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(400, "resume must be UTF-8 text (Markdown or plain text)")
    cfg = _read_json(paths.config_path(), {})
    path = paths.resume_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return {"exists": True, "path": str(path), "bytes": len(data), "filename": file.filename}


# --- scan ---------------------------------------------------------------------

@router.get("/scan/status")
def scan_status() -> dict:
    return runner.status()


@router.get("/scan/logs")
def scan_logs(limit: int = 500) -> dict:
    return {"lines": runner.recent_lines(limit), **runner.status()}


@router.post("/scan/start")
def scan_start() -> dict:
    try:
        runner.start()
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return runner.status()


@router.post("/scan/stop")
def scan_stop() -> dict:
    stopped = runner.stop()
    return {"stopped": stopped, **runner.status()}


def _read_seen_urls() -> list:
    state = _read_json(paths.seen_jobs_path(), {}) or {}
    urls = state.get("seen_urls", [])
    return urls if isinstance(urls, list) else []


def _write_seen_urls(urls: list) -> None:
    path = paths.seen_jobs_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"seen_urls": urls}, indent=2))


@router.get("/scan/seen")
def scan_seen(limit: int = 0) -> dict:
    """The scanner's seen-jobs memory: URLs it will skip on the next scan.

    Returns the total count always; include ?limit=N to also get up to N URLs
    (limit=0, the default, returns the count only — cheap for the button badge).
    """
    urls = _read_seen_urls()
    body: dict = {"seen": len(urls)}
    if limit:
        body["urls"] = urls[:limit]
        body["truncated"] = len(urls) > limit
    return body


@router.put("/scan/seen")
def scan_seen_set(urls: list = Body(..., embed=True)) -> dict:
    """Replace the seen-jobs memory with an edited list. Removing a URL makes the
    next scan re-discover and re-score just that job."""
    if runner.running:
        raise HTTPException(409, "A scan is running — stop it before editing history.")
    if not isinstance(urls, list) or not all(isinstance(u, str) for u in urls):
        raise HTTPException(400, "urls must be a list of strings")
    before = len(_read_seen_urls())
    # De-dup while preserving order.
    seen: set = set()
    cleaned = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            cleaned.append(u)
    _write_seen_urls(cleaned)
    return {"seen": len(cleaned), "removed": max(0, before - len(cleaned))}


@router.post("/scan/forget")
def scan_forget() -> dict:
    """Clear the scanner's seen-jobs memory so the next scan re-discovers and
    re-scores every job (useful to redo jobs after a scoring/model problem).

    Only the seen-URL memory is cleared — last_scan.json and job_history.json
    (your saved results) are left intact.
    """
    if runner.running:
        raise HTTPException(409, "A scan is running — stop it before clearing history.")
    before = len(_read_seen_urls())
    _write_seen_urls([])
    return {"forgotten": before, "seen": 0}


@router.get("/scan/stream")
def scan_stream() -> StreamingResponse:
    def event_stream():
        q = runner.subscribe()
        try:
            while True:
                try:
                    item = q.get(timeout=1.0)
                except queue.Empty:
                    if not runner.running:
                        yield "event: end\ndata: done\n\n"
                        break
                    yield ": keep-alive\n\n"
                    continue
                if item is None:
                    yield "event: end\ndata: done\n\n"
                    break
                yield f"data: {item}\n\n"
        finally:
            runner.unsubscribe(q)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


# --- results ------------------------------------------------------------------

_RESULT_STATUSES = ("new", "applied", "not_applied")


def _read_results_raw() -> list:
    """The cumulative, status-carrying results store as saved. Falls back to
    last_scan.json (seeding status) for installs that haven't run a scan since
    the upgrade."""
    path = paths.results_path()
    if path.exists():
        data = _read_json(path, [])
        return data if isinstance(data, list) else []
    legacy = _read_json(paths.last_scan_path(), [])
    return [{**j, "status": j.get("status", "new")}
            for j in (legacy if isinstance(legacy, list) else []) if isinstance(j, dict)]


def _read_results() -> list:
    """The results store with repeat listings of the same job folded into one row
    (every link kept in "sources"). See job_hunt/dedupe.py."""
    return collapse_duplicates([j for j in _read_results_raw() if isinstance(j, dict)])


def _save_results(jobs: list) -> None:
    """Write ``jobs`` (already folded). The first time that folds rows already on
    disk, keep the old list as state/results.pre-dedupe.json so it can be undone."""
    raw = _read_results_raw()
    if len(jobs) < len(raw) and paths.results_path().exists():
        backup_once(paths.results_path(), raw)
    _write_results(jobs)


def _write_results(jobs: list) -> None:
    path = paths.results_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(jobs, indent=2))


@router.get("/results")
def results() -> dict:
    jobs = _read_results()
    for j in jobs:
        j.setdefault("status", "new")
        # Roles saved before pay was read get it from their stored listing text.
        j["pay"] = pay_for(j)
    jobs = sorted(jobs, key=lambda j: j.get("score", 0), reverse=True)
    return {"jobs": jobs, "count": len(jobs)}


@router.put("/results/status")
def set_result_status(url: str = Body(..., embed=True),
                      status: str = Body(..., embed=True)) -> dict:
    """Mark a result applied / not_applied / new. Results persist across scans
    until they're marked and (optionally) hidden, or deleted."""
    if status not in _RESULT_STATUSES:
        raise HTTPException(400, f"status must be one of {', '.join(_RESULT_STATUSES)}")
    jobs = _read_results()
    idx = find_job(jobs, url)
    if idx < 0:
        raise HTTPException(404, "no result with that URL")
    jobs[idx]["status"] = status
    _save_results(jobs)
    return {"url": url, "status": status, "count": len(jobs)}


@router.delete("/results")
def delete_result(url: str = Body(..., embed=True)) -> dict:
    """Remove a single job (matched by URL) from the saved results.

    The job's URL stays in the seen-jobs memory, so deleting a result you don't
    want doesn't make it re-appear on the next scan. Use Scan → Previously seen
    jobs to un-remember it if you do want it back.
    """
    jobs = _read_results()
    idx = find_job(jobs, url)
    if idx < 0:
        raise HTTPException(404, "no result with that URL")
    kept = jobs[:idx] + jobs[idx + 1:]
    _save_results(kept)
    return {"removed": 1, "count": len(kept)}


@router.delete("/results/all")
def clear_results() -> dict:
    """Clear all saved results (results.json). Job history is left intact."""
    before = len(_read_results())
    _write_results([])
    return {"removed": before, "count": 0}


# --- rescore queue ------------------------------------------------------------

@router.get("/rescore")
def rescore_status() -> dict:
    """How many jobs are waiting to be re-scored (their scoring failed earlier)."""
    q = _read_json(paths.rescore_queue_path(), [])
    return {"queued": len(q) if isinstance(q, list) else 0}


@router.post("/rescore")
def rescore_run() -> dict:
    """Retry scoring the queued jobs now. Runs `autopilot rescore` as a subprocess
    in the project dir (so the scanner's state files resolve), and returns the
    recovered / gave-up / remaining counts."""
    if runner.running:
        raise HTTPException(409, "A scan is running — it rescores the queue automatically; wait for it.")
    cfg = _read_json(paths.config_path(), {})
    _resume_or_400(cfg)  # 400 if no resume yet
    from job_hunt.web.scan_runner import _subprocess_env
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "job_hunt.main", "rescore"],
            cwd=str(paths.project_dir()), env=_subprocess_env(),
            capture_output=True, text=True, timeout=1800,
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "Rescore timed out after 30 min.")
    if proc.returncode != 0:
        detail = (proc.stderr.strip() or proc.stdout.strip())[:300]
        raise HTTPException(500, f"Rescore failed: {detail}")
    summary = {"attempted": 0, "recovered": 0, "gave_up": 0, "remaining": 0}
    for line in proc.stdout.splitlines():
        if line.startswith("RESCORE_SUMMARY "):
            try:
                summary = json.loads(line[len("RESCORE_SUMMARY "):])
            except json.JSONDecodeError:
                pass
    return summary


@router.get("/results/history")
def results_history() -> dict:
    jobs = _read_json(paths.job_history_path(), [])
    return {"jobs": jobs, "count": len(jobs)}


# --- schedule -----------------------------------------------------------------

@router.get("/schedule")
def get_schedule() -> dict:
    return {**read_schedule(), "next_run": scheduler.next_run_now(), "scan_running": runner.running}


@router.put("/schedule")
def put_schedule(enabled: bool = Body(...), time: str = Body(...)) -> dict:
    import re
    if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", time):
        raise HTTPException(400, "time must be 24h HH:MM, e.g. 02:00")
    saved = write_schedule(enabled, time)
    return {**saved, "next_run": scheduler.next_run_now()}
