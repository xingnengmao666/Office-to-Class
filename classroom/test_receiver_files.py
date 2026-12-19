"""Tests for reliable, path-safe files received by the classroom client."""

from base64 import urlsafe_b64encode
import hashlib
import hmac
import json
from pathlib import Path
import tempfile
import unittest
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

from receiver import LocalFileUploadServer, ReceivedFiles


class ReceivedFileTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name) / "received"
        self.files = ReceivedFiles(self.directory)
        self.content = b"lesson material\x00\x01"
        self.transfer_id = str(uuid4())

    def save(self, name="lesson.txt", sha256=None):
        return self.files.save(
            self.transfer_id,
            name,
            self.content,
            len(self.content),
            sha256 or hashlib.sha256(self.content).hexdigest(),
        )

    def test_saves_file_and_reuses_receipt_after_a_retried_transfer(self):
        first = self.save("..\\lesson.txt")
        second = self.save("..\\lesson.txt")

        self.assertEqual(first, second)
        self.assertEqual(first.parent, self.directory)
        self.assertIn("lesson.txt", first.name)
        self.assertEqual(first.read_bytes(), self.content)

    def test_rejects_corrupt_content_before_creating_received_files(self):
        with self.assertRaises(ValueError):
            self.save(sha256="0" * 64)

        self.assertFalse(self.directory.exists())

    def test_local_upload_requires_a_signed_ticket_and_reports_progress(self):
        token = "a" * 64
        channel = {
            "id": self.transfer_id,
            "token": token,
            "expiresAt": 4_000_000_000_000,
        }
        progress = []
        server = LocalFileUploadServer(
            channel, "https://office.example", self.files, progress.append,
        )
        self.addCleanup(server.close)
        probe_url = f"http://127.0.0.1:{server.port}/probe?nonce={self.transfer_id}"

        preflight = Request(probe_url, method="OPTIONS", headers={
            "Origin": "https://office.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Private-Network": "true",
        })
        with urlopen(preflight, timeout=5) as response:
            self.assertEqual(response.status, 204)
            self.assertEqual(response.headers["Access-Control-Allow-Private-Network"], "true")

        probe = Request(probe_url, headers={"Origin": "https://office.example"})
        with urlopen(probe, timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.read())["proof"], server.sign("probe:" + self.transfer_id))

        metadata = {
            "id": self.transfer_id,
            "name": "lesson.txt",
            "senderName": "王老师",
            "size": len(self.content),
            "sha256": hashlib.sha256(self.content).hexdigest(),
            "origin": "https://office.example",
            "expiresAt": 4_000_000_000_000,
        }
        payload = urlsafe_b64encode(
            json.dumps(metadata, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        ).decode("ascii").rstrip("=")
        signature = hmac.new(token.encode("ascii"), ("upload:" + payload).encode("ascii"), hashlib.sha256).hexdigest()
        request = Request(f"http://127.0.0.1:{server.port}/upload", data=self.content,
                          method="POST", headers={
            "Origin": "https://office.example",
            "Authorization": f"OTC {payload}.{signature}",
            "Content-Type": "application/octet-stream",
        })
        with urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 201)
            self.assertEqual(response.headers["Access-Control-Allow-Origin"], "https://office.example")
        self.assertEqual(self.files.existing(self.transfer_id).read_bytes(), self.content)
        self.assertEqual(progress[0].state, "receiving")
        self.assertEqual(progress[-1].state, "saved")
        self.assertEqual(progress[-1].transferred, len(self.content))
        self.assertEqual(progress[-1].file.sender, "王老师")

        rejected = Request(f"http://127.0.0.1:{server.port}/probe?nonce={self.transfer_id}", headers={
            "Origin": "https://other.example",
        })
        with self.assertRaises(HTTPError) as error:
            urlopen(rejected, timeout=5)
        self.assertEqual(error.exception.code, 403)
        error.exception.close()


if __name__ == "__main__":
    unittest.main()
