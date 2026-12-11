import json
import os
import shutil

import kb_sync
import pytest
from test_push import TREE_READ, push, write, wrote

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
    assert captured.out.splitlines()[-3:] == ["untracked dir/notes.txt", "untracked mine.txt", "fetched 1, deleted 3, unchanged 0, no text yet 1, untracked 2"]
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
    cases = [(("a", "a/b"), False, "a and a/"), (("Readme.md", "README.md"), True, "README.md and Readme.md"), (("Docs/a.txt", "docs/b.txt"), True, "Docs and docs")]
    for number, (paths, insensitive, named) in enumerate(cases):
        monkeypatch.setattr(kb_sync, "case_insensitive", lambda root, answer=insensitive: answer)
        platform.documents.clear()
        platform.add("fine.txt", "fine")
        for path in paths:
            platform.add(path, path)
        directory = tmp_path / f"case{number}"

        assert pull(platform, directory) == 1, paths

        message = capsys.readouterr().err
        assert f"conflict: {named} cannot both" in message and "nothing written" in message, paths
        assert not directory.exists() or files_in(directory) == [], paths


def test_a_name_this_system_cannot_hold_is_skipped_and_never_deleted(platform, tmp_path, monkeypatch, capsys):
    everywhere = ["../x.txt", "sub/../x.txt", "./x.txt", "back\\slash.txt"]
    windows = ["C:evil.txt", "Q: refunds.md", "aux.txt", "sub/COM1", "nul", "con.txt"]
    for host in (False, True):
        monkeypatch.setattr(kb_sync, "WINDOWS", host)
        for number, name in enumerate(everywhere + windows):
            platform.documents.clear()
            platform.add("fine.txt", "fine")
            platform.add(name, "odd name")
            directory = tmp_path / f"case{host}{number}"
            skipped = host or name in everywhere

            assert pull(platform, directory) == 0, name

            assert ("not mirrored: 1 documents" in capsys.readouterr().err) == skipped, name
            assert files_in(directory) == sorted([".kb-sync.json", "fine.txt"] + ([] if skipped else [name])), name
            assert all(path.startswith("case") for path in files_in(tmp_path)), name
            assert push(platform, directory) == 0 and sorted(platform.documents) == sorted(["fine.txt", name]), name
            capsys.readouterr()


def test_unsafe_names(monkeypatch):
    assert all(kb_sync.unsafe_name(name) for name in ("", ".", "..", "a/b", "a\\b", "a\0b"))
    assert not any(kb_sync.unsafe_name(name) for name in ("con.txt", "Q: refunds.md", "trail.", "...", ".hidden"))
    monkeypatch.setattr(kb_sync, "WINDOWS", True)
    assert all(kb_sync.unsafe_name(name) for name in ("con.txt", "Q: refunds.md", "trail.", "trail ", "LPT1", "x:y")) and not kb_sync.unsafe_name("console.txt")


def test_names_the_mirror_cannot_hold_are_reported_and_left_in_the_knowledge_base(platform, mirror, capsys):
    seed(platform)
    for name in ("half.part", "sub/.kb-sync.json", "x.txt.meta.json", "x.txt.extracted.md"):
        platform.add(name, "kept by the tool")
    remote = sorted(platform.documents)

    assert pull(platform, mirror) == 0

    captured = capsys.readouterr()
    assert captured.err.count("not mirrored") == 1 and "4 documents" in captured.err
    assert captured.out.splitlines()[-1] == "fetched 3, deleted 0, unchanged 0, no text yet 1, untracked 0"
    assert not (mirror / "half.part").exists() and not (mirror / "sub").exists() and not (mirror / "x.txt.meta.json").exists()
    assert push(platform, mirror) == 0 and sorted(platform.documents) == remote


