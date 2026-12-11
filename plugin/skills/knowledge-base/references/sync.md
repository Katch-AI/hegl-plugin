# kb_sync.py

Syncs a directory with a Hegl knowledge base, sending only what changed. Save the block below as `kb_sync.py` and run it with `python3 kb_sync.py`; it needs only the Python standard library.

````python
"""Sync a directory with a knowledge base.

kb_sync.py push <dir> <knowledge_base_id> [--prefix P] [--no-delete] [--allow-mass-delete] [--dry-run] [--jobs N]
kb_sync.py pull <knowledge_base_id> <dir> [--prefix P] [--only originals,text,metadata] [--dry-run] [--jobs N]
"""
import argparse
import hashlib
import json
import os
import re
import shlex
import stat
import sys
import tempfile
import time
import unicodedata
from bisect import bisect_left
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http.client import HTTPException
from typing import Optional
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

STATE_FILE = ".kb-sync.json"
SIDECAR = ".meta.json"
TEXT = ".extracted.md"
RESERVED = (SIDECAR, TEXT)
PARTS = ("originals", "text", "metadata")
MAX_FILE_BYTES = 5 * 1024**3
MAX_PATH_BYTES = 1024
BATCH_FILES = 500
BATCH_BYTES = 2 * 1024**3
PULL_BATCH_FILES = 100
# The server drops an upload 65 minutes after it is started: no PUT starts after 30, and one still running at 55 is given up.
BATCH_SECONDS = 30 * 60
DEADLINE_SECONDS = 55 * 60
BOTH_CHANGED = "changed here and in the knowledge base; move yours away and pull, then put it back and push to keep yours"
TOO_SLOW = "too slow to upload within the server's 65-minute window"
LATE = object()
NO_BASE = object()
DEVICES = {"con", "prn", "aux", "nul", *(f"{device}{number}" for device in ("com", "lpt") for number in range(1, 10))}
clock = time.monotonic
WINDOWS = os.name == "nt"
SAVE_SECONDS = 30
RETRIES = 5
RETRY_WAIT = 3
RETRY_MESSAGE = "try again shortly"
USER_AGENT = "kb-sync/1"

OPERATIONS = {
    "tree": """query($id: KnowledgeBaseId!, $path: String, $withText: Boolean, $after: String) {
  findKnowledgeBase(id: $id) {
    tree(path: $path, withText: $withText, after: $after) {
      hash fileCount endCursor hasMore
      entries { name directory hash sha256 byteSize fileCount }
    }
  }
}""",
    "documents": """query($id: KnowledgeBaseId!, $paths: [String!]!) {
  findKnowledgeBase(id: $id) { documentsAt(paths: $paths) { path contentSha256 metadata syncHash } }
}""",
    "links": """query($id: KnowledgeBaseId!, $paths: [String!]!) {
  findKnowledgeBase(id: $id) {
    documentsAt(paths: $paths) { path contentSha256 metadata syncHash textStamp downloadUrl extractedTextUrl }
  }
}""",
    "start": """mutation($id: KnowledgeBaseId!, $files: [KnowledgeUploadInput!]!) {
  startKnowledgeUploads(knowledgeBaseId: $id, files: $files) { uploads { id path uploadUrl unchanged } errors }
}""",
    "finish": """mutation($id: KnowledgeBaseId!, $uploadIds: [KnowledgeUploadId!]!) {
  finishKnowledgeUploads(knowledgeBaseId: $id, uploadIds: $uploadIds) { errors { path message } }
}""",
    "delete": """mutation($id: KnowledgeBaseId!, $paths: [String!]!) {
  deleteKnowledgeDocuments(knowledgeBaseId: $id, paths: $paths) { deletedCount errors }
}""",
}


class PlatformError(Exception):
    pass


@dataclass
class LocalFile:
    sha256: str
    size: int
    sidecar: Optional[dict]
    sidecar_sha256: Optional[str]
    token: Optional[str]
    source: str = ""
    mtime_ns: int = 0
    matched: bool = False
    confirmed: bool = False
    unpulled: bool = False
    metadata_base: Optional[str] = None


@dataclass
class PushPlan:
    send: list
    delete_paths: list
    remote_count: int
    metadata_only: set = field(default_factory=set)
    unpulled: list = field(default_factory=list)
    vanished: list = field(default_factory=list)
    stale: list = field(default_factory=list)
    conflicts: list = field(default_factory=list)
    removed: list = field(default_factory=list)
    missing: dict = field(default_factory=dict)


@dataclass
class PullPlan:
    fetch: dict
    delete_local: list
    conflicts: list
    untracked: list
    remote_count: int = 0
    unmirrored: list = field(default_factory=list)
    unmirrored_count: int = 0
    forget: list = field(default_factory=list)
    kept: list = field(default_factory=list)
    only: dict = field(default_factory=dict)
    early: set = field(default_factory=set)


def directory_hash(files):
    lines = sorted((path.encode(), token.encode()) for token, path in files)
    return hashlib.sha256(b"\n".join(token + b" " + path for path, token in lines)).hexdigest()


def chunks(items, size):
    return [items[start:start + size] for start in range(0, len(items), size)]


def agent_token_from_files():
    home = os.environ.get("HOME", "")
    token = None
    for path in (os.environ.get("PLATFORM_PROFILE_ENV_FILE"), os.path.join(home, ".env"), os.path.join(home, ".marcus_env.sh")):
        if not path or not os.path.isfile(path):
            continue
        for line in open(path):
            try:
                words = shlex.split(line, comments=True)
            except ValueError:
                continue
            words = words[1:] if words[:1] == ["export"] else words
            if words and words[0].startswith("PLATFORM_AGENT_TOKEN="):
                token = words[0].split("=", 1)[1]
    return token


def refusal(error):
    try:
        return json.load(error)["errors"][0]["message"]
    except (ValueError, LookupError, TypeError):
        return str(error)


class NoRedirect(HTTPRedirectHandler):
    """A redirect would carry the token to wherever it points, so the GraphQL request follows none."""

    def redirect_request(self, *arguments, **options):
        return None


post_request = build_opener(NoRedirect).open


def trusted(url):
    parts = urlsplit(url)
    return parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1"))


