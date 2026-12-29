
"""Submit selected album photos to Dress through the configured GitHub fork."""
import base64
from http.client import IncompleteRead
from hashlib import sha1, sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from PIL import Image, ImageOps

UPSTREAM = "Cute-Dress/Dress"
BATCH_SIZE = 10
PHOTO_TEMPLATE = ".github/PULL_REQUEST_TEMPLATE/images.md"
_JFIF_APP0 = b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
_HEADER_FORBIDDEN = (
    b"exif", b"xmp", b"icc_profile", b"mpf", b"xiaomi", b"cloud_water",
    b"xmth", b"gainmap", b"motionphoto", b"ftyp", b"pk\x03\x04",
)
_BODY_FORBIDDEN = (b"\xff\xd8\xff\xe0", b"\xff\xd8\xff\xe1", b"\xff\xd8\xff\xe2", b"ftypmp4", b"ftypisom", b"PK\x03\x04")


def _parse_jpeg_segments(data):
    """Parse top-level JPEG segments up to SOS and locate the real EOI offset."""
    n = len(data)
    if n < 4 or data[:2] != b"\xff\xd8":
        raise ValueError("Prepared image is not a valid JPEG")
    pos = 2
    segs = []
    sos_pos = None
    eoi_pos = None
    while pos < n:
        if data[pos] != 0xFF:
            raise ValueError("Unexpected non-marker byte in JPEG header")
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = data[pos]
        pos += 1
        if marker == 0xD9:
            eoi_pos = pos
            break
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            segs.append((marker, b""))
            continue
        if pos + 2 > n:
            raise ValueError("Truncated JPEG marker segment")
        length = int.from_bytes(data[pos:pos + 2], "big")
        if length < 2 or pos + length > n:
            raise ValueError("Invalid JPEG marker segment length")
        payload = data[pos + 2:pos + length]
        segs.append((marker, payload))
        pos += length
        if marker == 0xDA:
            sos_pos = pos
            j = sos_pos
            while j < n - 1:
                if data[j] == 0xFF:
                    nxt = data[j + 1]
                    if nxt == 0x00 or 0xD0 <= nxt <= 0xD7:
                        j += 2
                        continue
                    if nxt == 0xFF:
                        j += 1
                        continue
                    if nxt == 0xD9:
                        eoi_pos = j + 2
                        break
                j += 1
            break
    return segs, sos_pos, eoi_pos


def inspect_input_risks(data):
    """Summarize non-basic JPEG metadata segments or appended payloads for logging."""
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return []
    risks = []
    try:
        segs, _, eoi_pos = _parse_jpeg_segments(data)
    except ValueError:
        return ["malformed-jpeg"]
    for marker, payload in segs:
        if marker == 0xE1:
            tag = "APP1:XMP" if b"http://ns.adobe.com/xap" in payload[:32] else "APP1:Exif"
            if tag not in risks:
                risks.append(tag)
        elif marker == 0xE2:
            if payload.startswith(b"ICC_PROFILE"):
                continue
            tag = "APP2:MPF" if payload.startswith(b"MPF\x00") else "APP2:extra"
            if tag not in risks:
                risks.append(tag)
        elif 0xE3 <= marker <= 0xEF:
            tag = f"APP{marker - 0xE0}"
            if tag not in risks:
                risks.append(tag)
        elif marker == 0xFE and "COM" not in risks:
            risks.append("COM")
    if eoi_pos is not None and eoi_pos < len(data):
        risks.append("trailing-data")
    return risks


