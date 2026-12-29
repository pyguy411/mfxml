#!/usr/bin/env python3
"""Inspect and edit Google Mail filter export files (mailFilters.xml)."""

from __future__ import annotations

import argparse
import re
import shutil
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

ATOM_NS = "http://www.w3.org/2005/Atom"
APPS_NS = "http://schemas.google.com/apps/2006"
NS = {"atom": ATOM_NS, "apps": APPS_NS}

DEFAULT_FILE = Path("mailFilters.xml")

# Gmail's undocumented UI/import limit is roughly 1,450-1,500 chars per criteria field.
APPROX_FIELD_CHAR_LIMIT = 1500
FIELD_CHAR_WARN_RATIO = 0.8
MAX_FILTERS_LIMIT = 1000
FILTER_COUNT_WARN_RATIO = 0.8

CRITERIA_PROPS = (
    "from",
    "to",
    "subject",
    "hasTheWord",
    "doesNotHaveTheWord",
    "hasAttachment",
    "excludeChats",
    "size",
    "sizeOperator",
    "sizeUnit",
)
SENDER_LIST_PROPS = ("from", "to")
TEXT_CRITERIA_PROPS = ("from", "to", "subject", "hasTheWord", "doesNotHaveTheWord")
ACTION_BOOL_LABELS = {
    "shouldArchive": "archive",
    "shouldMarkAsRead": "markRead",
    "shouldStar": "star",
    "shouldTrash": "trash",
    "shouldNeverSpam": "neverSpam",
    "shouldAlwaysMarkAsImportant": "important",
    "shouldNeverMarkAsImportant": "neverImportant",
}
ACTION_VALUE_PROPS = ("label", "forwardTo", "smartLabelToApply")

DOMAIN_RE = re.compile(r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
OR_SPLIT_RE = re.compile(r"\s+OR\s+")
QUOTED_TOKEN_RE = re.compile(r'"[^"]*"|\S+')
DOUBLE_SPACE_RE = re.compile(r" {2,}")
FILTER_ID_PREFIX = "tag:mail.google.com,2008:filter:"

COMMON_EMAIL_DOMAINS = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "google.com",
        "yahoo.com",
        "ymail.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "msn.com",
        "icloud.com",
        "me.com",
        "mac.com",
        "aol.com",
        "proton.me",
        "protonmail.com",
        "fastmail.com",
        "zoho.com",
        "mail.com",
        "gmx.com",
        "comcast.net",
        "att.net",
        "verizon.net",
        "amazonses.com",
        "mailchimp.com",
        "sendgrid.net",
        "constantcontact.com",
    }
)

MULTI_PART_TLDS = frozenset(
    {
        "co.uk",
        "org.uk",
        "gov.uk",
        "ac.uk",
        "com.au",
        "net.au",
        "org.au",
        "co.jp",
        "co.nz",
        "com.br",
        "co.in",
        "co.za",
    }
)


@dataclass
class FilterEntry:
    index: int
    full_id: str
    updated: str
    properties: list[tuple[str, str]] = field(default_factory=list)

    @property
    def short_id(self) -> str:
        if self.full_id.startswith(FILTER_ID_PREFIX):
            return self.full_id[len(FILTER_ID_PREFIX) :]
        return self.full_id

    @property
    def prop_map(self) -> dict[str, str]:
        return dict(self.properties)

    @property
    def has_active_size_filter(self) -> bool:
        return "size" in self.prop_map

    def criteria(self) -> list[tuple[str, str]]:
        result = []
        for name, value in self.properties:
            if name in ("sizeOperator", "sizeUnit") and not self.has_active_size_filter:
                continue
            if name in CRITERIA_PROPS:
                result.append((name, value))
        return result

    def actions(self) -> list[tuple[str, str]]:
        result = []
        for name, value in self.properties:
            if name in ACTION_VALUE_PROPS or name in ACTION_BOOL_LABELS:
                result.append((name, value))
        return result

    def other_properties(self) -> list[tuple[str, str]]:
        known = set(CRITERIA_PROPS) | set(ACTION_VALUE_PROPS) | set(ACTION_BOOL_LABELS)
        return [(name, value) for name, value in self.properties if name not in known]

    def action_summary(self) -> str:
        parts = []
        for name, value in self.actions():
            if name in ACTION_BOOL_LABELS:
                if value.lower() == "true":
                    parts.append(ACTION_BOOL_LABELS[name])
                else:
                    parts.append(f"{ACTION_BOOL_LABELS[name]}={value}")
            else:
                parts.append(f"{name}={value!r}")
        return ", ".join(parts) if parts else "(no actions)"

    def action_signature(self) -> tuple[tuple[str, str], ...]:
        return tuple(sorted((k, v) for k, v in self.actions()))


@dataclass
class MailFilterFeed:
    path: Path
    title: str
    updated: str
    author_name: str
    author_email: str
    entries: list[FilterEntry]


@dataclass
class FieldAnalysis:
    name: str
    raw_value: str
    wrapper: str | None
    terms: list[str]
    kind_counts: dict[str, int]
    duplicates: list[str]
    overlaps: list[tuple[str, str]]
    has_extra_whitespace: bool
    has_leading_at: bool
    mixed_at_style: bool
    compact_len: int
    issues: list[str]


def parse_feed(path: Path) -> MailFilterFeed:
    """Parse a Gmail mailFilters.xml Atom feed."""
    tree = ET.parse(path)
    root = tree.getroot()

    title = (root.findtext("atom:title", default="", namespaces=NS) or "").strip()
    updated = (root.findtext("atom:updated", default="", namespaces=NS) or "").strip()
    author_name = (
        root.findtext("atom:author/atom:name", default="", namespaces=NS) or ""
    ).strip()
    author_email = (
        root.findtext("atom:author/atom:email", default="", namespaces=NS) or ""
    ).strip()

    entries: list[FilterEntry] = []
    for idx, elem in enumerate(root.findall("atom:entry", NS), start=1):
        full_id = (elem.findtext("atom:id", default="", namespaces=NS) or "").strip()
        entry_updated = (
            elem.findtext("atom:updated", default="", namespaces=NS) or ""
        ).strip()
        props: list[tuple[str, str]] = []
        for prop in elem.findall("apps:property", NS):
            name = prop.attrib.get("name", "")
            value = prop.attrib.get("value", "")
            props.append((name, value))
        entries.append(
            FilterEntry(
                index=idx,
                full_id=full_id,
                updated=entry_updated,
                properties=props,
            )
        )

    return MailFilterFeed(
        path=path,
        title=title,
        updated=updated,
        author_name=author_name,
        author_email=author_email,
        entries=entries,
    )


