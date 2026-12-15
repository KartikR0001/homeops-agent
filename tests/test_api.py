"""Offline FastAPI endpoint tests using FakeLLMClient / DEMO_MODE replay."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api.main import create_app, rate_limiter


@pytest.fixture(autouse=True)
def _reset_rate_limiter() -> None:
    rate_limiter.reset()


def test_api_all_endpoints_in_demo_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEMO_MODE", "1")
    db_path = tmp_path / "api_demo.db"
    app = create_app(
        database_url=f"sqlite:///{db_path}",
        traces_dir=tmp_path / "traces",
    )

    with TestClient(app) as client:
        # 1) GET /health
        h = client.get("/health")
        assert h.status_code == 200
        assert h.json()["mode"] == "DEMO_MODE"

        # 2) GET /schedule?week_start=2026-12-14
        sched = client.get("/schedule?week_start=2026-12-14")
        assert sched.status_code == 200
        sched_data = sched.json()
        assert len(sched_data["helpers"]) == 10
        assert len(sched_data["households"]) == 8

        # 3) POST /demo/reset (enabled in DEMO_MODE=1)
        reset_resp = client.post("/demo/reset")
        assert reset_resp.status_code == 200
        assert reset_resp.json()["ok"] is True

        # 4) POST /requests (main example request)
        req_resp = client.post(
            "/requests",
            json={
                "household_id": "HH1",
                "text": (
                    "Deep clean the kitchen Saturday morning, laundry Tuesdays and Fridays, "
                    "cook dinner for 4 on weekdays"
                ),
            },
        )
        assert req_resp.status_code == 200
        req_data = req_resp.json()
        assert req_data["outcome"] == "ASSIGN"
        assert len(req_data["bookings"]) == 8
        assert len(req_data["approvals"]) >= 1

        # 5) POST /requests with unrecorded free-typed text in DEMO_MODE gives clear note
        unrec_resp = client.post(
            "/requests",
            json={"household_id": "HH1", "text": "Something completely custom not recorded"},
        )
        assert unrec_resp.status_code == 200
        assert "scripted demo: no model is running" in unrec_resp.json()["demo_note"]

        # 6) POST /disruptions ("Priya" -> CLARIFY, then "Priya S" -> ASSIGN with churn 0)
        clar_dis = client.post(
            "/disruptions",
            json={
                "text": "Priya called in sick today",
                "reference_time": "2026-12-14T07:00:00+05:30",
            },
        )
        assert clar_dis.status_code == 200
        assert clar_dis.json()["outcome"] == "CLARIFY"

        ok_dis = client.post(
            "/disruptions",
            json={
                "text": "Priya S called in sick today",
                "reference_time": "2026-12-14T07:00:00+05:30",
            },
        )
        assert ok_dis.status_code == 200
        dis_data = ok_dis.json()
        assert dis_data["outcome"] == "ASSIGN"
        assert dis_data["churn"] == 0
        assert "B_SEED_1" in dis_data["changed_booking_ids"]

        # 7) GET /approvals, POST approve, POST reject
        aprs = client.get("/approvals").json()["approvals"]
        pending = [a for a in aprs if a["status"] == "pending"]
        assert len(pending) >= 2

        app_dec = client.post(f"/approvals/{pending[0]['id']}/approve")
        assert app_dec.status_code == 200
        assert app_dec.json()["committed"] is True
        assert app_dec.json()["status"] == "approved"

        rej_dec = client.post(f"/approvals/{pending[1]['id']}/reject")
        assert rej_dec.status_code == 200
        assert rej_dec.json()["committed"] is True
        assert rej_dec.json()["status"] == "rejected"

        # 8) GET /outbox?household_id=HH1
        ob = client.get("/outbox?household_id=HH1")
        assert ob.status_code == 200
        assert len(ob.json()["messages"]) >= 2


def test_demo_reset_disabled_in_live_mode_and_rate_limit_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEMO_MODE", "0")
    monkeypatch.setenv("RATE_LIMIT_PER_MIN", "2")
    db_path = tmp_path / "api_live.db"
    app = create_app(
        database_url=f"sqlite:///{db_path}",
        traces_dir=tmp_path / "traces",
    )

    with TestClient(app) as client:
        h = client.get("/health")
        assert h.status_code == 200
        assert h.json()["mode"] == "LIVE_MODE"

        # /demo/reset disabled unless DEMO_MODE=1 (2 calls allowed, 3rd hits rate limit)
        r1 = client.post("/demo/reset")
        assert r1.status_code == 403
        r2 = client.post("/demo/reset")
        assert r2.status_code == 403
        r3 = client.post("/demo/reset")
        assert r3.status_code == 429

        # CORS restricts origin (allowed vs disallowed)
        cors_ok = client.get("/health", headers={"Origin": "http://localhost:5173"})
        assert cors_ok.headers.get("access-control-allow-origin") == "http://localhost:5173"
        cors_bad = client.get("/health", headers={"Origin": "https://evil.example"})
        assert cors_bad.headers.get("access-control-allow-origin") is None
