"""Verify the public EXE and sign the Office to Class update manifest."""

import argparse
from base64 import b64encode
import hashlib
import json
import os
from pathlib import Path
import sys

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "classroom"))
import updater


def main() -> None:
    publisher_dir = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "OfficeToClassPublisher"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("exe", type=Path, help="Single-file EXE built from this checkout")
    parser.add_argument("file_id", help="UUID from the public drive download URL")
    parser.add_argument("out", type=Path, help="Output path for latest.json")
    parser.add_argument("--key", type=Path, default=publisher_dir / "office-to-class-ed25519.key")
    parser.add_argument("--notes-file", type=Path, help="UTF-8 release notes, at most 1000 characters")
    parser.add_argument("--download-url", help="Sign an explicit HTTP(S) package URL for a custom source")
    args = parser.parse_args()

    try:
        key = Ed25519PrivateKey.from_private_bytes(args.key.read_bytes())
        if key.public_key().public_bytes_raw().hex() != updater.PUBLIC_KEY:
            raise ValueError("Private key does not match the public key in the client")
        notes = args.notes_file.read_text(encoding="utf-8-sig").strip() if args.notes_file else ""
        with args.exe.open("rb") as package:
            size = os.fstat(package.fileno()).st_size
            if not 1 <= size <= updater.PACKAGE_LIMIT:
                raise ValueError("EXE exceeds the permitted size or is empty")
            digest = hashlib.file_digest(package, "sha256").hexdigest()
        fields = {
            "version": updater.VERSION, "build": updater.BUILD, "fileId": args.file_id,
            "size": size, "sha256": digest, "notes": notes,
        }
        if args.download_url:
            fields["downloadUrl"] = updater.service_url(args.download_url).geturl()
        payload = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        signature = key.sign(updater.SIGNING_CONTEXT + payload)
        envelope = json.dumps({
            "payload": b64encode(payload).decode("ascii"),
            "signature": b64encode(signature).decode("ascii"),
        }, separators=(",", ":")).encode("ascii")
        release = updater.read_manifest(envelope)
        url = updater.package_url(updater.MANIFEST_URL, release)
        with updater.open_public(url) as response:
            if response.status != 200:
                raise ValueError("Unexpected public download response")
            updater.verify_package(response, release)
        args.out.write_bytes(envelope + b"\n")
    except updater.REQUEST_ERRORS as error:
        parser.exit(1, f"Manifest was not written: {error}\n")
    print(f"Verified {url}\nSigned {release.version} (build {release.build}): {args.out}")


if __name__ == "__main__":
    main()
