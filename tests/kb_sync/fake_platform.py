import base64
import hashlib
import json
import math
import re
import threading
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Our own double of the knowledge-base sync contract: field and argument names are the server's.
TYPES = {
    "Query": {"findKnowledgeBase": "KnowledgeBase"},
    "Mutation": {
        "startKnowledgeUploads": "StartKnowledgeUploadsPayload",
        "finishKnowledgeUploads": "FinishKnowledgeUploadsPayload",
        "deleteKnowledgeDocuments": "DeleteKnowledgeDocumentsPayload",
    },
    "KnowledgeBase": {"id": None, "tree": "KnowledgeTreeLevel", "documentsAt": "KnowledgeDocument"},
    "KnowledgeTreeLevel": {"hash": None, "fileCount": None, "byteSize": None, "entries": "KnowledgeTreeEntry", "endCursor": None, "hasMore": None},
    "KnowledgeTreeEntry": {"name": None, "directory": None, "hash": None, "fileCount": None, "byteSize": None, "sha256": None},
    "KnowledgeDocument": {
        "path": None, "contentSha256": None, "byteSize": None, "metadata": None, "syncHash": None, "textStamp": None,
        "downloadUrl": None, "extractedTextUrl": None,
    },
    "StartKnowledgeUploadsPayload": {"uploads": "KnowledgeUpload", "errors": None},
    "KnowledgeUpload": {"id": None, "path": None, "uploadUrl": None, "expiresAt": None, "unchanged": None},
    "FinishKnowledgeUploadsPayload": {"documents": "KnowledgeDocument", "errors": "KnowledgeUploadError"},
    "KnowledgeUploadError": {"path": None, "message": None},
    "DeleteKnowledgeDocumentsPayload": {"deletedCount": None, "more": None, "errors": None},
}
ARGUMENTS = {
    "findKnowledgeBase": {"id"},
    "tree": {"path", "withText", "first", "after"},
    "documentsAt": {"paths"},
    "startKnowledgeUploads": {"knowledgeBaseId", "files"},
    "finishKnowledgeUploads": {"knowledgeBaseId", "uploadIds"},
    "deleteKnowledgeDocuments": {"knowledgeBaseId", "paths", "pathPrefix"},
}
DEAD_AGENT_TOKEN = "Agent token is revoked or unknown. Re-source your credentials file and retry."
DEAD_TOKEN = {"errors": [{"message": "Knowledge sync token is expired or no longer valid. Issue new credentials and retry."}], "data": None}
NOT_FOUND = "Knowledge base not found"
BEING_INDEXED = "this document is being indexed, try again shortly"
RESERVED_SUFFIXES = (".meta.json", ".extracted.md")
MAX_BYTE_SIZE = 5 * 1024**3
SHA256 = re.compile(r"\A[0-9a-f]{64}\Z")
METADATA_KEY = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9_-]{0,63}\Z")
UPLOAD_URL_SECONDS = 3600
UPLOAD_ROW_SECONDS = UPLOAD_URL_SECONDS + 300
SETTLED = ("pending", "indexed", "unsupported")


class GraphQLError(Exception):
    pass


def parse(query):
    tokens = re.findall(r"\$?\w+|[{}()]", query)
    kind = tokens.pop(0)
    if tokens[0] == "(":
        del tokens[: tokens.index(")") + 1]
    return {"query": "Query", "mutation": "Mutation"}[kind], selection(tokens)


def selection(tokens):
    tokens.pop(0)
    fields = []
    while tokens[0] != "}":
        name, arguments, children = tokens.pop(0), {}, None
        if tokens[0] == "(":
            tokens.pop(0)
            while tokens[0] != ")":
                argument, variable = tokens.pop(0), tokens.pop(0)
                if not variable.startswith("$"):
                    raise GraphQLError(f"{name}({argument}:) must be given as a variable")
                arguments[argument] = variable[1:]
            tokens.pop(0)
        if tokens[0] == "{":
            children = selection(tokens)
        fields.append((name, arguments, children))
    tokens.pop(0)
    return fields


