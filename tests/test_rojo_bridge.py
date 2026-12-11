"""Bridge tests: health, single-worker queue, auth, path traversal, and HUD XSS."""

from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
import xml.etree.ElementTree as ET
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from PIL import Image

from rojo_bridge import (
    app,
    build_ipad_profile,
    bind_host,
    build_workflow,
    engine,
    output_dir,
    resolve_output_file,
)


def tiny_png() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (8, 8), (7, 11, 20)).save(buffer, format="PNG")
    return buffer.getvalue()


class ScriptedTransport(httpx.AsyncBaseTransport):
    """Stand-in for Ollama and ComfyUI. Gates let a test pause one render."""

    def __init__(
        self,
        *,
        expansion: str = "Expanded night-set prompt.",
        generate_mode: str = "ok",
        history: str = "done",
        prompt_status: int = 200,
        prompt_error: str = "",
        image: bytes | None = None,
        comfy_up: bool = True,
        ollama_up: bool = True,
        block_expand: bool = False,
        block_render: bool = False,
    ) -> None:
        self.expansion = expansion
        self.generate_mode = generate_mode
        self.history = history
        self.prompt_status = prompt_status
        self.prompt_error = prompt_error
        self.image = tiny_png() if image is None else image
        self.comfy_up = comfy_up
        self.ollama_up = ollama_up
        self.expand_started = threading.Event()
        self.expand_release = threading.Event()
        self.render_started = threading.Event()
        self.render_release = threading.Event()
        self.lock = threading.Lock()
        self.active_prompts = 0
        self.max_prompts = 0
        self.prompts: list[dict] = []
        self.generate_prompts: list[dict] = []
        self.frees: list[dict] = []
        self.generate_calls = 0
        if not block_expand:
            self.expand_release.set()
        if not block_render:
            self.render_release.set()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/tags":
            if not self.ollama_up:
                raise httpx.ConnectError("ollama down", request=request)
            return httpx.Response(200, json={"models": [{"name": "llama3.2"}]})
        if path == "/api/generate":
            self.generate_calls += 1
            try:
                self.generate_prompts.append(json.loads(request.content))
            except ValueError:
                self.generate_prompts.append({})
            self.expand_started.set()
            while not self.expand_release.is_set():
                await asyncio.sleep(0.01)
            if self.generate_mode == "connect":
                raise httpx.ConnectError("ollama down", request=request)
            if self.generate_mode == "http":
                return httpx.Response(503, json={"error": "ollama unavailable"})
            return httpx.Response(200, json={"response": self.expansion})
        if path == "/system_stats":
            if not self.comfy_up:
                raise httpx.ConnectError("comfy down", request=request)
            return httpx.Response(
                200,
                json={
                    "devices": [
                        {
                            "name": "cuda:0 NVIDIA GeForce RTX 5060",
                            "vram_total": 8 * 1024 * 1024 * 1024,
                            "vram_free": 6 * 1024 * 1024 * 1024,
                        }
                    ]
                },
            )
        if path == "/prompt":
            self.prompts.append(json.loads(request.content))
            with self.lock:
                self.active_prompts += 1
                self.max_prompts = max(self.max_prompts, self.active_prompts)
            self.render_started.set()
            while not self.render_release.is_set():
                await asyncio.sleep(0.01)
            with self.lock:
                self.active_prompts -= 1
            if not self.comfy_up:
                raise httpx.ConnectError("comfy down", request=request)
            if self.prompt_error:
                return httpx.Response(
                    200,
                    json={
                        "error": {
                            "type": "prompt_outputs_failed_validation",
                            "message": self.prompt_error,
                            "details": "",
                        },
                        "node_errors": {},
                    },
                )
            if self.prompt_status >= 400:
                return httpx.Response(self.prompt_status, text="workflow rejected")
            return httpx.Response(
                200,
                json={"prompt_id": "prompt-1", "number": 1, "node_errors": {}},
            )
        if path.startswith("/history/"):
            prompt_id = path.rsplit("/", 1)[-1]
            if self.history == "pending":
                return httpx.Response(200, json={})
            if self.history == "error":
                return httpx.Response(
                    200,
                    json={
                        prompt_id: {
                            "status": {
                                "status_str": "error",
                                "completed": True,
                                "messages": ["sampler blew up"],
                            },
                            "outputs": {},
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    prompt_id: {
                        "outputs": {
                            "9": {
                                "images": [
                                    {
                                        "filename": "BAD_render_00001_.png",
                                        "subfolder": "",
                                        "type": "output",
                                    }
                                ]
                            }
                        },
                        "status": {
                            "status_str": "success",
                            "completed": True,
                            "messages": [],
                        },
                    }
                },
            )
        if path == "/view":
            return httpx.Response(200, content=self.image)
        if path == "/free":
            try:
                self.frees.append(json.loads(request.content))
            except ValueError:
                self.frees.append({})
            if not self.comfy_up:
                raise httpx.ConnectError("comfy down", request=request)
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"detail": f"unhandled {path}"})


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BAD_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("COMFY_POLL_INTERVAL", "0.01")
    monkeypatch.setenv("COMFY_POLL_TIMEOUT", "3")
    monkeypatch.setenv("OLLAMA_TIMEOUT", "2")
    monkeypatch.setenv("BAD_PROBE_TIMEOUT", "1")
    monkeypatch.setenv("OLLAMA_MODEL", "llama3.2")
    monkeypatch.delenv("BAD_HUD_TOKEN", raising=False)
    monkeypatch.delenv("OLLAMA_ENABLED", raising=False)
    engine.reset()
    with TestClient(app) as test_client:
        yield test_client
    engine.transport = None
    engine.reset()


