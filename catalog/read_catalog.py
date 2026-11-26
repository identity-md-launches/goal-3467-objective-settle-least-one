#!/usr/bin/env python3
"""Capture or check the public Conjectures catalog using GET requests and local files."""
import argparse
from collections import Counter
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
from urllib.parse import urlsplit


BASE = "https://conjectures.io"
LIST = f"{BASE}/v1/catalog/conjectures"
META = f"{BASE}/v1/catalog/meta"
TASKS = f"{BASE}/v1/tasks"
INDEX = f"{BASE}/v1/catalog/index"
SYSTEM = f"{BASE}/v1/system/status"
GITHUB = "https://github.com/conjectures-io"
DOC = f"{GITHUB}/conjectures-validator/blob/main"
PUBLIC_DOC = f"{DOC}/docs/PUBLIC_API.md"
HASH_DOC = f"{DOC}/verifier/hashing.py"
TERMS = f"{BASE}/submission-terms"
HOW = f"{BASE}/how-it-works"
PROBLEMS = f"{BASE}/problems"
HOME = BASE + "/"
ATTEMPTS = (
    "API submissions counted by reward_target_id across modes and pin rotations. "
    "A task's attempt count pertains to that task ID."
)
AXIOMS = {"propext", "Classical.choice", "Quot.sound"}
SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
COMMIT = re.compile(r"[a-f0-9]{40}")
DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
URL = re.compile(r"https?://(?:[^\s<>()\[\]{}]+|\([^\s()]*\))+")
BUNDLE_FILES = {
    "Challenge.lean", "manifest.json", "source-metadata.json", "task-version.json",
    "SolutionHeader.lean.txt", "SolutionFooter.lean.txt",
    "comparator-config.json", "trusted-hashes.json",
}


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def sha(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def named_digest(files):
    digest = hashlib.sha256()
    for name, data in sorted(files.items()):
        for part in (name.encode("utf-8"), data):
            digest.update(len(part).to_bytes(8, "big"))
            digest.update(part)
    return "sha256:" + digest.hexdigest()


def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class Reader:
    def __init__(self, temporary):
        self.temporary = Path(temporary)
        self.observations = {}
        self.failures = []

    def get(self, url):
        destination = self.temporary / f"response-{len(self.observations):03d}"
        statuses = []
        for attempt in range(4):
            command = [
                "curl", "-q", "--silent", "--show-error", "--location", "--max-redirs", "5",
                "--proto", "=https", "--proto-redir", "=https", "--max-time", "120",
                "--max-filesize", "75000000", "--output", str(destination),
                "--write-out", "%{http_code}\n%{url_effective}", url,
            ]
            if attempt:
                command[-1:-1] = ["--user-agent", "Mozilla/5.0"]
            result = subprocess.run(command, capture_output=True, text=True, check=False)
            status_text, _, effective = result.stdout.partition("\n")
            status = int(status_text) if status_text.isdigit() else None
            statuses.append(status)
            if status != 403:
                break
        evidence = {
            "url": url, "http_status": status, "effective_url": effective or None,
            "observed_at_utc": utc(), "statuses": statuses, "curl_exit_code": result.returncode,
        }
        self.observations[url] = evidence
        if result.returncode or status != 200:
            self.failures.append({"status": "UNVERIFIED", **evidence})
            return None
        return destination

    def read_json(self, url):
        path = self.get(url)
        if path is not None:
            try:
                data = json.loads(path.read_bytes())
                if isinstance(data, dict):
                    return data
            except (ValueError, UnicodeError):
                pass
            self.failures.append({
                "status": "UNVERIFIED", "reason": "Expected a JSON object",
                **self.observations[url],
            })
        return {}

    def omission(self, field, url, **context):
        return {"field": field, "status": "UNVERIFIED", **context, **self.observations.get(url, {
            "url": url, "http_status": None, "observed_at_utc": None,
        })}


def unique(rows, key):
    found = {}
    duplicates = []
    for row in rows:
        value = row[key]
        if value in found:
            duplicates.append(value)
        else:
            found[value] = row
    return found, duplicates


def read_pages(reader, endpoint, limit):
    pages, rows = [], []
    offset = 0
    while offset <= 10000:
        url = f"{endpoint}?limit={limit}&offset={offset}"
        page = reader.read_json(url)
        batch = page.get("items", [])
        pages.append({
            **reader.observations[url], "requested_offset": offset, "requested_limit": limit,
            "offset": page.get("offset"), "limit": page.get("limit"), "count": len(batch),
            "total": page.get("total"), "repository_commit": page.get("repository_commit"),
            "submissions_open": page.get("submissions_open"),
        })
        rows.extend((row, url) for row in batch)
        offset += len(batch)
        if not batch or not isinstance(page.get("total"), int) or offset >= page["total"]:
            break
    return rows, pages


def check_pages(pages):
    if not pages:
        return False
    first = pages[0]
    total, commit, switch = (first[k] for k in ("total", "repository_commit", "submissions_open"))
    if not isinstance(total, int) or total < 0 or not COMMIT.fullmatch(commit or ""):
        return False
    offset = 0
    for page in pages:
        count = page["count"]
        if (page["http_status"] != 200 or page["total"] != total
                or page["repository_commit"] != commit or page["submissions_open"] != switch
                or page["requested_offset"] != offset or page["offset"] != offset
                or page["limit"] != page["requested_limit"]
                or not 0 <= count <= page["requested_limit"]
                or count != min(page["requested_limit"], total - offset)):
            return False
        offset += count
    return offset == total


def website_cards(html):
    chunks = re.findall(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', html)
    payload = "".join(map(json.loads, chunks))
    match = re.search(r'"cards":\s*(?=\[)', payload)
    if not match:
        return []
    cards, _ = json.JSONDecoder().raw_decode(payload[match.end():])
    return [
        {key: card.get(key) for key in ("href", "title", "status", "attempts", "modes", "note")}
        for card in cards
    ]


def website_counts(reader, live):
    result = {}
    for url, pattern in (
        (HOW, r"([\d,]+) open problems"),
        (HOME, r'<span class="sr-only">([\d,]+)</span>(?:(?!</dd>).)*</dd>\s*'
               r'<dt[^>]*><span class="sr-only">Open bounties</span>'),
        (PROBLEMS, r'>([\d,]+) problems</p>'),
    ):
        path = reader.get(url)
        html = path.read_text(encoding="utf-8") if path else ""
        match = re.search(pattern, html, re.DOTALL)
        result[url] = {
            **reader.observations[url],
            "count": int(match[1].replace(",", "")) if match else None,
        }
        if url != PROBLEMS:
            continue
        cards = website_cards(html)
        mapping, duplicates = unique(cards, "href")
        expected = {"/problems/" + slug for slug in live}
        live_cards = [card for key, card in mapping.items() if key in expected]
        result[url].update({
            "card_count": len(cards),
            "duplicate_card_hrefs": duplicates,
            "live_slugs_missing": sorted(expected - mapping.keys()),
            "card_status_counts": dict(Counter(c["status"] or "(no badge)" for c in cards)),
            "api_open_cards_with_test_only_note": sum(
                mapping.get("/problems/" + slug, {}).get("note") == "Test only · submissions disabled"
                for slug, row in live.items() if row["accepting_submissions"] is True
            ),
            "live_card_note_counts": dict(Counter(c["note"] or "(no note)" for c in live_cards)),
            "additional_cards": [card for key, card in mapping.items() if key not in expected],
        })
    return result


def archive_contents(path, revision, wanted):
    bundle_files, auxiliary = {}, {}
    files_wanted = {"allowlist.json", "tiers/tier-1/retired-conjectures.json"}
    with tarfile.open(path, "r|gz") as archive:
        for member in archive:
            root, _, relative = member.name.partition("/")
            if root != f"conjectures-tasks-{revision}" or not member.isfile():
                continue
            parts = relative.split("/")
            is_bundle = (
                len(parts) == 3 and parts[0] == "versions"
                and parts[1] in wanted and parts[2] in BUNDLE_FILES
            )
            if relative not in files_wanted and not is_bundle:
                continue
            if member.size > 2_000_000:
                raise ValueError(f"Oversized archive member: {relative}")
            data = archive.extractfile(member).read()
            destination, key = (bundle_files.setdefault(parts[1], {}), parts[2]) if is_bundle else (
                auxiliary, relative,
            )
            if key in destination:
                raise ValueError(f"Duplicate archive member: {relative}")
            destination[key] = data
    return bundle_files, auxiliary


def source_links(source, slug):
    citations = source.get("references", [])
    urls = list(dict.fromkeys(
        match.group().rstrip(".,;") for raw in [*citations, source.get("docstring") or ""]
        for match in URL.finditer(raw)
    ))
    def priority(url):
        parts = urlsplit(url)
        if parts.hostname in {"erdosproblems.com", "www.erdosproblems.com"}:
            return 0
        if "Landau%27s_problems" in parts.path and slug != "twinprimes-twin-primes":
            return 2
        return 1

    return sorted(urls, key=priority)


def challenge_imports(data):
    return re.findall(r"^(?:public |private |meta )?import\s+([^\s]+)",
                      data.decode("utf-8"), re.MULTILINE)


def capture_mode(files, task, mode, allow, active, folder, issues, pins):
    task_id = task["task_id"]
    manifest, source, version, trusted = (
        json.loads(files.get(name, b"{}"))
        for name in ("manifest.json", "source-metadata.json", "task-version.json", "trusted-hashes.json")
    )
    if set(files) != BUNDLE_FILES:
        issues("archive_members", task_id=task_id, missing=sorted(BUNDLE_FILES - files.keys()))
    data = files.get("Challenge.lean")
    published = trusted.get("Challenge.lean")
    stored = None
    if data is not None:
        stored = f"targets/{folder.name}/{mode}/Challenge.lean"
        destination = folder / mode / "Challenge.lean"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
    bundle_digest = named_digest(files) if set(files) == BUNDLE_FILES else None
    expected_bundle = task.get("task_bundle_sha256")
    generated_type = manifest.get("generated_target_type_hash")
    environment = version.get("environment", {})
    checks = {
        "challenge_digest_matches": bool(data is not None and sha(data) == published),
        "all_trusted_file_hashes_match": (
            bool(trusted) and manifest.get("trusted_file_hashes") == trusted
            and set(trusted) == BUNDLE_FILES - {"manifest.json", "trusted-hashes.json"}
            and all(name in files and sha(files[name]) == digest for name, digest in trusted.items())
        ),
        "bundle_digest_matches_api_and_allowlist": (
            bool(bundle_digest) and bundle_digest == expected_bundle == allow.get("task_bundle_sha256")
            == active.get("task_bundle_sha256")
        ),
        "target_type_commitments_agree": (
            bool(generated_type)
            and [generated_type] == active.get("target_type_sha256s") == allow.get("target_type_sha256s")
        ),
        "identities_agree": (
            task_id == manifest.get("task_id") == allow.get("task_id") == active.get("task_id")
            and mode == manifest.get("task_mode") == allow.get("mode")
        ),
        "pinned_toolchain_agrees": (
            bool(environment.get("lean_toolchain"))
            and environment.get("lean_toolchain") == pins.get("lean", {}).get("toolchain")
            and environment.get("lean_commit") == pins.get("lean", {}).get("commit")
            and environment.get("mathlib_commit") == pins.get("mathlib", {}).get("commit")
        ),
    }
    for name, passed in checks.items():
        if not passed:
            issues(name, task_id=task_id)
    contract = {key: manifest.get(key) for key in (
        "challenge_module", "solution_module", "target_theorem", "theorem_names", "definition_names",
        "permitted_axioms", "forbidden_dependencies", "timeout_seconds", "max_submission_bytes",
        "adapter_version", "answer_policy", "enable_nanoda", "dependency_identity_sha256",
        "environment_identity_sha256", "known_proof_collisions",
    )}
    return {
        "task_id": task_id, "task_mode": mode, "attempts": task.get("attempts"),
        "bundle_url": None, "challenge_path": stored, "challenge_sha256": sha(data) if data is not None else None,
        "published_challenge_sha256": published, "task_bundle_sha256": expected_bundle,
        "computed_bundle_sha256": bundle_digest, "target_type_sha256s": active.get("target_type_sha256s"),
        "source_type_sha256": source.get("type_hash"),
        "imports": challenge_imports(data) if data is not None else None,
        "machine_contract": contract, "checks": checks,
    }, source, environment


def status(row):
    display = row.get("display_status")
    accepting = row.get("accepting_submissions")
    return {
        "research_open_at_pin": row.get("is_open"), "category": row.get("category"),
        "accepting_submissions": accepting, "display_status": display,
        "bounty_reason": row.get("bounty", {}).get("reason"),
        "pending": display in {"in_review", "solved_documentation_pending", "on_hold"},
        "solved_at": row.get("solved_at"), "added_at": row.get("added_at"),
    }


def capture_target(root, row, page_url, archive_url, reader, bundles, allow, miner, pins, meta):
    slug = row["slug"]
    folder = root / "targets" / slug
    omissions = []

    def archive_issue(field, **context):
        omissions.append(reader.omission(field, archive_url or META, **context))

    source, modes, environments = {}, [], {}
    repo = pins.get("tasks", {}).get("commit")
    detail_url = f"{LIST}/{slug}"
    detail_evidence = None
    for task in row["tasks"]:
        task_id, mode = task["task_id"], task["task_mode"]
        if not SLUG.fullmatch(task_id) or not SLUG.fullmatch(mode):
            raise ValueError("Invalid public task ID or mode")
        mode_record, candidate_source, environment = capture_mode(
            bundles.get(task_id, {}), task, mode, allow.get(task_id, {}),
            miner.get(task_id, {}), folder, archive_issue, pins,
        )
        if candidate_source:
            if source and source != candidate_source:
                archive_issue("mode_source_metadata_agreement", task_id=task_id)
            source = candidate_source
        if environment:
            environments[mode_record["machine_contract"]["environment_identity_sha256"]] = environment
        if repo and task_id in bundles:
            mode_record["bundle_url"] = f"{GITHUB}/conjectures-tasks/tree/{repo}/versions/{task_id}"
        mode_record["machine_contract"].update({
            "max_bundle_bytes": meta.get("max_bundle_bytes"),
            "max_submission_lexical_tokens": 5_000_000,
            "max_submission_lexical_tokens_evidence": f"{DOC}/docs/MINER.md#2-write-your-proof",
            "bundle_format": meta.get("bundle_format"), "reward_target_id": row.get("reward_target_id"),
        })
        modes.append(mode_record)

    links = source_links(source, slug)
    if not links:
        links = source_links({"docstring": row.get("summary")}, slug)
    if not links or not source.get("source_path") or row.get("statement") != source.get("type_pretty"):
        # Only use detail reads for gaps or disagreements in the bulk sources.
        detail = reader.read_json(detail_url)
        detail_evidence = reader.observations[detail_url]
        links = links or [ref["url"] for ref in detail.get("references", []) if ref.get("url")]
    for name in ("theorem", "module", "source_path", "type_pretty"):
        if not source.get(name):
            archive_issue(name)
    if source.get("type_pretty") != row.get("statement"):
        archive_issue("list_archive_statement_agreement")
    if not links:
        omissions.append(reader.omission("source_problem_url", detail_url))
    bounty = row.get("bounty", {})
    quote_record = {
        **bounty, "unit": "Subnet 66 Alpha rao" if meta.get("bounty", {}).get("asset") == "alpha" else None,
        "observed_at_utc": reader.observations[page_url]["observed_at_utc"],
    }
    for field in ("amount_rao", "amount_usd", "as_of", "unit"):
        if quote_record.get(field) is None:
            omissions.append(reader.omission("bounty." + field, page_url))
    for field in ("title", "display_title", "statement", "attempts", "reward_target_id", "problem_id"):
        if row.get(field) is None:
            omissions.append(reader.omission(field, page_url))

    formal = pins.get("formal_conjectures", {})
    metadata = {
        "slug": slug, "problem_id": row.get("problem_id"), "reward_target_id": row.get("reward_target_id"),
        "classification": row.get("classification"), "archived_source_theorem": source.get("theorem"),
        "archived_source_module": source.get("module"), "archived_source_path": source.get("source_path"),
        "source_revision": formal.get("commit"), "upstream_base_revision": formal.get("base_commit"),
        "audit_patch_sha256": formal.get("patch_sha256"), "tasks_revision": repo,
        "source_type_pretty": source.get("type_pretty"), "source_references": source.get("references", []),
        "source_problem_urls": links, "environments_by_sha256": environments, "modes": modes,
        "evidence": {
            "api_page": reader.observations[page_url], "api_detail_url": detail_url,
            "api_detail_observation": detail_evidence, "archive_url": archive_url,
            "miner_tasks_url": TASKS, "bundle_digest_algorithm": HASH_DOC,
        },
        "omissions": omissions,
    }
    write_json(folder / "metadata.json", metadata)
    return {
        "slug": slug, "title": row.get("display_title"), "theorem_name": row.get("title"),
        "problem_id": row.get("problem_id"), "reward_target_id": row.get("reward_target_id"),
        "source_problem_url": links[0] if links else None, "source_problem_urls": links,
        "statement": row.get("statement"),
        "status": status(row), "bounty": quote_record,
        "attempts": {
            "count": row.get("attempts"), "observed_at_utc": quote_record["observed_at_utc"],
            "definition": ATTEMPTS,
        },
        "modes": [{key: mode[key] for key in (
            "task_id", "task_mode", "attempts", "challenge_path", "published_challenge_sha256",
        )} for mode in modes],
        "metadata_path": f"targets/{slug}/metadata.json",
        "evidence": {"api_page": page_url, "api_detail": detail_url, "website": f"{PROBLEMS}/{slug}"},
        "omissions": omissions,
    }


def spot_check(reader, targets, root):
    results = {}
    # Two public contracts across different sources, independent of the archive.
    samples = ("erdos11-erdos-11", "artinprimitiverootsconjecture-artin-primitive-roots-parts-i")
    for slug in samples:
        row = targets.get(slug)
        if not row:
            continue
        url = row["evidence"]["api_detail"]
        detail = reader.read_json(url)
        metadata = json.loads((root / row["metadata_path"]).read_bytes())
        tasks, duplicates = unique(detail.get("tasks", []), "task_id")
        modes = {}
        for mode in metadata["modes"]:
            remote = tasks.get(mode["task_id"], {})
            contract = remote.get("machine_contract", {})
            local = mode["machine_contract"]
            modes[mode["task_id"]] = (
                isinstance(remote.get("challenge_lean"), str)
                and mode["challenge_path"] is not None
                and remote["challenge_lean"].encode("utf-8") == (root / mode["challenge_path"]).read_bytes()
                and remote.get("bundle_url") == mode["bundle_url"]
                and remote.get("task_bundle_sha256") == mode["task_bundle_sha256"]
                and contract.get("target_type_sha256s") == mode["target_type_sha256s"]
                and all(contract.get(key) == local.get(key) for key in (
                    "permitted_axioms", "forbidden_dependencies", "timeout_seconds",
                    "max_submission_bytes", "max_bundle_bytes", "reward_target_id",
                ))
            )
        results[slug] = {
            **reader.observations[url], "duplicate_task_ids": duplicates,
            "statement_matches": detail.get("statement") == row["statement"],
            "accepting_submissions": detail.get("accepting_submissions"),
            "upstream_source_url": detail.get("source_url"), "source_patched": detail.get("source_patched"),
            "exact_bytes_and_selected_contract_fields_match": modes,
        }
    sample_url = f"{PROBLEMS}/erdos11-erdos-11"
    sample_page = reader.get(sample_url)
    return {
        "api_details": results,
        "website_detail": {
            **reader.observations[sample_url],
            "has_target_submit_link": bool(sample_page and re.search(
                rb'href="/submit/erdos11-erdos-11\?mode=formalized"', sample_page.read_bytes(),
            )),
        },
    }


def render(inventory, shortlist):
    counts = inventory["counts"]
    opened = counts["submission_open_targets"]
    modes = counts["submission_open_modes"]
    research = counts["research_open_at_pin"]
    total = counts["api_catalog_total"]
    website = inventory["website"]
    live = website[PROBLEMS]
    rows = [
        "# Conjectures.io catalog snapshot", "",
        f"Observed {inventory['started_at_utc']} through {inventory['completed_at_utc']}. "
        "Times come from separate HTTP reads. Bounties retain the server's quote time.", "",
        f"The public API exposed **{opened} submission-open reward targets** and **{modes} active task IDs**. "
        f"Its live list held {total} targets, of which {research} were marked research open at the pin. "
        f"The API display-status counts were {counts['live_display_statuses']}. "
        "Documentation pending is a closed submission status in this snapshot. "
        "In general, a result awaiting review can coexist with open intake. "
        "The inventory uses `accepting_submissions` and cross-checks `/v1/tasks`. "
        f"[Public API]({PUBLIC_DOC})", "",
        f"The homepage open-bounty count was {website[HOME]['count']} and the How it works open-problem "
        f"count was {website[HOW]['count']}. The catalog page reported {live['count']} cards "
        f"with {len(live['additional_cards'])} extra cards. "
        f"The open cards carrying a website-only test label numbered {live['api_open_cards_with_test_only_note']}. "
        "The API marked these targets as accepting submissions. "
        f"Actual admission is UNVERIFIED. [Home]({HOME}) "
        f"[How it works]({HOW}) [Problems]({PROBLEMS}) [Sample detail]({PROBLEMS}/erdos11-erdos-11)", "",
        f"The separate API index lists {counts['api_index_families']} problem families. It includes "
        f"{counts['indexed_non_live_targets']} non-live slugs. See their published retirement or hold "
        f"data in [inventory.json](inventory.json). [Catalog index]({INDEX})", "",
        "Attempt counts represent API submissions across both directions and pin rotations. "
        "Per-mode counts identify the current task ID. Amounts are integer Alpha rao on subnet 66. "
        "USD values are the API's display quotes. "
        f"[Public API]({PUBLIC_DOC}) [Submission terms]({TERMS})", "",
        "Each Challenge link points to the original bytes from the immutable task archive. The "
        "contract file records the published SHA-256 and local hash, task identity, import list, "
        "axioms, dependency exclusions, limits, toolchain and source revision. "
        "The published challenge templates contain placeholders.", "",
        f"There were {len(inventory['omissions'])} unresolved observations and "
        f"{len(inventory['failures'])} HTTP or parse failures. Per-row timestamps, statuses and "
        "checks are in the JSON inventory. [Checks and observations](inventory.json)", "",
        "## Reproduce or check", "",
        "From the checkout root, use Python 3.11 or later and curl. Capture into a fresh directory. "
        "The reader processes the pinned archive in a temporary directory and writes the selected source files.", "",
        "```sh",
        "PYTHONDONTWRITEBYTECODE=1 python3 catalog/read_catalog.py capture test/scratch/catalog-replay",
        "PYTHONDONTWRITEBYTECODE=1 python3 catalog/read_catalog.py check catalog",
        "PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s catalog -v",
        "```", "",
        "## Open reward targets", "",
        "| Slug | Title | Source problem | Attempts | Alpha rao | Quoted USD | Challenge files and contract |",
        "| --- | --- | --- | ---: | ---: | ---: | --- |",
    ]

    def cell(value):
        return "UNVERIFIED" if value is None else str(value).replace("|", r"\|").replace("\n", " ")

    for row in inventory["targets"]:
        source = f"[Source](<{row['source_problem_url']}>)" if row["source_problem_url"] else "UNVERIFIED"
        links = [
            f"[{m['task_mode']}]({m['challenge_path']})" if m["challenge_path"] else "UNVERIFIED"
            for m in row["modes"]
        ]
        links.append(f"[Contract]({row['metadata_path']})")
        rows.append("| " + " | ".join(map(cell, (
            row["slug"], row["title"], source, row["attempts"]["count"], row["bounty"].get("amount_rao"),
            row["bounty"].get("amount_usd"), " · ".join(links),
        ))) + " |")
    rows += ["", "## Provisional screening", "",
             "These are intake leads based on the catalog text. Literature and exact scope remain "
             "UNVERIFIED. No proof search was run.", ""]
    for label, entries in (("Candidates", shortlist["candidates"]), ("Alternates", shortlist["alternates"])):
        rows += [f"### {label}", ""]
        for entry in entries:
            slug = entry["slug"]
            rows.append(f"- `{slug}` — {entry['lead']}")
        rows.append("")
    return "\n".join(rows)


def capture(root):
    started = utc()
    with tempfile.TemporaryDirectory(prefix=".catalog-downloads-", dir=root) as temporary:
        reader = Reader(temporary)
        docs = (
            HOW, TERMS,
            "https://raw.githubusercontent.com/conjectures-io/conjectures-validator/main/docs/MINER.md",
            "https://raw.githubusercontent.com/conjectures-io/conjectures-validator/main/docs/PUBLIC_API.md",
        )
        for url in docs:
            reader.get(url)
        meta = reader.read_json(META)
        system = reader.read_json(SYSTEM)
        scoped, pages = read_pages(reader, LIST, 100)
        miner_feed = reader.read_json(TASKS)
        index_feed = reader.read_json(INDEX)
        final_count = reader.read_json(f"{LIST}?limit=500&offset=0")
        live, dup_slugs = unique((row for row, _ in scoped), "slug")
        _, dup_targets = unique(live.values(), "reward_target_id")
        _, dup_problems = unique(live.values(), "problem_id")
        page_of = {row["slug"]: url for row, url in scoped}
        for slug in live:
            if not SLUG.fullmatch(slug):
                raise ValueError("Invalid public slug")
        open_rows = [row for row in live.values() if row["accepting_submissions"] is True]
        wanted_rows = [mode for row in open_rows for mode in row["tasks"]]
        wanted, dup_modes = unique(wanted_rows, "task_id")
        miner, dup_miner = unique(miner_feed.get("tasks", []), "task_id")
        pins = {pin["component"]: pin for pin in meta.get("pins", [])}
        website = website_counts(reader, live)
        revision = pins.get("tasks", {}).get("commit")
        archive_url, archive_sha = None, None
        bundles, aux = {}, {}
        if COMMIT.fullmatch(revision or ""):
            archive_url = f"https://codeload.github.com/conjectures-io/conjectures-tasks/tar.gz/{revision}"
            path = reader.get(archive_url)
            if path:
                with path.open("rb") as stream:
                    archive_sha = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
                try:
                    bundles, aux = archive_contents(path, revision, wanted)
                except (ValueError, tarfile.TarError) as exc:
                    reader.failures.append({
                        **reader.observations[archive_url], "status": "UNVERIFIED", "reason": str(exc),
                    })
        allowlist = json.loads(aux.get("allowlist.json", b"{}"))
        allow, dup_allow = unique(allowlist.get("allowed_task_bundles", []), "task_id")
        retirement = json.loads(aux.get("tiers/tier-1/retired-conjectures.json", b"{}"))
        archived_retirements, dup_retired = unique(retirement.get("retired", []), "theorem")
        indexed_non_live = {}
        for family in index_feed.get("items", []):
            for entry in [family, *family["variants"]]:
                slug = entry["slug"]
                if slug not in live:
                    record = indexed_non_live.setdefault(slug, {
                        "slug": slug, "retired_index_flag": entry["retired"], "accepting_submissions": False,
                        "evidence": [INDEX, f"{LIST}/{slug}"],
                    })
                    if entry.get("source_theorem") in archived_retirements:
                        record["archived_status"] = {
                            key: archived_retirements[entry["source_theorem"]].get(key)
                            for key in ("pool_status", "retired_on", "reason_code", "decision_url")
                        }
        # Variants in the public index omit theorem names. Match the retired archive via
        # the published slug normalization and only retain unambiguous matches.
        archive_by_slug = {}
        for entry in archived_retirements.values():
            slug = re.sub("[^a-z0-9]+", "-", entry["theorem"].lower()).strip("-")
            archive_by_slug.setdefault(slug, []).append(entry)
        for slug, record in indexed_non_live.items():
            candidates = archive_by_slug.get(slug, [])
            if "archived_status" not in record and len(candidates) == 1:
                record["archived_status"] = {key: candidates[0].get(key) for key in (
                    "pool_status", "retired_on", "reason_code", "decision_url",
                )}
        targets = {
            row["slug"]: capture_target(
                root, row, page_of[row["slug"]], archive_url, reader, bundles, allow, miner, pins, meta,
            ) for row in open_rows
        }
        spot = spot_check(reader, targets, root)
        shortlist = json.loads(Path(__file__).with_name("shortlist.json").read_bytes())
        non_open = [
            {"slug": row["slug"], "reward_target_id": row["reward_target_id"], "status": status(row),
             "evidence_url": page_of[row["slug"]]}
            for row in live.values() if row["slug"] not in targets
        ]
        final_rows, dup_bulk = unique(final_count.get("items", []), "slug")
        final_open = {slug for slug, row in final_rows.items() if row.get("accepting_submissions") is True}
        pin = meta.get("repository_commit")
        website_catalog = website[PROBLEMS]
        counts = {
            "api_catalog_total": pages[0]["total"] if pages else None,
            "api_catalog_unique_slugs": len(live), "api_catalog_pages": len(pages),
            "api_index_families": index_feed.get("total"),
            "indexed_non_live_targets": len(indexed_non_live),
            "research_open_at_pin": sum(row["is_open"] is True for row in live.values()),
            "submission_open_targets": len(targets),
            "submission_open_modes": len(wanted),
            "closed_or_pending_live_targets": len(non_open),
            "miner_tasks_total": miner_feed.get("total"), "miner_unique_task_ids": len(miner),
            "archived_allowlist_modes": len(allow),
            "live_display_statuses": dict(Counter(row["display_status"] for row in live.values())),
            "website_catalog_cards": website_catalog["card_count"],
            "website_additional_cards": len(website_catalog["additional_cards"]),
            "meta_open_conjectures": meta.get("open_conjectures"),
            "meta_bounty_open_targets": meta.get("bounty", {}).get("open_targets"),
        }
        verified = {
            "catalog_pages_contiguous_and_complete": check_pages(pages),
            "catalog_unique_slugs_reward_targets_and_problem_ids": not (dup_slugs or dup_targets or dup_problems),
            "paginated_and_bulk_catalog_agree_on_slug_and_intake": (
                not dup_bulk and set(live) == final_rows.keys() and targets.keys() == final_open
                and final_count.get("total") == len(live)
            ),
            "system_and_catalog_submissions_open_agree": (
                isinstance(system.get("submissions_open"), bool)
                and all(p["submissions_open"] == system["submissions_open"] for p in pages)
                and final_count.get("submissions_open") == system["submissions_open"]
            ),
            "pins_agree": bool(pin) and (
                pin == pins.get("formal_conjectures", {}).get("commit")
                == miner_feed.get("repository_commit") == system.get("repository_commit")
                == index_feed.get("repository_commit") == final_count.get("repository_commit")
                == allowlist.get("repository_commit") == retirement.get("repository_commit")
                and all(p["repository_commit"] == pin for p in pages)
            ),
            "active_unique_modes_equal_miner_feed": (
                not (dup_modes or dup_miner) and wanted.keys() == miner.keys()
                and len(miner) == miner_feed.get("total")
            ),
            "api_catalog_totals_reconciled": len(live) == counts["api_catalog_total"] == meta.get("conjectures"),
            "research_open_count_reconciled": counts["research_open_at_pin"] == meta.get("open_conjectures"),
            "api_bounty_count_reconciled": len(targets) == counts["meta_bounty_open_targets"],
            "api_index_complete": (
                len(index_feed.get("items", [])) == index_feed.get("total")
                and all(record["retired_index_flag"] for record in indexed_non_live.values())
                and set(live) <= {
                    entry["slug"] for family in index_feed.get("items", [])
                    for entry in [family, *family["variants"]]
                }
            ),
            "catalog_website_counts_and_extra_cards_reconciled": (
                not website_catalog["duplicate_card_hrefs"] and not website_catalog["live_slugs_missing"]
                and website_catalog["count"] == website_catalog["card_count"]
                == len(live) + len(website_catalog["additional_cards"])
                and all(card["modes"] == 0 for card in website_catalog["additional_cards"])
                and website[HOW]["count"] == website[HOME]["count"] == len(targets)
            ),
            "archive_allowlist_matches_full_catalog_modes": (
                not dup_allow and set(allow) == {
                    task["task_id"] for row in live.values() for task in row["tasks"]
                }
            ),
            "archive_retired_count_reconciled": not dup_retired and len(archived_retirements) == len(indexed_non_live),
            "sample_api_details_match_archived_challenges": len(spot["api_details"]) == 2 and all(
                obs["statement_matches"] and obs["accepting_submissions"] is True
                and not obs["duplicate_task_ids"] and all(obs["exact_bytes_and_selected_contract_fields_match"].values())
                for obs in spot["api_details"].values()
            ),
        }
        omissions = [omission | {"slug": slug} for slug, row in targets.items() for omission in row["omissions"]]
        for url in (HOME, HOW, PROBLEMS):
            if website[url]["count"] is None:
                omissions.append(reader.omission("website.count", url))
        for record in indexed_non_live.values():
            if "archived_status" not in record:
                record["archived_status"] = None
                omissions.append(reader.omission("archived_status", archive_url or INDEX, slug=record["slug"]))
        for name, passed in verified.items():
            if not passed:
                url = PROBLEMS if name.startswith("catalog_website") else pages[0]["url"]
                omissions.append(reader.omission(name, url))
        if website_catalog["api_open_cards_with_test_only_note"]:
            omissions.append(reader.omission(
                "website.test_only_note_meaning", PROBLEMS,
                affected_open_targets=website_catalog["api_open_cards_with_test_only_note"],
                cross_checks=[pages[0]["url"], TASKS, spot["website_detail"]["url"]],
            ))
        inventory = {
            "started_at_utc": started, "completed_at_utc": utc(), "counts": counts, "checks": verified,
            "pages": pages, "website": website, "spot_checks": spot, "pins": pins,
            "task_archive": {"url": archive_url, "sha256": archive_sha},
            "pool_contract": {
                key: meta.get(key) for key in ("repository_commit", "pins_sha256", "bundle_format",
                                               "max_bundle_bytes", "credit_price_rao", "credits_per_attempt")
            },
            "pool_bounty": meta.get("bounty"), "system_status": system,
            "observations": list(reader.observations.values()), "failures": reader.failures,
            "omissions": omissions,
            "status_scope": {
                "submission_open_evidence": [LIST, TASKS, SYSTEM],
                "website_test_only_note": "UNVERIFIED meaning. Public API intake and sampled website detail indicate availability. No submission or admission was attempted.",
                "retired_and_held_evidence": [INDEX, archive_url],
            },
            "duplicates_and_set_differences": {
                "slug": dup_slugs, "reward_target_id": dup_targets, "problem_id": dup_problems,
                "catalog_task_id": dup_modes, "miner_task_id": dup_miner, "allowlist_task_id": dup_allow,
                "catalog_open_task_ids_missing_from_miner": sorted(wanted.keys() - miner.keys()),
                "miner_task_ids_missing_from_catalog_open": sorted(miner.keys() - wanted.keys()),
                "open_slugs_added_in_bulk_read": sorted(final_open - targets.keys()),
                "open_slugs_missing_in_bulk_read": sorted(targets.keys() - final_open),
            },
            "non_open_live_targets": non_open, "indexed_non_live_targets": list(indexed_non_live.values()),
            "targets": list(targets.values()),
        }
        write_json(root / "inventory.json", inventory)
        write_json(root / "triage.json", [
            {"slug": slug, "status": "NOT_INDIVIDUALLY_TRIAGED", "class": None,
             "literature": "UNVERIFIED"} for slug in targets
        ])
        (root / "inventory.md").write_text(render(inventory, shortlist), encoding="utf-8")
        return inventory


def validate(root):
    inventory = json.loads((root / "inventory.json").read_bytes())
    targets = inventory["targets"]
    ledger = json.loads((root / "triage.json").read_bytes())
    shortlist = json.loads(Path(__file__).with_name("shortlist.json").read_bytes())
    slugs = {row["slug"] for row in targets}
    assert len(slugs) == len(targets)
    assert len({row["reward_target_id"] for row in targets}) == len(targets)
    assert len(ledger) == len(targets) and {row["slug"] for row in ledger} == slugs
    assert all(row["status"] == "NOT_INDIVIDUALLY_TRIAGED" and row["class"] is None
               and row["literature"] == "UNVERIFIED" for row in ledger)
    combined = [*shortlist["candidates"], *shortlist["alternates"]]
    assert len(shortlist["candidates"]) == 12
    assert len({row["slug"] for row in combined}) == len(combined)
    task_ids, checked_challenges = set(), set()
    missing = Counter()
    for row in targets:
        assert row["status"]["accepting_submissions"] is True
        meta = json.loads((root / row["metadata_path"]).read_bytes())
        assert meta["reward_target_id"] == row["reward_target_id"] and meta["omissions"] == row["omissions"]
        omissions = {omission["field"] for omission in row["omissions"]}
        missing.update(omissions)
        for key in ("title", "source_problem_url", "statement", "reward_target_id"):
            assert row[key] is not None or key in omissions
        assert row["attempts"]["count"] is not None or "attempts" in omissions
        for key in ("amount_rao", "amount_usd", "as_of", "unit"):
            assert row["bounty"].get(key) is not None or f"bounty.{key}" in omissions
        assert row["bounty"]["observed_at_utc"] == row["attempts"]["observed_at_utc"]
        assert {m["task_id"] for m in row["modes"]} == {m["task_id"] for m in meta["modes"]}
        for mode in meta["modes"]:
            task_id = mode["task_id"]
            assert task_id not in task_ids
            task_ids.add(task_id)
            if mode["challenge_path"] is None:
                assert "archive_members" in omissions
                continue
            data = (root / mode["challenge_path"]).read_bytes()
            assert sha(data) == mode["challenge_sha256"]
            assert mode["imports"] == challenge_imports(data)
            if all(mode["checks"].values()):
                assert sha(data) == mode["published_challenge_sha256"]
                assert all(DIGEST.fullmatch(mode[key]) for key in (
                    "published_challenge_sha256", "task_bundle_sha256", "computed_bundle_sha256",
                ))
                assert mode["task_bundle_sha256"] == mode["computed_bundle_sha256"]
                assert set(mode["machine_contract"]["permitted_axioms"]) == AXIOMS
                assert mode["machine_contract"]["forbidden_dependencies"]
                assert mode["machine_contract"]["timeout_seconds"] > 0
                assert mode["machine_contract"]["max_submission_bytes"] > 0
                assert mode["machine_contract"]["max_bundle_bytes"] > 0
                assert mode["machine_contract"]["environment_identity_sha256"] in meta["environments_by_sha256"]
                checked_challenges.add(mode["challenge_path"])
    counts = inventory["counts"]
    if inventory["checks"]["catalog_pages_contiguous_and_complete"]:
        assert check_pages(inventory["pages"])
    assert len(targets) == counts["submission_open_targets"]
    assert len(task_ids) == counts["submission_open_modes"]
    assert all(o["status"] == "UNVERIFIED" and {"url", "http_status", "observed_at_utc"} <= o.keys()
               for o in inventory["omissions"])
    return {
        "unique_targets": len(targets), "unique_task_ids": len(task_ids),
        "verified_challenges": len(checked_challenges),
        "missing_shortlist_slugs": sorted({row["slug"] for row in combined} - slugs),
        "per_target_omissions_by_field": dict(missing),
        "all_omissions": len(inventory["omissions"]), "failures": len(inventory["failures"]),
        "failed_reconciliation_checks": [k for k, passed in inventory["checks"].items() if not passed],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("capture", "check"))
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    if args.action == "capture":
        args.directory.mkdir(parents=True, exist_ok=True)
        if (args.directory / "inventory.json").exists() or (args.directory / "targets").exists():
            parser.error("capture needs a fresh output directory")
        capture(args.directory)
    print(json.dumps(validate(args.directory), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