def plain(error):
    """An error's text without any `?name=value…` query string, where a presigned link keeps its signature."""
    return re.sub(r"\?[^\s'\"=]*=[^\s'\"]*", "", str(error)) or type(error).__name__


class Platform:
    def __init__(self, url, token, refresh=None):
        self.url, self.token, self.refresh, self.agent = url, token, refresh, refresh is not None

    def post(self, payload):
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json", "User-Agent": USER_AGENT}
        if os.environ.get("PLATFORM_SESSION_ID"):
            headers["X-Platform-Session-Id"] = os.environ["PLATFORM_SESSION_ID"]
        with post_request(Request(self.url, data=payload, headers=headers), timeout=120) as response:
            try:
                return json.load(response)
            except ValueError:
                raise PlatformError("the server did not answer with JSON") from None

    def call(self, operation, variables):
        payload = json.dumps({"query": OPERATIONS[operation], "variables": variables}).encode()
        try:
            body = self.post(payload)
        except HTTPError as error:
            if error.code not in ((401, 403) if self.agent else (401,)):
                raise
            # A dead token is rate-limited as an anonymous caller, so it is tried again only with a different token.
            fresh = self.refresh() if self.refresh else None
            if not fresh or fresh == self.token:
                raise PlatformError(refusal(error) if self.agent else "the token has expired; issue a new one") from None
            self.token, self.refresh = fresh, None
            body = self.post(payload)
        if not isinstance(body, dict) or not (body.get("errors") or isinstance(body.get("data"), dict)):
            raise PlatformError("the server's answer has no data")
        if body.get("errors"):
            raise PlatformError("; ".join(error["message"] for error in body["errors"]))
        (result,) = body["data"].values()
        if result is None:
            raise PlatformError("knowledge base not found, or this token may not use it")
        return result

    def tree(self, knowledge_base_id, path, with_text=False):
        after = None
        while True:
            level = self.call("tree", {"id": knowledge_base_id, "path": path, "withText": with_text, "after": after})["tree"]
            if after is None:
                yield level
            yield from level["entries"]
            if not level["hasMore"]:
                return
            after = level["endCursor"]

    def documents_at(self, knowledge_base_id, paths, operation="documents"):
        for chunk in chunks(paths, 500):
            yield from self.call(operation, {"id": knowledge_base_id, "paths": chunk})["documentsAt"]

    def start_uploads(self, knowledge_base_id, files):
        return self.payload("start", {"id": knowledge_base_id, "files": files})["uploads"]

    def finish_uploads(self, knowledge_base_id, upload_ids):
        errors = self.call("finish", {"id": knowledge_base_id, "uploadIds": upload_ids})["errors"]
        if any(error["path"] is None for error in errors):
            raise PlatformError("; ".join(error["message"] for error in errors))
        return errors

    def delete_paths(self, knowledge_base_id, paths):
        return self.payload("delete", {"id": knowledge_base_id, "paths": paths})["deletedCount"]

    def payload(self, operation, variables):
        result = self.call(operation, variables)
        if result["errors"]:
            raise PlatformError("; ".join(result["errors"]))
        return result


def unsafe_name(name):
    """Whether one name of a path could leave the mirror, or is not a file name on this system."""
    if name in ("", ".", "..") or any(character in name for character in "/\\\0"):
        return True
    return WINDOWS and (any(character in name for character in ':<>"|?*') or name.endswith((".", " ")) or name.split(".")[0].casefold() in DEVICES)


def remove_file(target):
    if os.path.lexists(target):
        os.remove(target)


def write_part(target, fill):
    """Writes through <target>.part so nobody reads half a file; a .part already there is replaced, never followed."""
    part = f"{target}.part"
    os.makedirs(os.path.dirname(target), exist_ok=True)
    remove_file(part)
    try:
        with open(part, "xb") as out:
            fill(out)
        os.replace(part, target)
    finally:
        remove_file(part)


def write_file(target, data):
    write_part(target, lambda out: out.write(data))


def open_url(url, timeout, **request):
    if not trusted(url):
        raise PlatformError("the server sent a link that is not https; it was not opened")
    headers = {"User-Agent": USER_AGENT, **request.pop("headers", {})}
    return urlopen(Request(url, headers=headers, **request), timeout=timeout)


class State:
    """Per path: the original on disk (sha256, size, mtime_ns), the content both sides last shared (base_sha256), the remote
    content at token (remote_sha256), and the same for the sidecar (sidecar_base, metadata_token) and the text."""

    def __init__(self, root, knowledge_base_id, prefix):
        self.root, self.knowledge_base_id, self.prefix = root, knowledge_base_id, prefix
        self.files, self.foreign, self.unreadable, self.exists = {}, None, False, False
        self.orphans, self.saved, self.dirty, self.pending = set(), clock(), False, {}

    @classmethod
    def load(cls, root, knowledge_base_id, prefix):
        state = cls(root, knowledge_base_id, prefix)
        try:
            with open(os.path.join(root, STATE_FILE)) as stored:
                data = json.load(stored)
            state.foreign = None if (data["knowledge_base_id"], data["prefix"]) == (knowledge_base_id, prefix) else (data["knowledge_base_id"], data["prefix"])
            files = {path: dict(entry) for path, entry in data["files"].items()
                     if path.startswith(prefix) and not any(unsafe_name(name) for name in path[len(prefix):].split("/"))}
            state.files = {} if state.foreign else files
            state.orphans, state.exists = set(data.get("orphans", [])), True
            state.pending = data["pending_deletes"] if isinstance(data.get("pending_deletes"), dict) else {}
        except FileNotFoundError:
            pass
        except (ValueError, LookupError, TypeError, AttributeError):
            state.unreadable = True
        return state

    def remember(self, path, file):
        # What the disk holds is recorded only with a token for it; a later pull must not find a local change already noted.
        if not file.token:
            self.files.get(path, {}).update(token=None)
            return
        entry = self.files.setdefault(path, {})
        if file.unpulled:
            entry.update(dict(sidecar_base=file.sidecar_sha256, metadata_token=file.token, token=file.token) if file.confirmed else {})
            return
        entry.update(sha256=file.sha256, size=file.size, mtime_ns=file.mtime_ns, sidecar_sha256=file.sidecar_sha256, token=file.token)
        if file.matched:
            entry.update(base_sha256=file.sha256, remote_sha256=file.sha256)
        if file.metadata_base:
            entry.update(metadata_base=file.metadata_base)
        if file.confirmed:
            entry.update(sidecar_base=file.sidecar_sha256, metadata_token=file.token)

    def save(self):
        data = {"knowledge_base_id": self.knowledge_base_id, "prefix": self.prefix, "files": self.files, "orphans": sorted(self.orphans),
                "pending_deletes": self.pending}
        write_file(os.path.join(self.root, STATE_FILE), json.dumps(data).encode())
        self.saved, self.dirty = clock(), False

    def checkpoint(self, final=False):
        """Saves what a batch changed, but the whole file at most every SAVE_SECONDS: at 300,000 documents one save is 200 MB."""
        self.dirty = self.dirty or not final
        if self.dirty and (final or clock() - self.saved >= SAVE_SECONDS):
            self.save()


