import hashlib
import json
import os
import unicodedata
from pathlib import Path

import kb_sync
import pytest
from fake_platform import FakePlatform

TREE_READ = [("graphql", "findKnowledgeBase")]
MUTATIONS = {"startKnowledgeUploads", "finishKnowledgeUploads", "deleteKnowledgeDocuments"}


@pytest.fixture
def platform(monkeypatch, tmp_path):
    fake = FakePlatform().start()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PLATFORM_GRAPHQL_URL", fake.url)
    monkeypatch.setenv("PLATFORM_AGENT_TOKEN", fake.token)
    for name in ("PLATFORM_KNOWLEDGE_TOKEN", "PLATFORM_SESSION_ID", "PLATFORM_PROFILE_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)
    yield fake
    fake.stop()


@pytest.fixture
def mirror(tmp_path):
    directory = tmp_path / "mirror"
    directory.mkdir()
    return directory


def write(directory, files):
    for name, content in files.items():
        target = directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode() if isinstance(content, str) else json.dumps(content).encode())


def push(platform, directory, *options):
    return kb_sync.main(["push", str(directory), platform.id, *options])


def snapshot(platform):
    return {path: (document["bytes"], document["metadata"]) for path, document in platform.documents.items()}


def wrote(platform, since=0):
    return [request for request in platform.requests[since:] if request[0] == "put" or request[1] in MUTATIONS]


def test_directory_hash_matches_the_platform_vectors():
    for vector in json.loads((Path(__file__).parent / "tree_vectors.json").read_text()):
        files = [tuple(file) for file in vector["files"]]
        assert kb_sync.directory_hash(files) == vector["hash"], files
        assert kb_sync.directory_hash(files[::-1]) == vector["hash"], files


def test_operations_are_fixed_documents():
    for name, document in kb_sync.OPERATIONS.items():
        assert document.startswith(("query", "mutation")), name


def test_push_uploads_files_with_sidecar_metadata(platform, mirror, capsys):
    write(mirror, {
        "a.txt": "alpha", "a.txt.meta.json": {"lender": "Chase", "year": 2026}, "dir/b.txt": "beta",
        "dir/b.txt.extracted.md": "text", "c.part": "half",
    })

    assert push(platform, mirror) == 0

    assert snapshot(platform) == {"a.txt": (b"alpha", {"lender": "Chase", "year": 2026}), "dir/b.txt": (b"beta", {})}
    assert capsys.readouterr().out.splitlines()[-1] == "uploaded 2, metadata updated 0, deleted 0, unchanged 0, skipped 0"
    assert (mirror / ".kb-sync.json").exists()


def test_push_under_a_prefix_touches_nothing_outside_it(platform, mirror):
    platform.add("other/keep.txt", "kept")
    platform.add("docs/gone.txt", "gone")
    platform.add("docs/same.txt", "same")
    platform.add("docs/also.txt", "also")
    write(mirror, {"same.txt": "same", "also.txt": "also", "new.txt": "new"})

    assert push(platform, mirror, "--prefix", "docs") == 0

    assert sorted(platform.documents) == ["docs/also.txt", "docs/new.txt", "docs/same.txt", "other/keep.txt"]


def test_second_push_is_one_request(platform, mirror, capsys):
    write(mirror, {"a.txt": "alpha", "a.txt.meta.json": {"k": "v"}, "dir/b.txt": "beta"})
    assert push(platform, mirror) == 0
    before = len(platform.requests)

    assert push(platform, mirror) == 0

    assert platform.requests[before:] == TREE_READ
    assert capsys.readouterr().out.splitlines()[-1] == "uploaded 0, metadata updated 0, deleted 0, unchanged 2, skipped 0"


def test_changed_sidecar_sends_metadata_without_bytes(platform, mirror, capsys):
    write(mirror, {"a.txt": "alpha", "a.txt.meta.json": {"k": "v"}, "b.txt": "beta"})
    assert push(platform, mirror) == 0
    puts = platform.puts

    write(mirror, {"a.txt.meta.json": {"k": "w"}})
    assert push(platform, mirror) == 0
    assert platform.documents["a.txt"]["metadata"] == {"k": "w"}
    assert capsys.readouterr().out.splitlines()[-1] == "uploaded 0, metadata updated 1, deleted 0, unchanged 1, skipped 0"

    write(mirror, {"a.txt.meta.json": {}})
    assert push(platform, mirror) == 0
    assert platform.documents["a.txt"]["metadata"] == {}

    write(mirror, {"a.txt.meta.json": {"k": "x"}})
    assert push(platform, mirror) == 0
    (mirror / "a.txt.meta.json").unlink()
    before = len(platform.requests)
    assert push(platform, mirror) == 0
    assert platform.documents["a.txt"]["metadata"] == {"k": "x"}
    assert wrote(platform, before) == []

    before = len(platform.requests)
    assert push(platform, mirror) == 0
    assert platform.requests[before:] == TREE_READ
    assert platform.puts == puts


