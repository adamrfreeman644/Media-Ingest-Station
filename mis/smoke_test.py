"""Run with python -m mis.smoke_test on the VM or in CI."""

import os
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from mis.discord_inbox import youtube_request
from mis.ingest import import_rip, verified_copy


def main():
    assert youtube_request("https://youtu.be/abcdefghijk")[0] == "abcdefghijk"
    assert youtube_request("https://www.youtube.com/watch?v=abcdefghijk&list=ignored")[2] is False
    assert youtube_request("https://www.youtube.com.evil.example/watch?v=abcdefghijk") is None
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        os.environ.update(MIS_PASSWORD="test-only", MIS_STATE=str(root / "state"),
                          MIS_STAGING=str(root / "staging"), MIS_MEDIA=str(root / "media"))
        from mis.app import app
        with TestClient(app) as client:
            assert client.get("/").status_code == 401
            client.auth = ("mis", "test-only")
            assert client.get("/").status_code == 200
            assert client.get("/scan").status_code == 200
            assert client.get("/api/status").json()["armed"] is None
            assert client.post("/api/disarm").json()["ok"]
            assert client.post("/api/disarm", headers={"Origin": "https://elsewhere.test"}).status_code == 403
        staging = root / "staging"
        media = root / "media"
        staging.mkdir()
        (media / "1 ~ Movies").mkdir(parents=True)
        video = staging / "track.mkv"
        video.write_bytes(b"original")
        title = {"media_type": "movie", "title": "Sample", "year": 2025}
        assert import_rip(media, staging, title, 1) is None
        destination = media / "1 ~ Movies" / "Sample (2025)" / "Sample (2025).mkv"
        verified_copy(video, destination)
        video.write_bytes(b"replacement")
        try:
            verified_copy(video, destination)
        except FileExistsError:
            pass
        else:
            raise AssertionError("Existing media was overwritten")
        assert destination.read_bytes() == b"original"


if __name__ == "__main__":
    main()
