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
from urllib.request import Request, urlopen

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
# The server drops an upload 65 minutes after it is started, so a batch is finished well inside that.
BATCH_SECONDS = 30 * 60
LATE = object()
clock = time.monotonic
RETRIES = 5
RETRY_WAIT = 3
RETRY_MESSAGE = "try again shortly"
USER_AGENT = "kb-sync/1"

OPERATIONS = {
    "tree": """query($id: KnowledgeBaseId!, $path: String, $withText: Boolean, $after: String) {
  findKnowledgeBase(id: $id) {
    tree(path: $path, withText: $withText, after: $after) {
      hash fileCount endCursor hasMore
      entries { name directory hash sha256 byteSize }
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


@dataclass
class PushPlan:
    send: list
    delete_paths: list
    remote_count: int
    metadata_only: set = field(default_factory=set)


@dataclass
class PullPlan:
    fetch: dict
    delete_local: list
    conflicts: list
    untracked: list
    remote_count: int = 0
    reserved: list = field(default_factory=list)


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
            words = shlex.split(line, comments=True)
            words = words[1:] if words[:1] == ["export"] else words
            if words and words[0].startswith("PLATFORM_AGENT_TOKEN="):
                token = words[0].split("=", 1)[1]
    return token


def refusal(error):
    try:
        return json.load(error)["errors"][0]["message"]
    except (ValueError, LookupError, TypeError):
        return str(error)


class Platform:
    def __init__(self, url, token, refresh=None):
        self.url, self.token, self.refresh, self.agent = url, token, refresh, refresh is not None

    def post(self, payload):
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json", "User-Agent": USER_AGENT}
        if os.environ.get("PLATFORM_SESSION_ID"):
            headers["X-Platform-Session-Id"] = os.environ["PLATFORM_SESSION_ID"]
        with urlopen(Request(self.url, data=payload, headers=headers), timeout=120) as response:
            return json.load(response)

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


class State:
    def __init__(self, root, knowledge_base_id, prefix, files=None, foreign=False):
        self.root, self.knowledge_base_id, self.prefix = root, knowledge_base_id, prefix
        self.files, self.foreign = files or {}, foreign

    @classmethod
    def load(cls, root, knowledge_base_id, prefix):
        try:
            with open(os.path.join(root, STATE_FILE)) as stored:
                data = json.load(stored)
            own = data["knowledge_base_id"] == knowledge_base_id and data["prefix"] == prefix
            files = {path: dict(entry) for path, entry in data["files"].items()}
        except FileNotFoundError:
            return cls(root, knowledge_base_id, prefix)
        except (ValueError, LookupError, TypeError, AttributeError):
            print(f"ignoring {STATE_FILE}: it cannot be read, so everything is compared again", file=sys.stderr)
            return cls(root, knowledge_base_id, prefix)
        return cls(root, knowledge_base_id, prefix, files if own else {}, foreign=not own)

    def remember(self, path, file):
        entry = self.files.setdefault(path, {})
        # metadata_synced says the sidecar, present or absent, is the remote metadata at this token; pull relies on it.
        if (entry.get("token"), entry.get("sidecar_sha256")) != (file.token, file.sidecar_sha256):
            entry["metadata_synced"] = file.token is not None and file.sidecar is not None
        entry.update(sha256=file.sha256, size=file.size, mtime_ns=file.mtime_ns, sidecar_sha256=file.sidecar_sha256, token=file.token)

    def save(self):
        target = os.path.join(self.root, STATE_FILE)
        with open(f"{target}.part", "w") as out:
            json.dump({"knowledge_base_id": self.knowledge_base_id, "prefix": self.prefix, "files": self.files}, out)
        os.replace(f"{target}.part", target)


def original_of(path):
    suffix = next((suffix for suffix in RESERVED if path.lower().endswith(suffix)), None)
    return path[:-len(suffix)] if suffix else None


def ignored(path):
    return path.rsplit("/", 1)[-1] == STATE_FILE or path.endswith(".part")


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
    """Returns the files to push, the skipped ones with reasons, and every remote path a local file that is not pushed stands for."""
    found, files, skipped, collided = {}, {}, [], set()
    for path, source in walk_local(root, prefix):
        if path in found:
            collided.add(path)
        found.setdefault(path, source)
    skipped += [(path, "two local names differ only in Unicode normalization") for path in sorted(collided)]
    for path, source in sorted(found.items()):
        if ignored(path) or path in collided:
            continue
        original = original_of(path)
        if original is not None:
            if original not in found:
                skipped.append((path, "it has no original file"))
            elif not path.endswith(RESERVED):
                skipped.append((path, f"its ending must be lower case, like {SIDECAR}, to be used"))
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
            sidecar_sha256 = hashlib.sha256(raw).hexdigest()
            try:
                sidecar = json.loads(raw)
            except ValueError:
                sidecar = None
            if not isinstance(sidecar, dict):
                problem = f"its {SIDECAR} file is not a JSON object"
        if problem:
            skipped.append((path, problem))
            continue
        known = state.files.get(path, {})
        sha256 = content_sha256(source, status, known)
        in_sync = known.get("sha256") == sha256 and known.get("sidecar_sha256") == sidecar_sha256
        files[path] = LocalFile(sha256, status.st_size, sidecar, sidecar_sha256, known.get("token") if in_sync else None, source, status.st_mtime_ns)
    keep = (set(found) - set(files)) | {original_of(path) or path for path, _ in skipped}
    return files, skipped, keep


def kept(path, keep):
    """Whether push must leave a remote path alone: the mirror cannot hold its name, or a local file that was not pushed stands for it."""
    parts = path.split("/")
    return ignored(path) or any("/".join(parts[:count]) in keep for count in range(1, len(parts) + 1))


def beneath(paths, directory):
    return paths[bisect_left(paths, directory):bisect_left(paths, directory[:-1] + "0")] if directory else paths


def plan_push(local, platform, knowledge_base_id, prefix, delete=True, keep=frozenset()):
    paths = sorted(local)
    plan = PushPlan([], [], 0)
    settled = set()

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
                if delete or beneath(paths, f"{path}/"):
                    walk(f"{path}/")
            elif file is None:
                if delete and not kept(path, keep):
                    plan.delete_paths.append(path)
            elif file.token == entry["hash"] or (file.sidecar is None and file.sha256 == entry["sha256"]):
                file.token = entry["hash"]
                settled.add(path)
            elif file.sha256 == entry["sha256"]:
                plan.metadata_only.add(path)
        return level

    plan.remote_count = walk(prefix)["fileCount"]
    plan.send = [path for path in paths if path not in settled]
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
    except (OSError, HTTPException, PlatformError, ValueError) as error:
        return str(error) or type(error).__name__
    return None


def put_file(url, file):
    headers = {"Content-Length": str(file.size), "Content-Type": "application/octet-stream", "User-Agent": USER_AGENT}
    with open(file.source, "rb") as content:
        urlopen(Request(url, data=content, method="PUT", headers=headers), timeout=3600).close()


def upload_input(path, file):
    upload = {"path": path, "sha256": file.sha256, "byteSize": file.size}
    return upload if file.sidecar is None else {**upload, "metadata": file.sidecar}


def send_batch(platform, knowledge_base_id, batch, local, jobs):
    uploads = platform.start_uploads(knowledge_base_id, [upload_input(path, local[path]) for path in batch])
    slots = {upload["path"]: upload for upload in uploads if not upload["unchanged"]}
    started = clock()

    def put(path):
        return LATE if clock() - started > BATCH_SECONDS else attempt(put_file, slots[path]["uploadUrl"], local[path])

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
            file.token = document["syncHash"]
    uploaded = [path for path in sent if path in slots]
    updated = [path for path in sent if path not in slots and local[path].sidecar is not None]
    return uploaded, updated, failures, late


def directory_prefix(prefix):
    prefix = prefix.strip("/")
    return f"{prefix}/" if prefix else ""


def push(args, platform):
    if not os.path.isdir(args.dir):
        raise PlatformError(f"{args.dir} is not a directory")
    prefix = directory_prefix(args.prefix)
    state = State.load(args.dir, args.knowledge_base_id, prefix)
    local, skipped, keep = scan_local(args.dir, prefix, state)
    for path, reason in skipped:
        print(f"skipped {path}: {reason}", file=sys.stderr)
    plan = plan_push(local, platform, args.knowledge_base_id, prefix, delete=not args.no_delete, keep=keep)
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
            state.save()
        for path, reason in failed.items():
            print(f"failed {path}: {reason}", file=sys.stderr)
        # Deletes come last and only after every upload finished, so an interrupted push never leaves less than before.
        for chunk in chunks(plan.delete_paths, 500) if not failed else []:
            counts["deleted"] += platform.delete_paths(args.knowledge_base_id, chunk)
            for path in chunk:
                state.files.pop(path, None)
        for path, file in local.items():
            state.remember(path, file)
        state.save()
    counts["unchanged"] = len(local) - counts["uploaded"] - counts["metadata sent"] - len(failed)
    counts["skipped"] = len(skipped)
    summary = ", ".join(f"{name} {count}" for name, count in counts.items()) + (f", failed {len(failed)}" if failed else "")
    print(f"dry run: {summary}" if args.dry_run else summary)
    return 1 if failed or skipped else 0


def local_path(root, prefix, path):
    return os.path.join(root, *path[len(prefix):].split("/"))


def bytes_sha256(source):
    try:
        with open(source, "rb") as stored:
            return hashlib.sha256(stored.read()).hexdigest()
    except FileNotFoundError:
        return None


def held(entry, source, only):
    """The hash the tree shows for a path when nothing changed since it was synced, or None when the disk lacks a part asked for."""
    if not entry.get("token"):
        return None
    if "originals" in only:
        try:
            status = os.stat(source)
        except OSError:
            return None
        if (entry.get("size"), entry.get("mtime_ns")) != (status.st_size, status.st_mtime_ns):
            return None
    if "metadata" in only and not (entry.get("metadata_synced") and bytes_sha256(source + SIDECAR) == entry.get("sidecar_sha256")):
        return None
    if "text" not in only:
        return entry["token"]
    stamp = entry.get("text_stamp")
    if stamp is None or (stamp != "-" and not os.path.exists(source + TEXT)):
        return None
    return f"{entry['token']}:{stamp}"


def case_insensitive(root):
    while not os.path.isdir(root):
        root = os.path.dirname(os.path.abspath(root))
    with tempfile.NamedTemporaryFile(dir=root, prefix="kb") as probe:
        return os.path.exists(os.path.join(root, os.path.basename(probe.name).swapcase()))


def find_conflicts(paths, insensitive):
    conflicts, spelled = set(), {}
    for path in sorted(paths):
        parts = path.split("/")
        for count in range(1, len(parts) + 1):
            ancestor = "/".join(parts[:count])
            if count < len(parts) and ancestor in paths:
                conflicts.add((ancestor, path))
            if insensitive and spelled.setdefault(ancestor.casefold(), ancestor) != ancestor:
                conflicts.add((spelled[ancestor.casefold()], ancestor))
    return sorted(conflicts)


def plan_pull(state, root, platform, knowledge_base_id, prefix, only):
    tracked = sorted(state.files)
    plan = PullPlan({}, [], [], [])
    present = set()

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
            if "/" in name or "\\" in name or name in (".", ".."):
                raise PlatformError(f"{path!r} cannot be written as a file name; nothing was written")
            if entry["directory"]:
                walk(f"{path}/")
            elif ignored(path):
                plan.reserved.append(path)
            else:
                present.add(path)
                if have(path) != entry["hash"]:
                    plan.fetch[path] = int(entry["byteSize"]) if "originals" in only else 0
        return level

    plan.remote_count = walk(prefix)["fileCount"] - len(plan.reserved)
    plan.conflicts = find_conflicts(present, case_insensitive(root))
    plan.delete_local = [path for path in tracked if path not in present and state.files[path].get("token")]
    for path, _ in walk_local(root, prefix) if os.path.isdir(root) else []:
        if (original_of(path) or path) not in present | state.files.keys() and not ignored(path):
            plan.untracked.append(path)
    plan.untracked.sort()
    return plan


def write_file(target, data):
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(f"{target}.part", "wb") as out:
        out.write(data)
    os.replace(f"{target}.part", target)


def remove_file(target):
    if os.path.lexists(target):
        os.remove(target)


def download(url, target, sha256):
    os.makedirs(os.path.dirname(target), exist_ok=True)
    digest = hashlib.sha256()
    with urlopen(Request(url, headers={"User-Agent": USER_AGENT}), timeout=3600) as response, open(f"{target}.part", "wb") as out:
        while block := response.read(1024 * 1024):
            digest.update(block)
            out.write(block)
    if digest.hexdigest() != sha256:
        os.remove(f"{target}.part")
        raise PlatformError("the downloaded bytes do not match the document's SHA-256")
    os.replace(f"{target}.part", target)


def render_text(pages):
    many = len(pages) > 1
    rendered = [(f"<!-- page {page['number'] or position} -->\n" if many else "") + page["markdown"] for position, page in enumerate(pages, 1)]
    return "\n\n".join(rendered).rstrip("\n") + "\n"


def fetch_one(document, source, known, only, entry):
    entry.update(known)
    if "originals" in only:
        current = os.path.isfile(source) and content_sha256(source, os.stat(source), known) == document["contentSha256"]
        if not current:
            download(document["downloadUrl"], source, document["contentSha256"])
        status = os.stat(source)
        entry.update(sha256=document["contentSha256"], size=status.st_size, mtime_ns=status.st_mtime_ns)
    if "metadata" in only:
        sidecar = json.dumps(document["metadata"], indent=2, sort_keys=True, ensure_ascii=False).encode() + b"\n"
        if not document["metadata"]:
            remove_file(source + SIDECAR)
        elif bytes_sha256(source + SIDECAR) != hashlib.sha256(sidecar).hexdigest():
            write_file(source + SIDECAR, sidecar)
        entry["sidecar_sha256"] = bytes_sha256(source + SIDECAR)
    entry["metadata_synced"] = "metadata" in only or bool(known.get("metadata_synced") and known.get("token") == document["syncHash"])
    if "text" in only:
        stamp = document["textStamp"] or "-"
        if not document["extractedTextUrl"]:
            remove_file(source + TEXT)
        elif known.get("text_stamp") != stamp or not os.path.exists(source + TEXT):
            with urlopen(Request(document["extractedTextUrl"], headers={"User-Agent": USER_AGENT}), timeout=600) as response:
                write_file(source + TEXT, render_text(json.load(response)["pages"]).encode())
        entry["text_stamp"] = stamp
    entry["token"] = document["syncHash"]


def remove_local(root, source, entry):
    try:
        status = os.stat(source)
        if (entry.get("size"), entry.get("mtime_ns")) == (status.st_size, status.st_mtime_ns):
            os.remove(source)
        else:
            print(f"kept {source}: it changed since it was pulled", file=sys.stderr)
    except FileNotFoundError:
        pass
    for suffix in RESERVED:
        remove_file(source + suffix)
    directory = os.path.dirname(source)
    while directory != root and os.path.isdir(directory) and not os.listdir(directory):
        os.rmdir(directory)
        directory = os.path.dirname(directory)


def pull(args, platform):
    only = set(args.only.split(","))
    if not only or not only <= set(PARTS):
        raise PlatformError(f"--only takes a comma-separated list of: {', '.join(PARTS)}")
    root, prefix = os.path.normpath(args.dir), directory_prefix(args.prefix)
    state = State.load(root, args.knowledge_base_id, prefix)
    if state.foreign:
        raise PlatformError(f"{root} mirrors another knowledge base or prefix; nothing was written")
    plan = plan_pull(state, root, platform, args.knowledge_base_id, prefix, only)
    for path in plan.reserved:
        print(f"not pulled {path}: the sync tool keeps that name for itself", file=sys.stderr)
    for first, second in plan.conflicts:
        print(f"conflict: {first} and {second} cannot both be written to this disk", file=sys.stderr)
    if plan.conflicts:
        print("stopped, nothing written", file=sys.stderr)
        return 1
    for path in plan.untracked[:20]:
        print(f"untracked {path}")
    if len(plan.untracked) > 20:
        print(f"untracked: {len(plan.untracked) - 20} more")
    failed, fetched, no_text, doomed = {}, 0, 0, plan.delete_local
    if args.dry_run:
        for line in [f"fetch {path}" for path in plan.fetch] + [f"delete {path}" for path in plan.delete_local]:
            print(line)
        fetched = len(plan.fetch)
    else:
        os.makedirs(root, exist_ok=True)

        def fetch(document):
            path, entry = document["path"], {}
            return attempt(fetch_one, document, local_path(root, prefix, path), state.files.get(path, {}), only, entry), entry

        for batch in batches(plan.fetch.items(), PULL_BATCH_FILES):
            documents = list(platform.documents_at(args.knowledge_base_id, batch, "links"))
            with ThreadPoolExecutor(args.jobs) as pool:
                results = list(pool.map(fetch, documents))
            for document, (problem, entry) in zip(documents, results):
                if problem is not None:
                    failed[document["path"]] = problem
                    continue
                state.files[document["path"]] = entry
                fetched += 1
                no_text += "text" in only and entry["text_stamp"] == "-"
            state.save()
        for path, reason in failed.items():
            print(f"failed {path}: {reason}", file=sys.stderr)
        # Like push, nothing is deleted after a failure: a re-run fetches what is missing first.
        doomed = [] if failed else plan.delete_local
        for path in doomed:
            remove_local(root, local_path(root, prefix, path), state.files.pop(path))
        if plan.fetch or doomed:
            state.save()
    counts = {"fetched": fetched, "deleted": len(doomed), "unchanged": plan.remote_count - len(plan.fetch),
              "no text yet": no_text, "untracked": len(plan.untracked)}
    summary = ", ".join(f"{name} {count}" for name, count in counts.items()) + (f", failed {len(failed)}" if failed else "")
    if not plan.fetch and not plan.delete_local:
        summary = "nothing to do"
    print(f"dry run: {summary}" if args.dry_run else summary)
    return 1 if failed or plan.reserved else 0


def connect():
    url = os.environ.get("PLATFORM_GRAPHQL_URL")
    knowledge_token, agent_token = os.environ.get("PLATFORM_KNOWLEDGE_TOKEN"), os.environ.get("PLATFORM_AGENT_TOKEN")
    if not url or not (knowledge_token or agent_token):
        raise PlatformError("set PLATFORM_GRAPHQL_URL and PLATFORM_KNOWLEDGE_TOKEN")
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
    except (PlatformError, OSError, HTTPException) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
````
