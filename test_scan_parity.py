import base64
import os
import tempfile
import unittest
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

sandbox = tempfile.TemporaryDirectory()
root = Path(sandbox.name)
os.environ.update(MIS_STATE=str(root / "state"), MIS_STAGING=str(root / "stage"),
                  MIS_MEDIA=str(root / "media"), MIS_PASSWORD="test-only-not-a-real-password",
                  MIS_DISCORD_TOKEN="")
from mis import app as mis
from mis.ingest import import_rip
from mis import barcode as providers
import asyncio
import httpx


class ScanParity(unittest.TestCase):
    def setUp(self):
        # Avoid the lifespan optical watcher. These tests never operate hardware.
        mis.init()
        value = base64.b64encode(f'mis:{os.environ["MIS_PASSWORD"]}'.encode()).decode()
        self.client = TestClient(mis.app, headers={"Authorization": "Basic " + value})
        self.body = {"title": " The Book ", "media_type": "audiobook", "creator": "An Author",
                     "narrator": "A Narrator", "first_disc": 3, "manual": True}

    def test_scan_is_served_and_route_authenticated(self):
        self.assertEqual(TestClient(mis.app).get("/scan").status_code, 401)
        self.assertIn('id="manual"', self.client.get("/scan").text)
        self.assertIn('clear-scan', self.client.get("/static/scan.js").text)

    def test_manual_is_explicit_and_normal_path_is_preserved(self):
        self.assertEqual(self.client.post("/api/release", json={**self.body, "manual": False}).status_code, 422)
        self.assertEqual(self.client.post("/api/release", json={**self.body, "photos": "a"*32}).status_code, 422)
        self.assertEqual(self.client.post("/api/release", json=self.body).json(), {"armed": True})
        mis.STATE.joinpath("boxes", "b"*32).mkdir(parents=True, exist_ok=True)
        mis.STATE.joinpath("boxes", "b"*32, "ocr.json").write_text("{}")
        self.assertEqual(self.client.post("/api/release", json={
            "barcode": "123456789012", "photos": "b"*32, "media_type": "movie",
            "title": "Normal disc", "first_disc": 1}).status_code, 200)

    def test_preview_uses_real_staging_and_library_paths_without_arming(self):
        before = len(mis.query("SELECT id FROM releases"))
        reply = self.client.post("/api/release/preview", json=self.body)
        self.assertEqual(reply.status_code, 200, reply.text)
        paths = reply.json()
        self.assertTrue(paths["staging"].endswith("AudioBooks/An Author/The Book {A Narrator}/Disc 3"))
        self.assertTrue(paths["library"].endswith("4 ~ Audiobooks/An Author/The Book {A Narrator}/Disc 03"))
        self.assertEqual(len(mis.query("SELECT id FROM releases")), before)
        self.assertIsNone(mis.selected_release())
        staged = root / "fixture"
        staged.mkdir(exist_ok=True)
        (staged / "Track 01.mp3").write_bytes(b"test audio")
        (mis.MEDIA / "4 ~ Audiobooks").mkdir(parents=True, exist_ok=True)
        self.assertIsNone(import_rip(mis.MEDIA, staged, {**self.body, "title":"The Book"}, 3))
        self.assertEqual((Path(paths["library"]) / "Track 01.mp3").read_bytes(), b"test audio")

    def test_destination_variants_and_range_validation(self):
        movie = {"title": "A Movie", "media_type": "movie", "manual": True}
        def preview(body): return self.client.post("/api/release/preview", json=body)
        self.assertTrue(preview(movie).json()["staging"].endswith("Movies/A Movie"))
        self.assertTrue(preview({**movie,"first_disc": 1}).json()["staging"].endswith("Movies/A Movie/Disk 1"))
        self.assertTrue(preview({**movie,"disc_count": 2}).json()["staging"].endswith("Movies/A Movie/Disk 1"))
        self.assertEqual(preview({**movie,"first_disc":999,"disc_count":2}).status_code, 422)
        self.assertEqual(preview({**movie,"media_type":"tv","season":None}).status_code, 422)
        tv = preview({"title":"A Show","media_type":"tv","season":0,"first_disc":2}).json()
        self.assertTrue(tv["staging"].endswith("TV/A Show/Season 0/Disk 2"))
        self.assertTrue(tv["library"].endswith("2 ~ TV/A Show/Season 00"))
        self.assertEqual(preview({"title":"A game","media_type":"other"}).json(), {"staging":None,"library":None})

    def test_per_drive_wait_edit_stop_and_stale_operations(self):
        ports = {"A": "/dev/disk/by-path/pci-usb-a", "B": "/dev/disk/by-path/pci-usb-b"}
        snapshots = {slot: {"name":slot, "exists":True, "tray":"open",
                            "media":{"present":False,"tray":"open"}} for slot in ports}
        seen = []
        def submit(slot, action, **fields):
            return self.client.post("/api/release", json={**self.body, "drive_slot":slot,
                     "drive_port":ports[slot], "drive_action":action, **fields})
        def control(slot, action, **fields):
            return self.client.post(f"/api/drives/{slot}/control", json={"port":ports[slot],
                     "action":action, **fields})
        path = mis.STATE / "control-test.json"
        path.write_text(__import__("json").dumps(ports))
        with patch.object(mis, "OPERATOR_MAP", path), \
             patch.object(mis.optical, "get_device", side_effect=lambda slot: ports[slot]), \
             patch.object(mis.optical, "strict_device_matches", return_value=True), \
             patch.object(mis.optical, "get_drive_status", side_effect=lambda slot: deepcopy(snapshots[slot])), \
             patch.object(mis, "claim_job", side_effect=lambda slot, row, body: seen.append((slot, body["title"]))), \
             patch.object(mis.optical, "close", return_value={"ok": True}) as close, \
             patch.object(mis.optical, "eject", return_value={"ok": True}) as eject, \
             patch.object(mis.optical, "cancel_rip", return_value={"ok": True}) as cancel:
            mis.seen.clear()
            with ThreadPoolExecutor(max_workers=2) as executor:
                a = executor.submit(submit, "A", "wait")
                b = executor.submit(submit, "B", "wait", title="B Title")
                self.assertEqual(a.result().status_code, 200)
                self.assertEqual(b.result().status_code, 200)
            self.assertEqual(__import__("json").loads(mis.selected_release(ports["B"])["body"])["title"], "B Title")
            self.assertEqual(self.client.post("/api/release", json=self.body).status_code, 409)
            self.assertEqual(submit("A","wait").status_code, 409)
            current = mis.selected_release(ports["A"])["id"]
            self.assertEqual(submit("A","edit",pending_id=current,title="Updated A Title").status_code, 200)
            new = mis.selected_release(ports["A"])["id"]
            self.assertNotEqual(current, new)
            self.assertEqual(control("A","stop-waiting",pending_id=current).status_code,409)
            self.assertEqual(control("B","stop-waiting",pending_id=mis.selected_release(ports["B"])["id"]).status_code,200)
            self.assertIsNone(mis.selected_release(ports["B"]))
            self.assertEqual(control("A","close").status_code,200)
            close.assert_called_once_with("A", authorization=None)
            snapshots["A"].update(tray="disc", media={"present":True,"tray":"disc"})
            self.assertEqual(control("A","open").status_code,409)
            eject.assert_not_called()
            with patch.object(mis,"scan_drives",return_value=[{**snapshots["A"],"control_port":ports["A"]},
                        {**snapshots["B"],"control_port":ports["B"]}]):
                mis.tick_drives()
                mis.tick_drives()
            self.assertEqual(seen,[("A","Updated A Title")])
            snapshots["A"]["active_job"] = {"id":"fresh-job"}
            self.assertEqual(control("A","open").status_code,409)
            eject.assert_not_called()
            self.assertEqual(control("A","cancel",job_id="wrong-job").status_code,409)
            cancel.assert_not_called()
            self.assertEqual(control("A","cancel",job_id="fresh-job").status_code,200)
            cancel.assert_called_once_with("A", authorization=None, expected_job_id="fresh-job")
            self.assertIsNone(mis.selected_release(ports["A"]))
            snapshots["B"].update(tray="disc", media={"present":True,"tray":"disc"})
            response = submit("B","start")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()["started"])
            self.assertEqual(seen[-1], ("B","The Book"))
            self.assertEqual(submit("B","start").status_code, 409)
            self.assertEqual(seen.count(("B","The Book")), 1)

    def test_unverified_or_remapped_drive_cannot_control_hardware(self):
        port = "/dev/disk/by-path/pci-usb-test"
        path = mis.STATE / "control-bad.json"
        path.write_text('{"A":"/dev/disk/by-path/pci-usb-test"}')
        with patch.object(mis, "OPERATOR_MAP", path), \
             patch.object(mis.optical, "get_device", return_value="/dev/sr1"), \
             patch.object(mis.optical, "eject") as eject:
            body = {"port":port,"action":"open"}
            self.assertEqual(self.client.post("/api/drives/A/control",json=body).status_code,409)
            self.assertEqual(self.client.post("/api/drives/BAY1/control",json=body).status_code,409)
            self.assertEqual(self.client.post("/api/drives/A/control",json=body,
                headers={"Origin":"https://example.org"}).status_code,403)
            eject.assert_not_called()

    def test_stable_port_identity_and_prelaunch_renumber_check(self):
        port = "/dev/disk/by-path/pci-usb-test"
        def reply(actual_id):
            return SimpleNamespace(returncode=0, stdout=f"ID_CDROM=1\nID_PATH={actual_id}\n")
        with patch.object(mis.optical, "resolve_device", return_value="/dev/sr2"), \
             patch.object(mis.optical, "run_command", return_value=reply("pci-usb-test")):
            self.assertTrue(mis.optical.strict_device_matches(port))
            self.assertTrue(mis.optical.strict_device_matches(port, "/dev/sr2"))
            self.assertFalse(mis.optical.strict_device_matches(port, "/dev/sr1"))
        with patch.object(mis.optical, "resolve_device", return_value="/dev/sr2"), \
             patch.object(mis.optical, "run_command", return_value=reply("wrong-port")):
            self.assertFalse(mis.optical.strict_device_matches(port))
        with patch.object(mis.optical, "resolve_device", return_value=port):
            self.assertFalse(mis.optical.strict_device_matches(port))
        with patch.object(mis.optical, "resolve_device", side_effect=["/dev/sr2", "/dev/sr3"]), \
             patch.object(mis.optical, "run_command", return_value=reply("pci-usb-test")):
            self.assertFalse(mis.optical.strict_device_matches(port))

    def test_provider_paid_opt_in_and_verified_isbn(self):
        requests = []
        def transport(req):
            requests.append(req)
            if req.url.host == "api.upcitemdb.com":
                return httpx.Response(200, json={"items":[{"title":"The Real Film [DVD]", "category":"DVD"}]})
            if req.url.host == "musicbrainz.org":
                return httpx.Response(200, json={"releases":[{"title":"A CD","date":"2002-09-24","score":87,
                    "artist-credit":[{"name":"The Artist"}]}]})
            if req.url.host == "www.googleapis.com":
                return httpx.Response(200, json={"items":[
                    {"volumeInfo":{"title":"Correct Book","authors":["The Author"],"publishedDate":"2001",
                        "industryIdentifiers":[{"type":"ISBN_10","identifier":"0306406152"}]}},
                    {"volumeInfo":{"title":"Unrelated book","industryIdentifiers":[{"type":"ISBN_13","identifier":"9780140328721"}]}}]})
            raise AssertionError(req.url.host)
        def factory(**kwargs): return httpx.AsyncClient(transport=httpx.MockTransport(transport), **kwargs)
        with patch.dict(os.environ, {"MIS_UPCITEMDB_MODE":"free", "MIS_UPCITEMDB_KEY":"mock-upc-key",
                                     "MIS_GOOGLE_BOOKS_KEY":"mock-books-key", "MIS_OMDB_KEY":""}):
            rows=asyncio.run(providers.barcode_candidates("9780306406157", factory))
        self.assertIn("Correct Book", [x["title"] for x in rows])
        self.assertNotIn("Unrelated book", [x["title"] for x in rows])
        self.assertEqual(next(x for x in rows if x["source"]=="MusicBrainz")["confidence"],87)
        trial=next(x for x in requests if x.url.host=="api.upcitemdb.com")
        self.assertTrue(trial.url.path.endswith("/trial/lookup"))
        self.assertNotIn("user_key",trial.headers)
        book=next(x for x in requests if x.url.host=="www.googleapis.com")
        self.assertEqual(book.url.params["key"],"mock-books-key")
        requests.clear()
        with patch.dict(os.environ, {"MIS_UPCITEMDB_MODE":"paid", "MIS_UPCITEMDB_KEY":"mock-upc-key",
                                     "MIS_GOOGLE_BOOKS_KEY":"mock-books-key", "MIS_OMDB_KEY":""}):
            asyncio.run(providers.barcode_candidates("9780306406158", factory))
        self.assertFalse(any(x.url.host=="www.googleapis.com" for x in requests))
        paid=next(x for x in requests if x.url.host=="api.upcitemdb.com")
        self.assertTrue(paid.url.path.endswith("/v1/lookup"))
        self.assertEqual(paid.headers["user_key"],"mock-upc-key")
        self.assertEqual(providers.normalize_code("0-8044-2957-X"),"080442957X")
        self.assertIsNone(providers.normalize_code("080442956X"))

    def test_omdb_accepts_only_matching_title_type_and_unambiguous_fallback(self):
        def transport(req):
            if req.url.host == "api.upcitemdb.com":
                return httpx.Response(200, json={"items":[{"title":"The Real Film [DVD]"}]})
            if req.url.host == "musicbrainz.org":
                return httpx.Response(500)
            if "t" in req.url.params:
                return httpx.Response(200,json={"Response":"True","Title":"The Real Film","Type":"series","Year":"2013"})
            return httpx.Response(200,json={"Response":"True","Search":[
                {"Title":"Real Film","Type":"movie","Year":"2003"},
                {"Title":"Real Film 2","Type":"movie","Year":"2013"}]})
        def factory(**kwargs): return httpx.AsyncClient(transport=httpx.MockTransport(transport), **kwargs)
        with patch.dict(os.environ, {"MIS_OMDB_KEY":"mock-omdb-key"}):
            rows=asyncio.run(providers.barcode_candidates("12345678",factory))
        self.assertEqual(rows,[{"title":"Real Film","source":"UPCitemdb + OMDb","media_type":"movie","year":2003}])

    def test_default_auto_eject_can_be_explicitly_disabled_for_preview(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(mis.optical_request({"title":"A","media_type":"movie","disc_count":1},1).auto_eject)
        with patch.dict(os.environ, {"MIS_AUTO_EJECT":"0"}):
            self.assertFalse(mis.optical_request({"title":"A","media_type":"movie","disc_count":1},1).auto_eject)

    def test_saved_barcode_candidates_do_not_contact_catalogues(self):
        barcode = "8101234567890"
        body = {**self.body, "barcode": barcode}
        self.assertEqual(self.client.post("/api/release", json=body).status_code, 200)
        with patch.object(mis, "barcode_candidates", side_effect=AssertionError("external request")):
            rows = self.client.get("/api/barcode/" + barcode).json()
        self.assertEqual(rows[0]["title"], "The Book")
        self.assertEqual(rows[0]["narrator"], "A Narrator")
        self.assertEqual(rows[0]["first_disc"], 3)
        self.assertEqual(rows[0]["source"], "Saved on this station")


if __name__ == "__main__":
    unittest.main()
