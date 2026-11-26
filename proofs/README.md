# IdentityMD pinned proof harness

This directory is a reusable, target-independent preflight harness. It does not
contain a conjecture solution and does not import an unproved Formal Conjectures
declaration. Attempts belong in isolated directories such as
`attempts/<slug>/<approach>/Main.lean`; each attempt must carry an `attempt.json`.

## Pins and dependency plane

The project is pinned to Lean `v4.35.0-rc2` (resolved source commit
`11acb17ec6b07a8f9e9173e6845197929540936b`), Mathlib commit
`065356127b1dc0016f66b7283ce0ce2c4055aa55`, and Formal Conjectures commit
`6adcbe13652f4e7c69ad02a783465ae2a99d5cb3`. URLs and revisions are in
`lakefile.toml`, `lean-toolchain`, and `pins.json`, with the lock format in
`lake-manifest.json`. The build/fetch worker is expected to populate Lake's
dependency cache or checkout these exact revisions. No cache or download is
committed.

Offline use: provide an already populated pinned Lake environment and run the
commands below with `lake env`. If a dependency, toolchain, or cache is absent,
the result is `UNVERIFIED`, never a fabricated success.

## Commands

```sh
python3 tools/verify.py fixture-tests
python3 tools/verify.py check --attempt attempts/SLUG/APPROACH --challenge /path/to/Challenge.lean
python3 tools/verify.py chat-export --input /path/to/workspace-conversation.json --output attempts/SLUG/APPROACH/chat-export.json
```

`check` validates byte limits, SHA-256 fields, forbidden source patterns,
imports, exact challenge digest, and chat-export provenance. With `--run-lean`
it invokes the supplied `lake env lean` and captures output. `--comparator PATH`
records an explicit `UNVERIFIED` status: Comparator parity is target-specific
and is not implemented by this harness. Use `--allowed-import PREFIX` only in a
future target adapter; target-specific `limits.json` supplies forbidden imports
and byte/time limits.

The chat command copies the supplied export byte-for-byte, validates an event
list, and records its SHA-256. It never searches private session directories or
reconstructs events. Without an authentic export the manifest must say
`missing_original_chat_export` and readiness remains false.

The machine-readable result has `PASS`, `FAIL`, or `UNVERIFIED` for compile,
axioms, identity, Comparator, and chat. Only `propext`, `Classical.choice`, and
`Quot.sound` are permitted in an accepted axiom closure; `sorry`, `admit`,
`native_decide`, `set_option`, declarations of axioms, and extra imports are
rejected before Lean runs. Auxiliary checker modules and logs are not submitted
as `Main.lean`. Synthetic fixtures are tests only, never catalog solutions.

