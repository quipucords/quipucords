#!/usr/bin/env python3
"""Helper script to generate the Discovery facts data dictionary doc.

Almost everything in the generated document is derived at *runtime* from
quipucords itself, not by parsing source code:

* raw fact names come from each scanner's own ``raw_facts_template()`` /
  entity models / collectable-fact constants;
* the raw fact -> fingerprint fact mapping comes from the metadata the
  fingerprinter already records for every fact it maps (see
  ``FingerprintTaskRunner._add_fact_to_fingerprint``);
* post-processed network facts are named from the ``PROCESSORS`` registry.

The only thing read from source files is the shell command behind each network
fact, because those only exist in the Ansible role YAML. They are linked to
their fact via Ansible's own ``register:`` name, not by proximity.

Usage:
    python scripts/generate_fact_dictionary.py docs docs/fact-dictionary.md
    python scripts/generate_fact_dictionary.py compare docs/fact-dictionary.md
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
ROLES_GLOB = "quipucords/scanner/network/runner/roles/*/tasks/main.yml"

#: The only hand-written input: fact name -> human-readable description.
DESCRIPTIONS_PATH = REPO_ROOT / "docs" / "fact-descriptions.yaml"

#: Longest command shown in the Markdown table. Only affects the rendered
#: document; fact-dictionary.json always carries the full command.
MAX_COMMAND_CHARS = 100

COLUMN_HEADERS = {
    "name": "Raw fact",
    "description": "Description",
    "role": "Role",
    "fingerprint_facts": "Fingerprint fact",
    "collected_by": "Collected by:",
}

#: Markdown variants: filename suffix -> columns, all rendered from the same
#: JSON. ".md" is the real document -- it is what the API serves and what the
#: release tag carries. The numbered ones are narrower cuts for demo purposes
#: and are deliberately left out of the up-to-date check.
MARKDOWN_VARIANTS = {
    ".md": ("name", "description", "role", "fingerprint_facts", "collected_by"),
    "2.md": ("name", "description", "role", "fingerprint_facts"),
    "3.md": ("name", "description", "fingerprint_facts"),
    "4.md": ("name", "description"),
}

#: Only these are verified by the `compare` subcommand.
CHECKED_SUFFIXES = (".md", ".json")

#: The one command that fixes any failure of the `compare` subcommand.
FIX_COMMAND = "make generate-fact-dictionary"
ERROR_TITLE = "Fact dictionary is out of date"

# Bookkeeping fact that marks role entry; not a collected fact.
ROLE_MARKER_FACT = "internal_host_started_processing_role"
# Sentinel an Ansible role sets when the value is computed by a Processor.
POST_PROCESS_SENTINEL = "QUIPUCORDS_FORCE_POST_PROCESS"

JINJA_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
LOCALE_PREFIX_RE = re.compile(r"^export\s+LANG=C\s+LC_ALL=C(\s+TERM=dumb)?;\s*")
#: lookup('pipe', '<command>') -- runs on the Ansible controller.
LOOKUP_PIPE_RE = re.compile(r"""lookup\(\s*['"]pipe['"]\s*,\s*['"](.+?)['"]\s*\)""")
#: Ansible's own inventory/host variables, not facts Discovery collects.
ANSIBLE_VAR_PREFIX = "ansible_"

#: Section headings, matching the source type names the Discovery UI shows.
SOURCE_LABELS = {
    "network": "Network range",
    "satellite": "Satellite",
    "vcenter": "vCenter Server",
    "openshift": "OpenShift",
    "ansible": "Ansible Controller",
    "rhacs": "RHACS",
}

# Extra raw fact dicts fed to each fingerprint processor so that branches
# choosing between alternative raw fact keys are all exercised. Without these,
# a single pass only records whichever branch an all-empty fact dict happens to
# take. Keep in sync with the conditionals in fingerprinter/runner.py.
FINGERPRINT_BRANCH_SEEDS = {
    "network": (
        {"ifconfig_ip_addresses": ["127.0.0.1"], "ifconfig_mac_addresses": ["a"]},
        {"subman_virt_is_guest": True},
        {"hostnamectl": {"value": {"chassis": "vm"}}},
        {"hostnamectl": {"value": {"chassis": "desktop"}}},
    ),
    "vcenter": ({"vm.dns_name": "host.example.com"},),
}


def setup_django():
    """Bootstrap Django so quipucords modules are importable."""
    sys.path.insert(0, str(REPO_ROOT / "quipucords"))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "quipucords.settings")

    import django

    django.setup()


@dataclass
class Fact:
    """A single raw fact collected by a scanner."""

    name: str
    role: str = ""
    collected_by: str = ""
    #: ``(fingerprint_fact, nested_raw_key_or_empty)`` pairs.
    fingerprint_facts: list[tuple[str, str]] = field(default_factory=list)

    @property
    def is_internal(self) -> bool:
        """Whether this is an intermediate fact rather than a reported one."""
        return self.name.startswith("internal_")


# ---------------------------------------------------------------------------
# Ansible role parsing (network commands only)
# ---------------------------------------------------------------------------


def _parse_roles():
    """Read the network Ansible roles.

    :returns: tuple of (registers, references, roles, expressions) where
        ``registers`` maps a ``register:`` name to the ``raw:`` command that
        produced it, ``references`` maps a fact name to the variable names its
        value refers to, ``roles`` maps a fact name to the role that sets it,
        and ``expressions`` maps a fact name to its ``set_fact`` value.
    """
    registers: dict[str, str] = {}
    references: dict[str, set[str]] = {}
    roles: dict[str, str] = {}
    expressions: dict[str, str] = {}

    for playbook in sorted(REPO_ROOT.glob(ROLES_GLOB)):
        role = playbook.parent.parent.name
        tasks = yaml.safe_load(playbook.read_text()) or []
        for task in tasks:
            if not isinstance(task, dict):
                continue
            if task.get("register") and task.get("raw"):
                registers[task["register"]] = task["raw"]
            set_fact = task.get("set_fact")
            if not isinstance(set_fact, dict):
                continue
            for name, value in set_fact.items():
                references.setdefault(name, set()).update(
                    JINJA_NAME_RE.findall(str(value))
                )
                roles.setdefault(name, role)
                expressions.setdefault(name, str(value))

    return registers, references, roles, expressions


def _commands_for(name, registers, references, _seen=None):
    """Resolve the raw command(s) a fact's value is derived from.

    Follows Ansible's own ``register:`` links, transitively through
    intermediate ``set_fact`` variables, so the command attributed to a fact is
    the one it actually consumes rather than whichever one happens to appear
    above it in the file.
    """
    seen = _seen if _seen is not None else set()
    if name in seen:
        return set()
    seen.add(name)

    commands = set()
    for referenced in references.get(name, ()):
        if referenced in registers:
            commands.add(registers[referenced])
        elif referenced in references:
            commands |= _commands_for(referenced, registers, references, seen)
    return commands


def _clean_command(command):
    """Normalize a shell command for display."""
    return LOCALE_PREFIX_RE.sub("", " ".join(command.split())).strip()


def _describe_expression(name, expression, references):
    """Describe a set_fact value that resolves to no command and no processor.

    These are not all the same thing, and calling them all "derived from other
    facts" is simply wrong: most refer to an Ansible inventory variable, a
    lookup that runs on the controller, or a literal.
    """
    tokens = set(JINJA_NAME_RE.findall(expression))

    # Genuinely built from other collected facts.
    fact_refs = sorted(
        token for token in tokens if token in references and token != name
    )
    if fact_refs:
        return "derived from " + ", ".join(f"`{ref}`" for ref in fact_refs)

    # lookup('pipe', '...') runs on the Ansible controller, not the scanned
    # host, which is a meaningful distinction for a fact dictionary.
    pipe_lookup = LOOKUP_PIPE_RE.search(expression)
    if pipe_lookup:
        return f"`{pipe_lookup.group(1)}` _(run on the Ansible controller)_"

    ansible_vars = sorted(
        token for token in tokens if token.startswith(ANSIBLE_VAR_PREFIX)
    )
    if ansible_vars:
        joined = ", ".join(f"`{var}`" for var in ansible_vars)
        return f"Ansible inventory variable {joined}"

    if "{{" not in expression:
        return "_(constant)_"

    return "_(computed in the role)_"


def network_facts():
    """Collect network scan facts, with the command or processor behind each."""
    from scanner.network.processing import process

    registers, references, roles, expressions = _parse_roles()

    facts = []
    for name in sorted(references):
        if name == ROLE_MARKER_FACT:
            continue

        commands = sorted(
            _clean_command(command)
            for command in _commands_for(name, registers, references)
        )
        processor = process.PROCESSORS.get(name)

        if commands:
            collected_by = "<br>".join(f"`{command}`" for command in commands)
        elif processor is not None:
            module = processor.__module__.rsplit(".", 1)[-1]
            collected_by = f"post-processed by `{module}.{processor.__name__}`"
        else:
            collected_by = _describe_expression(
                name, expressions.get(name, ""), references
            )

        facts.append(Fact(name=name, role=roles[name], collected_by=collected_by))
    return facts


# ---------------------------------------------------------------------------
# Non-network scanners
# ---------------------------------------------------------------------------


def vcenter_facts():
    """Collect vCenter facts from the entity fact-name classes."""
    from scanner.vcenter import utils

    facts = []
    for cls, entity in (
        (utils.VcenterRawFacts, "vm"),
        (utils.HostRawFacts, "host"),
        (utils.ClusterRawFacts, "cluster"),
    ):
        names = sorted(
            name
            for attr, name in vars(cls).items()
            if not attr.startswith("_") and isinstance(name, str)
        )
        facts += [
            Fact(name=name, role=entity, collected_by=f"pyVmomi ({entity})")
            for name in names
        ]
    return facts


def satellite_facts():
    """Collect Satellite facts from the scanner's raw facts template."""
    from scanner.satellite.utils import raw_facts_template

    return [
        Fact(name=name, role="satellite", collected_by="Satellite API")
        for name in sorted(raw_facts_template())
    ]


def _model_field_names(model):
    """Return a pydantic model's field names (pydantic v1 and v2)."""
    return sorted(getattr(model, "model_fields", None) or model.__fields__)


def openshift_facts():
    """Collect OpenShift facts from the OCP entity models and metrics registry."""
    from scanner.openshift import metrics
    from scanner.openshift.entities import OCPCluster, OCPNode, OCPWorkload
    from scanner.openshift.inspect import InspectTaskRunner

    facts = []
    for model, entity in ((OCPCluster, "cluster"), (OCPNode, "node")):
        for name in _model_field_names(model):
            if name in {"kind", "errors"}:
                continue
            facts.append(
                Fact(
                    name=f"{entity}__{name}",
                    role=entity,
                    collected_by=f"OCP API ({entity})",
                )
            )

    for name in InspectTaskRunner.EXTRA_CLUSTER_FACTS:
        collected_by = f"OCP API (`retrieve_{name}`)"
        if name == "workloads":
            fields = ", ".join(_model_field_names(OCPWorkload))
            collected_by += f"<br>fields: {fields}"
        facts.append(Fact(name=name, role="cluster", collected_by=collected_by))

    for name in sorted(metrics.OCP_PROMETHEUS_METRICS):
        facts.append(
            Fact(name=name, role="cluster", collected_by="OCP Prometheus query")
        )
    return facts


def ansible_facts():
    """Collect AAP facts from the inspect runner's fact constants."""
    from scanner.ansible.inspect import InspectTaskRunner

    facts = [
        Fact(name=name, role="ansible", collected_by=f"AAP API (`get_{name}`)")
        for name in InspectTaskRunner.COLLECTABLE_FACTS
    ]
    facts += [
        Fact(name=name, role="ansible", collected_by="computed during inspection")
        for name in InspectTaskRunner.DERIVED_FACTS
    ]
    return sorted(facts, key=lambda fact: fact.name)


def rhacs_facts():
    """Collect RHACS facts from the inspect runner's fact constants."""
    from scanner.rhacs.inspect import InspectTaskRunner

    return [
        Fact(name=name, role="rhacs", collected_by=f"RHACS API (`get_{name}`)")
        for name in sorted(InspectTaskRunner.COLLECTABLE_FACTS)
    ]


def collect_facts():
    """Collect the raw facts of every source type."""
    return {
        "network": network_facts(),
        "satellite": satellite_facts(),
        "vcenter": vcenter_facts(),
        "openshift": openshift_facts(),
        "ansible": ansible_facts(),
        "rhacs": rhacs_facts(),
    }


# ---------------------------------------------------------------------------
# Fingerprint mappings, read back out of the fingerprinter's own metadata
# ---------------------------------------------------------------------------


def _fingerprint_seeds():
    """Build the baseline raw fact dict handed to each fingerprint processor."""
    from scanner.network.utils import raw_facts_template as network_template
    from scanner.satellite.utils import raw_facts_template as satellite_template
    from scanner.vcenter.utils import raw_facts_template as vcenter_template

    return {
        "network": network_template(),
        "satellite": satellite_template(),
        "vcenter": vcenter_template(),
        # OCP facts are nested entity dicts; seed the keys whose formatters
        # iterate their value so the processor runs to completion.
        "openshift": {"node": {"addresses": [], "labels": {}}},
        "ansible": {},
        "rhacs": {},
    }


def fingerprint_mappings():
    """Return ``{source_type: {raw_fact_key: [fingerprint_fact, ...]}}``.

    The fingerprinter records ``raw_fact_key`` in the metadata of every
    fingerprint fact it produces, so running each processor over a template of
    raw facts yields the full mapping without inspecting any source code.
    """
    from fingerprinter.runner import FingerprintTaskRunner
    from quipucords.utils import deepget  # noqa: F401  (imported by runner)

    source = {"server_id": "", "source_name": "", "source_type": ""}
    runner = FingerprintTaskRunner.__new__(FingerprintTaskRunner)

    mappings: dict[str, dict[str, list[str]]] = {}
    for source_type, template in _fingerprint_seeds().items():
        process = getattr(runner, f"_process_{source_type}_fact")
        mapping: dict[str, set[str]] = {}

        passes = [template]
        for overrides in FINGERPRINT_BRANCH_SEEDS.get(source_type, ()):
            passes.append({**template, **overrides})

        for facts in passes:
            fingerprint = process(dict(source, source_type=source_type), facts)
            for fingerprint_key, meta in fingerprint["metadata"].items():
                raw_fact_key = meta.get("raw_fact_key")
                if raw_fact_key:
                    mapping.setdefault(raw_fact_key, set()).add(fingerprint_key)

        mappings[source_type] = {
            raw_key: sorted(values) for raw_key, values in mapping.items()
        }
    return mappings


def attach_fingerprints(all_facts, mappings):
    """Attach fingerprint facts to each raw fact, in place.

    A fingerprint mapping may be keyed on a nested path (``node__capacity__cpu``)
    whose top-level raw fact is ``node``, so unmatched keys are also attached to
    their nearest parent fact.
    """
    for source_type, facts in all_facts.items():
        mapping = dict(mappings.get(source_type, {}))
        by_name = {fact.name: fact for fact in facts}

        for raw_key, fingerprint_facts in sorted(mapping.items()):
            fact = by_name.get(raw_key)
            if fact is None:
                # Walk up a nested path until a declared fact is found.
                parts = raw_key.split("__")
                while len(parts) > 1 and fact is None:
                    parts.pop()
                    fact = by_name.get("__".join(parts))
            if fact is None:
                continue
            for fingerprint_fact in fingerprint_facts:
                entry = (fingerprint_fact, "" if fact.name == raw_key else raw_key)
                if entry not in fact.fingerprint_facts:
                    fact.fingerprint_facts.append(entry)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def load_descriptions(all_facts):
    """Read the hand-written descriptions and check them against reality.

    Descriptions are the one thing here that cannot be derived from the code,
    so they are the one thing that can rot. The full fact list is already
    known, so the mapping is validated in both directions: a key naming a
    fact that does not exist is an error, and a public fact with no
    description is reported as a coverage gap.
    """
    if not DESCRIPTIONS_PATH.is_file():
        raise SystemExit(f"Error: {DESCRIPTIONS_PATH} is missing.")

    described = yaml.safe_load(DESCRIPTIONS_PATH.read_text()) or {}
    # Shown in messages; absolute when pointed outside the repo, as tests do.
    relative = (
        DESCRIPTIONS_PATH.relative_to(REPO_ROOT)
        if DESCRIPTIONS_PATH.is_relative_to(REPO_ROOT)
        else DESCRIPTIONS_PATH
    )

    unknown = []
    for source_type, entries in described.items():
        if source_type not in SOURCE_LABELS:
            unknown.append(f"{source_type} (not a source type)")
            continue
        known = {fact.name for fact in all_facts[source_type]}
        unknown += [
            f"{source_type}.{name}" for name in entries or {} if name not in known
        ]

    if unknown:
        raise SystemExit(
            f"\nError: {relative} describes facts that do not exist:\n"
            + "".join(f"  {entry}\n" for entry in sorted(unknown))
            + "Remove them, or correct the name if the fact was renamed.\n"
        )

    missing = [
        f"{source_type}.{fact.name}"
        for source_type, facts in all_facts.items()
        for fact in facts
        if not fact.is_internal
        and not (described.get(source_type) or {}).get(fact.name)
    ]
    if missing:
        plural = "fact" if len(missing) == 1 else "facts"
        sys.stderr.write(
            f"Warning: {len(missing)} {plural} with no description in {relative}:\n"
            + "".join(f"  {entry}\n" for entry in sorted(missing))
        )

    return described


def build_data(all_facts, version):
    """Build the structured document: the canonical form of the dictionary.

    Keyed by fact name with one value per field, so that a diff between two
    releases points at the fact and field that changed rather than at a
    rewritten table row. The Markdown is rendered from this, never alongside
    it, so the two artifacts cannot disagree.
    """
    described = load_descriptions(all_facts)

    sources = {}
    for source_type in SOURCE_LABELS:
        entries = described.get(source_type) or {}
        sources[source_type] = {
            fact.name: {
                "description": entries.get(fact.name, ""),
                "role": fact.role,
                "collected_by": fact.collected_by,
                "internal": fact.is_internal,
                # {fingerprint fact: nested raw key it came from, or ""}.
                # A mapping rather than a formatted string: one line per
                # mapping in a diff, and nothing for a reader to re-parse.
                "fingerprint_facts": {
                    name: via for name, via in fact.fingerprint_facts
                },
            }
            # Order is whatever each collector produced; it is already
            # deterministic, and re-sorting here would churn the Markdown.
            for fact in all_facts[source_type]
        }
    return {"version": version, "sources": sources}


def render_json(data):
    """Serialise the structured document."""
    return json.dumps(data, indent=2) + "\n"


def _shorten(command):
    """Trim an over-long command so it does not crush the other columns.

    Commands run to 596 characters, and renderers set ``white-space: nowrap``
    on ``<code>``, so one long cell claims its full natural width and leaves
    Description a sliver. Markdown cannot set column widths, so the content
    has to give. The untruncated value is always in fact-dictionary.json.
    """
    if len(command) <= MAX_COMMAND_CHARS:
        return command

    shortened = command[:MAX_COMMAND_CHARS].rstrip() + "..."
    # Cutting mid-code-span would leave the backtick unclosed, which runs the
    # code span on into the rest of the table. Close it.
    if shortened.count("`") % 2:
        shortened += "`"
    return shortened


def _cell(column, name, fact):
    """Render one table cell."""
    if column == "name":
        return f"`{name}`"
    if column == "fingerprint_facts":
        return ", ".join(
            f"`{fingerprint}`" + (f" (via `{via}`)" if via else "")
            for fingerprint, via in fact["fingerprint_facts"].items()
        )
    if column == "collected_by":
        return _shorten(fact["collected_by"]).replace("|", "\\|")
    return str(fact[column]).replace("|", "\\|")


def _table(facts, columns):
    """Render facts as a Markdown table with the given columns."""
    # ":---" only for "Collected by:": it goes last because even truncated it
    # is the widest column, and without the marker its header cell inherits
    # the browser default of a centred <th> over left-aligned commands.
    header = " | ".join(COLUMN_HEADERS[column] for column in columns)
    rule = " | ".join(
        ":---" if column == "collected_by" else "---" for column in columns
    )

    lines = [f"| {header} |", f"| {rule} |"]
    for name, fact in facts:
        cells = " | ".join(_cell(column, name, fact) for column in columns)
        lines.append(f"| {cells} |")
    return lines


def render_document(data, columns=None):
    """Render the structured document as Markdown with the given columns."""
    columns = columns or MARKDOWN_VARIANTS[".md"]
    version = data["version"]
    lines = [
        "# Red Hat Asset Discovery Facts Data Dictionary",
        "",
        f"Red Hat Asset Discovery (quipucords) version: **{version}**",
        "",
        "> **Auto-generated.** Do not edit this file by hand -- run",
        "> `make generate-fact-dictionary` and commit the result.",
        "",
        "Every raw fact Red Hat Asset Discovery collects, the role/API that",
        "collects it, and the fingerprint fact (if any) it is mapped to by the",
        "fingerprinter.",
        "",
        "The copy of this document matching a released version of",
        "Red Hat Asset Discovery is available at:",
        "",
        "* `https://raw.githubusercontent.com/quipucords/quipucords/<version>/docs/fact-dictionary.md`",
        "* `GET /api/v2/fact-dictionary/` with `Accept: text/markdown`, on a",
        "  running Red Hat Asset Discovery server",
        "",
        "`docs/fact-dictionary.json` alongside it holds the same content in",
        "structured form, for tooling and for diffing two releases. That is",
        "what the same endpoint returns by default, without an `Accept` header.",
        "",
    ]
    if "collected_by" in columns:
        lines[-1:] = [
            "It also carries the full text of any command truncated below.",
            "",
        ]

    for source_type, label in SOURCE_LABELS.items():
        facts = list(data["sources"][source_type].items())
        public = [item for item in facts if not item[1]["internal"]]
        internal = [item for item in facts if item[1]["internal"]]

        lines += [f"## {label}", "", f"{len(public)} facts.", ""]
        lines += _table(public, columns)
        lines.append("")

        if internal:
            lines += [
                "<details>",
                f"<summary>{len(internal)} internal facts "
                "(intermediate values, not reported)</summary>",
                "",
            ]
            lines += _table(internal, columns)
            lines += ["", "</details>", ""]

    return "\n".join(lines).rstrip() + "\n"


def generate_documents():
    """Generate every artifact.

    :returns: ``{suffix: <text>}`` for the JSON and each Markdown variant, all
        derived from the same structured data in a single pass.
    """
    setup_django()

    from quipucords.release import infer_version

    all_facts = collect_facts()
    attach_fingerprints(all_facts, fingerprint_mappings())
    data = build_data(all_facts, infer_version())

    documents = {".json": render_json(data)}
    for suffix, columns in MARKDOWN_VARIANTS.items():
        documents[suffix] = render_document(data, columns)
    return documents


def _paths_for(md_path, suffixes=None):
    """Map each artifact suffix to its path, given the main Markdown path."""
    base = str(Path(md_path).with_suffix(""))
    suffixes = suffixes or (".json", *MARKDOWN_VARIANTS)
    return {suffix: Path(base + suffix) for suffix in suffixes}


def create_document_files(md_path):
    """Write every artifact, deriving the other paths from the Markdown one."""
    documents = generate_documents()
    for suffix, path in _paths_for(md_path).items():
        path.write_text(documents[suffix])


def _fail(summary, detail=""):
    """Report a comparison failure and exit non-zero.

    The remedy is always the same single command, so it is stated plainly in
    the message rather than left for the reader to look up. Under GitHub
    Actions the summary is also emitted as a workflow annotation so it shows
    up on the pull request itself, not only in the job log.
    """
    remedy = f"Run '{FIX_COMMAND}' and commit the result."

    if os.environ.get("GITHUB_ACTIONS") == "true":
        sys.stdout.write(f"::error title={ERROR_TITLE}::{summary} {remedy}\n")

    sys.stderr.write(f"\nError: {summary}\n{remedy}\n")
    if detail:
        sys.stderr.write(f"\n{detail}\n")
    sys.exit(1)


def compare_documents(md_path):
    """Exit non-zero if either artifact does not match a fresh generation."""
    documents = generate_documents()

    missing = []
    stale = []
    details = []

    for suffix, path in _paths_for(md_path, CHECKED_SUFFIXES).items():
        if not path.is_file():
            missing.append(str(path))
            continue
        current = path.read_text()
        generated = documents[suffix]
        if current == generated:
            continue
        stale.append(str(path))
        details.append(
            "".join(
                difflib.unified_diff(
                    current.splitlines(keepends=True),
                    generated.splitlines(keepends=True),
                    fromfile=f"{path} (checked in)",
                    tofile=f"{path} (expected)",
                    n=1,
                )
            )
        )

    if missing:
        _fail(f"missing: {', '.join(missing)}")
    if stale:
        _fail(
            f"{', '.join(stale)} does not match the facts the code collects.",
            "Expected changes:\n" + "\n".join(details),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=["docs", "compare"], help="Command to execute"
    )
    parser.add_argument(
        "file_path",
        help="Path to the Markdown file; the .json companion is derived from it",
    )
    args = parser.parse_args()

    if args.command == "docs":
        create_document_files(args.file_path)
    elif args.command == "compare":
        compare_documents(args.file_path)