def original_of(path):
    suffix = next((suffix for suffix in RESERVED if path.lower().endswith(suffix)), None)
    return path[:-len(suffix)] if suffix else None


def ignored(path):
    return path.rsplit("/", 1)[-1] == STATE_FILE or path.endswith(".part")


def push_ignored(path):
    parts = path.split("/")
    return ignored(path) or ".git" in parts[:-1] or parts[-1] == ".DS_Store"


def unmirrored(path):
    """Whether a remote path is one the mirror keeps for itself, so pull never writes it and push never deletes it."""
    return ignored(path) or original_of(path) is not None


def path_problem(path):
    try:
        size = len(path.encode())
    except UnicodeEncodeError:
        return "its name is not valid UTF-8"
    if "\\" in path:
        return "its name has a backslash"
    if any(ord(character) < 32 or ord(character) == 127 for character in path):
        return "its name has a control character"
    if size > MAX_PATH_BYTES:
        return f"its path is longer than {MAX_PATH_BYTES} bytes"
    if any(part.isspace() or part.startswith(" ") or part.endswith((".", " ")) for part in path.split("/")):
        return "a name in its path is blank, starts with a space, or ends with a dot or a space"
    return None


def file_sha256(source):
    digest = hashlib.sha256()
    with open(source, "rb") as content:
        while block := content.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def content_sha256(source, status, known):
    fresh = known.get("size") == status.st_size and known.get("mtime_ns") == status.st_mtime_ns
    return known["sha256"] if fresh else file_sha256(source)


