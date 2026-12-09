"""Validate archives for publication and stage the public CI evidence."""
import argparse
from io import BytesIO
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tarfile
import zipfile


PRIVATE_DATA = {
    "workstation or server path": rb"/(?:Users/[^/]+/|home/(?:ubuntu|ec2-user)/|srv/ariadne/)",
    "internal host name": rb"\bip-(?:[0-9]{1,3}-){3}[0-9]{1,3}\b|\b[a-z0-9.-]+\.(?:compute|ec2)\.internal\b",
    "captured container identity": rb"\bariadne-delivery-\d+-[0-9a-f]{6}\b|docker[-/][0-9a-f]{64}\.scope\b",
    "AWS resource identifier": rb"\b(?:i|vol|snap|sg|subnet|vpc|eipalloc)-[0-9a-f]{17}\b|arn:aws:[\w-]+:[\w-]*:\d{12}:",
    "private key or service token": rb"-----BEGIN (?:RSA |EC |OPENSSH |ENCRYPTED )?PRIVATE KEY-----|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\bgh[pousr]_[A-Za-z0-9]{36,}\b|\bgithub_pat_[A-Za-z0-9_]{60,}\b|\bAIza[A-Za-z0-9_-]{35}\b",
}
SIGNALS = {name: re.compile(pattern) for name, pattern in PRIVATE_DATA.items()}
MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_DEPTH = 4


def check(name, data, depth=0):
    path = PurePosixPath(name)
    if (path.is_absolute() or ".." in path.parts
            or {".git", ".secrets", "__pycache__"} & set(path.parts)
            or any(part.startswith(".env") and part != ".env.example" for part in path.parts)
            or path.suffix in {".key", ".p12", ".pfx", ".pyc", ".sqlite", ".sqlite3", ".tfstate"}):
        raise ValueError("private or generated member name")
    if depth > MAX_ARCHIVE_DEPTH or len(data) > MAX_FILE_BYTES:
        raise ValueError("inspection limit exceeded")
    stream = BytesIO(data)
    if zipfile.is_zipfile(stream):
        with zipfile.ZipFile(stream) as archive:
            for member in archive.infolist():
                if member.is_dir():
                    continue
                if member.file_size > MAX_FILE_BYTES or stat.S_ISLNK(member.external_attr >> 16):
                    raise ValueError("oversized or linked ZIP member")
                check(member.filename, archive.read(member), depth + 1)
        return
    if name.endswith((".tar", ".tar.gz", ".tgz")):
        with tarfile.open(fileobj=stream, mode="r:*") as archive:
            for member in archive:
                if member.isdir():
                    continue
                if not member.isfile() or member.size > MAX_FILE_BYTES:
                    raise ValueError("oversized or linked tar member")
                with archive.extractfile(member) as file:
                    check(member.name, file.read(), depth + 1)
        return
    for label, pattern in SIGNALS.items():
        if pattern.search(data):
            # Error details must be safe even when the rejected sample is a secret.
            raise ValueError(label)


def validate(path):
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("expected a regular input file")
        check(path.name, path.read_bytes())
    except (ValueError, OSError, RuntimeError, tarfile.TarError, zipfile.BadZipFile) as error:
        reason = str(error) if type(error) is ValueError else "unreadable payload"
        raise SystemExit(f"Public evidence rejected ({reason}). Inspect the input privately.") from None


def stage(mode):
    raw = Path("release-dist")
    public = Path("release-public")
    files = [
        "logs/package-parity.json", "logs/documentation.json",
        "logs/requirements.log", "logs/runtime-locks.log", "logs/pip-check.log",
    ]
    if mode == "source-build":
        files += [
            "release-manifest.json", "SHA256SUMS",
            "installed-packages.json", "native-media-inventory.json",
            "kit-acceptance/summary.json", "logs/sdist-documentation.json",
            "logs/verifier-ui.json",
        ]
        files += [path.relative_to(raw).as_posix() for path in raw.glob("*.whl")]
        files += [path.relative_to(raw).as_posix() for path in raw.glob("*.tar.gz")]
        files += [path.relative_to(raw).as_posix()
                  for path in (raw / "kit-acceptance").glob("*.report.json")]
    else:
        files += ["published-qualification.json", "client-journey/summary.json", "logs/client-docs.json"]
    for name in files:
        validate(raw / name)
    if public.exists():
        raise SystemExit("Public evidence staging directory already exists.")
    for name in files:
        target = public / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(raw / name, target)
    log = (raw / "logs/full-media.log").read_text()
    match = re.search(r"^Ran (\d+) tests? in ([0-9.]+)s$", log, re.M)
    if not match or not re.search(r"^OK$", log, re.M):
        raise SystemExit("Successful media results are missing.")
    (public / "logs/full-media.log").write_text(match[0] + "\n\nOK\n")
    print("Public evidence verified.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--check", type=Path, nargs="+")
    choice.add_argument("--stage", choices=("source-build", "published-package"))
    args = parser.parse_args()
    if args.check:
        for input_path in args.check:
            validate(input_path)
    else:
        stage(args.stage)