def test_a_mirror_of_another_knowledge_base_is_refused(platform, mirror, capsys):
    seed(platform)
    assert pull(platform, mirror, "--prefix", "dir") == 0
    before = files_in(mirror)

    assert pull(platform, mirror) == 1

    assert "another knowledge base or prefix" in capsys.readouterr().err and files_in(mirror) == before == [".kb-sync.json", "two.pdf", "two.pdf.extracted.md"]

    state = json.loads((mirror / ".kb-sync.json").read_text())
    (mirror / ".kb-sync.json").write_text(json.dumps({**state, "knowledge_base_id": "kb_other"}))
    assert pull(platform, mirror, "--prefix", "dir") == 1
    assert "another knowledge base or prefix" in capsys.readouterr().err and platform.documents["dir/two.pdf"]["bytes"] == PDF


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


def test_a_lost_state_file_costs_a_compare_and_no_download(platform, mirror, capsys):
    seed(platform)
    assert pull(platform, mirror) == 0
    (mirror / ".kb-sync.json").unlink()
    write(mirror, {"a.txt.extracted.md": "stale text", "pending.bin.extracted.md": "left behind"})
    before = len(platform.requests)

    assert pull(platform, mirror) == 0
    assert requests(platform, before, "downloads") == []
    assert (mirror / "a.txt.extracted.md").read_text() == "Alpha text.\n" and not (mirror / "pending.bin.extracted.md").exists()
    assert (mirror / "a.txt.meta.json").exists()
    before = len(platform.requests)
    assert pull(platform, mirror) == 0
    assert platform.requests[before:] == TREE_READ


def test_a_lost_state_file_still_protects_originals_and_sidecars(platform, tmp_path, capsys):
    for number, (name, content) in enumerate({"a.txt": "edited locally", "a.txt.meta.json": {"lender": "edited"}}.items()):
        platform.documents.clear()
        seed(platform)
        directory = tmp_path / f"case{number}"
        assert pull(platform, directory) == 0
        (directory / ".kb-sync.json").unlink()
        write(directory, {name: content, "a.txt.extracted.md": "stale text"})
        capsys.readouterr()

        assert pull(platform, directory) == 1, name

        assert capsys.readouterr().err.splitlines() == [f"conflict: {name} has local changes that pull would overwrite; move it away, or push it to replace the document", "stopped, nothing written"]
        assert (directory / "a.txt.extracted.md").read_text() == "stale text", name


def test_pull_dry_run_writes_nothing(platform, mirror, capsys):
    seed(platform)

    assert pull(platform, mirror, "--dry-run") == 0
    assert pull(platform, mirror / "not-there-yet", "--dry-run") == 0
    capsys.readouterr()
    assert pull(platform, mirror, "--dry-run") == 0

    assert files_in(mirror) == [] and not (mirror / "not-there-yet").exists()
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


def ten_documents(platform):
    for number in range(7):
        platform.add(f"indexed{number}.txt", f"indexed {number}", {"n": number}, pages=ONE_PAGE)
    for number in range(3):
        platform.add(f"plain{number}.txt", f"plain {number}")
    return sorted(platform.documents)


def test_push_after_an_incomplete_pull_deletes_nothing(platform, tmp_path, monkeypatch, capsys):
    def without_originals(directory):
        assert pull(platform, directory, "--only", "text,metadata") == 0

    def with_failed_downloads(directory):
        platform.corrupt_downloads = 4
        assert pull(platform, directory) == 1

    def interrupted(directory):
        fetch_one, calls = kb_sync.fetch_one, []

        def stop_after_six(*arguments):
            calls.append(1)
            if len(calls) > 6:
                raise KeyboardInterrupt
            return fetch_one(*arguments)

        with monkeypatch.context() as patch:
            patch.setattr(kb_sync, "fetch_one", stop_after_six)
            with pytest.raises(KeyboardInterrupt):
                pull(platform, directory, "--jobs", "1")

    for number, incomplete_pull in enumerate((without_originals, with_failed_downloads, interrupted)):
        platform.documents.clear()
        remote = ten_documents(platform)
        directory = tmp_path / f"case{number}"
        incomplete_pull(directory)
        write(directory, {"new.txt": "new"})
        capsys.readouterr()

        assert push(platform, directory) == 0, incomplete_pull.__name__

        assert sorted(platform.documents) == sorted([*remote, "new.txt"]), incomplete_pull.__name__
        assert "not pulled, left alone" in capsys.readouterr().err, incomplete_pull.__name__


