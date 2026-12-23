from __future__ import annotations

import os
import pathlib
from typing import Any

import yaml

from ..config import CONFIG
from .vault import _yaml_list

CATALOGUE_PATH = CONFIG / "security_catalogue.yaml"


def load_catalogue(path: pathlib.Path | None = None) -> dict[str, Any]:
    target = path or CATALOGUE_PATH
    data = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"invalid security catalogue: {target}")
    return data


def _format_item(item: dict[str, Any]) -> str:
    title = str(item["title"]).strip()
    status = str(item.get("status", "linked")).strip()
    url = item.get("url")
    if url:
        heading = f"- [{title}]({url})"
    else:
        heading = f"- **{title}** *(unlinked)*"
    for extra in item.get("secondary_urls") or []:
        if extra.get("url") and extra.get("label"):
            heading += f" ([{extra['label']}]({extra['url']}))"
    if status == "abuse-pattern-ref":
        heading += " `[abuse-pattern reference only: do not run]`"
    elif status == "unlinked":
        heading += " `[name-only]`"
    desc = str(item.get("description", "")).strip()
    caveats = str(item.get("caveats", "")).strip()
    lic = str(item.get("license", "")).strip()
    ref = str(item.get("source_ref", "")).strip()
    parts = [f"{heading}: {desc}"]
    meta_bits: list[str] = []
    if caveats:
        meta_bits.append(f"Caveat: {caveats}")
    if lic:
        meta_bits.append(f"License/access: {lic}")
    if ref:
        meta_bits.append(f"Source: `{ref}`")
    if meta_bits:
        parts.append("  - " + " | ".join(meta_bits))
    return "\n".join(parts)


def render(catalogue: dict[str, Any]) -> str:
    """Render the deterministic Security & Cyber markdown page.

    Pure function of `catalogue`: no clock, no network, no LLM. Same input YAML always
    produces byte-identical markdown for reproducible vault and docs updates.
    """
    groups = catalogue.get("groups") or []
    items = catalogue.get("items") or []
    cross_refs = catalogue.get("cross_references") or []
    live_sources = catalogue.get("live_sources") or []
    group_keys = [str(g["key"]) for g in groups]

    by_group: dict[str, list[dict[str, Any]]] = {k: [] for k in group_keys}
    for item in items:
        by_group.setdefault(str(item.get("group", "")), []).append(item)

    sections: list[str] = []
    for g in groups:
        key = str(g["key"])
        label = str(g["label"])
        summary = str(g.get("summary", "")).strip()
        group_items = by_group.get(key, [])
        body = "\n".join(_format_item(it) for it in group_items)
        sections.append(f"## {label} ({len(group_items)})\n\n{summary}\n\n{body}\n")

    cross_body = "\n".join(
        f"- [{c['title']}]({c['url']}) (`{c['group']}`, primary: {c['primary_section']}): "
        f"{c['description']} Caveat: {c['caveats']} Source: `{c['source_ref']}`"
        for c in cross_refs
    )

    feed_rows = "\n".join(
        f"| {s['name']} | `{s['status']}` | {s['endpoint']} | {s['notes']} |"
        for s in live_sources
    )

    probed_on = str(catalogue.get("probed_on", "")).strip()
    source_note = str(catalogue.get("source_note", "")).strip()

    frontmatter = (
        "---\n"
        "type: cerebro-security-catalogue\n"
        'title: "Security & Cyber"\n'
        f"count: {len(items)}\n"
        f"cross_refs: {len(cross_refs)}\n"
        f"groups: {_yaml_list(group_keys)}\n"
        f"probed_on: {probed_on}\n"
        "---\n"
    )
    intro = (
        "# Security & Cyber\n\n"
        f"Curated catalogue of {len(items)} security items (plus {len(cross_refs)} cross-references) "
        f"sourced from `{source_note}` (work-specific notes excluded). "
        "Test only systems you own or have explicit authorisation to assess.\n\n"
    )
    feeds_section = (
        "## Live feed status\n\n"
        f"Verified {probed_on} with conservative requests and robots/terms checks.\n\n"
        "| Source | Status | Endpoint | Notes |\n"
        "|---|---|---|---|\n"
        f"{feed_rows}\n"
    )
    cross_section = (
        f"## Cross-references ({len(cross_refs)})\n\n"
        "Mixed-purpose tools whose primary entries sit outside `## Security` in the source note.\n\n"
        f"{cross_body}\n"
    )
    return frontmatter + intro + "\n".join(sections) + "\n" + cross_section + "\n" + feeds_section


def _atomic_write(target: pathlib.Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, target)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def write(settings, *, out_path: pathlib.Path | None = None, catalogue_path: pathlib.Path | None = None) -> dict[str, Any]:
    """Write the rendered Security & Cyber catalogue note.

    When `out_path` is omitted, writes to `Security/index.md` under the vault root
    (or `_scratch/Security/index.md` when `settings.dry_run` is true).
    """
    catalogue = load_catalogue(catalogue_path)
    text = render(catalogue)
    if out_path is None:
        root = (settings.vault_path / "_scratch") if settings.dry_run else settings.vault_path
        target = root / "Security" / "index.md"
    else:
        target = out_path
    _atomic_write(target, text)
    return {
        "path": str(target),
        "count": len(catalogue.get("items") or []),
        "cross_refs": len(catalogue.get("cross_references") or []),
        "groups": [str(g["key"]) for g in catalogue.get("groups") or []],
        "dry_run": bool(getattr(settings, "dry_run", True)) if out_path is None else False,
    }