def strip_outer_wrapper(raw: str) -> tuple[str, str | None]:
    """Strip matching outer (...) or {...} wrapper if it encloses the whole value."""
    text = raw.strip()
    if len(text) < 2:
        return text, None

    pairs = {"(": ")", "{": "}"}
    opener = text[0]
    closer = pairs.get(opener)
    if closer is None or text[-1] != closer:
        return text, None

    depth = 0
    in_quotes = False
    for i, ch in enumerate(text):
        if ch == '"':
            in_quotes = not in_quotes
        elif not in_quotes:
            if ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
                if depth == 0 and i != len(text) - 1:
                    return text, None
    return text[1:-1].strip(), opener + closer


def split_terms(raw: str) -> tuple[list[str], str | None]:
    """Split a Gmail sender criteria string into individual terms."""
    inner, wrapper = strip_outer_wrapper(raw)
    if not inner:
        return [], wrapper

    if wrapper == "{}":
        terms = QUOTED_TOKEN_RE.findall(inner)
        return [t.strip() for t in terms if t.strip()], wrapper

    if OR_SPLIT_RE.search(inner):
        terms = OR_SPLIT_RE.split(inner)
        return [t.strip() for t in terms if t.strip()], wrapper

    return [inner.strip()], wrapper


def classify_term(term: str) -> str:
    stripped = term.strip().strip('"')
    if stripped.startswith("@") and "." in stripped[1:]:
        return "@domain"
    if "@" in stripped and not stripped.startswith("@"):
        return "email"
    if DOMAIN_RE.match(stripped):
        return "domain"
    return "keyword"


def normalize_domain_key(term: str) -> str | None:
    """Return lowercase bare domain for email/@domain/domain terms, else None."""
    cleaned = term.strip().strip('"').lower()
    if cleaned.startswith("@") and "." in cleaned[1:]:
        return cleaned[1:]
    if "@" in cleaned:
        _, _, domain = cleaned.partition("@")
        return domain if "." in domain else None
    if DOMAIN_RE.match(cleaned):
        return cleaned
    return None


def find_domain_overlap(term_a: str, term_b: str) -> bool:
    """Return True if term_a is covered by a broader domain term_b."""
    dom_a = normalize_domain_key(term_a)
    dom_b = normalize_domain_key(term_b)
    if not dom_a or not dom_b:
        return False

    kind_a = classify_term(term_a)
    kind_b = classify_term(term_b)
    if kind_b not in ("domain", "@domain"):
        return False

    if dom_a == dom_b:
        # e.g., user@example.com covered by example.com / @example.com,
        # or @example.com vs example.com (equivalent).
        return kind_a != kind_b or term_a.strip().lower() != term_b.strip().lower()

    return dom_a.endswith("." + dom_b)


def format_sender_terms(terms: list[str], syntax: str = "braces") -> str:
    """Format sender terms using Gmail's `{a b c}` shorthand or `a OR b OR c`."""
    if not terms:
        return ""
    if len(terms) == 1:
        return terms[0]
    if syntax == "or":
        return " OR ".join(terms)
    rendered = []
    for term in terms:
        if " " in term and not (term.startswith('"') and term.endswith('"')):
            rendered.append(f'"{term}"')
        else:
            rendered.append(term)
    return "{" + " ".join(rendered) + "}"


def is_strictly_subsumed_by(term_a: str, term_b: str) -> bool:
    """Return True if term_b strictly covers term_a (acyclic partial order)."""
    dom_a = normalize_domain_key(term_a)
    dom_b = normalize_domain_key(term_b)
    if not dom_a or not dom_b:
        return False
    kind_a = classify_term(term_a)
    kind_b = classify_term(term_b)
    if kind_b not in ("domain", "@domain"):
        return False
    if dom_a == dom_b:
        return kind_a == "email" or (kind_a == "@domain" and kind_b == "domain")
    return dom_a.endswith("." + dom_b)


def estimate_compact_length(terms: list[str]) -> int:
    """Estimate length using Gmail's `{a b c}` OR shorthand (quoting phrases)."""
    deduped = list(dict.fromkeys(t.strip() for t in terms if t.strip()))
    return len(format_sender_terms(deduped, syntax="braces"))


def check_field_char_limit(raw: str) -> str | None:
    """Return a warning message if a criteria field approaches/exceeds Gmail's limit."""
    length = len(raw)
    warn_at = int(APPROX_FIELD_CHAR_LIMIT * FIELD_CHAR_WARN_RATIO)
    pct = (length / APPROX_FIELD_CHAR_LIMIT) * 100
    if length > APPROX_FIELD_CHAR_LIMIT:
        return (
            f"WARNING: {length} chars (~{pct:.1f}%) exceeds ~{APPROX_FIELD_CHAR_LIMIT} "
            "char Gmail limit"
        )
    if length >= warn_at:
        return (
            f"WARNING: {length} chars (~{pct:.1f}%) approaching "
            f"~{APPROX_FIELD_CHAR_LIMIT} char Gmail limit "
            f"(warn >= {warn_at}, real cap ~1,450-1,500)"
        )
    return None


def analyze_sender_field(name: str, raw: str) -> FieldAnalysis:
    terms, wrapper = split_terms(raw)
    kind_counts: dict[str, int] = defaultdict(int)
    seen: dict[str, str] = {}
    duplicates: list[str] = []

    for term in terms:
        kind_counts[classify_term(term)] += 1
        key = term.lower()
        if key in seen:
            duplicates.append(term)
        else:
            seen[key] = term

    unique_terms = list(seen.values())
    overlaps: list[tuple[str, str]] = []
    for i, term_a in enumerate(unique_terms):
        for j, term_b in enumerate(unique_terms):
            if i == j:
                continue
            if find_domain_overlap(term_a, term_b):
                pair = (term_a, term_b)
                if pair not in overlaps:
                    overlaps.append(pair)

    has_extra_ws = bool(DOUBLE_SPACE_RE.search(raw)) or raw != raw.strip()
    has_at = kind_counts.get("@domain", 0) > 0
    has_bare_domain = kind_counts.get("domain", 0) > 0
    mixed_at_style = has_at and has_bare_domain

    # Compute deduplicated normalized compact length for savings estimate.
    normalized_for_size = [
        t[1:] if classify_term(t) == "@domain" else t for t in unique_terms
    ]
    compact_len = estimate_compact_length(normalized_for_size)

    issues: list[str] = []
    if duplicates:
        issues.append(f"duplicate term(s): {', '.join(duplicates)}")
    if overlaps:
        desc = ", ".join(f"{a} <= {b}" for a, b in overlaps)
        issues.append(f"overlapping/subsumed: {desc}")
    if has_extra_ws:
        issues.append("extra whitespace")
    if wrapper == "()":
        issues.append("outer parens (...) add 2 chars")
    if mixed_at_style:
        issues.append("mixes '@domain' and bare 'domain'")
    elif has_at:
        issues.append("leading '@' on domain (bare domain is 1 char shorter)")

    limit_warning = check_field_char_limit(raw)
    if limit_warning:
        issues.append(limit_warning)

    return FieldAnalysis(
        name=name,
        raw_value=raw,
        wrapper=wrapper,
        terms=terms,
        kind_counts=dict(kind_counts),
        duplicates=duplicates,
        overlaps=overlaps,
        has_extra_whitespace=has_extra_ws,
        has_leading_at=has_at,
        mixed_at_style=mixed_at_style,
        compact_len=compact_len,
        issues=issues,
    )