def test_a_file_removed_after_it_was_pulled_is_deleted_by_push(platform, mirror, capsys):
    remote = ten_documents(platform)
    assert pull(platform, mirror) == 0
    (mirror / "plain0.txt").unlink()
    (mirror / "indexed0.txt").unlink()
    capsys.readouterr()

    write(mirror, {"indexed1.txt.meta.json": {"n": "edited"}})
    (mirror / "indexed1.txt").unlink()

    assert push(platform, mirror) == 0

    assert sorted(platform.documents) == remote[2:7] + remote[8:]
    assert capsys.readouterr().err.splitlines() == [f"kept {mirror / 'indexed1.txt.meta.json'}: it changed since it was synced"]
    assert [path for path in files_in(mirror) if path.startswith(("indexed0", "indexed1"))] == ["indexed1.txt.meta.json"]
    assert push(platform, mirror) == 0 and capsys.readouterr().err == ""


def test_an_edited_sidecar_of_a_document_pulled_without_its_original_is_sent_or_named(platform, mirror, capsys):
    remote = ten_documents(platform)
    assert pull(platform, mirror, "--only", "text,metadata") == 0
    write(mirror, {"indexed1.txt.meta.json": {"n": "edited"}, "plain0.txt.meta.json": {"new": True}, "indexed2.txt.meta.json": "[1]", "indexed3.txt.meta.json": {"n": "gone"}})
    del platform.documents["indexed3.txt"]
    puts = platform.puts
    capsys.readouterr()

    assert push(platform, mirror) == 1

    captured = capsys.readouterr()
    assert captured.out.splitlines()[-1] == "uploaded 0, metadata sent 2, deleted 0, unchanged 0, skipped 2"
    assert "skipped indexed2.txt: its .meta.json file is not a JSON object" in captured.err
    assert "skipped indexed3.txt: its original was not pulled and it is no longer in the knowledge base" in captured.err
    assert platform.documents["indexed1.txt"]["metadata"] == {"n": "edited"} and platform.documents["plain0.txt"]["metadata"] == {"new": True}
    assert platform.puts == puts and sorted(platform.documents) == [path for path in remote if path != "indexed3.txt"]
    before = len(platform.requests)
    assert push(platform, mirror) == 1 and wrote(platform, before) == []
    assert sorted(platform.documents) == [path for path in remote if path != "indexed3.txt"]
    write(mirror, {"indexed3.txt.meta.json": "[1]"})
    assert pull(platform, mirror, "--only", "text,metadata") == 0 and push(platform, mirror) == 1
    assert sorted(platform.documents) == [path for path in remote if path != "indexed3.txt"]


def test_push_right_after_an_interrupted_pull_sends_no_metadata_again(platform, mirror, capsys):
    ten_documents(platform)
    assert pull(platform, mirror) == 0
    state = json.loads((mirror / ".kb-sync.json").read_text())
    write(mirror, {".kb-sync.json": {**state, "files": {path: {} for path in state["files"]}}})
    before = len(platform.requests)

    assert push(platform, mirror) == 0

    assert wrote(platform, before) == [] and capsys.readouterr().out.splitlines()[-1] == "uploaded 0, metadata sent 0, deleted 0, unchanged 10, skipped 0"
    before = len(platform.requests)
    assert push(platform, mirror) == 0 and platform.requests[before:] == TREE_READ


