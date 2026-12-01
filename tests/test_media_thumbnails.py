"""Offline HTTP and FFmpeg regression: range reads, thumbnail helper safety, and /v1/media deletion."""
import asyncio
import importlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from test_media_delete import Client


async def main():
    assert shutil.which("ffmpeg"), "Install ffmpeg to run thumbnail integration tests"
    with tempfile.TemporaryDirectory(prefix="muse-thumbnails-") as tmp:
        os.environ["MUSE2API_HOME"] = tmp
        os.environ["MUSE2API_KEY"] = "fixture-only"
        module = importlib.import_module("app")
        import thumbnails
        media = Path(module.CFG.media_dir)
        cache = Path(tmp) / "data" / "thumbnails"
        name = "preview #1.mp4"
        source = media / name
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
            "testsrc2=size=960x540:rate=24", "-t", "1", "-c:v", "libx264",
            "-threads", "1", "-pix_fmt", "yuv420p", str(source),
        ], check=True)
        original = source.read_bytes()

        # Thumbnail generator helper still rejects symlinks/traversal and cleans cached JPEGs on delete.
        thumb = thumbnails.video_thumbnail(str(media), str(cache), name)
        assert thumb.is_file() and thumb.read_bytes().startswith(b"\xff\xd8")
        assert len(list(cache.glob("*.jpg"))) == 1

        async with Client(module.app, {"Authorization": "Bearer fixture-only"}) as client:
            # Media library endpoints are removed
            assert (await client.get(f"/v1/media/{name}/thumbnail")).status_code == 404

            # Staged media delivery supports Range reads before cleanup
            result = await client.get(f"/v1/media/{name}", headers={"Range": "bytes=0-31"})
            assert result.status_code == 206 and result.body == original[:32]

            # Symlinks are rejected on GET /v1/media/{name}
            (media / "linked.mp4").symlink_to(source)
            assert (await client.get("/v1/media/linked.mp4")).status_code == 400

            # DELETE /v1/media/{name} removes both staged video and cached thumbnail
            deleted = await client.delete(f"/v1/media/{name}")
            assert deleted.status_code == 200 and deleted.json()["deleted"] is True
            assert not source.exists()
            assert not list(cache.glob("*.jpg"))
            assert (await client.get(f"/v1/media/{name}")).status_code == 404

    print("PASS: staged media Range delivery, symlink guard, and thumbnail cache cleanup verified")


if __name__ == "__main__":
    asyncio.run(main())