def format_action_items(actions: set[tuple[str, str]]) -> str:
    """Format a set of (name, value) action pairs concisely."""
    parts = []
    for name, value in sorted(actions):
        if name in ACTION_BOOL_LABELS:
            if value.lower() == "true":
                parts.append(ACTION_BOOL_LABELS[name])
            else:
                parts.append(f"{ACTION_BOOL_LABELS[name]}={value}")
        else:
            parts.append(f"{name}={value!r}")
    return ", ".join(parts) if parts else "(no actions)"


def extra_criteria_summary(entry: FilterEntry, exclude_field: str) -> str:
    """Summarize any criteria on entry other than exclude_field."""
    extras = [
        f"{name}={value!r}" for name, value in entry.criteria() if name != exclude_field
    ]
    return ", ".join(extras)


def describe_action_relation(entries: list[FilterEntry]) -> str:
    """Compare action sets across overlapping filters."""
    sigs = [set(e.action_signature()) for e in entries]
    if all(s == sigs[0] for s in sigs[1:]):
        return "identical actions (redundant)"

    if len(entries) == 2:
        a_entry, b_entry = entries
        a_sig, b_sig = sigs
        if a_sig < b_sig:
            extra_only = format_action_items(b_sig - a_sig)
            return (
                f"[{a_entry.index}] actions are a subset of [{b_entry.index}] "
                f"(extra in [{b_entry.index}]: {extra_only})"
            )
        if b_sig < a_sig:
            extra_only = format_action_items(a_sig - b_sig)
            return (
                f"[{b_entry.index}] actions are a subset of [{a_entry.index}] "
                f"(extra in [{a_entry.index}]: {extra_only})"
            )

    shared = set.intersection(*sigs)
    if shared:
        unique_parts = []
        for entry, sig in zip(entries, sigs):
            diff = sig - shared
            if diff:
                unique_parts.append(f"[{entry.index}]: {format_action_items(diff)}")
        detail = f"; unique -> {' | '.join(unique_parts)}" if unique_parts else ""
        return f"partially shared: {format_action_items(shared)}{detail}"

    return "different actions (likely intentional)"