def test_pull_refuses_to_overwrite_a_local_change_when_the_remote_part_changed_too(platform, tmp_path, capsys):
    def untracked(directory):
        platform.add("notes.txt", "from the knowledge base")
        write(directory, {"notes.txt": "my own notes"})
        return "notes.txt"

    def edited_original(directory):
        write(directory, {"a.txt": "edited locally"})
        platform.add("a.txt", "changed remotely", {"lender": "Chase", "tags": ["é", "b"]}, pages=ONE_PAGE)
        return "a.txt"

    def edited_sidecar(directory):
        write(directory, {"a.txt.meta.json": {"lender": "edited"}})
        platform.add("a.txt", "alpha", {"lender": "Wells"}, pages=ONE_PAGE)
        return "a.txt.meta.json"

    for number, arrange in enumerate((untracked, edited_original, edited_sidecar)):
        platform.documents.clear()
        seed(platform)
        directory = tmp_path / f"case{number}"
        assert pull(platform, directory) == 0
        name = arrange(directory)
        platform.add("other.txt", "would be written")
        before = {path: (directory / path).read_bytes() for path in files_in(directory)}
        capsys.readouterr()

        assert pull(platform, directory) == 1, name

        message = capsys.readouterr().err
        advice = "has local changes that pull would overwrite; move it away, or push it to replace the document" if arrange is untracked else kb_sync.BOTH_CHANGED
        assert f"conflict: {name} {advice}" in message, name
        assert {path: (directory / path).read_bytes() for path in files_in(directory)} == before, name


def test_a_local_change_is_kept_when_the_remote_part_did_not_change(platform, mirror, capsys):
    seed(platform)
    assert pull(platform, mirror) == 0
    write(mirror, {"a.txt": "edited locally", "dir/two.pdf.meta.json": {"mine": True}})
    platform.add("colleague.pdf", "added by someone else")
    capsys.readouterr()

    assert pull(platform, mirror) == 0

    assert capsys.readouterr().out.splitlines() == [
        "changed locally, kept a.txt", "changed locally, kept dir/two.pdf.meta.json",
        "fetched 1, deleted 0, unchanged 3, no text yet 1, untracked 0",
    ]
    assert (mirror / "colleague.pdf").read_bytes() == b"added by someone else" and (mirror / "a.txt").read_text() == "edited locally"
    before = len(platform.requests)
    assert pull(platform, mirror) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "nothing to do" and set(platform.requests[before:]) == set(TREE_READ)

    platform.add("dir/two.pdf", PDF + b"new", pages=TWO_PAGES)
    platform.add("a.txt", "alpha", {"lender": "Wells"}, pages=ONE_PAGE)
    assert pull(platform, mirror) == 0
    assert (mirror / "dir/two.pdf").read_bytes() == PDF + b"new" and json.loads((mirror / "dir/two.pdf.meta.json").read_text()) == {"mine": True}
    assert (mirror / "a.txt").read_text() == "edited locally" and json.loads((mirror / "a.txt.meta.json").read_text()) == {"lender": "Wells"}

    assert push(platform, mirror) == 0
    assert sorted(platform.documents) == ["a.txt", "colleague.pdf", "dir/two.pdf", "pending.bin"]
    assert platform.documents["a.txt"]["bytes"] == b"edited locally" and platform.documents["dir/two.pdf"]["metadata"] == {"mine": True}


def test_text_files_are_always_pulls_to_replace(platform, mirror, capsys):
    seed(platform)
    assert pull(platform, mirror) == 0
    write(mirror, {"a.txt.extracted.md": "my notes in the text file"})
    assert pull(platform, mirror) == 0
    assert (mirror / "a.txt.extracted.md").read_text() == "Alpha text.\n"

    state = json.loads((mirror / ".kb-sync.json").read_text())
    write(mirror, {".kb-sync.json": {**state, "files": {path: {} for path in state["files"]}}})
    before = len(platform.requests)
    assert pull(platform, mirror) == 0
    assert capsys.readouterr().err == "" and requests(platform, before, "downloads") == []
    before = len(platform.requests)
    assert push(platform, mirror) == 0 and wrote(platform, before) == []


def test_removing_an_emptied_directory_stops_at_a_symlink(tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "mirror").mkdir()
    (tmp_path / "mirror" / "linked").symlink_to(tmp_path / "elsewhere", target_is_directory=True)

    assert kb_sync.remove_local(str(tmp_path / "mirror"), str(tmp_path / "mirror" / "linked" / "gone.txt"), {})

    assert (tmp_path / "mirror" / "linked").is_symlink() and (tmp_path / "elsewhere").is_dir()


