import ast
import hashlib
import json
import os
import re
import unicodedata
from pathlib import Path

import kb_sync
import pytest

TREE_READ = [("graphql", "findKnowledgeBase")]
MUTATIONS = {"startKnowledgeUploads", "finishKnowledgeUploads", "deleteKnowledgeDocuments"}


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
    assert capsys.readouterr().out.splitlines()[-1] == "uploaded 2, metadata sent 0, deleted 0, unchanged 0, skipped 0"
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
    assert capsys.readouterr().out.splitlines()[-1] == "uploaded 0, metadata sent 0, deleted 0, unchanged 2, skipped 0"


def test_changed_sidecar_sends_metadata_without_bytes(platform, mirror, capsys):
    write(mirror, {"a.txt": "alpha", "a.txt.meta.json": {"k": "v"}, "b.txt": "beta"})
    assert push(platform, mirror) == 0
    puts = platform.puts

    write(mirror, {"a.txt.meta.json": {"k": "w"}})
    assert push(platform, mirror) == 0
    assert platform.documents["a.txt"]["metadata"] == {"k": "w"}
    assert capsys.readouterr().out.splitlines()[-1] == "uploaded 0, metadata sent 1, deleted 0, unchanged 1, skipped 0"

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
    assert capsys.readouterr().out.splitlines()[-1] == "uploaded 0, metadata sent 0, deleted 2, unchanged 3, skipped 0"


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


def test_a_local_file_that_is_not_pushed_protects_its_remote_document(platform, tmp_path, capsys):
    def symlink(directory):
        (directory / "link.txt").symlink_to(directory / "ok.txt")

    def linked_directory(directory):
        write(directory.parent / "elsewhere", {"deep/x.txt": "x"})
        (directory / "linked").symlink_to(directory.parent / "elsewhere", target_is_directory=True)

    cases = [
        ("empty.txt", lambda directory: write(directory, {"empty.txt": ""}), "empty.txt", 1),
        ("x.meta.json", lambda directory: write(directory, {"x.meta.json": {"k": "v"}}), "x", 1),
        ("x.txt.extracted.md", lambda directory: write(directory, {"x.txt.extracted.md": "text"}), "x.txt", 1),
        ("listed.txt", lambda directory: write(directory, {"listed.txt": "listed", "listed.txt.meta.json": ["k"]}), "listed.txt", 1),
        ("link.txt", symlink, "link.txt", 1),
        ("linked", linked_directory, "linked/deep/x.txt", 1),
        ("back\\slash.txt", lambda directory: write(directory, {"back\\slash.txt": "slash"}), "back\\slash.txt", 1),
        ("ok.txt.META.JSON", lambda directory: write(directory, {"ok.txt.META.JSON": {"k": "v"}}), "ok.txt.META.JSON", 1),
        (None, lambda directory: write(directory, {"c.part": "half"}), "c.part", 0),
        (None, lambda directory: write(directory, {"sub/.kb-sync.json": "{}"}), "sub/.kb-sync.json", 0),
        (None, lambda directory: None, ".kb-sync.json", 0),
        (None, lambda directory: None, "never/pulled.part", 0),
    ]
    for number, (name, arrange, protected, skipped) in enumerate(cases):
        directory = tmp_path / f"case{number}"
        write(directory, {"ok.txt": "ok"})
        arrange(directory)
        platform.documents.clear()
        platform.add(protected, "remote copy")
        platform.add("gone.txt", "gone")
        platform.add("ok.txt", "ok")

        assert push(platform, directory) == skipped, protected

        captured = capsys.readouterr()
        assert name is None or f"skipped {name}: " in captured.err, protected
        assert captured.out.splitlines()[-1] == f"uploaded 0, metadata sent 0, deleted 1, unchanged 1, skipped {skipped}", protected
        assert snapshot(platform) == {"ok.txt": (b"ok", {}), protected: (b"remote copy", {})}, protected


def test_two_local_names_that_collide_after_normalization_protect_the_document(platform, mirror, monkeypatch, capsys):
    write(mirror, {"ok.txt": "ok", "one": "first spelling", "two": "second spelling"})
    names = {"one": "café.txt", "two": "café.txt"}
    walk = kb_sync.walk_local
    monkeypatch.setattr(kb_sync, "walk_local", lambda root, prefix: ((names.get(path, path), source) for path, source in walk(root, prefix)))
    platform.add("café.txt", "remote copy")
    platform.add("ok.txt", "ok")

    assert push(platform, mirror) == 1

    assert "skipped café.txt: " in capsys.readouterr().err
    assert snapshot(platform) == {"ok.txt": (b"ok", {}), "café.txt": (b"remote copy", {})}