def describe_feed(feed: MailFilterFeed, verbose: bool = False) -> None:
    file_size = feed.path.stat().st_size
    labels: set[str] = set()
    action_counts: dict[str, int] = defaultdict(int)
    criteria_counts: dict[str, int] = defaultdict(int)
    total_sender_terms = 0
    total_raw_chars = 0
    total_compact_chars = 0

    entry_analyses: list[tuple[FilterEntry, list[FieldAnalysis]]] = []
    warnings: list[str] = []
    # Map normalized key -> list of (filter_index, field_name, original_term)
    cross_filter_terms: dict[str, list[tuple[int, str, str]]] = defaultdict(list)
    action_groups: dict[tuple[tuple[str, str], ...], list[int]] = defaultdict(list)

    filter_warn_at = int(MAX_FILTERS_LIMIT * FILTER_COUNT_WARN_RATIO)
    if len(feed.entries) > MAX_FILTERS_LIMIT:
        warnings.append(
            f"filter count {len(feed.entries)} exceeds Gmail limit of {MAX_FILTERS_LIMIT}"
        )
    elif len(feed.entries) >= filter_warn_at:
        warnings.append(
            f"filter count {len(feed.entries)} approaching Gmail limit of "
            f"{MAX_FILTERS_LIMIT} (warn >= {filter_warn_at})"
        )

    for entry in feed.entries:
        for name, value in entry.actions():
            if name == "label":
                labels.add(value)
                action_counts["label"] += 1
            elif name in ACTION_BOOL_LABELS and value.lower() == "true":
                action_counts[ACTION_BOOL_LABELS[name]] += 1
            else:
                action_counts[name] += 1

        action_groups[entry.action_signature()].append(entry.index)

        analyses: list[FieldAnalysis] = []
        for name, value in entry.criteria():
            criteria_counts[name] += 1
            if name in SENDER_LIST_PROPS:
                analysis = analyze_sender_field(name, value)
                analyses.append(analysis)
                total_sender_terms += len(analysis.terms)
                total_raw_chars += len(value)
                total_compact_chars += analysis.compact_len
                for term in dict.fromkeys(analysis.terms):
                    key = normalize_domain_key(term) or term.strip().lower()
                    cross_filter_terms[key].append((entry.index, name, term))
            if name in TEXT_CRITERIA_PROPS:
                limit_warning = check_field_char_limit(value)
                if limit_warning:
                    warnings.append(
                        f"[{entry.index}] {name}: {limit_warning.removeprefix('WARNING: ')}"
                    )
        entry_analyses.append((entry, analyses))

    print(f"File: {feed.path} ({file_size:,} bytes)")
    if feed.title:
        print(f"Title: {feed.title}")
    if feed.author_name or feed.author_email:
        author = f"{feed.author_name} <{feed.author_email}>".strip()
        print(f"Author: {author}")
    if feed.updated:
        print(f"Updated: {feed.updated}")
    print(f"Filters: {len(feed.entries)} (Gmail limit: {MAX_FILTERS_LIMIT:,} filters)")
    print(f"Labels referenced: {len(labels)}")
    if labels:
        print(f"  {', '.join(sorted(labels))}")

    if action_counts:
        action_parts = [f"{k}={v}" for k, v in sorted(action_counts.items())]
        print(f"Actions: {', '.join(action_parts)}")

    if criteria_counts:
        crit_parts = [f"{k}={v}" for k, v in sorted(criteria_counts.items())]
        print(f"Criteria fields: {', '.join(crit_parts)}")

    print(
        f"Sender terms (from/to): {total_sender_terms} total, "
        f"{total_raw_chars:,} chars raw -> ~{total_compact_chars:,} chars compacted "
        f"(saves ~{total_raw_chars - total_compact_chars:,} chars)"
    )
    warn_at = int(APPROX_FIELD_CHAR_LIMIT * FIELD_CHAR_WARN_RATIO)
    print(
        f"Note: Gmail enforces roughly ~{APPROX_FIELD_CHAR_LIMIT} chars per criteria "
        f"field (warning at >= {warn_at} chars; exact limit undocumented)."
    )

    if warnings:
        print("\nWarnings:")
        for warning in warnings:
            print(f"  WARNING: {warning}")

    print("\nFilters:")
    for entry, analyses in entry_analyses:
        print(f"\n  [{entry.index}] id={entry.short_id}")
        print(f"      actions: {entry.action_summary()}")

        analysis_by_name = {a.name: a for a in analyses}
        for name, value in entry.criteria():
            if name in analysis_by_name:
                a = analysis_by_name[name]
                pct = (len(value) / APPROX_FIELD_CHAR_LIMIT) * 100
                kinds = ", ".join(f"{k}:{v}" for k, v in sorted(a.kind_counts.items()))
                savings = len(value) - a.compact_len
                save_note = (
                    f", compact={a.compact_len} (-{savings})" if savings > 0 else ""
                )
                print(
                    f"      {name}: {len(a.terms)} term(s) [{kinds}], "
                    f"{len(value)} chars (~{pct:.1f}% of ~{APPROX_FIELD_CHAR_LIMIT})"
                    f"{save_note}"
                )
                for issue in a.issues:
                    print(f"        ! {issue}")
                if verbose:
                    for term in a.terms:
                        print(f"          - {term} ({classify_term(term)})")
            else:
                if name in TEXT_CRITERIA_PROPS:
                    pct = (len(value) / APPROX_FIELD_CHAR_LIMIT) * 100
                    print(
                        f"      {name}: {value!r} ({len(value)} chars, "
                        f"~{pct:.1f}% of ~{APPROX_FIELD_CHAR_LIMIT})"
                    )
                    limit_warning = check_field_char_limit(value)
                    if limit_warning:
                        print(f"        ! {limit_warning}")
                else:
                    print(f"      {name}: {value!r} ({len(value)} chars)")

        for name, value in entry.other_properties():
            print(f"      [other] {name}: {value!r}")

    # Cross-filter exact matches and domain/email subsumption (avoiding false
    # positives like two distinct @google.com addresses).
    exact_matches: dict[str, list[tuple[int, str, str]]] = defaultdict(list)
    all_occ_list: list[tuple[int, str, str]] = []
    for occs in cross_filter_terms.values():
        for occ in occs:
            all_occ_list.append(occ)
            exact_matches[occ[2].strip().lower()].append(occ)

    shared_exact = {
        key: occs
        for key, occs in exact_matches.items()
        if len({idx for idx, _, _ in occs}) > 1
    }

    seen_subsumed: set[tuple[tuple[int, str, str], tuple[int, str, str]]] = set()
    subsumed_overlaps: list[tuple[tuple[int, str, str], tuple[int, str, str], str]] = []
    for i, occ_a in enumerate(all_occ_list):
        for j, occ_b in enumerate(all_occ_list):
            if i == j or occ_a[0] == occ_b[0] or occ_a[1] != occ_b[1]:
                continue
            if occ_a[2].strip().lower() == occ_b[2].strip().lower():
                continue
            if is_strictly_subsumed_by(occ_a[2], occ_b[2]):
                pair = (occ_a, occ_b)
                reverse_pair = (occ_b, occ_a)
                if pair not in seen_subsumed and reverse_pair not in seen_subsumed:
                    seen_subsumed.add(pair)
                    dom_a = normalize_domain_key(occ_a[2])
                    dom_b = normalize_domain_key(occ_b[2])
                    if (
                        dom_a
                        and dom_a == dom_b
                        and classify_term(occ_a[2]) == "@domain"
                        and classify_term(occ_b[2]) == "domain"
                    ):
                        rel = "same domain (@ vs bare)"
                    elif dom_a and dom_a == dom_b:
                        rel = "email covered by domain"
                    else:
                        rel = "subdomain covered by domain"
                    subsumed_overlaps.append((occ_a, occ_b, rel))

    entry_by_index = {e.index: e for e in feed.entries}

    def format_overlap_line(idx: int, fname: str, term: str) -> str:
        entry = entry_by_index[idx]
        extras = extra_criteria_summary(entry, fname)
        extra_note = f" | also requires: {extras}" if extras else ""
        return f"[{idx}] {fname}: {term} -> {entry.action_summary()}{extra_note}"

    if shared_exact or subsumed_overlaps:
        total_overlaps = len(shared_exact) + len(subsumed_overlaps)
        print(f"\nCross-filter sender overlaps ({total_overlaps}):")
        for key in sorted(shared_exact):
            occs = shared_exact[key]
            entries = [
                entry_by_index[idx] for idx in dict.fromkeys(i for i, _, _ in occs)
            ]
            print(f"\n  exact: {key}")
            for idx, fname, term in occs:
                print(f"    - {format_overlap_line(idx, fname, term)}")
            print(f"    status: {describe_action_relation(entries)}")
        for occ_a, occ_b, rel in subsumed_overlaps:
            entries = [entry_by_index[occ_a[0]], entry_by_index[occ_b[0]]]
            print(f"\n  {rel}: {occ_a[2]} <= {occ_b[2]}")
            print(f"    - {format_overlap_line(*occ_a)}")
            print(f"    - {format_overlap_line(*occ_b)}")
            print(f"    status: {describe_action_relation(entries)}")

    mergeable = {sig: idxs for sig, idxs in action_groups.items() if len(idxs) > 1}
    if mergeable:
        print("\nFilters with identical actions (candidates to merge):")
        for sig, idxs in mergeable.items():
            idx_list = ", ".join(f"[{i}]" for i in idxs)
            sig_desc = (
                ", ".join(f"{k}={v!r}" for k, v in sig) if sig else "(no actions)"
            )
            print(f"  {idx_list}: {sig_desc}")


def base_domain(domain: str) -> str:
    """Return the registrable parent domain for common TLDs."""
    parts = domain.lower().split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in MULTI_PART_TLDS:
        return ".".join(parts[-3:])
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return domain.lower()