def value_sha256(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def sidecar_value(source):
    """A sidecar's hash by parsed value, so reformatting one is no change; by bytes when it is not a JSON object; None when absent."""
    if os.path.isdir(source):
        return "a directory"
    try:
        with open(source, "rb") as stored:
            raw = stored.read()
    except (FileNotFoundError, NotADirectoryError):
        return None
    value = sidecar_object(raw)
    return hashlib.sha256(raw).hexdigest() if value is None else value_sha256(value)


def same_metadata(base, metadata):
    return value_sha256(metadata) == base or (not metadata and base in (None, value_sha256({})))


def sidecar_object(raw):
    """The JSON object in a sidecar, or None: Python reads NaN, Infinity and lone surrogates, which the server refuses whole."""
    try:
        sidecar = json.loads(raw)
        json.dumps(sidecar, allow_nan=False, ensure_ascii=False).encode()
    except ValueError:
        return None
    return sidecar if isinstance(sidecar, dict) else None


def unreadable(error):
    raise error


def walk_local(root, prefix):
    for directory, subdirectories, names in os.walk(root, onerror=unreadable):
        relative = os.path.relpath(directory, root)
        base = "" if relative == "." else relative.replace(os.sep, "/") + "/"
        linked = [name for name in subdirectories if os.path.islink(os.path.join(directory, name))]
        for name in names + linked:
            yield prefix + unicodedata.normalize("NFC", base + name), os.path.join(directory, name)


def scan_local(root, prefix, state):
    """Returns the files to push, the skipped ones with reasons, every remote path a local file that is not pushed stands for,
    and how many files were ignored."""
    found, files, skipped, collided, released, passed = {}, {}, [], set(), set(), 0
    for path, source in walk_local(root, prefix):
        if path in found:
            collided.add(path)
        found.setdefault(path, source)
    skipped += [(path, "two local names differ only in Unicode normalization") for path in sorted(collided)]
    for path, source in sorted(found.items()):
        if push_ignored(path):
            passed += path != prefix + STATE_FILE
        if push_ignored(path) or path in collided or path in state.orphans:
            continue
        original = original_of(path)
        if original is not None:
            known = state.files.get(original)
            if original in found:
                if not path.endswith(RESERVED):
                    skipped.append((path, f"its ending must be lower case, like {SIDECAR}, to be used"))
            elif known is None:
                skipped.append((path, "it has no original file"))
            elif "size" in known:
                released.add(path)
            elif path.endswith(SIDECAR) and sidecar_value(source) != known.get("sidecar_base"):
                sidecar = read_json(source)
                if sidecar_object(json.dumps(sidecar).encode() if isinstance(sidecar, dict) else b"") is None:
                    skipped.append((original, f"its {SIDECAR} file is not a JSON object"))
                else:
                    files[original] = LocalFile(None, 0, sidecar, value_sha256(sidecar), None, unpulled=True)
            continue
        status = os.lstat(source)
        problem = path_problem(path)
        if stat.S_ISLNK(status.st_mode):
            problem = "it is a symlink"
        elif not stat.S_ISREG(status.st_mode):
            problem = "it is not a regular file"
        elif status.st_size == 0:
            problem = problem or "it is empty"
        elif status.st_size > MAX_FILE_BYTES:
            problem = problem or "it is larger than 5 GiB"
        sidecar = sidecar_sha256 = None
        if not problem and path + SIDECAR in found:
            with open(found[path + SIDECAR], "rb") as stored:
                raw = stored.read()
            sidecar = sidecar_object(raw)
            if sidecar is None:
                problem = f"its {SIDECAR} file is not a JSON object"
            else:
                sidecar_sha256 = value_sha256(sidecar)
        if problem:
            skipped.append((path, problem))
            continue
        known = state.files.get(path, {})
        sha256 = content_sha256(source, status, known)
        in_sync = known.get("sha256") == sha256 and known.get("sidecar_sha256") == sidecar_sha256
        files[path] = LocalFile(sha256, status.st_size, sidecar, sidecar_sha256, known.get("token") if in_sync else None, source, status.st_mtime_ns)
    # A companion left behind by an original this directory once held does not stand for the document.
    keep = (set(found) - set(files) - released) | {original_of(path) or path for path, _ in skipped}
    return files, skipped, keep, passed


def kept(path, keep):
    """Whether push must leave a remote path alone: the mirror cannot hold its name, or a local file that was not pushed stands for it."""
    parts = path.split("/")
    return unmirrored(path) or push_ignored(path) or any(unsafe_name(part) for part in parts) or any("/".join(parts[:count]) in keep for count in range(1, len(parts) + 1))


def beneath(paths, directory):
    return paths[bisect_left(paths, directory):bisect_left(paths, directory[:-1] + "0")] if directory else paths


def removed_and_changed(known, entry):
    """Whether a document whose file was removed here has changed since both sides shared it."""
    if known.get("token"):
        return entry["hash"] != known["token"]
    return known.get("base_sha256") not in (None, entry["sha256"])


def plan_push(local, platform, knowledge_base_id, prefix, delete=True, keep=frozenset(), state=None):
    known, listed, pending = (state.files, state.exists, state.pending) if state else ({}, False, {})
    paths = sorted(local)
    plan = PushPlan([], [], 0)
    settled, seen, doubtful, withheld = set(), set(), [], set()

    def walk(directory):
        entries = platform.tree(knowledge_base_id, directory)
        level = next(entries)
        mine = beneath(paths, directory)
        if all(local[path].token for path in mine) and directory_hash([(local[path].token, path) for path in mine]) == level["hash"]:
            settled.update(mine)
            return level
        for entry in entries:
            path = directory + entry["name"]
            file = local.get(path)
            if entry["directory"]:
                if not unsafe_name(entry["name"]) and (delete or not listed or beneath(paths, f"{path}/")):
                    walk(f"{path}/")
                continue
            seen.add(path)
            if file is None:
                # With a state file, only a path it says was on this disk is one the user removed.
                if kept(path, keep):
                    pass
                elif not listed or (path in pending and "size" not in known.get(path, {})):
                    # What a first push found missing here stays deletable until a push deletes it, at the version it saw.
                    plan.missing[path] = pending.get(path, entry["hash"]) if listed else entry["hash"]
                    if delete:
                        (plan.delete_paths if plan.missing[path] == entry["hash"] else plan.removed).append(path)
                elif "size" not in known.get(path, {}):
                    plan.unpulled.append(path)
                elif delete and removed_and_changed(known.get(path, {}), entry):
                    plan.removed.append(path)
                elif delete:
                    plan.delete_paths.append(path)
                continue
            if file.unpulled:
                file.sha256, file.size = entry["sha256"], int(entry["byteSize"])
            base = known.get(path, {}).get("base_sha256")
            if file.token == entry["hash"] or (file.sidecar is None and file.sha256 == entry["sha256"]):
                file.token, file.matched = entry["hash"], file.sha256 == entry["sha256"]
                settled.add(path)
            elif file.sidecar is not None:
                doubtful.append(path)
            elif base is not None and entry["sha256"] != base:
                (plan.stale if file.sha256 == base else plan.conflicts).append(path)
        return level

    plan.remote_count = walk(prefix)["fileCount"]
    # Each part is sent only when it changed here and not there; the state file's base is what tells the two apart.
    for document in platform.documents_at(knowledge_base_id, doubtful):
        path, file, entry = document["path"], local[document["path"]], known.get(document["path"], {})
        base, theirs = entry.get("base_sha256"), document["contentSha256"]
        verdicts = {"same" if theirs == file.sha256 else "send" if base in (None, theirs) else "stale" if file.sha256 == base else "conflict"}
        metadata_base = entry.get("sidecar_base") if entry.get("metadata_token") else entry.get("metadata_base", NO_BASE)
        named = path
        if file.sidecar == document["metadata"]:
            verdicts.add("same")
        elif metadata_base is NO_BASE or same_metadata(metadata_base, document["metadata"]):
            verdicts.add("send")
        elif file.sidecar_sha256 == entry.get("sidecar_base"):
            verdicts.add("stale")
        else:
            verdicts.add("conflict")
            named = path + SIDECAR
        if "conflict" in verdicts:
            plan.conflicts.append(named)
            withheld.add(path)
        elif "stale" in verdicts:
            plan.stale.append(path)
        elif verdicts == {"same"}:
            file.token, file.matched, file.confirmed = document["syncHash"], True, True
            settled.add(path)
        elif theirs == file.sha256:
            plan.metadata_only.add(path)
    # A file both sides once shared that is no longer in the knowledge base was deleted there.
    for path in paths:
        file, entry = local[path], known.get(path, {})
        if path in seen or path in settled:
            continue
        if file.unpulled:
            plan.vanished.append(path)
        elif entry.get("base_sha256") is not None:
            unchanged = file.sha256 == entry["base_sha256"] and file.sidecar_sha256 in (None, entry.get("sidecar_base"))
            (plan.stale if unchanged else plan.conflicts).append(path)
    held_back = settled | withheld | set(plan.vanished) | set(plan.stale) | set(plan.conflicts)
    plan.stale.sort()
    plan.conflicts.sort()
    plan.send = [path for path in paths if path not in held_back]
    return plan


def batches(weights, most):
    batch, size = [], 0
    for path, weight in weights:
        if batch and (len(batch) == most or size + weight > BATCH_BYTES):
            yield batch
            batch, size = [], 0
        batch.append(path)
        size += weight
    if batch:
        yield batch


def attempt(transfer, *arguments):
    """Runs one file's transfer and returns why it failed, or None."""
    try:
        transfer(*arguments)
    except (OSError, HTTPException, PlatformError, ValueError, LookupError, TypeError) as error:
        return plain(error)
    return None


class Deadlined:
    """A file whose reads stop at a deadline, which is how an upload that is still running is given up."""

    def __init__(self, content, deadline):
        self.content, self.deadline = content, deadline

    def read(self, size=-1):
        if clock() > self.deadline:
            raise PlatformError(TOO_SLOW)
        return self.content.read(size)


def put_file(url, file, deadline):
    headers = {"Content-Length": str(file.size), "Content-Type": "application/octet-stream"}
    with open(file.source, "rb") as content:
        open_url(url, 3600, data=Deadlined(content, deadline), method="PUT", headers=headers).close()


def upload_input(path, file):
    upload = {"path": path, "sha256": file.sha256, "byteSize": file.size}
    return upload if file.sidecar is None else {**upload, "metadata": file.sidecar}


def send_batch(platform, knowledge_base_id, batch, local, jobs):
    uploads = platform.start_uploads(knowledge_base_id, [upload_input(path, local[path]) for path in batch])
    slots = {upload["path"]: upload for upload in uploads if not upload["unchanged"]}
    started = clock()

    def put(path):
        if clock() - started > BATCH_SECONDS:
            return LATE
        if local[path].unpulled:
            return "its original was not pulled and the document changed; pull first"
        return attempt(put_file, slots[path]["uploadUrl"], local[path], started + DEADLINE_SECONDS)

    with ThreadPoolExecutor(jobs) as pool:
        results = dict(zip(slots, pool.map(put, slots)))
    late = [path for path in slots if results[path] is LATE]
    failures = {path: problem for path, problem in results.items() if problem is not None and problem is not LATE}
    pending = {slots[path]["id"]: path for path in slots if results[path] is None}
    for turn in range(RETRIES + 1):
        if not pending:
            break
        if turn:
            time.sleep(RETRY_WAIT)
        errors = {error["path"]: error["message"] for error in platform.finish_uploads(knowledge_base_id, list(pending))}
        failures.update({path: message for path, message in errors.items() if RETRY_MESSAGE not in message})
        pending = {upload_id: path for upload_id, path in pending.items() if RETRY_MESSAGE in errors.get(path, "")}
    failures.update({path: "it is still being indexed" for path in pending.values()})
    sent = [path for path in batch if path not in failures and path not in late]
    # A token is remembered only for what this push sent: a write in between must show up as a difference next time.
    for document in platform.documents_at(knowledge_base_id, sent):
        file = local[document["path"]]
        if document["contentSha256"] == file.sha256 and file.sidecar in (None, document["metadata"]):
            file.token, file.matched, file.confirmed = document["syncHash"], True, file.sidecar is not None
            file.metadata_base = value_sha256(document["metadata"] or {})
    uploaded = [path for path in sent if path in slots]
    updated = [path for path in sent if path not in slots and local[path].sidecar is not None]
    return uploaded, updated, failures, late


def directory_prefix(prefix):
    prefix = prefix.strip("/")
    return f"{prefix}/" if prefix else ""


def mirror_above(directory, knowledge_base_id):
    above = os.path.dirname(os.path.abspath(directory))
    while above != os.path.dirname(above):
        stored = read_json(os.path.join(above, STATE_FILE))
        if isinstance(stored, dict) and stored.get("knowledge_base_id") == knowledge_base_id:
            return above
        above = os.path.dirname(above)
    return None


def push(args, platform):
    if not os.path.isdir(args.dir):
        raise PlatformError(f"{args.dir} is not a directory")
    prefix = directory_prefix(args.prefix)
    state = State.load(args.dir, args.knowledge_base_id, prefix)
    if state.foreign:
        raise PlatformError(f"this directory mirrors {state.foreign[0]} at {state.foreign[1] or 'its root'}; push it there, or push another directory")
    if state.unreadable:
        raise PlatformError(f"{STATE_FILE} cannot be read, so push cannot tell what was pulled; nothing was written. Remove it and pull again.")
    above = None if state.exists else mirror_above(args.dir, args.knowledge_base_id)
    if above:
        raise PlatformError(f"{args.dir} is inside {above}, which mirrors this knowledge base; push that directory, or pull into this one first")
    local, skipped, keep, passed = scan_local(args.dir, prefix, state)
    if passed:
        print(f"ignored: {passed}", file=sys.stderr)
    for path, reason in skipped:
        print(f"skipped {path}: {reason}", file=sys.stderr)
    plan = plan_push(local, platform, args.knowledge_base_id, prefix, delete=not args.no_delete, keep=keep, state=state)
    for path in plan.vanished:
        del local[path]
        skipped.append((path, "its original was not pulled and it is no longer in the knowledge base"))
        print(f"skipped {path}: {skipped[-1][1]}", file=sys.stderr)
    for path in plan.conflicts:
        print(f"conflict: {path} {BOTH_CHANGED}", file=sys.stderr)
    for path in plan.removed:
        print(f"conflict: {path} removed here, changed in the knowledge base; pull to get it back, or delete it there", file=sys.stderr)
    for path in plan.stale[:20]:
        print(f"changed remotely, not pulled {path}", file=sys.stderr)
    if plan.stale:
        print(f"changed remotely, not pulled: {len(plan.stale)} (pull first)", file=sys.stderr)
    if plan.unpulled:
        print(f"not pulled, left alone: {len(plan.unpulled)} documents whose originals are not in this directory", file=sys.stderr)
    doomed = len(plan.delete_paths)
    if 2 * doomed > plan.remote_count and not args.allow_mass_delete:
        print(f"stopped, nothing written: this push would delete {doomed} of the {plan.remote_count} documents under "
              f"{prefix or 'the knowledge base'}. Pass --allow-mass-delete if that is intended.", file=sys.stderr)
        return 3
    counts = {"uploaded": 0, "metadata sent": 0, "deleted": 0}
    failed = {}
    if args.dry_run:
        for path in plan.send:
            print(f"{'metadata' if path in plan.metadata_only else 'upload'} {path}")
        for path in plan.delete_paths:
            print(f"delete {path}")
        counts = {"uploaded": len(plan.send) - len(plan.metadata_only), "metadata sent": len(plan.metadata_only), "deleted": doomed}
    else:
        walked = not state.exists or not args.no_delete
        state.pending = plan.missing if walked else {path: token for path, token in state.pending.items() if path not in local}
        try:
            queue = list(batches([(path, 0 if path in plan.metadata_only else local[path].size) for path in plan.send], BATCH_FILES))
            while queue:
                batch = queue.pop(0)
                uploaded, updated, failures, late = send_batch(platform, args.knowledge_base_id, batch, local, args.jobs)
                queue[:0] = [late] if late else []
                counts["uploaded"] += len(uploaded)
                counts["metadata sent"] += len(updated)
                failed.update(failures)
                for path in batch:
                    state.remember(path, local[path])
                state.checkpoint()
            for path, reason in failed.items():
                print(f"failed {path}: {reason}", file=sys.stderr)
            # Deletes come last and only after every upload finished, so an interrupted push never leaves less than before.
            for chunk in chunks(plan.delete_paths, 500) if not failed else []:
                counts["deleted"] += platform.delete_paths(args.knowledge_base_id, chunk)
                for path in chunk:
                    state.pending.pop(path, None)
                    entry, source = state.files.pop(path, None), local_path(args.dir, prefix, path)
                    if entry and not remove_local(args.dir, source, entry, prune=False):
                        state.orphans.add(path + SIDECAR)
            for path, file in local.items():
                state.remember(path, file)
        finally:
            state.save()
    held_back = len(plan.stale) + len(plan.conflicts)
    counts["unchanged"] = len(local) - counts["uploaded"] - counts["metadata sent"] - len(failed) - held_back
    counts["skipped"] = len(skipped)
    counts.update({name: count for name, count in (("changed remotely", len(plan.stale)), ("conflicts", len(plan.conflicts) + len(plan.removed)), ("failed", len(failed))) if count})
    summary = ", ".join(f"{name} {count}" for name, count in counts.items())
    print(f"dry run: {summary}" if args.dry_run else summary)
    return 1 if failed or skipped or plan.conflicts or plan.removed else 0


def local_path(root, prefix, path):
    return os.path.join(root, *path[len(prefix):].split("/"))


def bytes_sha256(source):
    if os.path.isdir(source):
        return "a directory"
    try:
        with open(source, "rb") as stored:
            return hashlib.sha256(stored.read()).hexdigest()
    except (FileNotFoundError, NotADirectoryError):
        return None


def read_json(source):
    try:
        with open(source, "rb") as stored:
            return json.load(stored)
    except (OSError, ValueError):
        return None


def clean_original(entry, source):
    """Whether the original on disk is still the copy the last sync left there, so pull may replace or remove it."""
    try:
        status = os.lstat(source)
    except OSError:
        return False
    unchanged = (entry.get("size"), entry.get("mtime_ns")) == (status.st_size, status.st_mtime_ns)
    # A rewrite with the same bytes moves only the time.
    if not unchanged and entry.get("size") == status.st_size and stat.S_ISREG(status.st_mode) and file_sha256(source) == entry.get("sha256"):
        entry["mtime_ns"], unchanged = status.st_mtime_ns, True
    return unchanged and entry.get("base_sha256") is not None and entry.get("sha256") == entry["base_sha256"]


def held(entry, source, only):
    """The hash the tree shows for a path when nothing changed since it was synced, or None when the disk lacks a part asked for."""
    if not entry.get("token"):
        return None
    if "originals" in only and not (clean_original(entry, source) and entry["sha256"] == entry.get("remote_sha256")):
        return None
    if "metadata" in only and not (entry.get("metadata_token") == entry["token"] and sidecar_value(source + SIDECAR) == entry.get("sidecar_base")):
        return None
    if "text" not in only:
        return entry["token"]
    if entry.get("text_stamp") is None or bytes_sha256(source + TEXT) != entry.get("text_sha256"):
        return None
    return f"{entry['token']}:{entry['text_stamp']}"


def case_insensitive(root):
    root = os.path.abspath(root)
    while not os.path.isdir(root):
        root = os.path.dirname(root)
    other = root.swapcase()
    return other == root or (os.path.exists(other) and os.path.samefile(root, other))


def find_conflicts(paths, root):
    directories = {"/".join(path.split("/")[:count]) for path in paths for count in range(1, path.count("/") + 1)}
    conflicts = {(path, f"{name}/") for path in paths for name in (path, path + SIDECAR, path + TEXT, path + ".part") if name in directories}
    spellings = {}
    for name in sorted(directories | set(paths)):
        spellings.setdefault(name.casefold(), []).append(name)
    clashes = [names for names in spellings.values() if len(names) > 1]
    if clashes and case_insensitive(root):
        conflicts.update((names[0], other) for names in clashes for other in names[1:])
    return [f"{first} and {second} cannot both be written to this disk" for first, second in sorted(conflicts)]


def plan_pull(state, root, platform, knowledge_base_id, prefix, only):
    tracked = sorted(state.files)
    plan = PullPlan({}, [], [], [])
    present, contents, shown = set(), {}, {}

    def have(path):
        return held(state.files.get(path, {}), local_path(root, prefix, path), only)

    def walk(directory):
        entries = platform.tree(knowledge_base_id, directory, with_text="text" in only)
        level = next(entries)
        mine = beneath(tracked, directory)
        hashes = [have(path) for path in mine]
        if all(hashes) and directory_hash(list(zip(hashes, mine))) == level["hash"]:
            present.update(mine)
            return level
        for entry in entries:
            name, path = entry["name"], directory + entry["name"]
            if unsafe_name(name) or (not entry["directory"] and unmirrored(path)):
                plan.unmirrored.append(path)
                plan.unmirrored_count += entry["fileCount"]
            elif entry["directory"]:
                walk(f"{path}/")
            else:
                present.add(path)
                if have(path) != entry["hash"]:
                    plan.fetch[path], contents[path], shown[path] = int(entry["byteSize"]) if "originals" in only else 0, entry["sha256"], entry["hash"]
        return level

    plan.remote_count = walk(prefix)["fileCount"] - plan.unmirrored_count
    plan.delete_local = [path for path in tracked if path not in present and state.files[path].get("token")]
    plan.forget = [path for path in tracked if path not in present and not state.files[path].get("token")]
    plan.conflicts = find_conflicts(present, root)

    def changed(path, shared):
        untracked = "has local changes that pull would overwrite; move it away, or push it to replace the document"
        plan.conflicts.append(f"{path} {BOTH_CHANGED if shared else untracked}")

    def in_the_way(path, here, there):
        message = f"{path} is a {here} here and a {there} in the knowledge base; move it away"
        plan.conflicts += [] if message in plan.conflicts else [message]

    def as_synced(path):
        source, entry = local_path(root, prefix, path), state.files.get(path)
        return path in doomed and (not os.path.lexists(source) or clean_original(entry, source)) and sidecar_value(source + SIDECAR) in (None, entry.get("sidecar_base"))

    inside, doubtful = os.path.realpath(root), []
    for path in list(plan.fetch) + plan.delete_local:
        source = local_path(root, prefix, path)
        # Also what keeps a name the checks above missed from leaving the mirror.
        if os.path.realpath(os.path.dirname(source)) != os.path.dirname(local_path(inside, prefix, path)):
            plan.conflicts.append(f"{path}: a directory on the way to it is a symlink")
    # A deleted document's untouched files make way when its path turned from a file into a directory, or back.
    doomed = set(plan.delete_local)
    for path in [] if plan.conflicts else plan.fetch:
        names, source = path[len(prefix):].split("/"), local_path(root, prefix, path)
        above = next((prefix + "/".join(names[:count]) for count in range(1, len(names))
                      if os.path.isfile(local_path(root, prefix, prefix + "/".join(names[:count])))), None)
        if above and as_synced(above):
            plan.early.add(above)
        elif above:
            in_the_way(above, "file", "directory")
        if "originals" in only and os.path.isdir(source):
            beneath_it = {original_of(inner) or inner for inner, _ in walk_local(source, f"{path}/")}
            if all(as_synced(inner) for inner in beneath_it):
                plan.early.update(beneath_it)
            else:
                in_the_way(path, "directory", "file")
    # A local change conflicts only when the remote part changed too; otherwise that part is left alone and kept.
    mine = {}
    for path in [] if plan.conflicts else plan.fetch:
        source, entry = local_path(root, prefix, path), state.files.setdefault(path, {})
        mine[path] = set()
        if "originals" in only and os.path.lexists(source) and not os.path.isdir(source) and not clean_original(entry, source):
            if os.path.isfile(source) and file_sha256(source) == contents[path]:
                status = os.stat(source)
                entry.update(sha256=contents[path], base_sha256=contents[path], size=status.st_size, mtime_ns=status.st_mtime_ns)
            elif os.path.isfile(source) and contents[path] == entry.get("remote_sha256"):
                mine[path].add("originals")
            else:
                changed(path, entry.get("base_sha256") is not None)
        sidecar = sidecar_value(source + SIDECAR)
        if "metadata" in only and sidecar is not None and sidecar != entry.get("sidecar_base"):
            if shown[path].split(":")[0] == entry.get("metadata_token"):
                mine[path].add("metadata")
            else:
                doubtful.append(path)
    for document in platform.documents_at(knowledge_base_id, doubtful):
        path = document["path"]
        if read_json(local_path(root, prefix, path) + SIDECAR) == document["metadata"]:
            continue
        if same_metadata(state.files[path].get("sidecar_base"), document["metadata"]):
            mine[path].add("metadata")
        else:
            changed(path + SIDECAR, state.files[path].get("metadata_token") is not None)
    for path, parts in mine.items() if not plan.conflicts else []:
        if parts:
            plan.kept += [path + (SIDECAR if part == "metadata" else "") for part in sorted(parts, reverse=True)]
            plan.only[path] = only - parts
            if held(state.files[path], local_path(root, prefix, path), plan.only[path]) == shown[path]:
                del plan.fetch[path]
    listed = present | set(tracked)
    for path, _ in walk_local(root, prefix) if os.path.isdir(root) else []:
        if (original_of(path) or path) not in listed and not ignored(path):
            plan.untracked.append(path)
    plan.untracked.sort()
    return plan


def download(url, target, sha256):
    def fill(out):
        digest = hashlib.sha256()
        with open_url(url, 3600) as response:
            while block := response.read(1024 * 1024):
                digest.update(block)
                out.write(block)
        if digest.hexdigest() != sha256:
            raise PlatformError("the downloaded bytes do not match the document's SHA-256")

    write_part(target, fill)


def render_sidecar(metadata):
    return json.dumps(metadata, indent=2, sort_keys=True, ensure_ascii=False).encode() + b"\n"


def render_text(pages):
    many = len(pages) > 1
    rendered = [(f"<!-- page {page['number'] or position} -->\n" if many else "") + page["markdown"] for position, page in enumerate(pages, 1)]
    return "\n\n".join(rendered).rstrip("\n") + "\n"


def fetch_one(document, source, known, only, entry):
    entry.update(known, remote_sha256=document["contentSha256"])
    if "originals" in only:
        if not (clean_original(known, source) and known["sha256"] == document["contentSha256"]):
            download(document["downloadUrl"], source, document["contentSha256"])
        status = os.stat(source)
        entry.update(sha256=document["contentSha256"], base_sha256=document["contentSha256"], size=status.st_size, mtime_ns=status.st_mtime_ns)
    if "metadata" in only:
        if not document["metadata"]:
            remove_file(source + SIDECAR)
        elif read_json(source + SIDECAR) != document["metadata"]:
            write_file(source + SIDECAR, render_sidecar(document["metadata"]))
        sidecar = sidecar_value(source + SIDECAR)
        entry.update(sidecar_sha256=sidecar, sidecar_base=sidecar, metadata_token=document["syncHash"])
    if "text" in only:
        stamp = document["textStamp"] or "-"
        if not document["extractedTextUrl"]:
            remove_file(source + TEXT)
        elif known.get("text_stamp") != stamp or bytes_sha256(source + TEXT) != known.get("text_sha256"):
            with open_url(document["extractedTextUrl"], 600) as response:
                write_file(source + TEXT, render_text(json.load(response)["pages"]).encode())
        entry.update(text_stamp=stamp, text_sha256=bytes_sha256(source + TEXT))
    entry["token"] = document["syncHash"]


def remove_local(root, source, entry, prune=True):
    """Removes the parts of one document that are still as the last sync left them; returns whether none had to be kept."""
    parts = {source: clean_original(entry, source), source + SIDECAR: sidecar_value(source + SIDECAR) == entry.get("sidecar_base"),
             source + TEXT: not os.path.isdir(source + TEXT)}
    kept_parts = [target for target, clean in parts.items() if os.path.lexists(target) and not clean]
    for target in kept_parts:
        print(f"kept {target}: it changed since it was synced", file=sys.stderr)
    for target, clean in parts.items():
        if clean:
            remove_file(target)
    directory = os.path.dirname(source)
    while prune and directory != root and os.path.isdir(directory) and not os.path.islink(directory) and not os.listdir(directory):
        os.rmdir(directory)
        directory = os.path.dirname(directory)
    return not kept_parts


def pull(args, platform):
    only = set(args.only.split(","))
    if not only or not only <= set(PARTS):
        raise PlatformError(f"--only takes a comma-separated list of: {', '.join(PARTS)}")
    root, prefix = os.path.normpath(args.dir), directory_prefix(args.prefix)
    state = State.load(root, args.knowledge_base_id, prefix)
    if state.foreign:
        raise PlatformError(f"{root} mirrors another knowledge base or prefix; nothing was written")
    if state.unreadable and os.listdir(root) != [STATE_FILE]:
        raise PlatformError(f"{STATE_FILE} cannot be read, so pull cannot tell which files it wrote; nothing was written. "
                            f"Remove it to compare every file again.")
    state.pending = {}
    plan = plan_pull(state, root, platform, args.knowledge_base_id, prefix, only)
    if plan.unmirrored:
        print(f"not mirrored: {plan.unmirrored_count} documents whose names this directory cannot hold, such as {plan.unmirrored[0]}", file=sys.stderr)
    for conflict in plan.conflicts:
        print(f"conflict: {conflict}", file=sys.stderr)
    if plan.conflicts:
        print("stopped, nothing written", file=sys.stderr)
        return 1
    for path in plan.untracked[:20]:
        print(f"untracked {path}")
    if len(plan.untracked) > 20:
        print(f"untracked: {len(plan.untracked) - 20} more")
    for path in plan.kept:
        print(f"changed locally, kept {path}")
    failed, fetched, no_text, removed = {}, 0, 0, len(plan.delete_local)
    if args.dry_run:
        for line in [f"fetch {path}" for path in plan.fetch] + [f"delete {path}" for path in plan.delete_local]:
            print(line)
        fetched = len(plan.fetch)
    else:
        os.makedirs(root, exist_ok=True)
        for path in plan.forget:
            del state.files[path]
        removed = sum(remove_local(root, local_path(root, prefix, path), state.files.pop(path)) for path in sorted(plan.early))
        for path in plan.fetch if "originals" in only else []:
            for emptied, _, _ in os.walk(local_path(root, prefix, path), topdown=False):
                os.rmdir(emptied)
        # Every path is listed before its first byte arrives, so push can tell "never pulled" from "removed here".
        if plan.fetch or plan.forget or plan.early:
            state.save()

        def fetch(document):
            path, entry = document["path"], {}
            return attempt(fetch_one, document, local_path(root, prefix, path), state.files[path], plan.only.get(path, only), entry), entry

        try:
            for batch in batches(plan.fetch.items(), PULL_BATCH_FILES):
                documents = list(platform.documents_at(args.knowledge_base_id, batch, "links"))
                failed.update({path: "it left the knowledge base while pulling" for path in set(batch) - {document["path"] for document in documents}})
                with ThreadPoolExecutor(args.jobs) as pool:
                    results = list(pool.map(fetch, documents))
                for document, (problem, entry) in zip(documents, results):
                    if problem is not None:
                        failed[document["path"]] = problem
                        continue
                    state.files[document["path"]] = entry
                    fetched += 1
                    no_text += "text" in only and entry["text_stamp"] == "-"
                state.checkpoint()
            for path, reason in failed.items():
                print(f"failed {path}: {reason}", file=sys.stderr)
            # Like push, nothing is deleted after a failure: a re-run fetches what is missing first.
            doomed = [] if failed else [path for path in plan.delete_local if path not in plan.early]
            removed += sum(remove_local(root, local_path(root, prefix, path), state.files.pop(path)) for path in doomed)
            state.dirty = state.dirty or bool(doomed)
        finally:
            state.checkpoint(final=True)
    counts = {"fetched": fetched, "deleted": removed, "unchanged": plan.remote_count - len(plan.fetch),
              "no text yet": no_text, "untracked": len(plan.untracked)}
    summary = ", ".join(f"{name} {count}" for name, count in counts.items()) + (f", failed {len(failed)}" if failed else "")
    if not plan.fetch and not plan.delete_local:
        summary = "nothing to do"
    print(f"dry run: {summary}" if args.dry_run else summary)
    return 1 if failed else 0


def connect():
    url = os.environ.get("PLATFORM_GRAPHQL_URL")
    knowledge_token, agent_token = os.environ.get("PLATFORM_KNOWLEDGE_TOKEN"), os.environ.get("PLATFORM_AGENT_TOKEN")
    if not url or not (knowledge_token or agent_token):
        raise PlatformError("set PLATFORM_GRAPHQL_URL and PLATFORM_KNOWLEDGE_TOKEN")
    if not trusted(url):
        raise PlatformError("PLATFORM_GRAPHQL_URL must be https")
    return Platform(url, knowledge_token) if knowledge_token else Platform(url, agent_token, refresh=agent_token_from_files)


def jobs(text):
    if int(text) < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return int(text)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("push", help="make the knowledge base match a directory")
    command.add_argument("dir")
    command.add_argument("knowledge_base_id")
    command.add_argument("--prefix", default="", help="sync only this directory of the knowledge base")
    command.add_argument("--no-delete", action="store_true", help="keep documents that have no local file")
    command.add_argument("--allow-mass-delete", action="store_true", help="delete even more than half of the documents")
    command.add_argument("--dry-run", action="store_true", help="print what would change and write nothing")
    command.add_argument("--jobs", type=jobs, default=4, help="parallel transfers")
    command = commands.add_parser("pull", help="make a directory match the knowledge base")
    command.add_argument("knowledge_base_id")
    command.add_argument("dir")
    command.add_argument("--prefix", default="", help="sync only this directory of the knowledge base")
    command.add_argument("--only", default=",".join(PARTS), help="what to write: originals, text (.extracted.md), metadata (.meta.json)")
    command.add_argument("--dry-run", action="store_true", help="print what would change and write nothing")
    command.add_argument("--jobs", type=jobs, default=4, help="parallel transfers")
    args = parser.parse_args(argv)
    try:
        return {"push": push, "pull": pull}[args.command](args, connect())
    except (PlatformError, OSError, HTTPException, ValueError, LookupError) as error:
        print(f"error: {plain(error)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
````