def test_a_remote_delete_keeps_the_parts_that_changed_locally(platform, mirror, capsys):
    seed(platform)
    assert pull(platform, mirror) == 0
    write(mirror, {"a.txt.meta.json": {"lender": "edited"}, "dir/two.pdf.extracted.md": "edited"})
    del platform.documents["a.txt"], platform.documents["dir/two.pdf"], platform.documents["pending.bin"]

    assert pull(platform, mirror) == 0

    assert files_in(mirror) == [".kb-sync.json", "a.txt.meta.json"]
    captured = capsys.readouterr()
    assert captured.out.splitlines()[-1] == "fetched 0, deleted 2, unchanged 0, no text yet 0, untracked 0"
    assert "kept" in captured.err and "a.txt.meta.json" in captured.err and "two.pdf" not in captured.err


def test_pull_stops_at_a_state_file_it_cannot_read_unless_the_directory_is_empty(platform, mirror, capsys):
    seed(platform)
    assert pull(platform, mirror) == 0
    (mirror / ".kb-sync.json").write_text("{trunc")
    before = len(platform.requests)

    assert pull(platform, mirror) == 1
    assert ".kb-sync.json cannot be read" in capsys.readouterr().err and platform.requests[before:] == []

    for path in mirror.iterdir():
        if path.name != ".kb-sync.json":
            shutil.rmtree(path) if path.is_dir() else path.unlink()
    assert pull(platform, mirror) == 0 and (mirror / "a.txt").read_bytes() == b"alpha"


def test_a_change_seen_while_pulling_without_originals_is_downloaded_later(platform, mirror):
    seed(platform)
    assert pull(platform, mirror) == 0
    platform.add("a.txt", "changed remotely", {"lender": "Chase"}, pages=ONE_PAGE)
    assert pull(platform, mirror, "--only", "text,metadata") == 0
    assert (mirror / "a.txt").read_bytes() == b"alpha"

    assert pull(platform, mirror) == 0

    assert (mirror / "a.txt").read_bytes() == b"changed remotely"


def test_nothing_is_written_or_removed_through_a_symlinked_directory(platform, tmp_path, capsys):
    outside, mirror = tmp_path / "outside", tmp_path / "mirror"
    write(outside, {"x.txt": "outside"})
    mirror.mkdir()
    (mirror / "shared").symlink_to(outside, target_is_directory=True)
    platform.add("fine.txt", "fine")
    platform.add("shared/x.txt", "remote", {"k": "v"})
    platform.add("shared/y.txt", "remote")

    assert pull(platform, mirror) == 1

    assert "shared/y.txt: a directory on the way to it is a symlink" in capsys.readouterr().err
    assert files_in(outside) == ["x.txt"] and (outside / "x.txt").read_bytes() == b"outside" and not (mirror / "fine.txt").exists()

    state = {"knowledge_base_id": platform.id, "prefix": "", "files": {"shared/x.txt": {"token": "t", "size": 7, "sha256": "s", "base_sha256": "s", "mtime_ns": os.stat(outside / "x.txt").st_mtime_ns}}}
    write(mirror, {".kb-sync.json": state})
    del platform.documents["shared/x.txt"], platform.documents["shared/y.txt"]
    assert pull(platform, mirror) == 1
    assert files_in(outside) == ["x.txt"]


def test_a_stale_part_file_is_replaced_and_a_failed_write_leaves_none(platform, mirror, tmp_path):
    platform.add("a.txt", "alpha")
    victim = tmp_path / "victim"
    victim.write_text("untouched")
    (mirror / "a.txt.part").symlink_to(victim)

    assert pull(platform, mirror) == 0
    assert (mirror / "a.txt").read_bytes() == b"alpha" and not (mirror / "a.txt").is_symlink() and victim.read_text() == "untouched"

    (mirror / "taken").mkdir()
    with pytest.raises(OSError):
        kb_sync.write_file(str(mirror / "taken"), b"data")
    with pytest.raises(kb_sync.PlatformError):
        kb_sync.download(platform.document("a.txt")["downloadUrl"], str(mirror / "b.txt"), "0" * 64)
    assert files_in(mirror) == [".kb-sync.json", "a.txt"]