def validate(type_name, fields):
    for name, arguments, children in fields:
        if name not in TYPES[type_name]:
            raise GraphQLError(f"Field '{name}' doesn't exist on type '{type_name}'")
        for argument in arguments:
            if argument not in ARGUMENTS.get(name, ()):
                raise GraphQLError(f"Field '{name}' doesn't accept argument '{argument}'")
        child = TYPES[type_name][name]
        if (child is None) != (children is None):
            raise GraphQLError(f"Field '{name}' has the wrong selections")
        if child:
            validate(child, children)


def project(value, fields, variables):
    if value is None or fields is None:
        return value
    if isinstance(value, list):
        return [project(item, fields, variables) for item in value]
    result = {}
    for name, arguments, children in fields:
        item = value[name]
        if callable(item):
            item = item(**{argument: variables.get(variable) for argument, variable in arguments.items()})
        result[name] = project(item, children, variables)
    return result


def path_error(path, directory=False):
    if not path.strip():
        return "path is empty"
    if re.search(r"[\x00-\x1f\x7f]", path):
        return "path contains a control character"
    if "\\" in path:
        return "path contains a backslash"
    if len(path.encode()) > 1024:
        return "path is too long (max 1024 bytes)"
    if unicodedata.normalize("NFC", path) != path:
        return "path is not NFC-normalized"
    components = path.split("/")
    if "" in components:
        return "path has an empty component"
    if "." in components or ".." in components:
        return "path has a relative component"
    if any(component.isspace() for component in components):
        return "path has a whitespace-only component"
    if any(component.startswith(" ") for component in components):
        return "path has a component that starts with a space"
    if any(component.endswith((".", " ")) for component in components):
        return "path has a component that ends with a dot or space"
    suffix = next((s for s in RESERVED_SUFFIXES if path.lower().endswith(s)), None)
    if suffix and not directory:
        return f"path must not end in the reserved suffix {suffix}"
    return None


def label(path):
    return json.dumps(path, ensure_ascii=False)


def kind_of(item):
    if isinstance(item, bool):
        return "boolean"
    return {str: "string", int: "number", float: "number"}.get(type(item))


def scalar_error(item):
    if item is None:
        return "must not be null"
    if isinstance(item, str) and len(item) > 1024:
        return "has a string over 1024 characters"
    if isinstance(item, int) and not isinstance(item, bool) and abs(item) > 2**53:
        return f"must be within ±{2**53} as an integer; send larger identifiers as a string"
    if isinstance(item, float) and not math.isfinite(item):
        return "must be a finite number"
    return None if kind_of(item) else "must be a string, number, boolean or list of those"


def value_error(item):
    if not isinstance(item, list):
        return scalar_error(item)
    if len(item) > 50:
        return "has more than 50 items"
    problems = [scalar_error(member) for member in item if scalar_error(member)]
    return problems[0] if problems else "must hold values of one type" if len({kind_of(member) for member in item}) > 1 else None


def metadata_error(metadata):
    if not isinstance(metadata, dict):
        return "metadata must be a JSON object"
    if len(metadata) > 50:
        return "metadata has more than 50 keys"
    for key, item in metadata.items():
        if not METADATA_KEY.match(key):
            return f"metadata key {label(key)} must match [A-Za-z0-9_][A-Za-z0-9_-]{{0,63}}"
        if value_error(item):
            return f"metadata {label(key)} {value_error(item)}"
    return None


def file_token(document):
    return hashlib.sha256(f"{document['sha256']} {json.dumps(document['metadata'], sort_keys=True)}".encode()).hexdigest()


def directory_hash(files):
    lines = sorted((path.encode(), token.encode()) for token, path in files)
    return hashlib.sha256(b"\n".join(token + b" " + path for path, token in lines)).hexdigest()


def strict_json(body):
    """The server's parser takes neither NaN, Infinity nor a lone surrogate; json.loads takes all three."""
    def refuse(constant):
        raise ValueError(constant)

    payload = json.loads(body, parse_constant=refuse)
    json.dumps(payload, ensure_ascii=False).encode()
    return payload