def test_push_deletes_paths_missing_locally(platform, mirror, capsys):
    write(mirror, {"a.txt": "alpha", "b.txt": "beta", "dir/c.txt": "gamma", "dir/sub/d.txt": "delta", "e.txt": "epsilon"})
    assert push(platform, mirror) == 0
    (mirror / "b.txt").unlink()
    (mirror / "dir/sub/d.txt").unlink()

    assert push(platform, mirror) == 0

    assert sorted(platform.documents) == ["a.txt", "dir/c.txt", "e.txt"]
    assert capsys.readouterr().out.splitlines()[-1] == "uploaded 0, metadata updated 0, deleted 2, unchanged 3, skipped 0"


def test_no_delete_keeps_them(platform, mirror):
    platform.add("gone.txt", "gone")
    platform.add("old/gone.txt", "gone")
    write(mirror, {"a.txt": "alpha"})

    assert push(platform, mirror, "--no-delete") == 0

    assert sorted(platform.documents) == ["a.txt", "gone.txt", "old/gone.txt"]
    assert platform.calls("deleteKnowledgeDocuments") == []


def test_guard_stops_before_any_write(platform, mirror, tmp_path, capsys):
    for name in ("a.txt", "b.txt", "dir/c.txt", "dir/d.txt"):
        platform.add(name, name)
    write(mirror, {"a.txt": "a.txt", "new.txt": "new"})
    before = snapshot(platform)

    assert push(platform, mirror) == 3
    assert snapshot(platform) == before and wrote(platform) == []
    message = capsys.readouterr().err
    assert "3 of the 4" in message and "--allow-mass-delete" in message

    empty = tmp_path / "empty"
    empty.mkdir()
    assert push(platform, empty) == 3
    assert snapshot(platform) == before and wrote(platform) == []

    assert push(platform, mirror, "--allow-mass-delete") == 0
    assert sorted(platform.documents) == ["a.txt", "new.txt"]

    platform.documents.clear()
    before = len(platform.requests)
    assert push(platform, empty) == 0
    assert platform.requests[before:] == TREE_READ


def test_unpushable_files_are_skipped_and_reported(platform, tmp_path, capsys):
    def symlink(directory):
        (directory / "link.txt").symlink_to(directory / "ok.txt")

    cases = {
        "empty.txt": lambda directory: write(directory, {"empty.txt": ""}),
        "x.meta.json": lambda directory: write(directory, {"x.meta.json": {"k": "v"}}),
        "listed.txt": lambda directory: write(directory, {"listed.txt": "listed", "listed.txt.meta.json": ["k"]}),
        "link.txt": symlink,
        "back\\slash.txt": lambda directory: write(directory, {"back\\slash.txt": "slash"}),
    }
    for number, (name, arrange) in enumerate(cases.items()):
        directory = tmp_path / f"case{number}"
        write(directory, {"ok.txt": "ok"})
        arrange(directory)
        platform.documents.clear()
        platform.add("empty.txt", "remote copy")
        platform.add("ok.txt", "ok")

        assert push(platform, directory) == 1, name

        captured = capsys.readouterr()
        assert name in captured.err, name
        kept = name == "empty.txt"
        assert captured.out.splitlines()[-1] == f"uploaded 0, metadata updated 0, deleted {0 if kept else 1}, unchanged 1, skipped 1", name
        assert snapshot(platform) == {"ok.txt": (b"ok", {}), **({"empty.txt": (b"remote copy", {})} if kept else {})}, name


def test_nfd_names_are_pushed_as_nfc(platform, mirror):
    composed = "café/résumé.txt"
    write(mirror, {unicodedata.normalize("NFD", composed): "text", unicodedata.normalize("NFD", composed) + ".meta.json": {"k": "v"}})

    assert push(platform, mirror) == 0
    assert snapshot(platform) == {composed: (b"text", {"k": "v"})}

    before = len(platform.requests)
    assert push(platform, mirror) == 0
    assert platform.requests[before:] == TREE_READ


def test_interrupted_push_resumes(platform, mirror, capsys):
    platform.add("old.txt", "old")
    files = {f"f{number}.txt": f"content {number}" for number in range(5)}
    write(mirror, {**files, "f0.txt.meta.json": {"k": "v"}})
    platform.fail_puts = {3}

    assert push(platform, mirror, "--allow-mass-delete", "--jobs", "2") == 1

    assert "old.txt" in platform.documents and platform.calls("deleteKnowledgeDocuments") == []
    missing = set(files) - set(platform.documents)
    assert len(missing) == 1
    assert next(iter(missing)) in capsys.readouterr().err

    before = len(platform.requests)
    assert push(platform, mirror, "--allow-mass-delete") == 0
    assert [request for request in platform.requests[before:] if request[0] == "put"] == [("put", name) for name in missing]
    assert sorted(platform.documents) == sorted(files)
    assert platform.documents["f0.txt"]["metadata"] == {"k": "v"}

    before = len(platform.requests)
    assert push(platform, mirror) == 0
    assert platform.requests[before:] == TREE_READ