def find_domain_collapse_candidates(
    terms: list[str],
) -> list[tuple[str, list[str]]]:
    """Return (domain, matched_terms) pairs with 2+ terms sharing a domain."""
    groups: dict[str, list[str]] = defaultdict(list)
    exact_domains: set[str] = set()

    for term in terms:
        kind = classify_term(term)
        dom = normalize_domain_key(term)
        if not dom:
            continue
        if kind == "email":
            groups[dom].append(term)
        else:
            parent = base_domain(dom)
            if dom == parent:
                exact_domains.add(parent)
            groups[parent].append(term)

    candidates: list[tuple[str, list[str]]] = []
    for domain, matched in groups.items():
        if domain in exact_domains:
            continue
        if len(matched) >= 2:
            candidates.append((domain, matched))
    return candidates


def apply_domain_collapse(
    terms: list[str],
    matched: list[str],
    replacement: str,
) -> list[str]:
    """Replace matched terms with a single replacement at the first match position."""
    matched_keys = {t.lower() for t in matched}
    result: list[str] = []
    inserted = False
    for term in terms:
        if term.lower() in matched_keys:
            if not inserted:
                result.append(replacement)
                inserted = True
        else:
            result.append(term)
    return result


@dataclass
class CompactResult:
    new_value: str
    removed_duplicates: list[str]
    removed_subsumed: list[tuple[str, str]]
    stripped_at_count: int
    collapsed_domains: list[tuple[str, list[str]]] = field(default_factory=list)


def compact_sender_value(
    raw: str,
    *,
    syntax: str = "braces",
    strip_at: bool = True,
    drop_subsumed: bool = True,
) -> CompactResult:
    """Normalize, deduplicate, and compact a from/to criteria string."""
    terms, _ = split_terms(raw)
    cleaned: list[str] = []
    stripped_at_count = 0

    for term in terms:
        normalized = re.sub(r"\s+", " ", term.strip())
        if strip_at and classify_term(normalized) == "@domain":
            normalized = normalized[1:]
            stripped_at_count += 1
        cleaned.append(normalized)

    seen_keys: set[str] = set()
    unique: list[str] = []
    removed_duplicates: list[str] = []
    for term in cleaned:
        key = term.lower()
        if key in seen_keys:
            removed_duplicates.append(term)
        else:
            seen_keys.add(key)
            unique.append(term)

    kept: list[str] = []
    removed_subsumed: list[tuple[str, str]] = []
    if drop_subsumed:
        for term in unique:
            cover = next(
                (other for other in unique if is_strictly_subsumed_by(term, other)),
                None,
            )
            if cover is not None:
                removed_subsumed.append((term, cover))
            else:
                kept.append(term)
    else:
        kept = unique

    new_value = format_sender_terms(kept, syntax=syntax)
    return CompactResult(
        new_value=new_value,
        removed_duplicates=removed_duplicates,
        removed_subsumed=removed_subsumed,
        stripped_at_count=stripped_at_count,
    )


def compact_feed(
    path: Path,
    *,
    output: Path | None = None,
    dry_run: bool = False,
    backup: bool = False,
    syntax: str = "braces",
    strip_at: bool = True,
    drop_subsumed: bool = True,
    collapse_domains: bool = False,
) -> int:
    """Compact from/to criteria across all entries in a mailFilters.xml file."""
    ET.register_namespace("", ATOM_NS)
    ET.register_namespace("apps", APPS_NS)
    tree = ET.parse(path)
    root = tree.getroot()

    changes: list[tuple[int, str, str, CompactResult]] = []
    warnings: list[str] = []
    total_before = 0
    total_after = 0

    entry_elems = list(enumerate(root.findall("atom:entry", NS), start=1))
    entries_meta: dict[int, FilterEntry] = {
        idx: element_to_entry(idx, elem) for idx, elem in entry_elems
    }
    field_records: list[tuple[int, ET.Element, str, str, CompactResult]] = []

    for idx, elem in entry_elems:
        for prop in elem.findall("apps:property", NS):
            name = prop.attrib.get("name", "")
            value = prop.attrib.get("value", "")
            if name in SENDER_LIST_PROPS:
                result = compact_sender_value(
                    value,
                    syntax=syntax,
                    strip_at=strip_at,
                    drop_subsumed=drop_subsumed,
                )
                field_records.append((idx, prop, name, value, result))

    if collapse_domains:
        # Build snapshot of all terms across filters (post-basic-compact) for overlap preview.
        all_filter_terms: list[tuple[int, str, list[str]]] = [
            (idx, name, split_terms(res.new_value)[0])
            for idx, _, name, _, res in field_records
        ]
        stop_prompting = False
        found_candidates = 0
        for idx, _prop, name, _old_value, result in field_records:
            if stop_prompting:
                break
            current_terms, _ = split_terms(result.new_value)
            candidates = find_domain_collapse_candidates(current_terms)
            if not candidates:
                continue
            entry = entries_meta[idx]
            for domain, matched in candidates:
                found_candidates += 1
                replacement = domain if strip_at else f"@{domain}"
                proposed_terms = apply_domain_collapse(
                    current_terms, matched, replacement
                )
                before_str = format_sender_terms(current_terms, syntax=syntax)
                after_str = format_sender_terms(proposed_terms, syntax=syntax)
                savings = len(before_str) - len(after_str)

                print(
                    f"\nCollapse candidate in [{idx}] {name} ({entry.action_summary()}):"
                )
                print(f"  terms: {', '.join(matched)}")
                print(
                    f"  replace with: {replacement} "
                    f"({len(before_str)} -> {len(after_str)} chars, {-savings:+d})"
                )
                if domain in COMMON_EMAIL_DOMAINS:
                    print(
                        f"  WARNING: '{domain}' is a common email provider/platform "
                        "domain — collapsing may match unintended senders!"
                    )

                # Warn if replacement would overlap terms in another filter.
                for other_idx, other_name, other_terms in all_filter_terms:
                    if other_idx == idx:
                        continue
                    for other_term in other_terms:
                        if other_term.lower() == replacement.lower() or (
                            is_strictly_subsumed_by(other_term, replacement)
                        ):
                            other_actions = entries_meta[other_idx].action_summary()
                            print(
                                f"  ! would overlap [{other_idx}] {other_name}: "
                                f"{other_term} ({other_actions})"
                            )

                if dry_run:
                    continue

                try:
                    answer = (
                        input(f"  Collapse into '{replacement}'? [y/N/q]: ")
                        .strip()
                        .lower()
                    )
                except (EOFError, KeyboardInterrupt):
                    print("\nStopping domain collapse prompts.")
                    stop_prompting = True
                    break

                if answer in ("q", "quit"):
                    print("Stopping domain collapse prompts.")
                    stop_prompting = True
                    break
                if answer in ("y", "yes"):
                    current_terms = proposed_terms
                    result.new_value = after_str
                    result.collapsed_domains.append((replacement, matched))
                    print(f"  -> collapsed into '{replacement}'")
                else:
                    print("  -> skipped")

        if found_candidates == 0:
            print("No domain-collapse candidates found.")
        print()

    for idx, prop, name, value, result in field_records:
        total_before += len(value)
        total_after += len(result.new_value)
        if result.new_value != value:
            changes.append((idx, name, value, result))
            prop.attrib["value"] = result.new_value
        limit_warning = check_field_char_limit(result.new_value)
        if limit_warning:
            warnings.append(
                f"[{idx}] {name}: {limit_warning.removeprefix('WARNING: ')}"
            )

    for idx, elem in entry_elems:
        for prop in elem.findall("apps:property", NS):
            name = prop.attrib.get("name", "")
            value = prop.attrib.get("value", "")
            if name not in SENDER_LIST_PROPS and name in TEXT_CRITERIA_PROPS:
                limit_warning = check_field_char_limit(value)
                if limit_warning:
                    warnings.append(
                        f"[{idx}] {name}: {limit_warning.removeprefix('WARNING: ')}"
                    )

    if not changes:
        print(f"No changes needed in {path}.")
    else:
        mode = "Dry run" if dry_run else "Compacted"
        saved = total_before - total_after
        print(
            f"{mode}: {len(changes)} field(s) updated, "
            f"{total_before:,} -> {total_after:,} chars (saved {saved:,} chars)"
        )
        for idx, name, old_val, result in changes:
            delta = len(old_val) - len(result.new_value)
            notes: list[str] = []
            if result.removed_duplicates:
                notes.append(f"removed dup(s): {', '.join(result.removed_duplicates)}")
            if result.removed_subsumed:
                sub = ", ".join(f"{a} <= {b}" for a, b in result.removed_subsumed)
                notes.append(f"removed subsumed: {sub}")
            if result.collapsed_domains:
                col = ", ".join(
                    f"{len(ms)} -> {dom}" for dom, ms in result.collapsed_domains
                )
                notes.append(f"collapsed: {col}")
            if result.stripped_at_count:
                notes.append(f"stripped {result.stripped_at_count} '@'")
            note_str = f" ({'; '.join(notes)})" if notes else ""
            print(
                f"  [{idx}] {name}: {len(old_val)} -> {len(result.new_value)} chars "
                f"(-{delta}){note_str}"
            )
            if dry_run:
                print(f"      - {old_val}")
                print(f"      + {result.new_value}")

    if warnings:
        print("\nWarnings (after compact):")
        for warning in warnings:
            print(f"  WARNING: {warning}")

    if dry_run or not changes:
        return 0

    write_feed_xml(tree, path, output=output, backup=backup)
    return 0


