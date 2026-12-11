import json
import os

import kb_sync
from test_pull import ONE_PAGE, PDF, TWO_PAGES, files_in, pull, seed
from test_push import TREE_READ, push, snapshot, write, wrote

LEFT_ALONE = "not pulled, left alone: 1 documents whose originals are not in this directory"


def test_push_does_not_overwrite_what_changed_remotely_since_the_last_pull(platform, mirror, capsys):
    seed(platform)
    assert pull(platform, mirror) == 0
    platform.add("a.txt", "alpha", {"lender": "Wells"}, pages=ONE_PAGE)
    platform.add("dir/two.pdf", PDF + b"new", pages=TWO_PAGES)
    del platform.documents["pending.bin"]
    platform.add("colleague.txt", "added by someone else")
    write(mirror, {"mine.txt": "new here", "dir/two.pdf.meta.json": {"mine": True}})
    remote = snapshot(platform)
    capsys.readouterr()

    assert push(platform, mirror) == 0

    captured = capsys.readouterr()
    assert captured.out.splitlines()[-1] == "uploaded 1, metadata sent 0, deleted 0, unchanged 0, skipped 0, changed remotely 3"
    assert captured.err.splitlines() == [
        "changed remotely, not pulled a.txt", "changed remotely, not pulled dir/two.pdf", "changed remotely, not pulled pending.bin",
        "changed remotely, not pulled: 3 (pull first)", LEFT_ALONE,
    ]
    assert snapshot(platform) == {**remote, "mine.txt": (b"new here", {})}

    assert pull(platform, mirror) == 0
    assert push(platform, mirror) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "uploaded 0, metadata sent 1, deleted 0, unchanged 3, skipped 0"
    assert snapshot(platform) == {**remote, "mine.txt": (b"new here", {}), "dir/two.pdf": (PDF + b"new", {"mine": True})}
    before = len(platform.requests)
    assert push(platform, mirror) == 0 and platform.requests[before:] == TREE_READ


def test_push_names_a_conflict_when_both_sides_changed(platform, mirror, capsys):
    seed(platform)
    assert pull(platform, mirror) == 0
    write(mirror, {"a.txt": "mine", "dir/two.pdf.meta.json": {"mine": True}, "pending.bin": "edited here"})
    platform.add("a.txt", "theirs", {"lender": "Chase", "tags": ["é", "b"]}, pages=ONE_PAGE)
    platform.add("dir/two.pdf", PDF, {"theirs": True}, pages=TWO_PAGES)
    del platform.documents["pending.bin"]
    remote = snapshot(platform)
    capsys.readouterr()

    for flags in (("--dry-run",), ()):
        before = len(platform.requests)
        assert push(platform, mirror, *flags) == 1

        captured = capsys.readouterr()
        advice = "changed here and in the knowledge base; move yours away and pull, then put it back and push to keep yours"
        assert captured.err.splitlines() == [f"conflict: {path} {advice}" for path in ("a.txt", "dir/two.pdf.meta.json", "pending.bin")]
        assert captured.out.splitlines()[-1].endswith("uploaded 0, metadata sent 0, deleted 0, unchanged 0, skipped 0, conflicts 3")
        assert snapshot(platform) == remote and wrote(platform, before) == []

    assert pull(platform, mirror) == 1
    assert f"conflict: a.txt {advice}" in capsys.readouterr().err


def test_a_reformatted_sidecar_is_not_a_change(platform, mirror, capsys):
    seed(platform)
    assert pull(platform, mirror) == 0
    (mirror / "a.txt.meta.json").write_text('{"tags": ["\\u00e9", "b"],\n\n   "lender": "Chase"}')
    before = len(platform.requests)

    assert push(platform, mirror) == 0 and pull(platform, mirror) == 0

    assert platform.requests[before:] == TREE_READ * 2
    platform.add("a.txt", "changed remotely", {"lender": "Chase", "tags": ["é", "b"]}, pages=ONE_PAGE)
    assert pull(platform, mirror) == 0 and (mirror / "a.txt").read_text() == "changed remotely"
    assert "tags" in (mirror / "a.txt.meta.json").read_text().splitlines()[0]


def test_a_path_that_turns_from_file_to_directory_or_back_is_followed(platform, mirror, capsys):
    seed(platform)
    platform.add("report/part1.txt", "one", {"k": "v"})
    assert pull(platform, mirror) == 0
    del platform.documents["a.txt"], platform.documents["report/part1.txt"]
    platform.add("a.txt/part1.txt", "now a directory", {"k": "v"})
    platform.add("report", "now a file")

    assert pull(platform, mirror) == 0

    assert capsys.readouterr().err == ""
    assert (mirror / "a.txt/part1.txt").read_text() == "now a directory" and (mirror / "report").read_text() == "now a file"
    before = len(platform.requests)
    assert pull(platform, mirror) == 0 and platform.requests[before:] == TREE_READ

    write(mirror, {"report": "edited here"})
    (mirror / "a.txt/notes.txt").write_text("mine")
    del platform.documents["a.txt/part1.txt"], platform.documents["report"]
    platform.add("a.txt", "a file again")
    platform.add("report/part1.txt", "a directory again")
    before = files_in(mirror)

    assert pull(platform, mirror) == 1

    message = capsys.readouterr().err
    assert "conflict: a.txt is a directory here and a file in the knowledge base; move it away" in message
    assert "conflict: report is a file here and a directory in the knowledge base; move it away" in message
    assert files_in(mirror) == before


