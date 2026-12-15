"""Test Bearer-authenticated /v1/media/{name} deletion and Media Library removal."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
SOURCE = ROOT / "app.py"


class Response:
    def __init__(self, status, body, headers):
        self.status_code, self.body = status, body
        self.headers = headers

    def json(self):
        return json.loads(self.body) if self.body else {}


class Client:
    def __init__(self, app, headers=None, host="test"):
        self.app, self.headers, self.host = app, (headers or {}), host

    async def request(self, method, path, body=b"", headers=None):
        hdr = {"host": self.host, **self.headers, **(headers or {})}
        hdr["content-length"] = str(len(body))
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": method, "scheme": "http", "path": path,
            "raw_path": path.encode(), "query_string": b"", "root_path": "",
            "headers": [(k.lower().encode(), v.encode()) for k, v in hdr.items()],
            "server": (self.host, 80), "client": ("127.0.0.1", 1)
        }
        messages = []
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.Event().wait()

        async def send(message):
            messages.append(message)

        await self.app(scope, receive, send)
        start = next(m for m in messages if m["type"] == "http.response.start")
        return Response(start["status"], b"".join(m.get("body", b"") for m in messages),
                        dict(start["headers"]))

    async def get(self, path, **kwargs):
        return await self.request("GET", path, **kwargs)

    async def post(self, path, json_data=None, **kwargs):
        body = json.dumps(json_data).encode() if json_data is not None else b""
        headers = {"content-type": "application/json", **(kwargs.pop("headers", None) or {})}
        return await self.request("POST", path, body=body, headers=headers, **kwargs)

    async def delete(self, path, **kwargs):
        return await self.request("DELETE", path, **kwargs)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


async def admin_headers(module, home):
    """Sign in to an isolated fixture using the same console session as the admin UI."""
    from admin_auth import password_record
    path = Path(home) / "data" / "admin-auth.json"
    assert path == module.ADMIN_SESSIONS.credentials
    credentials = {"username": "fixture", "password": "local-test-only"}
    with path.open("x") as f:
        json.dump(password_record(**credentials), f)
    client = Client(module.app)
    denied = await client.get("/admin/status", headers={"authorization": "Bearer " + module.CFG.api_key})
    assert denied.status_code == 401
    login = await client.post("/auth/login", credentials)
    assert login.status_code == 200
    return {"cookie": login.headers[b"set-cookie"].decode().split(";", 1)[0],
            "x-muse-csrf-token": login.json()["csrf_token"]}


async def main():
    with tempfile.TemporaryDirectory(prefix="muse-media-del-test-") as tmp:
        os.environ["MUSE2API_HOME"] = tmp
        os.environ["MUSE2API_KEY"] = "test-secret"
        media_dir = os.path.join(tmp, "data", "media")
        thumb_dir = os.path.join(tmp, "data", "thumbnails")
        os.makedirs(media_dir, exist_ok=True)
        os.makedirs(thumb_dir, exist_ok=True)

        spec = importlib.util.spec_from_file_location("app_candidate", SOURCE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        import thumbnails

        f1 = os.path.join(media_dir, "sample1.webp")
        f2 = os.path.join(media_dir, "sample2.mp4")
        with open(f1, "wb") as f:
            f.write(b"image-bytes")
        with open(f2, "wb") as f:
            f.write(b"video-bytes")
        thumb_path = Path(thumb_dir) / f"{thumbnails._prefix('sample2.mp4')}-v1.jpg"
        thumb_path.write_bytes(b"\xff\xd8cached-thumb")

        # 1. Unauthenticated or wrong Bearer key cannot delete staged media
        async with Client(module.app) as anon:
            res = await anon.delete("/v1/media/sample2.mp4")
            assert res.status_code == 401, f"Expected 401 without auth, got {res.status_code}"
            assert os.path.exists(f2)
            get_res = await anon.get("/v1/media/sample2.mp4")
            assert get_res.status_code == 200 and get_res.body == b"video-bytes"

        async with Client(module.app, {"Authorization": "Bearer wrong-secret"}) as bad:
            res = await bad.delete("/v1/media/sample2.mp4")
            assert res.status_code == 401, f"Expected 401 with bad key, got {res.status_code}"
            assert os.path.exists(f2)

        # 2. Authenticated DELETE /v1/media/{name} removes video + thumbnail and is idempotent
        async with Client(module.app, {"Authorization": "Bearer test-secret"}) as client:
            res = await client.delete("/v1/media/sample2.mp4")
            assert res.status_code == 200, f"DELETE /v1/media/sample2.mp4 failed: {res.status_code} {res.body}"
            assert res.json() == {"status": "ok", "deleted": True, "name": "sample2.mp4"}
            assert not os.path.exists(f2)
            assert not os.path.exists(thumb_path)

            # Repeat delete is idempotent 200 deleted=False
            res2 = await client.delete("/v1/media/sample2.mp4")
            assert res2.status_code == 200
            assert res2.json() == {"status": "ok", "deleted": False, "name": "sample2.mp4"}

            # 3. Symlink and traversal names are rejected without deleting target
            outside = os.path.join(tmp, "outside.txt")
            Path(outside).write_text("keep")
            link = os.path.join(media_dir, "linked.mp4")
            os.symlink(outside, link)
            assert (await client.delete("/v1/media/linked.mp4")).status_code == 400
            assert os.path.exists(outside)
            assert (await client.delete("/v1/media/..%5Capp.py")).status_code in (400, 404)

            # 4. Media library endpoints are removed
            assert (await client.get("/v1/media/sample1.webp/thumbnail")).status_code == 404

        # 5. Works under /muse entry prefix on backend.nvmes.com for image media too
        async with Client(module.app, {"Authorization": "Bearer test-secret"}, host="backend.nvmes.com") as prefixed:
            res = await prefixed.delete("/muse/v1/media/sample1.webp")
            assert res.status_code == 200
            assert res.json() == {"status": "ok", "deleted": True, "name": "sample1.webp"}
            assert not os.path.exists(f1)

        # 6. Admin UI removes Media Library tab/dialog/stats while preserving Tasks tab
        html = (ROOT / "admin.html").read_text(encoding="utf-8")
        assert 'data-t="media"' not in html
        assert 'id="tab-media"' not in html
        assert 'id="mediaGrid"' not in html
        assert 'id="mediaDialog"' not in html
        assert 'id="sMedia"' not in html
        assert "/admin/media" not in html
        assert 'data-t="tasks"' in html
        assert 'id="tab-tasks"' in html
        assert ">查看结果<" not in html

    print("PASS: /v1/media DELETE auth, idempotency, safety, and media library removal verified!")


if __name__ == "__main__":
    asyncio.run(main())