def write_feed_xml(
    tree: ET.ElementTree,
    path: Path,
    *,
    output: Path | None = None,
    backup: bool = False,
) -> None:
    """Write XML feed tree with optional backup and trailing newline."""
    dest = output or path
    if backup and dest.resolve() == path.resolve():
        bak_path = path.with_suffix(path.suffix + ".bak")
        shutil.copy2(path, bak_path)
        print(f"\nBackup written to: {bak_path}")

    tree.write(dest, encoding="UTF-8", xml_declaration=True)
    dest.write_text(dest.read_text(encoding="UTF-8") + "\n", encoding="UTF-8")
    print(f"Wrote: {dest}")


def element_to_entry(idx: int, elem: ET.Element) -> FilterEntry:
    full_id = (elem.findtext("atom:id", default="", namespaces=NS) or "").strip()
    updated = (elem.findtext("atom:updated", default="", namespaces=NS) or "").strip()
    props = [
        (prop.attrib.get("name", ""), prop.attrib.get("value", ""))
        for prop in elem.findall("apps:property", NS)
    ]
    return FilterEntry(index=idx, full_id=full_id, updated=updated, properties=props)


def select_entry_element(
    root: ET.Element,
    *,
    index: int | None = None,
    label: str | None = None,
    filter_id: str | None = None,
) -> tuple[int, ET.Element, FilterEntry]:
    """Select a single <entry> element by 1-based index, exact label, or ID."""
    elems = root.findall("atom:entry", NS)
    if not elems:
        raise ValueError("No filter entries found in file.")

    if index is not None:
        if index < 1 or index > len(elems):
            raise ValueError(f"Filter index {index} out of range (1..{len(elems)}).")
        elem = elems[index - 1]
        return index, elem, element_to_entry(index, elem)

    matches: list[tuple[int, ET.Element, FilterEntry]] = []
    for idx, elem in enumerate(elems, start=1):
        entry = element_to_entry(idx, elem)
        if (
            label is not None
            and entry.prop_map.get("label") == label
            or filter_id is not None
            and filter_id in (entry.short_id, entry.full_id)
        ):
            matches.append((idx, elem, entry))

    if label is not None:
        desc = f"label={label!r}"
    else:
        desc = f"id={filter_id!r}"

    if not matches:
        raise ValueError(f"No filter found matching {desc}.")
    if len(matches) > 1:
        ids = ", ".join(f"[{idx}]" for idx, _, _ in matches)
        raise ValueError(f"Multiple filters match {desc}: {ids}. Use index or --id.")
    return matches[0]


def update_feed_id(root: ET.Element) -> bool:
    """Rebuild <feed><id> filter ID list to match remaining <entry> elements."""
    id_elem = root.find("atom:id", NS)
    if id_elem is None or not id_elem.text:
        return False
    prefix = "tag:mail.google.com,2008:filters:"
    if not id_elem.text.startswith(prefix):
        return False
    short_ids = []
    for idx, elem in enumerate(root.findall("atom:entry", NS), start=1):
        short_id = element_to_entry(idx, elem).short_id
        if short_id:
            short_ids.append(short_id)
    new_id = prefix + ",".join(short_ids)
    if id_elem.text == new_id:
        return False
    id_elem.text = new_id
    return True


def normalize_match_key(term: str) -> str:
    """Normalize a term for case-insensitive matching (stripping outer quotes)."""
    return re.sub(r"\s+", " ", term.strip()).strip('"').lower()


