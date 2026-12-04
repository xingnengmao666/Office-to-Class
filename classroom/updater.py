"""Signed Windows updates for the single-file classroom receiver."""

from base64 import b64decode
import binascii
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import filecmp
import hashlib
from http.client import HTTPException
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import SplitResult, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


VERSION = "1.1.2"
BUILD = 3
PUBLIC_KEY = "70563cf8049a4083a8de6ec1da6ca739cf543e86274b69452dd0ff3b15a250d5"
SIGNING_CONTEXT = b"OfficeToClass/windows-x64/manifest/v1\0"
ORIGIN = "https://qlzx.lol"
MANIFEST_URL = ORIGIN + "/updates/office-to-class/windows-x64/latest.json"
MANIFEST_LIMIT = 16 * 1024
PACKAGE_LIMIT = 500 * 1024 * 1024
CHECK_INTERVAL_MS = 6 * 60 * 60 * 1000
JOB_PREFIX = ".office-to-class-update-"
LOGGER = logging.getLogger(__name__)
REQUEST_ERRORS = (OSError, ValueError, HTTPException, ImportError)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class Release:
    version: str
    build: int
    file_id: str
    size: int
    sha256: str
    notes: str
    download_url: str = ""


def service_url(value) -> SplitResult:
    """Normalize an HTTP(S) URL without embedded credentials."""
    if not isinstance(value, str):
        raise ValueError("Expected a URL")
    value = value.strip()
    if not value or len(value) > 2048 or any(char.isspace() or ord(char) < 32 or char == "\\" for char in value):
        raise ValueError("Invalid URL")
    url = urlsplit(value)
    host, port = url.hostname, url.port
    if (url.scheme not in {"http", "https"} or not host or url.username is not None
            or url.password is not None or "#" in value or port == 0):
        raise ValueError("Invalid URL")
    host = f"[{host}]" if ":" in host else host.encode("idna").decode("ascii")
    if port is not None and port != (443 if url.scheme == "https" else 80):
        host += f":{port}"
    return url._replace(netloc=host)


def package_url(source_url: str, release: Release) -> str:
    if release.download_url:
        return release.download_url
    source = urlsplit(source_url)
    return source._replace(path=f"/api/drive/file/{release.file_id}", query="").geturl()


def read_manifest(data: bytes) -> Release:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        if len(data) > MANIFEST_LIMIT:
            raise ValueError("Manifest exceeds its size limit")
        envelope = json.loads(data)
        payload = b64decode(envelope["payload"], validate=True)
        signature = b64decode(envelope["signature"], validate=True)
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(PUBLIC_KEY))
        key.verify(signature, SIGNING_CONTEXT + payload)
        fields = json.loads(payload)
        release = Release(fields["version"], fields["build"], fields["fileId"],
                          fields["size"], fields["sha256"], fields["notes"],
                          service_url(fields["downloadUrl"]).geturl() if "downloadUrl" in fields else "")
        if (not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?", release.version)
                or len(release.version) > 32 or type(release.build) is not int or release.build < 1
                or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", release.file_id)
                or type(release.size) is not int or not 1 <= release.size <= PACKAGE_LIMIT
                or not re.fullmatch(r"[0-9a-f]{64}", release.sha256)
                or not isinstance(release.notes, str) or len(release.notes) > 1000
                or any(ord(char) < 32 and char not in "\n\t" or 0xD800 <= ord(char) <= 0xDFFF
                       for char in release.notes)):
            raise ValueError("Invalid manifest fields")
        return release
    except (KeyError, TypeError, ValueError, binascii.Error, InvalidSignature, RecursionError) as error:
        raise ValueError("Invalid or unsigned update manifest") from error


def open_public(url: str, **headers):
    opener = build_opener(NoRedirect())
    request = Request(url, headers={"User-Agent": "OfficeToClass-Update", **headers})
    try:
        return opener.open(request, timeout=15)
    except HTTPError as error:
        error.close()
        raise


