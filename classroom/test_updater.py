import base64
from email.message import Message
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import updater


class Response(io.BytesIO):
    status = 200

    def __init__(self, data, content_type):
        super().__init__(data)
        self.headers = Message()
        self.headers["Content-Type"] = content_type


class UpdateTests(unittest.TestCase):
    package = b"Example Windows binary"

    def setUp(self):
        self.key = Ed25519PrivateKey.generate()
        self.fields = {
            "version": "1.1.1", "build": updater.BUILD + 1,
            "fileId": "467d6fb0-10f6-4891-83ee-090611d6bb5a", "size": len(self.package),
            "sha256": hashlib.sha256(self.package).hexdigest(), "notes": "更新通知",
        }
        public_key = self.key.public_key().public_bytes_raw().hex()
        self.enterContext(patch.object(updater, "PUBLIC_KEY", public_key))
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.executable = self.folder / "教室通知.exe"
        self.executable.write_bytes(b"old executable")

    def envelope(self, *, tamper=False):
        payload = json.dumps(self.fields).encode("utf-8")
        signature = self.key.sign(updater.SIGNING_CONTEXT + payload)
        if tamper:
            payload += b"\n"
        return json.dumps({
            "payload": base64.b64encode(payload).decode(), "signature": base64.b64encode(signature).decode(),
        }).encode()

    def attempt_download(self, package, *, cancelled=lambda: False):
        self.manifest_url = updater.MANIFEST_URL
        self.package_url = updater.ORIGIN + "/api/drive/file/" + self.fields["fileId"]

        def open_public(url):
            if url == self.manifest_url:
                return Response(self.envelope(), "application/json; charset=utf-8")
            self.assertEqual(url, self.package_url)
            return Response(package, "application/octet-stream")

        with (patch.object(updater, "open_public", side_effect=open_public),
              patch.object(updater, "download_with_aria2", return_value=False)):
            return updater.download_update(self.executable, cancelled)

    def test_manifest_signature_and_fields(self):
        self.assertEqual(updater.read_manifest(self.envelope()).notes, "更新通知")
        with self.assertRaises(ValueError):
            updater.read_manifest(self.envelope(tamper=True))
        self.fields["fileId"] = "https://example.com/another.exe"
        with self.assertRaises(ValueError):
            updater.read_manifest(self.envelope())

    def test_verified_download_stages_binary_and_helper(self):
        release, job = self.attempt_download(self.package)
        self.assertGreater(release.build, updater.BUILD)
        self.assertEqual((job / "package.exe").read_bytes(), self.package)
        self.assertEqual((job / "updater.exe").read_bytes(), self.executable.read_bytes())

    def test_bad_or_cancelled_download_leaves_no_job(self):
        for contents in (self.package[:-1], self.package + b"x", self.package[::-1]):
            with self.subTest(contents=contents), self.assertRaises(ValueError):
                self.attempt_download(contents)
        states = iter((False, True))
        with self.assertRaises(ValueError):
            self.attempt_download(self.package, cancelled=lambda: next(states))
        self.assertEqual(list(self.folder.iterdir()), [self.executable])

    def test_same_or_lower_build_does_not_download(self):
        self.fields["build"] = updater.BUILD
        with patch.object(updater, "open_public", return_value=Response(self.envelope(), "application/json")) as opened:
            self.assertIsNone(updater.download_update(self.executable, lambda: False))
        opened.assert_called_once_with(updater.MANIFEST_URL)

    def test_custom_manifest_origin_and_signed_package_url(self):
        source = "https://updates.example:8443/releases/stable.json?channel=test"
        release = updater.read_manifest(self.envelope())
        self.assertEqual(updater.package_url(source, release), f"https://updates.example:8443/api/drive/file/{release.file_id}")
        self.fields["downloadUrl"] = "https://cdn.example/releases/OfficeToClass.exe"
        release = updater.read_manifest(self.envelope())
        self.assertEqual(updater.package_url(source, release), self.fields["downloadUrl"])
        package = Response(self.package, "application/octet-stream")
        with (patch.object(updater, "open_public", side_effect=[Response(self.envelope(), "application/json"), package])
              as opened, patch.object(updater, "download_with_aria2", return_value=False)):
            self.assertIsNotNone(updater.download_update(self.executable, lambda: False, source))
        self.assertEqual([call.args[0] for call in opened.call_args_list], [source, release.download_url])

    def test_aria2_output_still_requires_signed_digest(self):
        def write_wrong_package(_url, package, *_args):
            package.write_bytes(self.package[::-1])
            return True

        with (patch.object(updater, "open_public", return_value=Response(self.envelope(), "application/json")),
              patch.object(updater, "download_with_aria2", side_effect=write_wrong_package)):
            with self.assertRaisesRegex(ValueError, "does not match"):
                updater.download_update(self.executable, lambda: False)
        self.assertEqual(list(self.folder.iterdir()), [self.executable])

    def test_notification_url_can_be_saved_before_entering_a_token(self):
        import receiver

        config = self.folder / "config.json"
        address = "http://10.0.0.5:8081/school/api/receiver/next"
        with patch.object(receiver, "CONFIG_FILE", config):
            partial = receiver.validate_connection(address, "", "", "", allow_unconfigured=True)
            receiver.save_config(partial)
            self.assertEqual(receiver.load_config(), partial)
            self.assertEqual(partial.origin, "http://10.0.0.5:8081/school")
            configured = receiver.validate_connection("https://worker.example:8443/alternate/", "a" * 43, "", "")
            receiver.save_config(configured)
            self.assertEqual(receiver.load_config(), configured)
        self.assertEqual(configured.origin, "https://worker.example:8443/alternate")

    def test_reply_guard_includes_saved_and_current_drafts(self):
        from receiver import HistoryWindow
        from types import SimpleNamespace
        from unittest.mock import Mock

        history = SimpleNamespace(current={"id": 1}, drafts={1: "old contents"}, timer=None, draft=Mock())
        history.draft.get.return_value = ""
        self.assertFalse(HistoryWindow.has_pending_reply(history))
        history.draft.get.return_value = "current draft"
        self.assertTrue(HistoryWindow.has_pending_reply(history))
        history.draft.get.return_value = ""
        history.drafts[2] = "a different draft"
        self.assertTrue(HistoryWindow.has_pending_reply(history))
        history.drafts.clear()
        history.timer = "queued request"
        self.assertTrue(HistoryWindow.has_pending_reply(history))


if __name__ == "__main__":
    unittest.main()