def wait_job(
    client: TestClient,
    job_id: str,
    timeout: float = 5.0,
    headers: dict | None = None,
) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        response = client.get(f"/api/jobs/{job_id}", headers=headers)
        assert response.status_code == 200, response.text
        last = response.json()
        if last["status"] in {"complete", "failed"}:
            return last
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} did not finish: {last}")


def queue(client: TestClient, storyboard: str = "Captain Rojo on set", duration: str = "20s Master"):
    response = client.post(
        "/api/render-ad",
        json={"storyboard": storyboard, "duration": duration},
    )
    assert response.status_code == 202, response.text
    return response.json()


def test_health_reports_live_probes_and_idle_queue(client: TestClient):
    engine.transport = ScriptedTransport()
    body = client.get("/api/health").json()
    assert body["status"] == "ok"
    assert body["comfyui"]["ok"] is True
    assert body["comfyui"]["url"] == "http://127.0.0.1:8188"
    assert body["ollama"]["ok"] is True
    assert body["ollama"]["enabled"] is True
    assert body["queue_depth"] == 0
    assert body["active_job"] is None
    assert body["vram_slots"] == 1
    assert body["bind_host"] == "127.0.0.1"
    assert "output_dir" in body
    gpu = body["comfyui"]["gpu"]
    assert gpu["name"] == "cuda:0 NVIDIA GeForce RTX 5060"
    assert gpu["vram_total_mb"] == 8192
    assert gpu["vram_free_mb"] == 6144
    assert gpu["vram_used_mb"] == 2048


