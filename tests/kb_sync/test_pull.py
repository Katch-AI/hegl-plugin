import json

import kb_sync
from test_push import TREE_READ, push, write

PDF = bytes(range(256)) * 4
TWO_PAGES = [{"number": 1, "markdown": "First page."}, {"number": 2, "markdown": "Second page."}]
ONE_PAGE = [{"number": None, "markdown": "Alpha text."}]


def pull(platform, directory, *options):
    return kb_sync.main(["pull", platform.id, str(directory), *options])


def seed(platform):
    platform.add("a.txt", "alpha", {"lender": "Chase", "tags": ["é", "b"]}, pages=ONE_PAGE)
    platform.add("dir/two.pdf", PDF, pages=TWO_PAGES)
    platform.add("pending.bin", "not indexed yet")


def files_in(directory):
    return sorted(str(path.relative_to(directory)) for path in directory.rglob("*") if path.is_file())


def requests(platform, since, kind):
    return [path for request, path in platform.requests[since:] if request == kind]


def last_line(capsys):
    return capsys.readouterr().out.splitlines()[-1]


def test_pull_mirrors_originals_sidecars_and_text(platform, mirror, capsys):
    seed(platform)

    assert pull(platform, mirror) == 0

    assert files_in(mirror) == [
        ".kb-sync.json", "a.txt", "a.txt.extracted.md", "a.txt.meta.json", "dir/two.pdf", "dir/two.pdf.extracted.md", "pending.bin",
    ]
    assert (mirror / "a.txt").read_bytes() == b"alpha" and (mirror / "dir/two.pdf").read_bytes() == PDF
    metadata = {"lender": "Chase", "tags": ["é", "b"]}
    assert (mirror / "a.txt.meta.json").read_text() == json.dumps(metadata, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    assert (mirror / "a.txt.extracted.md").read_text() == "Alpha text.\n"
    assert (mirror / "dir/two.pdf.extracted.md").read_text() == "<!-- page 1 -->\nFirst page.\n\n<!-- page 2 -->\nSecond page.\n"
    assert last_line(capsys) == "fetched 3, deleted 0, unchanged 0, no text yet 1, untracked 0"


def test_second_pull_is_one_request(platform, mirror, capsys):
    seed(platform)
    assert pull(platform, mirror) == 0
    before = len(platform.requests)

    assert pull(platform, mirror) == 0

    assert platform.requests[before:] == TREE_READ
    assert last_line(capsys) == "nothing to do"


def test_only_text_and_metadata_downloads_no_original(platform, mirror):
    seed(platform)

    assert pull(platform, mirror, "--only", "text,metadata") == 0

    assert files_in(mirror) == [".kb-sync.json", "a.txt.extracted.md", "a.txt.meta.json", "dir/two.pdf.extracted.md"]
    assert requests(platform, 0, "downloads") == []
    before = len(platform.requests)
    assert pull(platform, mirror, "--only", "text,metadata") == 0
    assert platform.requests[before:] == TREE_READ

    before = len(platform.requests)
    assert pull(platform, mirror) == 0
    assert sorted(requests(platform, before, "downloads")) == ["a.txt", "dir/two.pdf", "pending.bin"]
    assert requests(platform, before, "texts") == []
    assert (mirror / "dir/two.pdf").read_bytes() == PDF
    before = len(platform.requests)
    assert pull(platform, mirror) == 0
    assert platform.requests[before:] == TREE_READ


def test_remote_delete_removes_the_local_files_it_wrote_and_leaves_untracked_ones(platform, mirror, capsys):
    seed(platform)
    platform.add("deep/er/x.txt", "x")
    assert pull(platform, mirror) == 0
    write(mirror, {"mine.txt": "never pushed", "dir/notes.txt": "mine too", "pending.bin": "edited locally, a different size"})
    for path in ("a.txt", "dir/two.pdf", "pending.bin", "deep/er/x.txt"):
        del platform.documents[path]
    platform.add("other.txt", "other")

    assert pull(platform, mirror) == 0

    assert files_in(mirror) == [".kb-sync.json", "dir/notes.txt", "mine.txt", "other.txt", "pending.bin"]
    captured = capsys.readouterr()
    assert captured.out.splitlines()[-3:] == ["untracked dir/notes.txt", "untracked mine.txt", "fetched 1, deleted 4, unchanged 0, no text yet 1, untracked 2"]
    assert "pending.bin" in captured.err and not (mirror / "deep").exists()


def test_text_arrives_on_a_later_pull(platform, mirror):
    platform.add("a.txt", "alpha")
    assert pull(platform, mirror) == 0
    assert files_in(mirror) == [".kb-sync.json", "a.txt"]
    before = len(platform.requests)
    assert pull(platform, mirror) == 0
    assert platform.requests[before:] == TREE_READ

    platform.index("a.txt", ONE_PAGE)
    before = len(platform.requests)
    assert pull(platform, mirror) == 0

    assert (mirror / "a.txt.extracted.md").read_text() == "Alpha text.\n"
    assert requests(platform, before, "downloads") == [] and requests(platform, before, "texts") == ["a.txt"]
    before = len(platform.requests)
    assert pull(platform, mirror) == 0
    assert platform.requests[before:] == TREE_READ

    platform.documents["a.txt"].update(stamp=None, pages=None)
    assert pull(platform, mirror) == 0
    assert files_in(mirror) == [".kb-sync.json", "a.txt"]


def test_changed_metadata_rewrites_only_the_sidecar(platform, mirror):
    seed(platform)
    assert pull(platform, mirror) == 0
    before = len(platform.requests)
    platform.documents["a.txt"]["metadata"] = {"lender": "Wells"}
    platform.documents["dir/two.pdf"]["metadata"] = {"year": 2026}

    assert pull(platform, mirror) == 0

    assert json.loads((mirror / "a.txt.meta.json").read_text()) == {"lender": "Wells"}
    assert json.loads((mirror / "dir/two.pdf.meta.json").read_text()) == {"year": 2026}
    assert requests(platform, before, "downloads") == [] and requests(platform, before, "texts") == []

    platform.documents["a.txt"]["metadata"] = {}
    assert pull(platform, mirror) == 0
    assert not (mirror / "a.txt.meta.json").exists()
    before = len(platform.requests)
    assert pull(platform, mirror) == 0
    assert platform.requests[before:] == TREE_READ


def test_conflicts_stop_the_pull(platform, tmp_path, monkeypatch, capsys):
    cases = [(("a", "a/b"), False), (("Readme.md", "README.md"), True), (("Docs/a.txt", "docs/b.txt"), True)]
    for number, (paths, insensitive) in enumerate(cases):
        monkeypatch.setattr(kb_sync, "case_insensitive", lambda root, answer=insensitive: answer)
        platform.documents.clear()
        platform.add("fine.txt", "fine")
        for path in paths:
            platform.add(path, path)
        directory = tmp_path / f"case{number}"

        assert pull(platform, directory) == 1, paths

        message = capsys.readouterr().err
        assert all(path.split("/")[0] in message for path in paths) and "nothing written" in message, paths
        assert not directory.exists() or files_in(directory) == [], paths


def test_a_name_that_cannot_be_a_file_stops_the_pull(platform, mirror, capsys):
    platform.add("fine.txt", "fine")
    platform.add("back\\slash.txt", "legacy")

    assert pull(platform, mirror) == 1

    assert "back\\\\slash.txt" in capsys.readouterr().err and files_in(mirror) == []


def test_a_mirror_of_another_knowledge_base_is_refused(platform, mirror, capsys):
    seed(platform)
    assert pull(platform, mirror, "--prefix", "dir") == 0
    before = files_in(mirror)

    assert pull(platform, mirror) == 1

    assert "another knowledge base or prefix" in capsys.readouterr().err and files_in(mirror) == before == [".kb-sync.json", "two.pdf", "two.pdf.extracted.md"]


def test_a_corrupt_download_is_not_kept(platform, mirror, capsys):
    platform.add("a.txt", "alpha")
    platform.add("b.txt", "beta")
    platform.corrupt_downloads = 1

    assert pull(platform, mirror, "--jobs", "1") == 1

    assert files_in(mirror) == [".kb-sync.json", "b.txt"]
    assert "a.txt" in capsys.readouterr().err

    before = len(platform.requests)
    assert pull(platform, mirror) == 0
    assert (mirror / "a.txt").read_bytes() == b"alpha" and requests(platform, before, "downloads") == ["a.txt"]


def test_pull_then_push_is_one_request(platform, mirror):
    seed(platform)
    assert pull(platform, mirror) == 0

    before = len(platform.requests)
    assert push(platform, mirror) == 0
    assert platform.requests[before:] == TREE_READ

    before = len(platform.requests)
    assert pull(platform, mirror) == 0
    assert platform.requests[before:] == TREE_READ


def test_push_then_pull_downloads_no_original(platform, mirror):
    write(mirror, {"a.txt": "alpha", "a.txt.meta.json": {"k": "v"}, "dir/b.txt": "beta"})
    assert push(platform, mirror) == 0
    platform.index("a.txt", ONE_PAGE)
    before = len(platform.requests)

    assert pull(platform, mirror) == 0

    assert requests(platform, before, "downloads") == []
    assert files_in(mirror) == [".kb-sync.json", "a.txt", "a.txt.extracted.md", "a.txt.meta.json", "dir/b.txt"]
    assert json.loads((mirror / "a.txt.meta.json").read_text()) == {"k": "v"}
    for command in (push, pull, push):
        before = len(platform.requests)
        assert command(platform, mirror) == 0
        assert platform.requests[before:] == TREE_READ


def test_a_lost_state_file_costs_a_compare_and_no_download(platform, mirror):
    seed(platform)
    assert pull(platform, mirror) == 0
    (mirror / ".kb-sync.json").unlink()
    before = len(platform.requests)

    assert pull(platform, mirror) == 0

    assert requests(platform, before, "downloads") == []
    before = len(platform.requests)
    assert pull(platform, mirror) == 0
    assert platform.requests[before:] == TREE_READ


def test_pull_dry_run_writes_nothing(platform, mirror, capsys):
    seed(platform)

    assert pull(platform, mirror, "--dry-run") == 0

    assert files_in(mirror) == [] and len(platform.requests) == 2
    assert capsys.readouterr().out.splitlines() == [
        "fetch a.txt", "fetch dir/two.pdf", "fetch pending.bin", "dry run: fetched 3, deleted 0, unchanged 0, no text yet 0, untracked 0",
    ]


def test_expired_knowledge_token_says_so(platform, mirror, monkeypatch, capsys):
    seed(platform)
    monkeypatch.setenv("PLATFORM_KNOWLEDGE_TOKEN", "kst_dead")

    assert pull(platform, mirror) == 1

    assert "the token has expired; issue a new one" in capsys.readouterr().err
    assert platform.rejected == 1 and files_in(mirror) == []


def test_a_file_whose_upload_failed_is_not_deleted_by_pull(platform, mirror):
    write(mirror, {"a.txt": "alpha"})
    platform.fail_puts = {1}
    assert push(platform, mirror) == 1 and platform.documents == {}

    assert pull(platform, mirror) == 0

    assert (mirror / "a.txt").read_bytes() == b"alpha"


def test_a_failed_fetch_stops_the_local_deletes(platform, mirror):
    seed(platform)
    assert pull(platform, mirror) == 0
    del platform.documents["a.txt"]
    platform.add("new.txt", "new")
    platform.corrupt_downloads = 1

    assert pull(platform, mirror) == 1

    assert (mirror / "a.txt").exists() and not (mirror / "new.txt").exists()
    assert pull(platform, mirror) == 0
    assert not (mirror / "a.txt").exists() and (mirror / "new.txt").read_bytes() == b"new"
