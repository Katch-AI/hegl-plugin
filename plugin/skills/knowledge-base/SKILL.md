---
name: knowledge-base
description: Use when adding, replacing, deleting or reading many knowledge-base documents at once, mirroring a knowledge base to a directory, or changing how a knowledge base is indexed or how its search is tuned.
---

# Knowledge base

One upload, search or read is a tool call: `platform-api`. This skill covers the directory sync tool and tuning.

## Documents

A path is the document's identity. Writing a path replaces the document; there is no history, and Hegl never guesses that two paths are versions of one document.

In a synced directory `x.pdf.meta.json` is `x.pdf`'s metadata (one flat JSON object) and `x.pdf.extracted.md` is its text, written by pull and ignored by push. Nothing can be uploaded under either suffix. No sidecar keeps the document's metadata; `{}` clears it.

## The sync tool

Extract it from this skill's directory; never retype it:

~~~
sed -n '/^````python$/,/^````$/p' references/sync.md | sed '1d;$d' > kb_sync.py
~~~

- `python3 kb_sync.py push <dir> <knowledge_base_id> [--prefix P] [--no-delete] [--allow-mass-delete] [--dry-run] [--jobs N]` makes the knowledge base match the directory, sending only what changed. It **deletes** every document missing locally, and stops before writing (exit 3) when that is more than half of them: `--allow-mass-delete` goes ahead, `--no-delete` never deletes.
- `python3 kb_sync.py pull <knowledge_base_id> <dir> [--prefix P] [--only originals,text,metadata] [--dry-run] [--jobs N]` makes the directory match. `--only text,metadata` is how to read a large knowledge base: no original is downloaded.

Pull keeps a file you changed locally, and stops only when the document changed remotely too: move the file away, or push it (which also deletes remote documents missing locally). `.extracted.md` files are pull's own and are always replaced. Push never deletes a document that was pulled without its original; that record is `.kb-sync.json` in the directory, so if it is lost, pull again before pushing. Failures are named on stderr; a re-run sends only what is left.

Credentials: in a Hegl sandbox they are already set. Elsewhere call `issue_knowledge_sync_credentials(knowledge_base_id)` and export `graphqlUrl` as `PLATFORM_GRAPHQL_URL` and `token` as `PLATFORM_KNOWLEDGE_TOKEN` (24 hours, that knowledge base only).

## Tuning search

Query settings change per search and need no rebuild, so try them first: `mode`, `keyword_weight`, `filters`, `min_score` (not accepted in keyword mode).

Index settings need a new index version, which indexes every document again at the organization's cost: `chunking.target_chars` (200 to 8000), `chunking.overlap_chars`, `embedding.dimensions` (256 to 3072), `language`, `extraction.description_prompt`.

1. `create_knowledge_index(knowledge_base_id, recipe)` with only the settings you change. One candidate at a time.
2. Poll `get_knowledge_base`'s `indexes` until the version is `ready`.
3. Run the same queries through `search_knowledge_base` with and without `index_number`.
4. `promote_knowledge_index(id)` or `discard_knowledge_index(id)`. Promoting keeps the replaced version as `previous`: promote that one to roll back.
