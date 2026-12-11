# kb_sync.py

Syncs a directory with a Hegl knowledge base, sending only what changed. Save the block below as `kb_sync.py` and run it with `python3 kb_sync.py`; it needs only the Python standard library.

````python
"""Sync a directory with a knowledge base: kb_sync.py push <dir> <knowledge_base_id> [--prefix P] [--no-delete] [--dry-run]"""
import argparse
import hashlib
import json
import os
import shlex
import stat
import sys
import time
import unicodedata
from bisect import bisect_left
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from urllib.error import HTTPError
from urllib.request import Request, urlopen

STATE_FILE = ".kb-sync.json"
SIDECAR = ".meta.json"
RESERVED = (SIDECAR, ".extracted.md")
MAX_FILE_BYTES = 5 * 1024**3
MAX_PATH_BYTES = 1024
BATCH_FILES = 500
BATCH_BYTES = 2 * 1024**3
RETRIES = 5
RETRY_WAIT = 3
RETRY_MESSAGE = "try again shortly"
USER_AGENT = "kb-sync/1"

OPERATIONS = {
    "tree": """query($id: KnowledgeBaseId!, $path: String, $withText: Boolean, $after: String) {
  findKnowledgeBase(id: $id) {
    tree(path: $path, withText: $withText, after: $after) {
      hash fileCount endCursor hasMore
      entries { name directory hash sha256 }
    }
  }
}""",
    "documents": """query($id: KnowledgeBaseId!, $paths: [String!]!) {
  findKnowledgeBase(id: $id) { documentsAt(paths: $paths) { path contentSha256 metadata syncHash } }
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
    sidecar: dict | None
    sidecar_sha256: str | None
    token: str | None
    source: str = ""
    mtime_ns: int = 0


@dataclass
class PushPlan:
    send: list
    delete_paths: list
    remote_count: int
    metadata_only: set = field(default_factory=set)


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


class Platform:
    def __init__(self, url, token, refresh=None):
        self.url, self.token, self.refresh = url, token, refresh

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
            if error.code != 401:
                raise
            # A dead token is rate-limited as an anonymous caller, so it is tried again only with a different token.
            fresh = self.refresh() if self.refresh else None
            if not fresh or fresh == self.token:
                raise PlatformError("the token has expired; issue a new one") from None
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
        except FileNotFoundError:
            return cls(root, knowledge_base_id, prefix)
        own = data["knowledge_base_id"] == knowledge_base_id and data["prefix"] == prefix
        return cls(root, knowledge_base_id, prefix, data["files"] if own else {}, foreign=not own)

    def remember(self, path, file):
        self.files.setdefault(path, {}).update(
            sha256=file.sha256, size=file.size, mtime_ns=file.mtime_ns, sidecar_sha256=file.sidecar_sha256, token=file.token)

    def save(self):
        target = os.path.join(self.root, STATE_FILE)
        with open(f"{target}.part", "w") as out:
            json.dump({"knowledge_base_id": self.knowledge_base_id, "prefix": self.prefix, "files": self.files}, out)
        os.replace(f"{target}.part", target)


def original_of(path):
    suffix = next((suffix for suffix in RESERVED if path.lower().endswith(suffix)), None)
    return path[:-len(suffix)] if suffix else None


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


def unreadable(error):
    raise error


def scan_local(root, prefix, state):
    found, files, skipped = {}, {}, []
    for directory, subdirectories, names in os.walk(root, onerror=unreadable):
        relative = os.path.relpath(directory, root)
        base = "" if relative == "." else relative.replace(os.sep, "/") + "/"
        linked = [name for name in subdirectories if os.path.islink(os.path.join(directory, name))]
        for name in names + linked:
            path = prefix + unicodedata.normalize("NFC", base + name)
            if path in found:
                skipped.append((path, "two local names differ only in Unicode normalization"))
            found.setdefault(path, os.path.join(directory, name))
    for path, source in sorted(found.items()):
        if path == prefix + STATE_FILE or path.endswith(".part"):
            continue
        original = original_of(path)
        if original is not None:
            if original not in found:
                skipped.append((path, "it has no original file"))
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
        fresh = known.get("size") == status.st_size and known.get("mtime_ns") == status.st_mtime_ns
        sha256 = known["sha256"] if fresh else file_sha256(source)
        in_sync = known.get("sha256") == sha256 and known.get("sidecar_sha256") == sidecar_sha256
        files[path] = LocalFile(sha256, status.st_size, sidecar, sidecar_sha256, known.get("token") if in_sync else None, source, status.st_mtime_ns)
    return files, skipped


def kept(path, keep):
    parts = path.split("/")
    return any("/".join(parts[:count]) in keep for count in range(1, len(parts) + 1))


def plan_push(local, platform, knowledge_base_id, prefix, delete=True, keep=frozenset()):
    paths = sorted(local)
    plan = PushPlan([], [], 0)
    settled = set()

    def beneath(directory):
        return paths[bisect_left(paths, directory):bisect_left(paths, directory[:-1] + "0")] if directory else paths

    def walk(directory):
        entries = platform.tree(knowledge_base_id, directory)
        level = next(entries)
        mine = beneath(directory)
        if all(local[path].token for path in mine) and directory_hash([(local[path].token, path) for path in mine]) == level["hash"]:
            settled.update(mine)
            return level
        for entry in entries:
            path = directory + entry["name"]
            file = local.get(path)
            if entry["directory"]:
                if delete or beneath(f"{path}/"):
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


def batches(plan, local):
    batch, size = [], 0
    for path in plan.send:
        weight = 0 if path in plan.metadata_only else local[path].size
        if batch and (len(batch) == BATCH_FILES or size + weight > BATCH_BYTES):
            yield batch
            batch, size = [], 0
        batch.append(path)
        size += weight
    if batch:
        yield batch


def put_file(url, file):
    headers = {"Content-Length": str(file.size), "Content-Type": "application/octet-stream", "User-Agent": USER_AGENT}
    try:
        with open(file.source, "rb") as content:
            urlopen(Request(url, data=content, method="PUT", headers=headers), timeout=3600).close()
    except OSError as error:
        return str(error)


def upload_input(path, file):
    upload = {"path": path, "sha256": file.sha256, "byteSize": file.size}
    return upload if file.sidecar is None else {**upload, "metadata": file.sidecar}


def send_batch(platform, knowledge_base_id, batch, local, jobs):
    uploads = platform.start_uploads(knowledge_base_id, [upload_input(path, local[path]) for path in batch])
    slots = {upload["path"]: upload for upload in uploads if not upload["unchanged"]}
    with ThreadPoolExecutor(jobs) as pool:
        problems = pool.map(lambda path: put_file(slots[path]["uploadUrl"], local[path]), slots)
        failures = {path: problem for path, problem in zip(slots, problems) if problem}
    pending = {slots[path]["id"]: path for path in slots if path not in failures}
    for attempt in range(RETRIES + 1):
        if not pending:
            break
        if attempt:
            time.sleep(RETRY_WAIT)
        errors = {error["path"]: error["message"] for error in platform.finish_uploads(knowledge_base_id, list(pending))}
        failures.update({path: message for path, message in errors.items() if RETRY_MESSAGE not in message})
        pending = {upload_id: path for upload_id, path in pending.items() if RETRY_MESSAGE in errors.get(path, "")}
    failures.update({path: "it is still being indexed" for path in pending.values()})
    sent = [path for path in batch if path not in failures]
    # A token is remembered only for what this push sent: a write in between must show up as a difference next time.
    for document in platform.documents_at(knowledge_base_id, sent):
        file = local[document["path"]]
        if document["contentSha256"] == file.sha256 and file.sidecar in (None, document["metadata"]):
            file.token = document["syncHash"]
    uploaded = [path for path in sent if path in slots]
    updated = [path for path in sent if path not in slots and local[path].sidecar is not None]
    return uploaded, updated, failures


def push(args, platform):
    if not os.path.isdir(args.dir):
        raise PlatformError(f"{args.dir} is not a directory")
    prefix = args.prefix.strip("/")
    prefix = f"{prefix}/" if prefix else ""
    state = State.load(args.dir, args.knowledge_base_id, prefix)
    local, skipped = scan_local(args.dir, prefix, state)
    for path, reason in skipped:
        print(f"skipped {path}: {reason}", file=sys.stderr)
    keep = {original_of(path) or path for path, _ in skipped}
    plan = plan_push(local, platform, args.knowledge_base_id, prefix, delete=not args.no_delete, keep=keep)
    doomed = len(plan.delete_paths)
    if 2 * doomed > plan.remote_count and not args.allow_mass_delete:
        print(f"stopped, nothing written: this push would delete {doomed} of the {plan.remote_count} documents under "
              f"{prefix or 'the knowledge base'}. Pass --allow-mass-delete if that is intended.", file=sys.stderr)
        return 3
    counts = {"uploaded": 0, "metadata updated": 0, "deleted": 0}
    failed = {}
    if args.dry_run:
        for path in plan.send:
            print(f"{'metadata' if path in plan.metadata_only else 'upload'} {path}")
        for path in plan.delete_paths:
            print(f"delete {path}")
        counts = {"uploaded": len(plan.send) - len(plan.metadata_only), "metadata updated": len(plan.metadata_only), "deleted": doomed}
    else:
        for batch in batches(plan, local):
            uploaded, updated, failures = send_batch(platform, args.knowledge_base_id, batch, local, args.jobs)
            counts["uploaded"] += len(uploaded)
            counts["metadata updated"] += len(updated)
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
    counts["unchanged"] = len(local) - counts["uploaded"] - counts["metadata updated"] - len(failed)
    counts["skipped"] = len(skipped)
    summary = ", ".join(f"{name} {count}" for name, count in counts.items()) + (f", failed {len(failed)}" if failed else "")
    print(f"dry run: {summary}" if args.dry_run else summary)
    return 1 if failed or skipped else 0


def connect():
    url = os.environ.get("PLATFORM_GRAPHQL_URL")
    knowledge_token, agent_token = os.environ.get("PLATFORM_KNOWLEDGE_TOKEN"), os.environ.get("PLATFORM_AGENT_TOKEN")
    if not url or not (knowledge_token or agent_token):
        raise PlatformError("set PLATFORM_GRAPHQL_URL and PLATFORM_KNOWLEDGE_TOKEN")
    return Platform(url, knowledge_token) if knowledge_token else Platform(url, agent_token, refresh=agent_token_from_files)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("push", help="make the knowledge base match a directory")
    command.add_argument("dir")
    command.add_argument("knowledge_base_id")
    command.add_argument("--prefix", default="", help="sync only this directory of the knowledge base")
    command.add_argument("--no-delete", action="store_true", help="keep documents that have no local file")
    command.add_argument("--allow-mass-delete", action="store_true", help="delete even more than half of the documents")
    command.add_argument("--dry-run", action="store_true", help="print what would change and write nothing")
    command.add_argument("--jobs", type=int, default=4, help="parallel transfers")
    args = parser.parse_args(argv)
    try:
        return push(args, connect())
    except (PlatformError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
````
