#!/usr/bin/env python3
"""
Detect which components should get update PRs.

This script focuses only on "who should be updated".
It writes:
- changed component count
- changed component JSON payload
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import uuid
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

# Why this exists:
# The workflow runs scripts with `python -I` (isolated mode). In isolated mode,
# Python does not include the script directory on `sys.path`.
# We add it explicitly so this script can import shared local helpers.
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from component_update_shared import normalize_component_path, normalize_repo_ref

DEFAULT_PR_TITLE_TEMPLATE = "Update {component} ({old_tag} => {new_tag})"


@dataclass(frozen=True)
class Config:
    source_owner: str
    source_repo: str
    latest_tag: str
    target_repo_url: str
    values_file_path: str
    max_prs_per_run: int
    pr_title_template: str
    verbose: bool


@dataclass(frozen=True)
class ComponentSource:
    component: str
    old_tag: str


def fail(message: str) -> None:
    """Context: shared fail-fast path in the detect workflow step.

    Purpose: terminate execution immediately with a clear error message.
    Input: message (str) describing the violated assumption or runtime error.
    Output: no return value; exits process with status code 1.
    """
    print(f"Error: {message}", file=sys.stderr)
    sys.exit(1)


def read_required_env(name: str) -> str:
    """Context: workflow environment parsing in the detect step.

    Purpose: load a required environment variable and fail hard if missing.
    Input: name (str) of the environment variable.
    Output: trimmed non-empty environment value (str).
    """
    value = os.getenv(name, "").strip()
    if not value:
        fail(f"Missing required environment variable: {name}")
    return value


def read_non_negative_int_env(name: str, default: int) -> int:
    """Context: numeric workflow input parsing for detect configuration.

    Purpose: parse an integer env var and enforce non-negative values.
    Input: name (str) of env var; default (int) fallback when env var is absent.
    Output: validated non-negative integer.
    """
    raw = os.getenv(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError:
        fail(f"Environment variable {name} must be an integer. Got: '{raw}'.")
    if value < 0:
        fail(f"Environment variable {name} must be >= 0. Got: {value}.")
    return value


def load_config() -> Config:
    """Context: initialization phase of component-detection workflow logic.

    Purpose: construct the immutable runtime configuration used by all helpers.
    Input: reads required/optional values from process environment.
    Output: Config dataclass instance with parsed and validated values.
    """
    return Config(
        source_owner=read_required_env("SOURCE_OWNER"),
        source_repo=read_required_env("SOURCE_REPO"),
        latest_tag=read_required_env("NEW_TARGET_REVISION"),
        target_repo_url=read_required_env("TARGET_REPO_URL"),
        values_file_path=read_required_env("PROD_APP_OF_APPS_FILE_PATH"),
        max_prs_per_run=read_non_negative_int_env("MAX_PRS_PER_RUN", 0),
        pr_title_template=os.getenv("PR_TITLE_TEMPLATE", DEFAULT_PR_TITLE_TEMPLATE),
        verbose=os.getenv("VERBOSE", "").strip().lower() == "1",
    )


def gh_api_text(path: str, *, error_message: str, jq: str | None = None) -> str:
    """Context: GitHub API calls made by the detect helper script.

    Purpose: execute `gh api` and return raw text output with fail-fast behavior.
    Input: path (str) API path/query; error_message (str) on failure; jq (optional str) filter.
    Output: stdout text from `gh api`.
    """
    cmd = ["gh", "api", path]
    if jq:
        cmd.extend(["--jq", jq])
    result = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if result.returncode != 0:
        fail(result.stderr.strip() or error_message)
    return result.stdout


def gh_api_json(path: str, *, error_message: str) -> Any:
    """Context: JSON-based GitHub API reads during detection.

    Purpose: call a GitHub API endpoint and parse JSON safely.
    Input: path (str) API path/query; error_message (str) for call/parse failures.
    Output: parsed JSON payload (Any).
    """
    output = gh_api_text(path, error_message=error_message)
    try:
        return json.loads(output or "null")
    except json.JSONDecodeError:
        fail(f"{error_message} Invalid JSON response.")


def get_compare_files(source_owner: str, source_repo: str, head_tag: str, base_tag: str) -> list[str]:
    """Context: per-release diff inspection when selecting component target tag.

    Purpose: list changed file paths between two release tags.
    Input: source_owner (str), source_repo (str), head_tag (str), base_tag (str).
    Output: list of changed file paths (list[str]).
    """
    encoded_base = urllib.parse.quote(base_tag, safe="")
    encoded_head = urllib.parse.quote(head_tag, safe="")
    compare = f"{encoded_base}...{encoded_head}"
    output = gh_api_text(
        f"repos/{source_owner}/{source_repo}/compare/{compare}",
        error_message="Failed to fetch compare data from GitHub API.",
        jq=".files[].filename",
    )
    return [line.strip() for line in output.splitlines() if line.strip()]


def list_releases_until_tags(source_owner: str, source_repo: str, stop_tags: set[str]) -> list[dict[str, Any]]:
    """Context: release history loading before component tag selection.

    Purpose: page through releases until all required tags are seen or history ends.
    Input: source_owner (str), source_repo (str), stop_tags (set[str]).
    Output: releases in API order (newest first) as list of dict objects.
    """
    releases: list[dict[str, Any]] = []
    page = 1
    unresolved = {tag for tag in stop_tags if tag}
    while True:
        chunk = gh_api_json(
            f"repos/{source_owner}/{source_repo}/releases?per_page=100&page={page}",
            error_message="Failed to fetch releases from GitHub API.",
        )
        if not isinstance(chunk, list):
            fail("Unexpected releases API response format.")

        releases.extend(chunk)
        unresolved.difference_update(str(item.get("tag_name") or "") for item in chunk)
        if not unresolved or len(chunk) < 100:
            break
        page += 1
    return releases


def write_output(name: str, value: str) -> None:
    """Context: publishing outputs back to GitHub Actions workflow.

    Purpose: append single-line or multiline-safe values to GITHUB_OUTPUT.
    Input: name (str) output key; value (str) output value.
    Output: no return value; writes to output file.
    """
    output_file = os.environ.get("GITHUB_OUTPUT", "").strip()
    if not output_file:
        fail("GITHUB_OUTPUT is not set")
    if "\n" not in value:
        with open(output_file, "a", encoding="utf-8") as fh:
            fh.write(f"{name}={value}\n")
        return
    marker = f"EOF_{uuid.uuid4().hex}"
    with open(output_file, "a", encoding="utf-8") as fh:
        fh.write(f"{name}<<{marker}\n{value}")
        if not value.endswith("\n"):
            fh.write("\n")
        fh.write(f"{marker}\n")


def render_title_template(template: str, component_name: str, old_tag: str, new_tag: str) -> str:
    """Context: open-PR deduplication in component detection.

    Purpose: render expected PR title for a component/version transition.
    Input: template (str), component_name (str), old_tag (str), new_tag (str).
    Output: rendered PR title (str).
    """
    return (
        template.replace("{component}", component_name)
        .replace("{old_tag}", old_tag)
        .replace("{new_tag}", new_tag)
    )


def resolve_target_repo_identity() -> tuple[str, str]:
    """Context: target repository metadata lookup for open PR checks.

    Purpose: determine owner/repo from workflow environment with fallback parsing.
    Input: reads GITHUB_REPOSITORY_OWNER, GITHUB_REPOSITORY_NAME, GITHUB_REPOSITORY.
    Output: tuple (owner, repo_name).
    """
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "").strip()
    name = os.environ.get("GITHUB_REPOSITORY_NAME", "").strip()
    repo_full = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if (not owner or not name) and "/" in repo_full:
        full_owner, full_name = repo_full.split("/", 1)
        owner = owner or full_owner
        name = name or full_name
    return owner, name


def list_open_pr_titles(owner: str, repo: str) -> set[str]:
    """Context: duplicate PR prevention during detection.

    Purpose: collect titles of all open PRs in the target repository.
    Input: owner (str) and repo (str) of target repository.
    Output: set of PR titles (set[str]).
    """
    if not owner or not repo:
        return set()
    titles: set[str] = set()
    page = 1
    while True:
        pulls = gh_api_json(
            f"repos/{owner}/{repo}/pulls?state=open&per_page=100&page={page}",
            error_message="Failed to fetch open pull requests from GitHub API.",
        )
        if not isinstance(pulls, list):
            fail("Unexpected pull requests API response format.")
        for pr in pulls:
            title = str((pr or {}).get("title") or "")
            if title:
                titles.add(title)
        if len(pulls) < 100:
            break
        page += 1
    return titles


# Why this exists:
# We walk the YAML tree and collect both:
# - source: {repoURL, targetRevision, path}
# - sources: [{repoURL, targetRevision, path}, ...]
def collect_source_entries(data: Any) -> list[dict[str, str]]:
    """Context: parsing app-of-apps YAML to discover candidate component sources.

    Purpose: recursively extract normalized source/sources entries with repo/tag/path.
    Input: data (Any) parsed YAML object tree.
    Output: list of source entry dicts containing repo_url, target_revision, path.
    """
    entries: list[dict[str, str]] = []

    def visit(node: Any) -> None:
        if isinstance(node, dict):
            source = node.get("source")
            if isinstance(source, dict):
                entry = build_entry(source)
                if entry:
                    entries.append(entry)

            sources = node.get("sources")
            if isinstance(sources, list):
                for item in sources:
                    if isinstance(item, dict):
                        entry = build_entry(item)
                        if entry:
                            entries.append(entry)

            for value in node.values():
                visit(value)
            return

        if isinstance(node, list):
            for item in node:
                visit(item)

    visit(data)
    return entries


def build_entry(source: dict[str, Any]) -> dict[str, str] | None:
    """Context: entry normalization for source blocks in YAML traversal.

    Purpose: build one normalized source entry or discard incomplete entries.
    Input: source (dict[str, Any]) with possible repoURL/targetRevision/path fields.
    Output: normalized dict or None when required fields are missing.
    """
    repo_url = str(source.get("repoURL", "")).strip()
    target_revision = str(source.get("targetRevision", "")).strip()
    path_value = normalize_component_path(str(source.get("path", "")))
    if not repo_url or not target_revision or not path_value:
        return None
    return {"repo_url": repo_url, "target_revision": target_revision, "path": path_value}


def changed_files_for_component(compare_files: list[str], component: str) -> list[str]:
    """Context: component-change filtering in compare results.

    Purpose: keep only changed files that belong to a component path.
    Input: compare_files (list[str]) and component (str) path.
    Output: filtered file list for that component (list[str]).
    """
    return [filename for filename in compare_files if filename == component or filename.startswith(component + "/")]


def parse_component_sources(source_entries: list[dict[str, str]], target_repo_ref: str) -> list[ComponentSource]:
    """Context: candidate extraction after YAML source-entry collection.

    Purpose: convert raw source entries into component sources for the target repo only.
    Input: source_entries (list[dict[str, str]]), target_repo_ref (str).
    Output: list of ComponentSource records.
    """
    sources: list[ComponentSource] = []
    for entry in source_entries:
        if normalize_repo_ref(entry["repo_url"]) != target_repo_ref:
            continue
        old_tag = entry["target_revision"].strip()
        component = normalize_component_path(entry["path"])
        if not old_tag or not component:
            continue
        sources.append(ComponentSource(component=component, old_tag=old_tag))
    return sources


def read_yaml_file(values_file_path: str) -> Any:
    """Context: input-file loading before detection begins.

    Purpose: read and parse the configured app-of-apps values YAML file.
    Input: values_file_path (str) path to YAML file in checked-out repository.
    Output: parsed YAML object (Any), defaulting to empty dict for empty files.
    """
    values_path = Path(values_file_path)
    if not values_path.exists():
        fail(f"Values file not found: {values_file_path}")
    try:
        return yaml.safe_load(values_path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001
        fail(f"Could not parse YAML file '{values_file_path}': {exc}")


def build_release_index_by_tag(releases: list[dict[str, Any]], latest_tag: str) -> dict[str, int]:
    """Context: release-order calculations for per-component tag selection.

    Purpose: map release tags to list index and assert latest_tag exists in list.
    Input: releases (list[dict[str, Any]]) and latest_tag (str).
    Output: mapping {tag: index} where lower index means newer release.
    """
    index = {
        str(item.get("tag_name") or "").strip(): idx
        for idx, item in enumerate(releases)
        if str(item.get("tag_name") or "").strip()
    }
    if latest_tag not in index:
        fail(
            "Assumption failed: latest release tag from /releases/latest must exist in /releases list. "
            f"Missing tag: '{latest_tag}'."
        )
    return index


def resolve_selected_tag(
    *,
    releases: list[dict[str, Any]],
    release_index_by_tag: dict[str, int],
    latest_tag: str,
    old_tag: str,
    component: str,
    source_owner: str,
    source_repo: str,
    compare_cache: dict[tuple[str, str], list[str]],
) -> str:
    """Context: core selection logic for component-specific target release.

    Purpose: choose newest release tag with actual component-path changes.
    Input: release metadata/indexes, latest/old tags, component path, repo identity, compare cache.
    Output: selected tag (str) or empty string when no matching release change exists.
    """
    old_idx = release_index_by_tag.get(old_tag)
    if old_idx is None:
        fail(
            "Assumption failed: component old_tag must exist as a release tag in source repository. "
            f"component='{component}', old_tag='{old_tag}'."
        )

    latest_idx = release_index_by_tag[latest_tag]
    if latest_idx >= old_idx:
        fail(
            "Assumption failed: latest release must be newer than component old_tag. "
            f"component='{component}', old_tag='{old_tag}', latest_tag='{latest_tag}'."
        )

    for idx in range(latest_idx, old_idx):
        candidate = releases[idx]
        older = releases[idx + 1]
        candidate_tag = str(candidate.get("tag_name") or "").strip()
        older_tag = str(older.get("tag_name") or "").strip()
        if not candidate_tag or not older_tag:
            continue

        cache_key = (older_tag, candidate_tag)
        compare_files = compare_cache.get(cache_key)
        if compare_files is None:
            compare_files = get_compare_files(source_owner, source_repo, candidate_tag, older_tag)
            compare_cache[cache_key] = compare_files
        if changed_files_for_component(compare_files, component):
            return candidate_tag
    return ""


def build_component_payload(
    *,
    source_owner: str,
    source_repo: str,
    component: str,
    old_tag: str,
    new_tag: str,
    releases_by_tag: dict[str, dict[str, Any]],
    compare_cache: dict[tuple[str, str], list[str]],
) -> dict[str, Any]:
    """Context: workflow matrix payload assembly for one changed component.

    Purpose: construct the output object consumed by downstream PR-creation jobs.
    Input: source repo identity, component/old/new tags, release metadata map, compare cache.
    Output: dict with component_name, old_tag, new_tag, release info, compare URL and path links.
    """
    cache_key = (old_tag, new_tag)
    transition_files = compare_cache.get(cache_key)
    if transition_files is None:
        transition_files = get_compare_files(source_owner, source_repo, new_tag, old_tag)
        compare_cache[cache_key] = transition_files

    compare_url = f"https://github.com/{source_owner}/{source_repo}/compare/{old_tag}...{new_tag}"
    path_diff_links = [
        {
            "filename": filename,
            "compare_sha256_url": f"{compare_url}#diff-{hashlib.sha256(filename.encode()).hexdigest()}",
        }
        for filename in changed_files_for_component(transition_files, component)
    ]

    release = releases_by_tag.get(new_tag) or {}
    return {
        "component_name": component,
        "old_tag": old_tag,
        "new_tag": new_tag,
        "release_name": str(release.get("name") or ""),
        "release_url": str(release.get("html_url") or ""),
        "compare_url": compare_url,
        "path_diff_links": path_diff_links,
    }


def main() -> None:
    """Context: script entrypoint executed by the workflow detect step.

    Purpose: detect components needing updates and emit matrix outputs.
    Input: workflow environment variables and YAML file content.
    Output: writes changed_components_count and changed_components_json to GITHUB_OUTPUT.
    """
    config = load_config()
    yaml_data = read_yaml_file(config.values_file_path)
    all_source_entries = collect_source_entries(yaml_data)
    target_repo_ref = normalize_repo_ref(config.target_repo_url)
    component_sources = parse_component_sources(all_source_entries, target_repo_ref)

    target_owner, target_repo = resolve_target_repo_identity()
    open_pr_titles = list_open_pr_titles(target_owner, target_repo)
    old_tags = {source.old_tag for source in component_sources}
    releases = list_releases_until_tags(config.source_owner, config.source_repo, old_tags | {config.latest_tag})
    release_index_by_tag = build_release_index_by_tag(releases, config.latest_tag)
    releases_by_tag = {str(item.get("tag_name") or ""): item for item in releases}
    compare_cache: dict[tuple[str, str], list[str]] = {}

    changed_components: list[dict[str, Any]] = []
    seen_components: set[str] = set()

    for source in component_sources:
        if source.component in seen_components or source.old_tag == config.latest_tag:
            continue

        selected_tag = resolve_selected_tag(
            releases=releases,
            release_index_by_tag=release_index_by_tag,
            latest_tag=config.latest_tag,
            old_tag=source.old_tag,
            component=source.component,
            source_owner=config.source_owner,
            source_repo=config.source_repo,
            compare_cache=compare_cache,
        )
        if not selected_tag:
            continue

        expected_title = render_title_template(config.pr_title_template, source.component, source.old_tag, selected_tag)
        if expected_title in open_pr_titles:
            continue
        if config.max_prs_per_run > 0 and len(changed_components) >= config.max_prs_per_run:
            break

        changed_components.append(
            build_component_payload(
                source_owner=config.source_owner,
                source_repo=config.source_repo,
                component=source.component,
                old_tag=source.old_tag,
                new_tag=selected_tag,
                releases_by_tag=releases_by_tag,
                compare_cache=compare_cache,
            )
        )
        seen_components.add(source.component)

    if not changed_components:
        fail(
            "No eligible components found in k8s-components compare flow for "
            f"prod-app-of-apps file '{config.values_file_path}'."
        )

    write_output("changed_components_count", str(len(changed_components)))
    write_output("changed_components_json", json.dumps(changed_components, separators=(",", ":")))

    if config.verbose:
        print(f"Detected source entries: {len(all_source_entries)}")
        print(f"Target repo matches: {len(component_sources)}")
        print(f"Changed components: {len(changed_components)}")


if __name__ == "__main__":
    main()