def test_a_document_written_meanwhile_survives(platform, mirror):
    platform.add("keep.txt", "keep")
    platform.add("also.txt", "also")
    platform.add("gone.txt", "gone")
    write(mirror, {"keep.txt": "keep", "also.txt": "also"})
    platform.before_delete = lambda: platform.add("written-meanwhile.txt", "new")

    assert push(platform, mirror) == 0

    assert sorted(platform.documents) == ["also.txt", "keep.txt", "written-meanwhile.txt"]


def test_more_than_500_files_go_in_batches(platform, mirror):
    write(mirror, {f"f{number:03}.txt": "x" for number in range(501)})

    assert push(platform, mirror, "--jobs", "8") == 0

    assert len(platform.calls("startKnowledgeUploads")) == 2
    assert len(platform.documents) == 501

    before = len(platform.requests)
    assert push(platform, mirror) == 0
    assert platform.requests[before:] == TREE_READ


def test_a_large_directory_is_read_page_by_page(platform, mirror):
    platform.max_page = 2
    for number in range(5):
        platform.add(f"f{number}.txt", f"content {number}")
        platform.add(f"gone/g{number}.txt", "gone")
    write(mirror, {f"f{number}.txt": f"content {number}" for number in range(5)})
    write(mirror, {"f2.txt": "changed", "new.txt": "new"})

    assert push(platform, mirror) == 0

    assert sorted(platform.documents) == ["f0.txt", "f1.txt", "f2.txt", "f3.txt", "f4.txt", "new.txt"]
    assert platform.documents["f2.txt"]["bytes"] == b"changed"
    assert [request for request in platform.requests if request[0] == "put"] in ([("put", "f2.txt"), ("put", "new.txt")], [("put", "new.txt"), ("put", "f2.txt")])


def test_dry_run_writes_nothing(platform, mirror, capsys):
    platform.add("a.txt", "alpha")
    platform.add("b.txt", "beta")
    platform.add("gone.txt", "gone")
    write(mirror, {"a.txt": "alpha", "b.txt": "beta", "b.txt.meta.json": {"k": "v"}, "new.txt": "new"})
    before = snapshot(platform)

    assert push(platform, mirror, "--dry-run") == 0

    assert snapshot(platform) == before and wrote(platform) == []
    assert not (mirror / ".kb-sync.json").exists()
    lines = capsys.readouterr().out.splitlines()
    assert lines[:-1] == ["metadata b.txt", "upload new.txt", "delete gone.txt"]
    assert lines[-1] == "dry run: uploaded 1, metadata updated 1, deleted 1, unchanged 1, skipped 0"


def test_a_state_file_for_another_knowledge_base_is_ignored(platform, mirror):
    write(mirror, {"a.txt": "alpha"})
    digest = hashlib.sha256(b"alpha").hexdigest()
    stat = os.stat(mirror / "a.txt")
    entry = {"sha256": digest, "size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "sidecar_sha256": None, "token": "stale"}
    write(mirror, {".kb-sync.json": {"knowledge_base_id": "kb_other", "prefix": "", "files": {"a.txt": entry}}})

    assert push(platform, mirror) == 0

    assert snapshot(platform) == {"a.txt": (b"alpha", {})}
    assert json.loads((mirror / ".kb-sync.json").read_text())["knowledge_base_id"] == platform.id


def test_a_file_being_indexed_is_finished_again(platform, mirror, monkeypatch):
    monkeypatch.setattr(kb_sync, "RETRY_WAIT", 0)
    write(mirror, {"a.txt": "alpha", "b.txt": "beta"})
    platform.busy_finishes = 3

    assert push(platform, mirror) == 0

    assert sorted(platform.documents) == ["a.txt", "b.txt"]
    assert len(platform.calls("startKnowledgeUploads")) == 1 and platform.puts == 2


def test_a_dead_token_is_reported_or_replaced(platform, mirror, monkeypatch, capsys):
    write(mirror, {"a.txt": "alpha"})
    monkeypatch.setenv("PLATFORM_KNOWLEDGE_TOKEN", "kst_dead")

    assert push(platform, mirror) == 1
    assert "the token has expired; issue a new one" in capsys.readouterr().err
    assert platform.rejected == 1 and platform.documents == {}

    monkeypatch.delenv("PLATFORM_KNOWLEDGE_TOKEN")
    monkeypatch.setenv("PLATFORM_AGENT_TOKEN", "stale")
    (Path(os.environ["HOME"]) / ".env").write_text(f"export PLATFORM_AGENT_TOKEN={platform.token}\n")

    assert push(platform, mirror) == 0
    assert platform.rejected == 2 and sorted(platform.documents) == ["a.txt"]