def verify_clean_jpeg(blob):
    """Enforce that encoded JPEG output has only minimal APP0 and zero trailing bytes."""
    segs, sos_pos, eoi_pos = _parse_jpeg_segments(blob)
    if sos_pos is None or eoi_pos is None:
        raise ValueError("Prepared JPEG is missing SOS or EOI marker")
    if eoi_pos != len(blob):
        raise ValueError("Prepared JPEG contains unexpected trailing bytes")
    allowed = {0xE0, 0xDB, 0xC4, 0xC0, 0xC1, 0xC2, 0xDD, 0xDA}
    for marker, payload in segs:
        if marker not in allowed:
            raise ValueError(f"Prepared JPEG contains forbidden marker 0x{marker:02X}")
        if marker == 0xE0 and payload != _JFIF_APP0:
            raise ValueError("Prepared JPEG contains non-minimal APP0 header")
    header_lower = blob[:sos_pos].lower()
    for token in _HEADER_FORBIDDEN:
        if token in header_lower:
            raise ValueError("Prepared JPEG header contains unexpected metadata token")
    for token in _BODY_FORBIDDEN:
        if token in blob[1:]:
            raise ValueError("Prepared JPEG contains unexpected embedded container signature")
    return blob


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _github_json(opener, request, missing=False):
    """Retry transient reads twice. A lost write response may mean success."""
    retryable = request.get_method() == "GET" and request.data is None
    for attempt in range(3):
        try:
            with opener.open(request, timeout=20) as response:
                return json.load(response)
        except HTTPError as error:
            error.close()
            if missing and error.code == 404:
                return None
            if not retryable or attempt == 2 or error.code not in (502, 503, 504):
                raise RuntimeError(f"GitHub HTTP {error.code}") from None
        except (URLError, TimeoutError, ConnectionError, IncompleteRead) as error:
            cause = error.reason if isinstance(error, URLError) else error
            if not retryable or attempt == 2 or not isinstance(
                cause, (TimeoutError, ConnectionError, IncompleteRead)
            ):
                raise
        time.sleep(1 << attempt)


