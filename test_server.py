"""Runnable self-check for server.py (dual-port isolation, HTTP 206 Range, and live SSE)."""

from __future__ import annotations

import http.client
import json
import os
import threading
import time

os.environ["BANDLE_QUIET"] = "1"
import server  # noqa: E402


def _req(port: int, method: str, path: str, body: bytes | None = None, headers: dict | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, dict(resp.getheaders()), data
    finally:
        conn.close()


def main() -> None:
    priv, pub, _hub = server.create_servers("127.0.0.1", 0, 0)
    priv_port = priv.server_address[1]
    pub_port = pub.server_address[1]

    t1 = threading.Thread(target=priv.serve_forever, daemon=True)
    t2 = threading.Thread(target=pub.serve_forever, daemon=True)
    t1.start()
    t2.start()

    try:
        # 1. Private port routing & Range support
        st, hdrs, _ = _req(priv_port, "GET", "/")
        assert st == 302 and hdrs.get("Location") == "/play", (st, hdrs)

        st, _, body = _req(priv_port, "GET", "/play")
        assert st == 200 and b"Jundle" in body

        st, hdrs, chunk = _req(priv_port, "GET", "/style.css", headers={"Range": "bytes=0-31"})
        assert st == 206 and len(chunk) == 32 and hdrs.get("Content-Range", "").startswith("bytes 0-31/"), (st, hdrs)

        # 2. Public port strict isolation (Cloudflare boundary)
        st, hdrs, _ = _req(pub_port, "GET", "/")
        assert st == 302 and hdrs.get("Location") == "/view", (st, hdrs)

        for ok_path in ("/view", "/view.css", "/view.js", "/style.css", "/icon.svg", "/icons/guitar.svg", "/icons/piano.svg", "/api/state"):
            st, _, _ = _req(pub_port, "GET", ok_path)
            assert st == 200, f"Expected 200 on public {ok_path}, got {st}"

        blocked_paths = (
            "/play",
            "/play/",
            "/index.html",
            "/app.js",
            "/sw.js",
            "/manifest.json",
            "/data/catalog.json",
            "/../server.py",
            "/%2e%2e/server.py",
        )
        for bad_path in blocked_paths:
            st, _, _ = _req(pub_port, "GET", bad_path)
            assert st == 404, f"Security breach: public {bad_path} returned {st}"

        st, _, _ = _req(pub_port, "POST", "/api/state", body=b'{"active":true}')
        assert st == 404, f"Public POST /api/state must be blocked, got {st}"

        # 3. Input validation on private POST /api/state
        st, _, _ = _req(priv_port, "POST", "/api/state", body=b"not-json")
        assert st == 400
        st, _, _ = _req(priv_port, "POST", "/api/state", body=b"[" + b"1" + b"]")
        assert st == 400
        st, _, _ = _req(priv_port, "POST", "/api/state", body=b"x" * (server.MAX_STATE_BYTES + 1))
        assert st == 413

        # 4. Live SSE delivery from private POST -> public /api/events
        received: list[dict] = []
        connected = threading.Event()

        def sse_reader() -> None:
            conn = http.client.HTTPConnection("127.0.0.1", pub_port, timeout=5)
            conn.request("GET", "/api/events")
            resp = conn.getresponse()
            assert resp.status == 200
            assert "text/event-stream" in (resp.getheader("Content-Type") or "")
            connected.set()
            while len(received) < 2:
                line = resp.fp.readline().decode("utf-8")
                if not line:
                    break
                if line.startswith("data: "):
                    received.append(json.loads(line[6:]))
            conn.close()

        reader = threading.Thread(target=sse_reader, daemon=True)
        reader.start()
        assert connected.wait(2.0), "SSE viewer did not connect"
        time.sleep(0.05)

        sample = {
            "active": True,
            "round": 3,
            "year": 1985,
            "duration": 16,
            "playbackPos": 2.5,
            "isPlaying": True,
            "unlockedStep": 1,
            "playingStep": 1,
            "totalSteps": 4,
            "steps": [
                {"unlocked": True, "current": False, "instrument": "drums", "label": "Batterie"},
                {"unlocked": True, "current": True, "instrument": "bass", "label": "Basse"},
                {"unlocked": False, "current": False, "instrument": None, "label": "Piste 3"},
                {"unlocked": False, "current": False, "instrument": None, "label": "Piste 4"},
            ],
            "revealed": False,
            "guesses": [],
            "players": [{"name": "Camille", "score": 4}],
        }
        st, _, res_body = _req(
            priv_port,
            "POST",
            "/api/state",
            body=json.dumps(sample).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert st == 200
        res_json = json.loads(res_body.decode("utf-8"))
        assert res_json["ok"] is True and res_json["viewers"] == 1, res_json

        reader.join(timeout=3.0)
        assert len(received) == 2, f"Expected initial + live SSE frame, got {received}"
        assert received[0]["state"] is None
        assert received[1]["state"]["round"] == 3
        assert received[1]["state"]["steps"][1]["label"] == "Basse"
        assert "reveal" not in received[1]["state"]

        print("test_server.py: ALL CHECKS PASSED")
    finally:
        priv.shutdown()
        pub.shutdown()
        priv.server_close()
        pub.server_close()


if __name__ == "__main__":
    main()