def test_an_unreadable_directory_stops_the_push(platform, mirror, capsys):
    write(mirror, {"ok.txt": "ok", "locked/x.txt": "x"})
    platform.add("locked/x.txt", "x")
    (mirror / "locked").chmod(0)
    try:
        assert push(platform, mirror) == 1
    finally:
        (mirror / "locked").chmod(0o755)

    assert "locked" in capsys.readouterr().err and platform.requests == []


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
    assert sorted(platform.documents) == sorted([*files, "old.txt"]) and "not pulled, left alone: 1 documents" in capsys.readouterr().err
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
    assert lines[-1] == "dry run: uploaded 1, metadata sent 1, deleted 1, unchanged 1, skipped 0"


def test_push_refuses_a_directory_that_mirrors_something_else(platform, tmp_path, capsys):
    cases = [
        ({"knowledge_base_id": "kb_other", "prefix": ""}, "", (), "this directory mirrors kb_other at its root"),
        ({"knowledge_base_id": "kb_1", "prefix": "docs/"}, "", ("--prefix", "other"), "this directory mirrors kb_1 at docs/"),
        ({"knowledge_base_id": "kb_1", "prefix": ""}, "docs", ("--prefix", "docs"), "which mirrors this knowledge base; push that directory, or pull into this one first"),
    ]
    for number, (state, pushed, options, message) in enumerate(cases):
        directory = tmp_path / f"case{number}"
        write(directory, {"docs/a.txt": "alpha", ".kb-sync.json": {**state, "files": {}}})
        platform.add("docs/unpulled.txt", "never fetched")
        stored, before = (directory / ".kb-sync.json").read_bytes(), len(platform.requests)

        for flags in ((), ("--dry-run",), ("--allow-mass-delete",)):
            assert push(platform, directory / pushed, *options, *flags) == 1, message

            assert message in capsys.readouterr().err, message
            assert platform.requests[before:] == [] and (directory / ".kb-sync.json").read_bytes() == stored, message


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


def test_a_file_the_platform_rejects_is_named(platform, mirror, capsys):
    write(mirror, {"good.txt": "good", "bad.txt": "bad", "bad.txt.meta.json": {"not a key": "v"}})

    assert push(platform, mirror) == 1

    assert '"bad.txt": metadata key "not a key" must match' in capsys.readouterr().err
    assert platform.documents == {}


def test_a_sidecar_the_server_cannot_parse_is_skipped_and_named(platform, mirror, capsys):
    for number, sidecar in enumerate(('{"k": NaN}', '{"k": [1, -Infinity]}', '{"k": 1e999}', '{"k": "\\ud800"}')):
        write(mirror, {"good.txt": f"good {number}", "bad.txt": "bad", "bad.txt.meta.json": sidecar})

        assert push(platform, mirror) == 1, sidecar

        captured = capsys.readouterr()
        assert "skipped bad.txt: its .meta.json file is not a JSON object" in captured.err, sidecar
        assert captured.out.splitlines()[-1] == "uploaded 1, metadata sent 0, deleted 0, unchanged 0, skipped 1", sidecar
        assert sorted(platform.documents) == ["good.txt"], sidecar


def test_the_block_runs_on_python_3_9():
    source = Path(kb_sync.__file__).read_text()
    tree = ast.parse(source, feature_version=(3, 9))

    unions = [node.lineno for node in ast.walk(tree) if isinstance(node, ast.AnnAssign) and any(isinstance(part, ast.BinOp) for part in ast.walk(node.annotation))]
    assert unions == []
    assert not re.search(r"\.remove(prefix|suffix)\(|\bmatch \w+:|strict=|\bpairwise\b", source)


def test_the_usage_text_lists_every_flag():
    flags = set(re.findall(r'add_argument\("(--[a-z-]+)"', Path(kb_sync.__file__).read_text()))

    assert flags and all(flag in kb_sync.__doc__ for flag in flags)