def verify_package(source, release: Release, *, output=None, cancelled=lambda: False) -> None:
    digest = hashlib.sha256()
    size = 0
    deadline = time.monotonic() + 600
    while chunk := source.read1(256 * 1024):
        size += len(chunk)
        if cancelled() or time.monotonic() > deadline or size > release.size:
            raise ValueError("Unexpected size or interrupted update download")
        digest.update(chunk)
        if output is not None:
            output.write(chunk)
    if size != release.size or digest.hexdigest() != release.sha256:
        raise ValueError("Update package does not match the signed manifest")


def download_with_aria2(url: str, target: Path, size: int, cancelled) -> bool:
    embedded = Path(__file__).resolve().parent / "aria2" / "aria2c.exe"
    aria2 = str(embedded) if embedded.is_file() else (
        None if getattr(sys, "frozen", False) else shutil.which("aria2c"))
    if not aria2 or cancelled():
        return False
    try:
        with open_public(url, Range="bytes=0-0") as probe:
            if probe.status != 206 or probe.headers.get("Content-Range") != f"bytes 0-0/{size}":
                return False
        arguments = [aria2, "--no-conf", "--enable-rpc=false", "--check-certificate=true",
                     "--max-connection-per-server=8", "--split=8", "--min-split-size=1M",
                     "--follow-torrent=false", "--follow-metalink=false", "--no-netrc=true",
                     "--file-allocation=none", "--allow-overwrite=true", "--auto-file-renaming=false",
                     "--connect-timeout=10", "--timeout=15", "--max-tries=2", "--user-agent=OfficeToClass-Update",
                     f"--stop-with-process={os.getpid()}", f"--dir={target.parent}", f"--out={target.name}", url]
        with subprocess.Popen(arguments, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
            deadline = time.monotonic() + 600
            try:
                while not cancelled() and time.monotonic() < deadline:
                    if target.exists() and target.stat().st_size > size:
                        raise ValueError("Update package exceeds its signed size")
                    try:
                        return process.wait(timeout=.2) == 0
                    except subprocess.TimeoutExpired:
                        pass
            finally:
                if process.poll() is None:
                    process.kill()
            if cancelled():
                raise ValueError("Update download was cancelled")
    except (OSError, HTTPException) as error:
        LOGGER.info("aria2 下载不可用（%s）。", type(error).__name__)
    return False


def download_update(executable: Path, cancelled, source_url: str = MANIFEST_URL) -> tuple[Release, Path] | None:
    source_url = service_url(source_url).geturl()
    with open_public(source_url) as response:
        if response.status != 200 or response.headers.get_content_type() != "application/json":
            raise ValueError("Unexpected update manifest response")
        data = response.read(MANIFEST_LIMIT + 1)
    release = read_manifest(data)
    if release.build <= BUILD or cancelled():
        return None

    job = Path(tempfile.mkdtemp(prefix=JOB_PREFIX, dir=executable.parent))
    try:
        url = package_url(source_url, release)
        package = job / "package.exe"
        if download_with_aria2(url, package, release.size, cancelled):
            with package.open("rb") as source:
                verify_package(source, release, cancelled=cancelled)
        else:
            if cancelled():
                raise ValueError("Update check was cancelled")
            package.unlink(missing_ok=True)
            (job / "package.exe.aria2").unlink(missing_ok=True)
            with open_public(url) as response, package.open("xb") as output:
                if response.status != 200:
                    raise ValueError("Unexpected package response")
                verify_package(response, release, output=output, cancelled=cancelled)
        (job / "manifest.json").write_bytes(data)
        shutil.copyfile(executable, job / "updater.exe")
        if cancelled():
            raise ValueError("Update check was cancelled")
        return release, job
    except REQUEST_ERRORS:
        shutil.rmtree(job, ignore_errors=True)
        raise


def valid_job(job: Path, target: Path) -> bool:
    return (job.resolve() == job and job.parent == target.parent
            and re.fullmatch(re.escape(JOB_PREFIX) + r"[a-z0-9_]{8}", job.name) is not None
            and job.is_dir())


def spawn(executable: Path, *arguments: str, tray: bool = False):
    env = os.environ.copy()
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    if tray:
        arguments += ("--tray",)
    return subprocess.Popen([str(executable), *arguments], cwd=executable.parent, env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def start_install(job: Path, target: Path, *, tray: bool):
    return spawn(job / "updater.exe", "--apply-update", str(target), str(os.getpid()), tray=tray)


def wait_for_receiver(job: Path, pid: int) -> bool:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    process = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not process:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        (job / "armed").touch()
        for _ in range(800):
            if (job / "cancel").exists():
                return False
            result = kernel.WaitForSingleObject(process, 100)
            if result == 0:
                return (job / "install").exists()
            if result == 0xFFFFFFFF:
                raise ctypes.WinError(ctypes.get_last_error())
        return False
    finally:
        kernel.CloseHandle(process)


def replace_executable(source: Path, target: Path) -> None:
    deadline = time.monotonic() + 15
    while True:
        try:
            os.replace(source, target)
            return
        except OSError as error:
            if getattr(error, "winerror", None) not in {5, 32, 33, 1224} or time.monotonic() >= deadline:
                raise
            time.sleep(.2)


def wait_for_start(process, job: Path) -> bool:
    deadline = time.monotonic() + 45
    while process.poll() is None and time.monotonic() < deadline:
        if (job / "ready").is_file():
            return True
        time.sleep(.1)
    if process.poll() is None:
        taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
        subprocess.run([str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=subprocess.CREATE_NO_WINDOW, timeout=10, check=False)
        process.wait(timeout=10)
    return False


def apply_update(target: Path, pid: int, *, tray: bool) -> None:
    helper = Path(sys.executable).resolve()
    job = helper.parent
    if helper.name != "updater.exe" or target.resolve() != target or not valid_job(job, target):
        return

    package = job / "package.exe"
    backup = job / "previous.exe"
    try:
        release = read_manifest((job / "manifest.json").read_bytes())
        if release.build <= BUILD or not wait_for_receiver(job, pid):
            return
    except REQUEST_ERRORS:
        LOGGER.exception("无法启动更新程序。")
        return

    status = "unchanged"
    replaced = False
    try:
        with package.open("rb") as source:
            verify_package(source, release)
        filecmp.clear_cache()
        if not filecmp.cmp(target, helper, shallow=False):
            raise ValueError("Receiver changed before the update")
        shutil.copyfile(target, backup)
        replace_executable(package, target)
        replaced = True
        process = spawn(target, "--update-ready", str(job), str(release.build), tray=tray)
        if not wait_for_start(process, job):
            raise OSError("The new receiver did not report a successful start")
    except (*REQUEST_ERRORS, subprocess.SubprocessError):
        LOGGER.exception("无法安装更新，正在恢复接收端。")
        try:
            if replaced:
                replace_executable(backup, target)
                status = "restored"
            (job / "result").write_text(status, encoding="ascii")
            spawn(target, "--update-result", str(job), tray=tray)
        except OSError:
            LOGGER.exception("无法重新启动接收端。")
            detail = f"可使用备份恢复旧版本：\n{backup}" if backup.exists() else f"请尝试重新打开教室通知：\n{target}"
            ctypes.windll.user32.MessageBoxW(None, detail, "教室通知更新失败", 0x10)
    else:
        (job / "result").write_text("installed", encoding="ascii")


def cleanup_job(job: Path) -> None:
    # The updater's own executable remains locked until its PyInstaller parent exits.
    for _ in range(40):
        try:
            shutil.rmtree(job)
            return
        except FileNotFoundError:
            if not job.exists():
                return
        except OSError:
            pass
        time.sleep(.25)