def github_token():
    token = os.environ.get("DRESS_GITHUB_TOKEN")
    if token:
        return token
    git = shutil.which("git")
    if not git:
        git = str(Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/cmd/git.exe")
    result = subprocess.run(
        [git, "credential", "fill"], input="protocol=https\nhost=github.com\n\n",
        text=True, capture_output=True, timeout=15,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never"},
    )
    fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if result.returncode or not fields.get("password"):
        raise RuntimeError("GitHub credential unavailable")
    return fields["password"]


def prepare_photo(path):
    with Image.open(path) as original:
        photo = ImageOps.exif_transpose(original).convert("RGB")
    photo.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
    clean = Image.new("RGB", photo.size)
    clean.paste(photo)
    for quality in (88, 78, 68, 58):
        output = BytesIO()
        clean.save(output, "JPEG", quality=quality, optimize=True)
        if output.tell() < 1_000_000:
            return verify_clean_jpeg(output.getvalue())
    raise ValueError("Could not fit photo under 1 MB")



def photo_pr_body(api, prefix, base):
    entry = api(f"{prefix}/contents/{PHOTO_TEMPLATE}?" + urlencode({"ref": base}))
    if entry.get("type") != "file" or entry.get("encoding") != "base64":
        raise RuntimeError("Unexpected Dress photo PR template format")
    template = base64.b64decode(entry["content"]).decode("utf-8-sig")
    if "<!-- pr-type: images -->" not in template.splitlines():
        raise RuntimeError("Dress PR template is missing the photo submission marker")
    checks = (
        "Images are under 1 MiB",
        "High-sensitivity EXIF removed",
        "Folder under matching",
        "Images are original and not stolen from others",
    )
    for check in checks:
        template, matches = re.subn(
            r"(?m)^- \[ \](?= [^\r\n]*/ " + re.escape(check) + ")", "- [x]", template
        )
        if matches != 1:
            raise RuntimeError("Dress photo checklist changed; review the upstream template")
    if re.search(r"(?m)^[^\S\r\n]*[-*][^\S\r\n]+\[ \]", template):
        raise RuntimeError("Dress photo checklist contains an unverified item")
    return template


def submit_album(root, album_tag, owner, *, originals_album_tag=""):
    if not re.fullmatch(r"[0-9a-f]{16}", album_tag) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,38}", owner):
        raise ValueError("Invalid Dress album or GitHub owner")
    if originals_album_tag != album_tag:
        raise RuntimeError("Dress upload requires originality confirmation for the selected album")
    albums = [folder for folder in root.glob(f"*--{album_tag}")
              if folder.is_dir() and not folder.is_symlink() and folder.resolve().parent == root]
    if len(albums) != 1:
        return "album unavailable"
    photos = sorted(path for path in albums[0].iterdir()
                    if path.is_file() and not path.is_symlink()
                    and re.fullmatch(r"[0-9a-f]{16}", path.stem)
                    and path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"})
    if not photos:
        return "no photos"

    opener = build_opener(NoRedirect())
    headers = {"Authorization": "Bearer " + github_token(), "User-Agent": "gmn-dress",
               "Accept": "application/vnd.github+json", "Content-Type": "application/json"}

    def api(path, payload=None, method=None, missing=False):
        body = json.dumps(payload).encode() if payload is not None else None
        request = Request("https://api.github.com" + path, body, headers, method=method)
        return _github_json(opener, request, missing)

    if api("/user")["login"].casefold() != owner.casefold():
        raise RuntimeError("GitHub account mismatch")
    fork = owner + "/Dress"
    repo = api(f"/repos/{fork}")
    if repo.get("parent", {}).get("full_name", "").casefold() != UPSTREAM.casefold():
        raise RuntimeError("GitHub repository is not the Dress fork")
    base = api(f"/repos/{UPSTREAM}")["default_branch"]
    folder = f"{owner[0].upper()}/{owner}"
    prefix = f"/repos/{UPSTREAM}"
    merged = api(f"{prefix}/contents/{folder}?" + urlencode({"ref": base}), missing=True) or []
    names = {entry["name"] for entry in merged}
    published_blobs = {entry["sha"] for entry in merged if entry.get("type") == "file"}
    candidates = {}
    for path in photos:
        try:
            risks = inspect_input_risks(path.read_bytes()) if path.suffix.lower() in {".jpg", ".jpeg"} else []
            if risks:
                print("[Dress upload]: Stripping hidden input segments:", ",".join(risks))
            blob = prepare_photo(path)
        except (OSError, ValueError, Image.DecompressionBombError):
            print("[Dress upload]: Skipped unreadable, oversized, or unverified photo.")
            continue
        name = "outfit-" + sha256(blob).hexdigest()[:24] + ".jpg"
        git_blob = sha1(f"blob {len(blob)}\0".encode() + blob).hexdigest()
        if name not in names and git_blob not in published_blobs:
            candidates.setdefault(name, blob)
        if len(candidates) >= BATCH_SIZE:
            break
    if not candidates:
        return "no new photos"

    for page in range(1, 11):
        open_prs = api(f"{prefix}/pulls?state=open&per_page=100&page={page}")
        if any(pr.get("head", {}).get("label", "").casefold().startswith(
                owner.casefold() + ":gmn-album-dress-") for pr in open_prs):
            return "an album submission is awaiting review"
        if len(open_prs) < 100:
            break
    else:
        raise RuntimeError("Could not finish checking open Dress submissions")
    branch = "gmn-album-dress-" + sha256("\n".join(sorted(candidates)).encode()).hexdigest()[:16]
    query = urlencode({"state": "all", "head": owner + ":" + branch, "base": base})
    if api(f"{prefix}/pulls?{query}"):
        return "this batch has already been submitted"
    body = photo_pr_body(api, prefix, base)
    ref = f"/repos/{fork}/git/ref/heads/{branch}"
    if not api(ref, missing=True):
        upstream_sha = api(f"{prefix}/git/ref/heads/{quote(base, safe='')}")["object"]["sha"]
        api(f"/repos/{fork}/git/refs", {"ref": f"refs/heads/{branch}", "sha": upstream_sha})
    paths = []
    for name, blob in candidates.items():
        path = f"{folder}/{name}"
        paths.append(path)
        endpoint = f"/repos/{fork}/contents/{path}"
        existing = api(endpoint + "?" + urlencode({"ref": branch}), missing=True)
        if existing and existing.get("sha") != sha1(f"blob {len(blob)}\0".encode() + blob).hexdigest():
            raise RuntimeError("Dress branch photo differs from the prepared photo")
        if not existing:
            api(endpoint, {"message": f"Add {name}", "branch": branch,
                           "content": base64.b64encode(blob).decode()}, method="PUT")
    diff = api(f"{prefix}/compare/{quote(base, safe='')}...{owner}:{branch}")
    if sorted(item["filename"] for item in diff.get("files", [])) != sorted(paths):
        raise RuntimeError("Dress branch contains unexpected changes")
    title = "Add new outfit photo" if len(paths) == 1 else f"Add {len(paths)} new outfit photos"
    pr = api(f"{prefix}/pulls", {
        "title": title, "head": owner + ":" + branch, "base": base,
        "body": body,
    })
    return f"submitted {len(paths)} photos in PR #{pr['number']}"