def test_a_batch_older_than_half_an_hour_is_finished_and_the_rest_started_again(platform, mirror, monkeypatch):
    monkeypatch.setattr(kb_sync, "clock", lambda: platform.now)
    platform.put_seconds = 20 * 60
    files = {f"f{number}.txt": f"content {number}" for number in range(5)}
    write(mirror, files)

    assert push(platform, mirror, "--jobs", "1") == 0

    assert sorted(platform.documents) == sorted(files)
    assert sorted(path for kind, path in platform.requests if kind == "put") == sorted(files)
    assert len(platform.calls("startKnowledgeUploads")) == 3


def test_a_document_whose_indexing_failed_is_uploaded_again(platform, mirror, capsys):
    platform.add("a.txt", "alpha")
    platform.documents["a.txt"]["status"] = "failed"
    write(mirror, {"a.txt": "alpha", "a.txt.meta.json": {"k": "v"}})

    assert push(platform, mirror) == 0

    assert platform.puts == 1 and platform.documents["a.txt"]["status"] == "indexed"
    assert capsys.readouterr().out.splitlines()[-1] == "uploaded 1, metadata sent 0, deleted 0, unchanged 0, skipped 0"


def test_push_stops_at_a_state_file_it_cannot_read(platform, mirror, capsys):
    write(mirror, {"a.txt": "alpha"})
    platform.add("unpulled.txt", "never fetched")
    for content in ("", "{not json", "[]", '{"files": 3}'):
        (mirror / ".kb-sync.json").write_text(content)
        before = len(platform.requests)

        assert push(platform, mirror) == 1, content

        assert ".kb-sync.json cannot be read" in capsys.readouterr().err and platform.requests[before:] == [], content
        assert (mirror / ".kb-sync.json").read_text() == content


def test_the_token_goes_to_no_other_host_and_over_no_plain_connection(platform, mirror, monkeypatch, capsys):
    write(mirror, {"a.txt": "alpha"})
    platform.redirect_to = f"{platform.origin}/collect"

    assert push(platform, mirror) == 1

    assert platform.collected == [] and capsys.readouterr().err == "error: HTTP Error 302: Found\n"
    platform.redirect_to = None
    for url in ("http://192.0.2.1:9/graphql", "ftp://localhost/graphql", "graphql"):
        monkeypatch.setenv("PLATFORM_GRAPHQL_URL", url)
        assert push(platform, mirror) == 1, url
        assert capsys.readouterr().err == "error: PLATFORM_GRAPHQL_URL must be https\n", url
    assert platform.requests == []


def test_answers_and_files_the_tool_cannot_read_are_one_line_errors(platform, mirror, monkeypatch, capsys):
    write(mirror, {"a.txt": "alpha"})
    for answer, message in ((b"<html>challenge</html>", "error: the server did not answer with JSON\n"), (b'{"ok": true}', "error: the server's answer has no data\n"), (b"[]", "error: the server's answer has no data\n")):
        platform.raw_answer = answer
        assert push(platform, mirror) == 1, answer
        assert capsys.readouterr().err == message, answer
    platform.raw_answer = None
    (Path(os.environ["HOME"]) / ".env").write_text("NOTE='it's broken\nOTHER=\"two\nlines\"\nexport PLATFORM_AGENT_TOKEN=agent-token\n")
    monkeypatch.setenv("PLATFORM_AGENT_TOKEN", "stale")
    assert push(platform, mirror) == 0


def test_a_presigned_link_is_never_printed():
    def fail():
        raise kb_sync.HTTPException("URL can't contain control characters. '/key name?X-Amz-Signature=SECRETSIG&X-Amz-Date=1' (found at least ' ')")

    assert kb_sync.attempt(fail) == "URL can't contain control characters. '/key name' (found at least ' ')"


def test_push_ignores_tool_and_system_files(platform, mirror, capsys):
    write(mirror, {"a.txt": "alpha", ".hidden": "kept as today", ".git/config": "[core]", "sub/.git/HEAD": "ref", ".DS_Store": "x", "sub/.DS_Store": "x", "half.part": "x"})
    for path in (".git/config", "sub/.DS_Store", "half.part", "gone.txt"):
        platform.add(path, "remote copy")

    assert push(platform, mirror) == 0

    captured = capsys.readouterr()
    assert captured.err == "ignored: 5\n" and captured.out.splitlines()[-1] == "uploaded 2, metadata sent 0, deleted 1, unchanged 0, skipped 0"
    assert sorted(platform.documents) == [".git/config", ".hidden", "a.txt", "half.part", "sub/.DS_Store"]
    assert platform.documents[".git/config"]["bytes"] == b"remote copy"