class FakePlatform:
    def __init__(self):
        self.id = "kb_1"
        self.token = "agent-token"
        self.documents = {}
        self.uploads = {}
        self.started_uploads = 0
        self.requests = []
        self.rejected = 0
        self.max_page = 1000
        self.fail_puts = set()
        self.puts = 0
        self.busy_finishes = 0
        self.before_delete = None
        self.corrupt_downloads = 0
        self.garbled_puts = set()
        self.refusals = {}
        self.now = 0.0
        self.put_seconds = 0
        self.slow_puts = {}
        self.text_objects = {}
        self.before_documents = None
        self.stamps = 0
        self.redirect_to = None
        self.raw_answer = None
        self.collected = []
        self.lock = threading.RLock()
        self.server = None

    def start(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self, status, body=b""):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def body(self):
                return self.rfile.read(int(self.headers["Content-Length"]))

            def do_POST(self):
                if fake.redirect_to:
                    self.send_response(302)
                    self.send_header("Location", fake.redirect_to)
                    self.send_header("Content-Length", "0")
                    return self.end_headers()
                if fake.raw_answer is not None:
                    self.body()
                    return self.answer(200, fake.raw_answer)
                try:
                    payload = strict_json(self.body())
                except ValueError:
                    return self.answer(400, b"<!doctype html><title>400 Bad Request</title>")
                with fake.lock:
                    status, answer = fake.graphql(self.headers.get("Authorization"), payload)
                self.answer(status, json.dumps(answer).encode())

            def do_PUT(self):
                if "Content-Length" not in self.headers:
                    return self.answer(411)
                with fake.lock:
                    fake.begin_put(self.path.rsplit("/", 1)[-1])
                data = self.body()
                if len(data) < int(self.headers["Content-Length"]):
                    self.close_connection = True
                    return
                with fake.lock:
                    status = fake.put(self.path.rsplit("/", 1)[-1], data)
                if status is None:
                    self.wfile.write(b"not http\r\n\r\n")
                    self.close_connection = True
                else:
                    self.answer(status)

            def do_GET(self):
                if self.path == "/collect":
                    fake.collected.append(self.headers.get("Authorization"))
                    return self.answer(200, b"{}")
                with fake.lock:
                    body = fake.get(*self.path.strip("/").split("/"))
                self.answer(404) if body is None else self.answer(200, body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    @property
    def origin(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    @property
    def url(self):
        return f"{self.origin}/graphql"

    def add(self, path, data, metadata=None, pages=None):
        data = data.encode() if isinstance(data, str) else data
        self.documents[path] = {
            "bytes": data, "sha256": hashlib.sha256(data).hexdigest(), "metadata": metadata or {},
            "key": hashlib.sha256(path.encode() + data).hexdigest(), "stamp": None, "pages": None, "status": "indexed",
        }
        if pages:
            self.index(path, pages)

    def index(self, path, pages):
        self.stamps += 1
        self.documents[path].update(pages=pages, stamp=f"1.{self.stamps}")

    def get(self, kind, key):
        path = next((path for path, document in self.documents.items() if document["key"] == key), None)
        if path is None or kind not in ("downloads", "texts"):
            return None
        self.requests.append((kind, path))
        if kind == "texts":
            return json.dumps(self.text_objects.get(path, {"pages": self.documents[path]["pages"]})).encode()
        if self.corrupt_downloads > 0:
            self.corrupt_downloads -= 1
            return b"corrupt"
        return self.documents[path]["bytes"]

    def calls(self, name):
        return [request for request in self.requests if request == ("graphql", name)]

    def graphql(self, authorization, payload):
        if authorization != f"Bearer {self.token}":
            self.rejected += 1
            bearer = (authorization or "").removeprefix("Bearer ")
            status, message = self.refusals.get(bearer, (401, DEAD_TOKEN["errors"][0]["message"] if bearer.startswith("kst_") else DEAD_AGENT_TOKEN))
            return status, {"errors": [{"message": message}], "data": None}
        variables = payload.get("variables") or {}
        try:
            root, fields = parse(payload["query"])
            validate(root, fields)
            self.requests.extend(("graphql", name) for name, _, _ in fields)
            resolvers = {
                "findKnowledgeBase": lambda id: self.knowledge_base() if id == self.id else None,
                "startKnowledgeUploads": self.start_uploads,
                "finishKnowledgeUploads": self.finish_uploads,
                "deleteKnowledgeDocuments": self.delete_documents,
            }
            return 200, {"data": project(resolvers, fields, variables)}
        except GraphQLError as error:
            return 200, {"errors": [{"message": str(error)}], "data": None}

    def begin_put(self, upload_id):
        self.now += self.slow_puts.get(self.uploads.get(upload_id, {}).get("path"), 0)

    def put(self, upload_id, data):
        self.puts += 1
        upload = self.uploads.get(upload_id)
        if upload is None:
            return 404
        self.requests.append(("put", upload["path"]))
        if self.now - upload["started"] > UPLOAD_URL_SECONDS:
            return 403
        self.now += self.put_seconds
        if self.puts in self.garbled_puts:
            return None
        if self.puts in self.fail_puts:
            return 500
        upload["bytes"] = data
        return 200

    def knowledge_base(self):
        return {"id": self.id, "tree": self.tree, "documentsAt": self.documents_at}

    def tree(self, path=None, withText=None, first=None, after=None):
        path = path or ""
        error = path and path_error(path.removesuffix("/"), directory=True)
        if error:
            raise GraphQLError(error)
        prefix = path if not path or path.endswith("/") else f"{path}/"
        children = {}
        for document_path in self.documents:
            if document_path.startswith(prefix):
                name, nested, _ = document_path[len(prefix):].partition("/")
                children.setdefault((name.encode(), bool(nested)), []).append(document_path)
        keys = sorted(children)
        if after is not None:
            keys = [key for key in keys if key > self.cursor(after)]
        first = max(1, min(first or self.max_page, self.max_page))
        entries = [self.entry(name.decode(), directory, children[name, directory], withText) for name, directory in keys[:first]]
        beneath = [path for paths in children.values() for path in paths]
        return {
            "hash": self.hash_of(beneath, withText), "fileCount": len(beneath), "byteSize": self.size_of(beneath), "entries": entries,
            "endCursor": entries and self.encode_cursor(*keys[:first][-1]) or None, "hasMore": len(keys) > first,
        }

    def entry(self, name, directory, paths, with_text):
        document = self.documents[paths[0]]
        return {
            "name": name, "directory": directory, "fileCount": len(paths), "byteSize": self.size_of(paths),
            "hash": self.hash_of(paths, with_text) if directory else self.token_of(document, with_text),
            "sha256": None if directory else document["sha256"],
        }

    def token_of(self, document, with_text=False):
        return f"{file_token(document)}:{document['stamp'] or '-'}" if with_text else file_token(document)

    def hash_of(self, paths, with_text):
        return directory_hash([(self.token_of(self.documents[path], with_text), path) for path in paths])

    def size_of(self, paths):
        return str(sum(len(self.documents[path]["bytes"]) for path in paths))

    def encode_cursor(self, name, directory):
        return base64.urlsafe_b64encode(json.dumps([name.decode(), directory]).encode()).decode().rstrip("=")

    def cursor(self, after):
        try:
            name, directory = json.loads(base64.urlsafe_b64decode(after + "=" * (-len(after) % 4)))
            if not isinstance(name, str) or "\0" in name or not isinstance(directory, bool):
                raise ValueError
            return name.encode(), directory
        except ValueError:
            raise GraphQLError("after is not a cursor this field returned") from None

    def documents_at(self, paths=None):
        if not 1 <= len(paths) <= 500:
            raise GraphQLError("paths must hold 1 to 500 paths")
        if any("\0" in path for path in paths):
            raise GraphQLError("path contains a NUL byte")
        hook, self.before_documents = self.before_documents, None
        if hook:
            hook()
        return [self.document(path) for path in sorted(set(paths) & set(self.documents), key=str.encode)]

    def document(self, path):
        document = self.documents[path]
        return {
            "path": path, "contentSha256": document["sha256"], "byteSize": str(len(document["bytes"])), "metadata": document["metadata"],
            "syncHash": file_token(document), "textStamp": document["stamp"], "downloadUrl": f"{self.origin}/downloads/{document['key']}",
            "extractedTextUrl": f"{self.origin}/texts/{document['key']}" if document["stamp"] else None,
        }

    def start_uploads(self, knowledgeBaseId=None, files=None):
        if knowledgeBaseId != self.id:
            return {"uploads": None, "errors": [NOT_FOUND]}
        errors = self.start_errors(files)
        if errors:
            return {"uploads": None, "errors": errors}
        uploads = []
        for file in files:
            current = self.documents.get(file["path"])
            if current and current["sha256"] == file["sha256"] and current["status"] in SETTLED:
                if file.get("metadata") is not None:
                    current["metadata"] = file["metadata"]
                uploads.append({"id": None, "path": file["path"], "uploadUrl": None, "expiresAt": None, "unchanged": True})
                continue
            self.started_uploads += 1
            upload_id = f"kup_{self.started_uploads}"
            self.uploads[upload_id] = {**file, "bytes": None, "started": self.now}
            uploads.append({
                "id": upload_id, "path": file["path"], "uploadUrl": f"{self.origin}/uploads/{upload_id}",
                "expiresAt": "2026-12-11T13:00:00Z", "unchanged": False,
            })
        return {"uploads": uploads, "errors": []}

    def start_errors(self, files):
        if not 1 <= len(files) <= 500:
            return ["List 1 to 500 files"]
        errors = []
        for file in files:
            name = label(file["path"])
            problem = path_error(file["path"])
            if problem:
                errors.append(f"{name}: {problem}")
            if not SHA256.match(str(file["sha256"])):
                errors.append(f"{name}: sha256 must be 64 lowercase hex characters")
            if not isinstance(file["byteSize"], int) or not 1 <= file["byteSize"] <= MAX_BYTE_SIZE:
                errors.append(f"{name}: byte_size must be 1 to {MAX_BYTE_SIZE} bytes")
            if file.get("metadata") is not None and metadata_error(file["metadata"]):
                errors.append(f"{name}: {metadata_error(file['metadata'])}")
        paths = [file["path"] for file in files]
        errors += [f"{label(path)} is listed more than once" for path in dict.fromkeys(paths) if paths.count(path) > 1]
        return errors

    def finish_uploads(self, knowledgeBaseId=None, uploadIds=None):
        def failure(message):
            return {"documents": [], "errors": [{"path": None, "message": message}]}

        if knowledgeBaseId != self.id:
            return failure(NOT_FOUND)
        if not 1 <= len(uploadIds) <= 500:
            return failure("List 1 to 500 uploads")
        if len(set(uploadIds)) != len(uploadIds):
            return failure("An upload is listed more than once")
        self.uploads = {upload_id: upload for upload_id, upload in self.uploads.items() if self.now - upload["started"] <= UPLOAD_ROW_SECONDS}
        if any(upload_id not in self.uploads for upload_id in uploadIds):
            return failure("Upload not found")
        documents, errors = [], []
        for upload_id in uploadIds:
            upload = self.uploads[upload_id]
            message = self.finish_error(upload)
            if message:
                errors.append({"path": upload["path"], "message": message})
                continue
            kept = self.documents.get(upload["path"], {}).get("metadata", {})
            self.add(upload["path"], upload["bytes"], kept if upload.get("metadata") is None else upload["metadata"])
            del self.uploads[upload_id]
            documents.append(self.document(upload["path"]))
        return {"documents": documents, "errors": errors}

    def finish_error(self, upload):
        if self.busy_finishes > 0:
            self.busy_finishes -= 1
            return BEING_INDEXED
        if upload["bytes"] is None:
            return "nothing has been uploaded"
        if len(upload["bytes"]) != upload["byteSize"]:
            return f"uploaded {len(upload['bytes'])} bytes but declared {upload['byteSize']}"
        return None

    def delete_documents(self, knowledgeBaseId=None, paths=None, pathPrefix=None):
        def failure(message):
            return {"deletedCount": None, "more": None, "errors": [message]}

        if knowledgeBaseId != self.id:
            return failure(NOT_FOUND)
        if (paths is None) == (pathPrefix is None):
            return failure("Pass paths or path_prefix, not both" if paths else "Pass paths or path_prefix")
        hook, self.before_delete = self.before_delete, None
        if hook:
            hook()
        if paths is None:
            listed = sorted(path for path in self.documents if path.startswith(pathPrefix))
            paths, more = listed[:1000], len(listed) > 1000
        else:
            if not 1 <= len(paths) <= 500:
                return failure("List 1 to 500 paths")
            errors = [f"{path}: {path_error(path)}" for path in paths if path_error(path)]
            if errors:
                return {"deletedCount": None, "more": None, "errors": errors}
            more = False
        deleted = [self.documents.pop(path) for path in paths if path in self.documents]
        return {"deletedCount": len(deleted), "more": more, "errors": []}