def remove_from_feed(
    path: Path,
    *,
    index: int | None = None,
    label: str | None = None,
    filter_id: str | None = None,
    field_name: str = "from",
    terms: list[str],
    delete_entry: bool = False,
    syntax: str | None = None,
    output: Path | None = None,
    dry_run: bool = False,
    backup: bool = False,
) -> int:
    """Remove term(s) from a filter's from/to field, or delete the whole entry."""
    ET.register_namespace("", ATOM_NS)
    ET.register_namespace("apps", APPS_NS)
    tree = ET.parse(path)
    root = tree.getroot()

    try:
        idx, elem, entry = select_entry_element(
            root, index=index, label=label, filter_id=filter_id
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    mode = "Dry run" if dry_run else "Removed"

    # Deleting the whole entry directly when no terms are given.
    if not terms:
        if not delete_entry:
            print(
                "Error: specify at least one term to remove (or pass --delete-entry).",
                file=sys.stderr,
            )
            return 2
        extras = extra_criteria_summary(entry, "")
        extra_note = f" | criteria: {extras}" if extras else ""
        print(
            f"{'Dry run: would delete' if dry_run else 'Deleted'} "
            f"[{idx}] id={entry.short_id} ({entry.action_summary()}{extra_note})"
        )
        if dry_run:
            return 0
        root.remove(elem)
        if update_feed_id(root):
            print("Updated <feed><id> header.")
        write_feed_xml(tree, path, output=output, backup=backup)
        return 0

    prop = next(
        (
            p
            for p in elem.findall("apps:property", NS)
            if p.attrib.get("name") == field_name
        ),
        None,
    )
    if prop is None:
        print(
            f"Error: filter [{idx}] has no '{field_name}' field.",
            file=sys.stderr,
        )
        return 1

    old_value = prop.attrib.get("value", "")
    parsed_terms, wrapper = split_terms(old_value)
    target_keys = {normalize_match_key(t): t for t in terms}

    existing_keys = {normalize_match_key(t) for t in parsed_terms}
    missing = [orig for key, orig in target_keys.items() if key not in existing_keys]
    if missing:
        print(
            f"Error: term(s) not found in [{idx}] {field_name}: {', '.join(missing)}",
            file=sys.stderr,
        )
        return 1

    kept: list[str] = []
    removed: list[str] = []
    for term in parsed_terms:
        if normalize_match_key(term) in target_keys:
            removed.append(term)
        else:
            kept.append(term)

    if not kept:
        if not delete_entry:
            print(
                f"Error: removing {', '.join(removed)} would leave [{idx}] {field_name} "
                "empty. Pass --delete-entry to delete the whole filter.",
                file=sys.stderr,
            )
            return 1
        other = extra_criteria_summary(entry, field_name)
        other_note = f" | also had criteria: {other}" if other else ""
        print(
            f"{'Dry run: would delete' if dry_run else 'Deleted'} "
            f"[{idx}] id={entry.short_id} ({entry.action_summary()}{other_note}) "
            f"after removing last {field_name} term(s): {', '.join(removed)}"
        )
        if dry_run:
            return 0
        root.remove(elem)
        if update_feed_id(root):
            print("Updated <feed><id> header.")
        write_feed_xml(tree, path, output=output, backup=backup)
        return 0

    chosen_syntax = syntax or ("braces" if wrapper == "{}" else "or")
    new_value = format_sender_terms(kept, syntax=chosen_syntax)
    delta = len(old_value) - len(new_value)
    print(
        f"{mode}: [{idx}] {field_name}: {len(old_value)} -> {len(new_value)} chars "
        f"({-delta:+d}), removed: {', '.join(removed)}"
    )
    if dry_run:
        print(f"    - {old_value}")
        print(f"    + {new_value}")

    limit_warning = check_field_char_limit(new_value)
    if limit_warning:
        print(f"  {limit_warning}")

    if dry_run:
        return 0

    prop.attrib["value"] = new_value
    write_feed_xml(tree, path, output=output, backup=backup)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Inspect and edit Google Mail filter export XML files.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Gmail filter notes:\n"
            "  - Gmail allows up to 1,000 filters per account and caps criteria\n"
            "    fields at roughly ~1,450-1,500 chars (exact limit undocumented).\n"
            "  - `describe` warns at >= 80% of either limit.\n"
            "  - Run `mfxml compact --help` for notes on bare `domain`\n"
            "    vs `@domain` (--keep-at) and interactive --collapse-domains."
        ),
    )
    parser.add_argument(
        "-f",
        "--file",
        type=Path,
        default=None,
        help=f"Path to mail filters XML file (default: {DEFAULT_FILE} in cwd).",
    )
    subparsers = parser.add_subparsers(dest="command")

    describe_parser = subparsers.add_parser(
        "describe",
        help="Show summary, per-filter stats, lengths, and issues (default action).",
    )
    describe_parser.add_argument(
        "path",
        nargs="?",
        type=Path,
        help=f"Path to mail filters XML file (default: {DEFAULT_FILE} in cwd).",
    )
    describe_parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="List every individual term in each from/to filter field.",
    )

    compact_parser = subparsers.add_parser(
        "compact",
        help="Normalize, deduplicate, and compact from/to sender lists.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Notes on bare `domain` vs `@domain` (--keep-at):\n"
            "  Google does not formally document `@domain` vs bare `domain` in\n"
            "  `from:`, and Gmail's tokenizer handles punctuation loosely. In\n"
            "  practice:\n"
            "  - Bare `example.com` (default, 1 char shorter) matches\n"
            "    user@example.com and subdomains like user@mail.example.com.\n"
            "    Theoretically it could also match `example.com` in a display\n"
            "    name or local part.\n"
            "  - Leading `@example.com` (--keep-at) can be stricter on subdomains\n"
            "    (news@mail.example.com does not literally contain @example.com),\n"
            "    is more conservative against display-name false positives, and\n"
            "    preserves the original `@domain` style in diffs.\n"
            "  For maximizing capacity across multi-subdomain senders, bare\n"
            "  `domain` is usually the better default.\n"
            "\n"
            "Notes on --collapse-domains:\n"
            "  - Interactively proposes collapsing 2+ emails sharing a domain\n"
            "    (bob@every.com, tina@every.com -> every.com) AND 2+ sibling\n"
            "    subdomains sharing a base domain (mail.acme.co.uk,\n"
            "    news.acme.co.uk -> acme.co.uk).\n"
            "  - Common multi-part TLDs (co.uk, com.au, etc.) are guarded so\n"
            "    a.co.uk + b.co.uk will not collapse to co.uk.\n"
            "  - Because collapsing widens a rule to the whole root domain\n"
            "    (including other addresses/subdomains), prompts default to N and\n"
            "    warn on common providers (gmail.com, google.com, yahoo.com, etc.)\n"
            "    as well as any new cross-filter overlap."
        ),
    )
    compact_parser.add_argument(
        "path",
        nargs="?",
        type=Path,
        help=f"Path to mail filters XML file (default: {DEFAULT_FILE} in cwd).",
    )
    compact_parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Show planned changes without writing any file.",
    )
    compact_parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Write compacted XML to a different file instead of overwriting.",
    )
    compact_parser.add_argument(
        "--backup",
        action="store_true",
        help="Create a .bak copy before overwriting the input file in place.",
    )
    compact_parser.add_argument(
        "--syntax",
        choices=("braces", "or"),
        default="braces",
        help="OR syntax for multi-term lists: '{a b}' (default) or 'a OR b'.",
    )
    compact_parser.add_argument(
        "--keep-at",
        action="store_true",
        help="Keep leading '@' on '@domain' terms.",
    )
    compact_parser.add_argument(
        "--keep-subsumed",
        action="store_true",
        help="Keep terms already covered by a broader domain in the same filter.",
    )
    compact_parser.add_argument(
        "--collapse-domains",
        action="store_true",
        help="Interactively prompt to collapse 2+ emails/subdomains into a domain.",
    )

    remove_parser = subparsers.add_parser(
        "remove",
        help="Remove term(s) from a filter's from/to field, or delete a filter.",
    )
    target_group = remove_parser.add_mutually_exclusive_group()
    target_group.add_argument(
        "--label",
        default=None,
        help="Select filter by exact label name instead of index.",
    )
    target_group.add_argument(
        "--id",
        dest="filter_id",
        default=None,
        help="Select filter by short or full filter ID instead of index.",
    )
    remove_parser.add_argument(
        "--field",
        choices=SENDER_LIST_PROPS,
        default="from",
        help="Sender field to edit (default: from).",
    )
    remove_parser.add_argument(
        "--delete-entry",
        action="store_true",
        help="Delete the entire filter entry if the field becomes empty (or no terms given).",
    )
    remove_parser.add_argument(
        "--syntax",
        choices=("braces", "or"),
        default=None,
        help="OR syntax for remaining terms (default: preserve existing field style).",
    )
    remove_parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Show planned changes without writing any file.",
    )
    remove_parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Write updated XML to a different file instead of overwriting.",
    )
    remove_parser.add_argument(
        "--backup",
        action="store_true",
        help="Create a .bak copy before overwriting the input file in place.",
    )
    remove_parser.add_argument(
        "items",
        nargs="*",
        help="[INDEX] TERM [TERM ...] (omit INDEX when using --label or --id).",
    )
    return parser