def test_a_document_under_a_name_the_tool_derives_is_a_conflict(platform, mirror, capsys):
    for derived in ("a.txt.meta.json/b.txt", "a.txt.extracted.md/b.txt", "a.txt.part/b.txt"):
        platform.documents.clear()
        platform.add("a.txt", "alpha", {"k": "v"}, pages=ONE_PAGE)
        platform.add(derived, "nested")

        assert pull(platform, mirror) == 1, derived

        assert f"conflict: a.txt and {derived.split('/')[0]}/ cannot both" in capsys.readouterr().err and files_in(mirror) == [], derived


def test_text_of_an_unexpected_shape_fails_that_file_only(platform, mirror, capsys):
    seed(platform)
    platform.text_objects["a.txt"] = {"nopages": 1}

    assert pull(platform, mirror) == 1

    assert "failed a.txt: " in capsys.readouterr().err
    assert (mirror / "dir/two.pdf.extracted.md").exists() and not (mirror / "a.txt.extracted.md").exists()


def test_a_document_removed_while_pulling_is_reported(platform, mirror, capsys):
    seed(platform)
    platform.before_documents = lambda: platform.documents.pop("a.txt")

    assert pull(platform, mirror) == 1

    assert "failed a.txt: " in capsys.readouterr().err and (mirror / "pending.bin").exists()
    assert pull(platform, mirror) == 0 and "a.txt" not in json.loads((mirror / ".kb-sync.json").read_text())["files"]


def test_state_paths_outside_the_mirror_are_dropped(platform, tmp_path, capsys):
    mirror = tmp_path / "mirror"
    write(tmp_path, {"evil.txt": "outside"})
    status = os.stat(tmp_path / "evil.txt")
    entry = {"token": "t", "sha256": "s", "base_sha256": "s", "size": status.st_size, "mtime_ns": status.st_mtime_ns}
    write(mirror, {".kb-sync.json": {"knowledge_base_id": platform.id, "prefix": "", "files": {"../evil.txt": entry, "sub/../../evil.txt": entry, "": entry, "sub//x.txt": entry}}})
    platform.add("a.txt", "alpha")

    assert pull(platform, mirror) == 0

    assert (tmp_path / "evil.txt").read_text() == "outside"
    assert capsys.readouterr().out.splitlines()[-1] == "fetched 1, deleted 0, unchanged 0, no text yet 1, untracked 0"


def test_links_are_asked_for_in_small_batches(platform, mirror, monkeypatch):
    for number in range(250):
        platform.add(f"f{number:03}.txt", "x" * 10)

    assert pull(platform, mirror, "--jobs", "8") == 0
    assert len(platform.calls("findKnowledgeBase")) == 4

    monkeypatch.setattr(kb_sync, "BATCH_BYTES", 25)
    before = len(platform.requests)
    assert pull(platform, tmp := mirror.parent / "second", "--jobs", "8") == 0
    assert len([request for request in platform.requests[before:] if request == ("graphql", "findKnowledgeBase")]) == 126 and len(files_in(tmp)) == 251


def test_a_part_removed_from_the_mirror_comes_back(platform, mirror):
    seed(platform)
    assert pull(platform, mirror) == 0
    for name, kind in (("a.txt", "downloads"), ("a.txt.meta.json", None), ("a.txt.extracted.md", "texts")):
        content = (mirror / name).read_bytes()
        (mirror / name).unlink()
        before = len(platform.requests)

        assert pull(platform, mirror) == 0, name

        assert (mirror / name).read_bytes() == content, name
        assert [request[0] for request in platform.requests[before:] if request[0] != "graphql"] == ([kind] if kind else []), name


def test_a_file_push_found_already_there_is_updated_by_pull(platform, mirror):
    write(mirror, {"a.txt": "alpha"})
    assert push(platform, mirror) == 0
    (mirror / ".kb-sync.json").unlink()
    assert push(platform, mirror) == 0
    platform.add("a.txt", "changed remotely")

    assert pull(platform, mirror) == 0

    assert (mirror / "a.txt").read_bytes() == b"changed remotely"