def test_a_file_removed_here_and_changed_remotely_is_not_deleted(platform, mirror, capsys):
    seed(platform)
    assert pull(platform, mirror) == 0
    for name in ("a.txt", "dir/two.pdf", "pending.bin"):
        (mirror / name).unlink()
    platform.add("a.txt", "alpha", {"lender": "Wells"}, pages=ONE_PAGE)
    platform.add("dir/two.pdf", PDF + b"new", pages=TWO_PAGES)
    remote = snapshot(platform)
    capsys.readouterr()

    assert push(platform, mirror) == 1

    captured = capsys.readouterr()
    advice = "removed here, changed in the knowledge base; pull to get it back, or delete it there"
    assert captured.err.splitlines() == [f"conflict: a.txt {advice}", f"conflict: dir/two.pdf {advice}"]
    assert captured.out.splitlines()[-1] == "uploaded 0, metadata sent 0, deleted 1, unchanged 0, skipped 0, conflicts 2"
    del remote["pending.bin"]
    assert snapshot(platform) == remote
    assert pull(platform, mirror) == 0 and (mirror / "dir/two.pdf").read_bytes() == PDF + b"new"
    assert push(platform, mirror) == 0 and snapshot(platform) == remote


def test_an_unfinished_first_push_later_deletes_only_what_it_found_missing(platform, mirror, capsys):
    for name in ("old.txt", "back.txt", "moved.txt"):
        platform.add(name, name)
    write(mirror, {f"f{number}.txt": f"content {number}" for number in range(3)})
    platform.fail_puts = {2}
    assert push(platform, mirror, "--allow-mass-delete") == 1 and "old.txt" in platform.documents
    assert set(json.loads((mirror / ".kb-sync.json").read_text())["pending_deletes"]) == {"old.txt", "back.txt", "moved.txt"}
    platform.add("colleague.txt", "added after the first push")
    platform.add("moved.txt", "changed after the first push")
    write(mirror, {"back.txt": "back.txt"})
    capsys.readouterr()

    assert push(platform, mirror) == 1

    assert capsys.readouterr().err.splitlines() == [
        "conflict: moved.txt removed here, changed in the knowledge base; pull to get it back, or delete it there",
        "not pulled, left alone: 1 documents whose originals are not in this directory"]
    assert sorted(platform.documents) == ["back.txt", "colleague.txt", "f0.txt", "f1.txt", "f2.txt", "moved.txt"]
    assert list(json.loads((mirror / ".kb-sync.json").read_text())["pending_deletes"]) == ["moved.txt"]
    (mirror / "back.txt").unlink()
    assert push(platform, mirror) == 1 and "back.txt" not in platform.documents and "colleague.txt" in platform.documents
    assert pull(platform, mirror) == 0 and json.loads((mirror / ".kb-sync.json").read_text())["pending_deletes"] == {}


def test_a_first_push_without_deletes_later_deletes_only_what_it_found_missing(platform, mirror, capsys):
    platform.add("old.txt", "old")
    platform.add("dir/old2.txt", "old2")
    write(mirror, {"mine.txt": "mine"})
    assert push(platform, mirror, "--no-delete") == 0
    platform.add("colleague.txt", "added later")
    assert push(platform, mirror, "--no-delete") == 0

    assert push(platform, mirror, "--allow-mass-delete") == 0

    assert sorted(platform.documents) == ["colleague.txt", "mine.txt"]
    assert json.loads((mirror / ".kb-sync.json").read_text())["pending_deletes"] == {}

    state = json.loads((mirror / ".kb-sync.json").read_text())
    del state["pending_deletes"]
    (mirror / ".kb-sync.json").write_text(json.dumps({**state, "first_push": True}))
    assert push(platform, mirror) == 0 and "colleague.txt" in platform.documents

    other = mirror.parent / "other"
    write(other, {"theirs.txt": "theirs"})
    assert push(platform, other, "--no-delete") == 0
    assert pull(platform, other, "--only", "text,metadata") == 0
    assert push(platform, other) == 0 and "mine.txt" in platform.documents


def test_a_file_rewritten_with_the_same_bytes_is_not_a_local_change(platform, mirror, capsys):
    seed(platform)
    assert pull(platform, mirror) == 0
    for name in ("a.txt", "pending.bin"):
        os.utime(mirror / name, ns=(1, 1))
    platform.add("a.txt", "changed remotely", {"lender": "Chase", "tags": ["é", "b"]}, pages=ONE_PAGE)
    del platform.documents["pending.bin"]

    assert pull(platform, mirror) == 0

    assert capsys.readouterr().err == "" and (mirror / "a.txt").read_text() == "changed remotely" and not (mirror / "pending.bin").exists()


def test_a_sidecar_conflict_names_the_sidecar_also_when_the_sidecar_is_new(platform, mirror, capsys):
    write(mirror, {"plain.txt": "plain", "with.txt": "with", "with.txt.meta.json": {"k": "v"}})
    assert push(platform, mirror) == 0
    platform.add("plain.txt", "plain", {"theirs": True})
    platform.add("with.txt", "with", {"theirs": True})
    write(mirror, {"plain.txt.meta.json": {"mine": True}, "with.txt.meta.json": {"k": "w"}})
    remote = snapshot(platform)
    capsys.readouterr()

    assert push(platform, mirror) == 1

    assert capsys.readouterr().err.splitlines() == [f"conflict: {name}.meta.json {kb_sync.BOTH_CHANGED}" for name in ("plain.txt", "with.txt")]
    assert snapshot(platform) == remote

    platform.add("plain.txt", "plain")
    assert push(platform, mirror) == 1 and platform.documents["plain.txt"]["metadata"] == {"mine": True}


def test_only_a_query_string_is_cut_from_an_error():
    assert kb_sync.plain(OSError("No such file: 'what?.txt' in dir")) == "No such file: 'what?.txt' in dir"
    assert kb_sync.plain("GET https://s3.example/key?X-Amz-Signature=abc&x=1 failed?") == "GET https://s3.example/key failed?"
