import json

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
        assert captured.err.splitlines() == [f"conflict: {path} {advice}" for path in ("a.txt", "dir/two.pdf", "pending.bin")]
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