def test_health_degrades_when_comfy_is_down_and_ollama_disabled(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("OLLAMA_ENABLED", "0")
    engine.transport = ScriptedTransport(comfy_up=False)
    body = client.get("/api/health").json()
    assert body["status"] == "degraded"
    assert body["comfyui"]["ok"] is False
    assert "comfy down" in body["comfyui"]["detail"]
    assert body["ollama"]["enabled"] is False
    assert body["ollama"]["detail"] == "disabled"
    assert body["ollama"]["ok"] is False


def test_single_worker_tracks_states_and_serves_the_still(client: TestClient):
    transport = ScriptedTransport(block_expand=True, block_render=True)
    engine.transport = transport
    first = queue(client, "hook", "20s Master")
    first_id = first["job_id"]
    assert transport.expand_started.wait(3)
    assert client.get(f"/api/jobs/{first_id}").json()["status"] == "expanding"

    transport.expand_release.set()
    assert transport.render_started.wait(3)
    assert client.get(f"/api/jobs/{first_id}").json()["status"] == "rendering"

    second = queue(client, "body", "10s Reel")
    second_id = second["job_id"]
    assert client.get(f"/api/jobs/{second_id}").json()["status"] == "queued"
    health = client.get("/api/health").json()
    assert health["queue_depth"] >= 1
    assert health["active_job"] == first_id
    assert health["comfyui"]["ok"] is True

    transport.render_release.set()
    done_first = wait_job(client, first_id)
    done_second = wait_job(client, second_id)
    assert done_first["status"] == "complete"
    assert done_second["status"] == "complete"
    assert transport.max_prompts == 1
    assert done_first["expanded"] is True
    assert done_first["prompt"] == "Expanded night-set prompt."
    assert done_first["url"] == f"/outputs/{first_id}.png"
    assert done_first["comfy_prompt_id"] == "prompt-1"

    workflow = transport.prompts[0]["prompt"]
    assert workflow["5"]["inputs"]["batch_size"] == 1
    assert workflow["3"]["class_type"] == "KSampler"
    assert workflow["6"]["inputs"]["text"] == "Expanded night-set prompt."
    assert workflow["9"]["class_type"] == "SaveImage"

    still = client.get(done_first["url"])
    assert still.status_code == 200
    assert still.headers["content-type"].startswith("image/png")
    assert still.content.startswith(b"\x89PNG")

    recent = client.get("/api/jobs").json()["jobs"]
    assert [job["job_id"] for job in recent[:2]] == [second_id, first_id]
    assert client.get("/api/jobs/BAD_missing").status_code == 404


def test_ollama_connect_failure_uses_the_raw_prompt(client: TestClient):
    transport = ScriptedTransport(generate_mode="connect")
    engine.transport = transport
    created = queue(client, "visor ignition")
    job = wait_job(client, created["job_id"])
    assert job["status"] == "complete"
    assert job["expanded"] is False
    assert job["prompt"].startswith("Real human streetwear models and Captain Rojo")
    assert "visor ignition" in job["prompt"]
    assert "unreachable" in job["expansion_note"].lower()
    assert transport.generate_calls == 1


def test_ollama_http_error_uses_the_raw_prompt(client: TestClient):
    engine.transport = ScriptedTransport(generate_mode="http")
    created = queue(client, "lineup")
    job = wait_job(client, created["job_id"])
    assert job["status"] == "complete"
    assert job["expanded"] is False
    assert "lineup" in job["prompt"]


def test_disabled_ollama_is_not_called(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OLLAMA_MODEL", "disabled")
    transport = ScriptedTransport(generate_mode="connect")
    engine.transport = transport
    created = queue(client, "emblem lockup")
    job = wait_job(client, created["job_id"])
    assert transport.generate_calls == 0
    assert job["status"] == "complete"
    assert job["expanded"] is False
    assert "disabled" in job["expansion_note"].lower()
    assert "emblem lockup" in job["prompt"]


def test_comfy_prompt_error_fails_the_job(client: TestClient):
    engine.transport = ScriptedTransport(prompt_error="Checkpoint missing: v1-5")
    created = queue(client, "night set")
    job = wait_job(client, created["job_id"])
    assert job["status"] == "failed"
    assert "Checkpoint missing: v1-5" in job["error"]


def test_comfy_history_error_and_timeout(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    engine.transport = ScriptedTransport(history="error")
    created = queue(client, "error path")
    job = wait_job(client, created["job_id"])
    assert job["status"] == "failed"
    assert "sampler blew up" in job["error"]

    monkeypatch.setenv("COMFY_POLL_TIMEOUT", "0.25")
    monkeypatch.setenv("COMFY_POLL_INTERVAL", "0.05")
    engine.transport = ScriptedTransport(history="pending")
    created = queue(client, "slow path")
    job = wait_job(client, created["job_id"], timeout=3)
    assert job["status"] == "failed"
    assert "timed out" in job["error"].lower()


def test_comfy_down_and_unreadable_bytes_fail(
    client: TestClient, tmp_path: Path
):
    engine.transport = ScriptedTransport(comfy_up=False)
    created = queue(client, "offline gpu")
    job = wait_job(client, created["job_id"])
    assert job["status"] == "failed"
    assert "comfy down" in job["error"].lower()
    assert not (tmp_path / f"{created['job_id']}.png").exists()

    engine.transport = ScriptedTransport(image=b"not-an-image")
    created = queue(client, "bad bytes")
    job = wait_job(client, created["job_id"])
    assert job["status"] == "failed"
    assert "readable image" in job["error"].lower()


def test_http_rejection_from_comfy(client: TestClient):
    engine.transport = ScriptedTransport(prompt_status=400)
    created = queue(client, "rejected")
    job = wait_job(client, created["job_id"])
    assert job["status"] == "failed"
    assert "HTTP 400" in job["error"]


def test_auth_enforced_only_when_token_is_set(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    assert client.get("/").status_code == 200
    assert client.get("/api/health").status_code == 200

    monkeypatch.setenv("BAD_HUD_TOKEN", "hud-secret")
    assert client.get("/").status_code == 200
    assert client.get("/api/health").status_code == 401
    assert client.get("/api/jobs").status_code == 401
    denied = client.post(
        "/api/render-ad",
        json={"storyboard": "should not queue", "duration": "10s Reel"},
    )
    assert denied.status_code == 401
    assert denied.json()["detail"] == "Invalid or missing HUD token"

    wrong = client.get("/api/health", headers={"X-BAD-Token": "nope"})
    assert wrong.status_code == 401

    header = {"X-BAD-Token": "hud-secret"}
    bearer = {"Authorization": "Bearer hud-secret"}
    assert client.get("/api/health", headers=header).status_code == 200
    assert client.get("/api/jobs", headers=bearer).status_code == 200
    assert client.get("/api/jobs", headers={"Authorization": "bearer hud-secret"}).status_code == 200
    assert client.get("/api/jobs", headers=header).json()["jobs"] == []
    assert client.post("/api/enhance-prompt", json={"text": "idea", "mode": "tagline"}).status_code == 401
    assert client.get("/api/models").status_code == 401
    assert client.get("/api/outputs").status_code == 401
    assert client.post("/api/comfy/free-vram").status_code == 401

    engine.transport = ScriptedTransport()
    accepted = client.post(
        "/api/render-ad",
        headers=header,
        json={"storyboard": "authorized still", "duration": "20s Master"},
    )
    assert accepted.status_code == 202
    job = wait_job(client, accepted.json()["job_id"], headers=header)
    assert job["status"] == "complete"

    png = tiny_png()
    output = Path(output_dir())
    (output / "ok.png").write_bytes(png)
    assert client.get("/outputs/ok.png").status_code == 401
    opened = client.get("/outputs/ok.png", headers=bearer)
    assert opened.status_code == 200
    assert opened.content.startswith(b"\x89PNG")


def test_output_route_rejects_traversal(client: TestClient, tmp_path: Path):
    (tmp_path / "ok.png").write_bytes(tiny_png())
    outside = tmp_path.parent / f"secret-{tmp_path.name}.png"
    outside.write_bytes(b"PWNED-SECRET")
    try:
        ok = client.get("/outputs/ok.png")
        assert ok.status_code == 200
        assert ok.content.startswith(b"\x89PNG")
        assert b"PWNED-SECRET" not in ok.content

        attacks = [
            "/outputs/../secret.png",
            "/outputs/..%2Fsecret.png",
            "/outputs/%2e%2e%2fsecret.png",
            "/outputs/..%5Csecret.png",
            "/outputs/notes.txt",
            "/outputs/ok.png.exe",
            "/outputs/.png",
            "/outputs/subdir/ok.png",
            "/outputs/missing.png",
        ]
        for url in attacks:
            response = client.get(url)
            assert response.status_code in {400, 404}, url
            assert b"PWNED-SECRET" not in response.content

        for name in ("../secret.png", "..\\secret.png", "a/b.png", "notes.txt", "ok.png/../../secret.png"):
            with pytest.raises(HTTPException) as excinfo:
                resolve_output_file(name)
            assert excinfo.value.status_code == 400

        link = tmp_path / "link.png"
        link.symlink_to(outside)
        with pytest.raises(HTTPException) as excinfo:
            resolve_output_file("link.png")
        assert excinfo.value.status_code == 400
        followed = client.get("/outputs/link.png")
        assert followed.status_code == 400
        assert b"PWNED-SECRET" not in followed.content
    finally:
        if outside.exists():
            outside.unlink()


def test_hud_is_xss_safe_and_uses_the_studio_palette(client: TestClient):
    page = client.get("/")
    assert "text/html" in page.headers["content-type"]
    html = page.text
    lowered = html.lower()
    assert "innerhtml" not in lowered
    assert "insertadjacenthtml" not in lowered
    assert "document.write" not in lowered
    assert "textcontent" in lowered
    assert "createelement" in lowered
    assert "replacechildren" in lowered
    for color in ("#070B14", "#0F172A", "#38BDF8", "#EF4444"):
        assert color in html
    assert "bad.hud.token" in html
    assert "localStorage" in html
    assert "X-BAD-Token" in html
    assert "/api/health" in html
    assert "/api/jobs/" in html
    for banned in ("blackletter", "old english", "unifraktur"):
        assert banned not in lowered

    payload = "<script>alert(1)</script><img src=x onerror=alert(1)>"
    engine.transport = ScriptedTransport()
    created = queue(client, payload, "10s Reel")
    job = wait_job(client, created["job_id"])
    assert payload in job["storyboard"]
    assert payload not in client.get("/").text
    listed = client.get(f"/api/jobs/{job['job_id']}")
    assert "application/json" in listed.headers["content-type"]
    assert payload in listed.json()["storyboard"]


def test_validation_and_defaults(client: TestClient):
    empty = client.post("/api/render-ad", json={"storyboard": "", "duration": "20s Master"})
    assert empty.status_code == 422
    engine.transport = ScriptedTransport()
    created = client.post("/api/render-ad", json={"storyboard": "default duration"})
    assert created.status_code == 202
    job = wait_job(client, created.json()["job_id"])
    assert job["duration"] == "20s Master"
    assert job["job_id"].startswith("BAD_")
    assert len(job["job_id"]) == 12


def test_bind_host_and_output_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.delenv("BAD_BIND_HOST", raising=False)
    assert bind_host() == "127.0.0.1"
    monkeypatch.setenv("BAD_BIND_HOST", "100.64.8.8")
    assert bind_host() == "100.64.8.8"
    monkeypatch.setenv("BAD_BIND_HOST", "   ")
    assert bind_host() == "127.0.0.1"

    monkeypatch.setenv("BAD_OUTPUT_DIR", str(tmp_path))
    assert output_dir() == tmp_path
    monkeypatch.delenv("BAD_OUTPUT_DIR", raising=False)
    monkeypatch.setattr("rojo_bridge.os.name", "nt")
    assert str(output_dir()) == r"C:\Users\ikste\ComfyUI\output"
    monkeypatch.setattr("rojo_bridge.os.name", "posix")
    assert output_dir().name == "bad_output"


def test_workflow_is_vram_capped(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("COMFY_WIDTH", "9000")
    monkeypatch.setenv("COMFY_HEIGHT", "3")
    monkeypatch.setenv("COMFY_STEPS", "500")
    graph = build_workflow("a prompt", "BAD_abc", 7)
    assert graph["5"]["inputs"]["width"] == 1280
    assert graph["5"]["inputs"]["height"] == 64
    assert graph["5"]["inputs"]["batch_size"] == 1
    assert graph["3"]["inputs"]["steps"] == 30
    assert graph["3"]["inputs"]["seed"] == 7
    assert graph["6"]["inputs"]["text"] == "a prompt"
    monkeypatch.setenv("COMFY_WIDTH", "770")
    assert build_workflow("p", "BAD_abc", 1)["5"]["inputs"]["width"] == 768


def test_outputs_are_not_a_static_mount():
    assert not any(isinstance(getattr(route, "app", None), StaticFiles) for route in app.routes)
    source = Path("rojo_bridge.py").read_text(encoding="utf-8")
    assert "ImageDraw" not in source
    assert "StaticFiles" not in source
    assert "0.0.0.0" not in source
    assert "LIVE_RENDER_COMPLETE" not in source


def test_launcher_and_requirements_contract():
    script = Path("scripts/Start-BADStudio.ps1").read_text(encoding="utf-8")
    assert "tailscale ip -4" in script
    assert "127.0.0.1" in script
    assert "--lowvram" in script
    assert "--listen" in script
    assert "--port" in script
    assert "8188" in script
    assert "ollama serve" in script
    assert "100.64.0.0/10" in script
    assert "8787" in script
    assert "ConfigureFirewall" in script
    assert "BAD_BIND_HOST" in script
    assert "rojo_bridge:app" in script
    assert "iPad HUD URL:" in script
    requirements = Path("requirements.txt").read_text(encoding="utf-8")
    for package in ("fastapi", "uvicorn", "httpx", "pillow", "pydantic"):
        assert package in requirements.lower()


def test_enhance_prompt_modes_and_fallback(client: TestClient):
    transport = ScriptedTransport(expansion="Crimson visor, night set, live action.")
    engine.transport = transport
    for mode in ("image_prompt", "ad_hook", "tagline", "script_beats"):
        response = client.post(
            "/api/enhance-prompt",
            json={"text": "rough night-set idea", "mode": mode, "model": "llama3.2"},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["mode"] == mode
        assert body["source"] == "ollama"
        assert body["text"] == "Crimson visor, night set, live action."
        assert body["model"] == "llama3.2"
    assert transport.generate_calls == 4
    assert "rough night-set idea" in transport.generate_prompts[-1]["prompt"]

    rejected = client.post("/api/enhance-prompt", json={"text": "idea", "mode": "not-a-mode"})
    assert rejected.status_code == 422

    engine.transport = ScriptedTransport(generate_mode="connect")
    fallback = client.post(
        "/api/enhance-prompt",
        json={"text": "keep this line", "mode": "ad_hook"},
    )
    assert fallback.status_code == 200
    body = fallback.json()
    assert body["source"] == "raw"
    assert body["text"] == "keep this line"
    assert body["note"]


def test_models_list_comes_from_ollama_tags(client: TestClient):
    engine.transport = ScriptedTransport()
    body = client.get("/api/models").json()
    assert body["ok"] is True
    assert "llama3.2" in body["models"]
    assert body["default"] == "llama3.2"

    engine.transport = ScriptedTransport(ollama_up=False)
    down = client.get("/api/models").json()
    assert down["ok"] is False
    assert down["models"] == []


def test_output_gallery_lists_and_deletes_safely(client: TestClient, tmp_path: Path):
    (tmp_path / "shot.png").write_bytes(tiny_png())
    (tmp_path / "notes.txt").write_text("skip me", encoding="utf-8")
    outside = tmp_path.parent / f"gallery-secret-{tmp_path.name}.png"
    outside.write_bytes(b"PWNED-SECRET")
    link = tmp_path / "link.png"
    link.symlink_to(outside)
    try:
        listed = client.get("/api/outputs").json()["outputs"]
        names = [item["filename"] for item in listed]
        assert names == ["shot.png"]
        assert listed[0]["url"] == "/outputs/shot.png"
        assert listed[0]["bytes"] > 0

        for url in (
            "/api/outputs/..%2Fsecret.png",
            "/api/outputs/%2e%2e%2fsecret.png",
            "/api/outputs/notes.txt",
            "/api/outputs/link.png",
        ):
            response = client.delete(url)
            assert response.status_code in {400, 404}, url
            assert b"PWNED-SECRET" not in response.content
        assert outside.exists()
        assert link.exists()

        removed = client.delete("/api/outputs/shot.png")
        assert removed.status_code == 200
        assert removed.json()["deleted"] == "shot.png"
        assert not (tmp_path / "shot.png").exists()
        assert client.get("/api/outputs").json()["outputs"] == []
        missing = client.delete("/api/outputs/shot.png")
        assert missing.status_code == 404
    finally:
        if outside.exists():
            outside.unlink()


def test_cancel_queued_job_and_reject_active_job(client: TestClient):
    transport = ScriptedTransport(block_render=True)
    engine.transport = transport
    first = queue(client, "on the gpu")
    assert transport.render_started.wait(3)
    second = queue(client, "still waiting")
    assert client.get(f"/api/jobs/{second['job_id']}").json()["status"] == "queued"

    cancelled = client.post(f"/api/jobs/{second['job_id']}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert "Cancelled" in cancelled.json()["error"]

    conflict = client.post(f"/api/jobs/{first['job_id']}/cancel")
    assert conflict.status_code == 409
    missing = client.post("/api/jobs/BAD_missing/cancel")
    assert missing.status_code == 404

    transport.render_release.set()
    done = wait_job(client, first["job_id"])
    assert done["status"] == "complete"
    assert client.get(f"/api/jobs/{second['job_id']}").json()["status"] == "cancelled"
    assert transport.max_prompts == 1


def test_free_vram_posts_comfy_payload(client: TestClient):
    transport = ScriptedTransport()
    engine.transport = transport
    response = client.post("/api/comfy/free-vram")
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert transport.frees == [{"unload_models": True, "free_memory": True}]

    engine.transport = ScriptedTransport(comfy_up=False)
    failed = client.post("/api/comfy/free-vram")
    assert failed.status_code == 502
    assert "VRAM" in failed.json()["detail"]


def test_preset_seed_and_negative_reach_the_workflow(client: TestClient):
    transport = ScriptedTransport()
    engine.transport = transport
    created = client.post(
        "/api/render-ad",
        json={
            "storyboard": "emblem on a navy field",
            "preset": "vertical",
            "steps": 80,
            "cfg": 5.5,
            "seed": 42,
            "negative": "soft focus",
            "model": "llama3.2",
        },
    )
    assert created.status_code == 202
    job = wait_job(client, created.json()["job_id"])
    assert job["status"] == "complete"
    assert job["preset"] == "vertical"
    assert job["width"] == 768
    assert job["height"] == 1280
    assert job["steps"] == 30
    assert job["cfg"] == 5.5
    assert job["seed"] == 42
    assert job["negative"] == "soft focus"
    workflow = transport.prompts[0]["prompt"]
    assert workflow["5"]["inputs"]["width"] == 768
    assert workflow["5"]["inputs"]["height"] == 1280
    assert workflow["5"]["inputs"]["batch_size"] == 1
    assert workflow["3"]["inputs"]["steps"] == 30
    assert workflow["3"]["inputs"]["cfg"] == 5.5
    assert workflow["3"]["inputs"]["seed"] == 42
    assert workflow["7"]["inputs"]["text"] == "soft focus"

    logo = client.post(
        "/api/render-ad",
        json={"storyboard": "wordmark", "preset": "logo"},
    )
    logo_job = wait_job(client, logo.json()["job_id"])
    assert logo_job["width"] == 1024
    assert logo_job["height"] == 1024
    assert logo_job["preset"] == "logo"


def test_home_screen_icon_and_manifest(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    page = client.get("/")
    html = page.text
    assert '<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png">' in html
    assert '<link rel="icon" type="image/png" href="/assets/bad-studio-emblem.png">' in html
    assert '<link rel="manifest" href="/manifest.json">' in html
    assert '<meta name="apple-mobile-web-app-capable" content="yes">' in html
    assert '<meta name="apple-mobile-web-app-title" content="B.A.D. HUD">' in html
    assert 'src="/assets/bad-studio-emblem.png"' in html
    assert 'alt="B.A.D. Studio emblem"' in html

    monkeypatch.setenv("BAD_HUD_TOKEN", "hud-secret")
    icon = client.get("/apple-touch-icon.png")
    emblem = client.get("/assets/bad-studio-emblem.png")
    manifest = client.get("/manifest.json")
    assert icon.status_code == 200
    assert emblem.status_code == 200
    assert manifest.status_code == 200
    assert icon.headers["content-type"].startswith("image/png")
    assert emblem.headers["content-type"].startswith("image/png")
    assert manifest.headers["content-type"].startswith("application/manifest+json")
    assert icon.content.startswith(b"\x89PNG")
    assert emblem.content.startswith(b"\x89PNG")

    from io import BytesIO
    from PIL import Image

    with Image.open(BytesIO(icon.content)) as image:
        assert image.size == (180, 180)
    with Image.open(BytesIO(emblem.content)) as image:
        assert image.size == (1024, 1024)

    body = manifest.json()
    assert body["name"] == "B.A.D. Studio HUD"
    assert body["short_name"] == "B.A.D. HUD"
    assert body["display"] == "standalone"
    assert body["background_color"] == "#070B14"
    assert body["theme_color"] == "#070B14"
    sources = {item["src"] for item in body["icons"]}
    assert "/apple-touch-icon.png" in sources
    assert "/assets/bad-studio-emblem.png" in sources


def _plist_pairs(element: ET.Element) -> dict[str, ET.Element]:
    children = list(element)
    pairs: dict[str, ET.Element] = {}
    for index in range(0, len(children), 2):
        pairs[children[index].text or ""] = children[index + 1]
    return pairs


def test_ipad_install_profile_and_windows_installer(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    page = client.get("/").text
    assert 'href="/install-ipad-profile"' in page
    assert "INSTALL ON IPAD" in page
    assert "Profile Downloaded" in page
    assert "Add to Home Screen" in page
    assert "innerhtml" not in page.lower()

    monkeypatch.setenv("BAD_HUD_TOKEN", "hud-secret")
    response = client.get("/install-ipad-profile")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-apple-aspen-config")
    assert 'filename="BAD-Studio-HUD.mobileconfig"' in response.headers["content-disposition"]
    assert "com.apple.webClip.managed" in response.text

    document = response.text
    if document.startswith("<?xml"):
        document = document.split("?>", 1)[1]
    if "<!DOCTYPE" in document:
        document = document.split(">", 1)[1]
    plist = ET.fromstring(document.strip())
    assert plist.tag == "plist"
    profile = _plist_pairs(plist[0])
    assert profile["PayloadType"].text == "Configuration"
    clips = list(profile["PayloadContent"])
    web_clip = _plist_pairs(clips[0])
    assert web_clip["PayloadType"].text == "com.apple.webClip.managed"
    assert web_clip["Label"].text == "B.A.D. Studio"
    assert web_clip["FullScreen"].tag == "true"
    assert web_clip["IsRemovable"].tag == "true"
    assert web_clip["Precomposed"].tag == "true"
    expected = str(client.base_url).rstrip("/")
    assert web_clip["URL"].text == expected
    embedded = "".join((web_clip["Icon"].text or "").split())
    icon_b64 = base64.b64encode(Path("assets/apple-touch-icon.png").read_bytes()).decode("ascii")
    assert embedded == icon_b64

    other = build_ipad_profile("http://100.64.8.8:8787/")
    assert "<string>http://100.64.8.8:8787</string>" in other
    assert "http://100.64.8.8:8787/" not in other

    bat = Path("Install-BAD-Studio.bat").read_text(encoding="utf-8")
    assert "powershell.exe -NoProfile -ExecutionPolicy Bypass -File" in bat
    assert "%~dp0scripts\\Install-BADStudio.ps1" in bat
    assert "pause" in bat.lower()
    installer = Path("scripts/Install-BADStudio.ps1").read_text(encoding="utf-8")
    assert "Python 3 was not found on PATH." in installer
    assert ".venv" in installer
    assert "pip install -r" in installer
    assert "bad-studio-emblem.ico" in installer
    assert "WScript.Shell" in installer
    assert "Start-BADStudio.ps1" in installer
    assert "iPad HUD URL:" in installer