def test_the_state_file_is_written_at_most_every_thirty_seconds(platform, mirror, monkeypatch):
    saves, now = [], [0.0]
    save = kb_sync.write_file
    monkeypatch.setattr(kb_sync, "write_file", lambda target, data: (saves.append(target) if target.endswith(".kb-sync.json") else None, save(target, data))[1])
    monkeypatch.setattr(kb_sync, "clock", lambda: now[0])
    monkeypatch.setattr(kb_sync, "BATCH_FILES", 2)
    monkeypatch.setattr(kb_sync, "PULL_BATCH_FILES", 2)
    write(mirror, {f"{number}.txt": f"file {number}" for number in range(9)})

    assert push(platform, mirror) == 0
    assert len(saves) == 1 and json.loads((mirror / ".kb-sync.json").read_text())["files"].keys() == {f"{number}.txt" for number in range(9)}

    other = mirror.parent / "other"
    assert kb_sync.main(["pull", platform.id, str(other)]) == 0
    assert len(saves) == 3

    fetch_one = kb_sync.fetch_one

    def slow(*arguments):
        now[0] += 20
        return fetch_one(*arguments)

    monkeypatch.setattr(kb_sync, "fetch_one", slow)
    assert kb_sync.main(["pull", platform.id, str(mirror.parent / "third"), "--jobs", "1"]) == 0
    assert len(saves) == 3 + 1 + 5


def test_a_refused_agent_token_is_read_again_or_reported_in_the_server_words(platform, mirror, monkeypatch, capsys):
    write(mirror, {"a.txt": "alpha"})
    monkeypatch.setenv("PLATFORM_AGENT_TOKEN", "stale")

    assert push(platform, mirror) == 1
    assert "Agent token is revoked or unknown" in capsys.readouterr().err

    platform.refusals["chat"] = (403, "This token belongs to a chat. Re-source your credentials file and retry.")
    monkeypatch.setenv("PLATFORM_AGENT_TOKEN", "chat")
    assert push(platform, mirror) == 1
    assert "belongs to a chat" in capsys.readouterr().err

    (Path(os.environ["HOME"]) / ".env").write_text(f"export PLATFORM_AGENT_TOKEN={platform.token}\n")
    assert push(platform, mirror) == 0
    assert sorted(platform.documents) == ["a.txt"]


def test_jobs_below_one_is_an_argument_error(platform, mirror):
    for command in (["push", str(mirror), platform.id], ["pull", platform.id, str(mirror)]):
        with pytest.raises(SystemExit) as stopped:
            kb_sync.main([*command, "--jobs", "0"])
        assert stopped.value.code == 2 and platform.requests == []


def test_a_broken_transfer_is_reported_for_its_file_and_stops_the_deletes(platform, mirror, capsys):
    platform.add("keep.txt", "keep")
    platform.add("gone.txt", "gone")
    write(mirror, {"keep.txt": "keep", "a.txt": "alpha", "b.txt": "beta"})
    platform.garbled_puts = {1}

    assert push(platform, mirror, "--jobs", "1") == 1

    assert "failed a.txt: " in capsys.readouterr().err
    assert sorted(platform.documents) == ["b.txt", "gone.txt", "keep.txt"]


def test_an_upload_too_slow_for_the_server_is_given_up_and_the_rest_are_kept(platform, mirror, monkeypatch, capsys):
    monkeypatch.setattr(kb_sync, "clock", lambda: platform.now)
    platform.slow_puts = {"big.bin": 56 * 60}
    write(mirror, {"a.txt": "alpha", "z.txt": "omega"})
    (mirror / "big.bin").write_bytes(b"x" * (8 * 1024 * 1024))

    for _ in range(2):
        assert push(platform, mirror, "--jobs", "1") == 1

        assert "failed big.bin: too slow to upload within the server's 65-minute window" in capsys.readouterr().err
        assert sorted(platform.documents) == ["a.txt", "z.txt"]


def test_names_windows_cannot_hold(monkeypatch):
    monkeypatch.setattr(kb_sync, "WINDOWS", True)
    assert all(kb_sync.unsafe_name(f"a{character}b") for character in '<>"|?*')


def test_urls_the_tool_opens_are_https_or_local():
    for url in ("file:///etc/hosts", "http://example.com/x", "ftp://example.com/x", "/etc/hosts"):
        with pytest.raises(kb_sync.PlatformError):
            kb_sync.open_url(url, 1)