REMOVE_VALUE_FLAGS = ("--label", "--id", "--field", "--syntax", "-o", "--output")
REMOVE_BOOL_FLAGS = ("--delete-entry", "-n", "--dry-run", "--backup", "-h", "--help")


def hoist_remove_flags(args: list[str]) -> list[str]:
    """Allow mixing flags and positional args in `remove` on Python 3.9 argparse."""
    flags: list[str] = []
    positionals: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            positionals.extend(args[i:])
            break
        if arg in REMOVE_VALUE_FLAGS:
            flags.append(arg)
            if i + 1 < len(args):
                flags.append(args[i + 1])
                i += 2
                continue
        elif (
            any(arg.startswith(f"{flag}=") for flag in REMOVE_VALUE_FLAGS)
            or arg in REMOVE_BOOL_FLAGS
        ):
            flags.append(arg)
        else:
            positionals.append(arg)
        i += 1
    return flags + positionals


def normalize_argv(argv: list[str], commands: set[str]) -> list[str]:
    """Allow omitting the default 'describe' subcommand (including with a path arg)."""
    if not argv:
        return ["describe"]

    # Leave top-level help requests untouched.
    if argv[0] in ("-h", "--help"):
        return argv

    # Check whether any known subcommand appears; if not, insert 'describe' after
    # any leading global -f/--file option.
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("-f", "--file"):
            i += 2
            continue
        if arg.startswith("--file="):
            i += 1
            continue
        if arg in commands:
            if arg == "remove":
                return argv[: i + 1] + hoist_remove_flags(argv[i + 1 :])
            return argv
        # First non-global token isn't a subcommand -> default to 'describe'.
        return argv[:i] + ["describe"] + argv[i:]

    return argv + ["describe"]


def resolve_path(args: argparse.Namespace) -> Path:
    sub_path: Path | None = getattr(args, "path", None)
    global_path: Path | None = args.file
    if sub_path is not None and global_path is not None:
        raise ValueError(
            "Specify the XML file path only once (either positional or -f)."
        )
    return sub_path or global_path or DEFAULT_FILE


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    args = parser.parse_args(
        normalize_argv(raw_argv, {"describe", "compact", "remove"})
    )

    try:
        path = resolve_path(args)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if not path.is_file():
        print(f"Error: file not found: {path}", file=sys.stderr)
        return 1

    try:
        if args.command == "describe":
            feed = parse_feed(path)
            describe_feed(feed, verbose=args.verbose)
            return 0
        if args.command == "compact":
            return compact_feed(
                path,
                output=args.output,
                dry_run=args.dry_run,
                backup=args.backup,
                syntax=args.syntax,
                strip_at=not args.keep_at,
                drop_subsumed=not args.keep_subsumed,
                collapse_domains=args.collapse_domains,
            )
        if args.command == "remove":
            index: int | None = None
            terms: list[str]
            if args.label is None and args.filter_id is None:
                if not args.items:
                    print(
                        "Error: provide a filter index (or --label / --id).",
                        file=sys.stderr,
                    )
                    return 2
                try:
                    index = int(args.items[0])
                except ValueError:
                    print(
                        f"Error: expected numeric filter index, got {args.items[0]!r}.",
                        file=sys.stderr,
                    )
                    return 2
                terms = args.items[1:]
            else:
                terms = list(args.items)

            return remove_from_feed(
                path,
                index=index,
                label=args.label,
                filter_id=args.filter_id,
                field_name=args.field,
                terms=terms,
                delete_entry=args.delete_entry,
                syntax=args.syntax,
                output=args.output,
                dry_run=args.dry_run,
                backup=args.backup,
            )
    except ET.ParseError as exc:
        print(f"Error: failed to parse XML in {path}: {exc}", file=sys.stderr)
        return 1

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
