#!/usr/bin/env python3
"""Helper script to generate the Quipucords facts data dictionary doc.

Almost everything in the generated document is derived at *runtime* from
quipucords itself, not by parsing source code:

* raw fact names come from each scanner's own ``raw_facts_template()`` /
  entity models / collectable-fact constants;
* the raw fact -> fingerprint fact mapping comes from the metadata the
  fingerprinter already records for every fact it maps (see
  ``FingerprintTaskRunner._add_fact_to_fingerprint``);
* post-processed network facts are named from the ``PROCESSORS`` registry.

The only things read from source files are the shell command behind each
network fact and whether it needs elevated privileges, because those only
exist in the Ansible role YAML. They are linked to their fact via Ansible's
own ``register:`` name, not by proximity.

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

# The only hand-written input: fact name -> the attributes below.
DESCRIPTIONS_PATH = REPO_ROOT / "docs" / "fact-descriptions.json"

# Attributes a fact may carry in DESCRIPTIONS_PATH, and their default.
# An object per fact rather than a bare description string, so that a new
# attribute is added here and nowhere else.
DESCRIBED_ATTRIBUTES = {"description": ""}

# The artifacts generated from the structured data, in the order written.
SUFFIXES = (".md", ".json")

# The one command that fixes any failure of the `compare` subcommand.
FIX_COMMAND = "make generate-fact-dictionary"
ERROR_TITLE = "Fact dictionary is out of date"

# Bookkeeping fact that marks role entry; not a collected fact.
ROLE_MARKER_FACT = "internal_host_started_processing_role"
# Sentinel an Ansible role sets when the value is computed by a Processor.
POST_PROCESS_SENTINEL = "QUIPUCORDS_FORCE_POST_PROCESS"
# The keys an Ansible task loops over, whichever spelling the role uses.
LOOP_KEYS = ("with_items", "loop")

JINJA_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
LOCALE_PREFIX_RE = re.compile(r"^export\s+LANG=C\s+LC_ALL=C(\s+TERM=dumb)?;\s*")
# lookup('pipe', '<command>') -- runs on the Ansible controller.
LOOKUP_PIPE_RE = re.compile(r"""lookup\(\s*['"]pipe['"]\s*,\s*['"](.+?)['"]\s*\)""")
# Ansible's own inventory/host variables, not facts Quipucords collects.
ANSIBLE_VAR_PREFIX = "ansible_"

# Section headings, matching the source type names the Quipucords UI shows.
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
        # An entitlement is only recorded for a list entry that has a name.
        {"subman_consumed": [{"name": "Red Hat Enterprise Linux"}]},
        # Every raw date fact is replaced by system_creation_date. Only the
        # most accurate one present wins, so seed them one pass at a time.
        {"date_filesystem_create": "2024-01-01"},
        {"date_anaconda_log": "2024-01-01"},
        {"date_machine_id": "2024-01-01"},
    ),
    "satellite": (
        # is_redhat is read from os_release when os_name is empty, else os_name.
        {"os_name": "RedHat"},
        # A "virt-who-<n>" hostname is what marks a system as a hypervisor.
        {"hostname": "virt-who-host-1"},
        {"entitlements": [{"name": "Red Hat Enterprise Linux"}]},
        {"registration_time": "2024-01-01 00:00:00"},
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
    # Whether elevated privileges are the only way to collect this fact.
    requires_sudo: bool = False
    # ``(fingerprint_fact, nested_raw_key_or_empty)`` pairs.
    fingerprint_facts: list[tuple[str, str]] = field(default_factory=list)

    @property
    def is_internal(self) -> bool:
        """Whether this is an intermediate fact rather than a reported one."""
        return self.name.startswith("internal_")


@dataclass
class ParsedRoles:
    """What the network Ansible roles declare, indexed by name.

    :ivar registers: ``register:`` name -> the ``raw:`` commands filling it.
    :ivar privileged: the ``register:`` names whose task runs with ``become``.
    :ivar prerequisites: ``register:`` name -> the facts its loop iterates.
    :ivar references: fact name -> the variable names its value refers to.
    :ivar role_of: fact name -> the role that sets it.
    :ivar expressions: fact name -> its ``set_fact`` value.
    """

    registers: dict[str, set[str]] = field(default_factory=dict)
    privileged: set[str] = field(default_factory=set)
    prerequisites: dict[str, set[str]] = field(default_factory=dict)
    references: dict[str, set[str]] = field(default_factory=dict)
    role_of: dict[str, str] = field(default_factory=dict)
    expressions: dict[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Ansible role parsing (network commands only)
# ---------------------------------------------------------------------------


def _parse_roles():
    """Read the network Ansible roles.

    :returns: a :class:`ParsedRoles` of everything the roles declare.

    A register name can be assigned by more than one task -- the etc_release
    role fills ``internal_lsb_release`` from either of two commands, whichever
    its ``when:`` conditions select -- so every command is kept.

    ``become: yes`` is what marks a task as needing elevated privileges on the
    scanned host; the ``when: user_has_sudo`` guard most of them also carry
    only decides whether the attempt is worth making.

    A looping task is recorded as depending on whatever its loop iterates,
    because a loop over an empty list runs nothing at all. Only a loop over a
    Jinja expression counts: the roles also loop over literal path lists,
    which are never empty and so are no prerequisite for anything.
    """
    parsed = ParsedRoles()

    for playbook in sorted(REPO_ROOT.glob(ROLES_GLOB)):
        role = playbook.parent.parent.name
        tasks = yaml.safe_load(playbook.read_text()) or []
        for task in tasks:
            if not isinstance(task, dict):
                continue
            if task.get("register") and task.get("raw"):
                parsed.registers.setdefault(task["register"], set()).add(task["raw"])
                if task.get("become"):
                    parsed.privileged.add(task["register"])
                for key in LOOP_KEYS:
                    loop = str(task.get(key, ""))
                    if "{{" in loop:
                        parsed.prerequisites.setdefault(task["register"], set()).update(
                            JINJA_NAME_RE.findall(loop)
                        )
            set_fact = task.get("set_fact")
            if not isinstance(set_fact, dict):
                continue
            for name, value in set_fact.items():
                parsed.references.setdefault(name, set()).update(
                    JINJA_NAME_RE.findall(str(value))
                )
                parsed.role_of.setdefault(name, role)
                parsed.expressions.setdefault(name, str(value))

    return parsed


def _registers_for(name, registers, references, _seen=None):
    """Resolve the ``register:`` name(s) a fact's value is derived from.

    Follows Ansible's own ``register:`` links, transitively through
    intermediate ``set_fact`` variables, so the task attributed to a fact is
    the one it actually consumes rather than whichever one happens to appear
    above it in the file.
    """
    seen = _seen if _seen is not None else set()
    if name in seen:
        return set()
    seen.add(name)

    found = set()
    for referenced in references.get(name, ()):
        if referenced in registers:
            found.add(referenced)
        elif referenced in references:
            found |= _registers_for(referenced, registers, references, seen)
    return found


def _commands_for(name, registers, references):
    """Resolve the raw command(s) a fact's value is derived from."""
    return {
        command
        for register in _registers_for(name, registers, references)
        for command in registers[register]
    }


def _value_registers(name, parsed, processors, _seen=None):
    """Resolve every register a fact's value can come from.

    Beyond the links :func:`_registers_for` follows, a fact whose value a
    Processor computes is only a sentinel in the role itself: the data really
    comes from the facts the processor declares as its dependencies, so those
    are followed too, transitively and in the same way.
    """
    seen = _seen if _seen is not None else set()
    if name in seen:
        return set()
    seen.add(name)
    try:
        found = _registers_for(name, parsed.registers, parsed.references)
        if found:
            return found
        for dep in getattr(processors.get(name), "DEPS", ()):
            found |= _value_registers(dep, parsed, processors, seen)
        return found
    finally:
        # A register reached down one dependency may also be reachable down
        # the next, so only an unfinished branch is off limits.
        seen.discard(name)


def _requires_sudo(name, parsed, processors, _seen=None):
    """Whether elevated privileges are the only way to collect a fact.

    Two quite different things make a fact unreachable without sudo, and the
    roles combine them, so both are resolved here:

    * every task that can produce the value runs with ``become``. The
      qualifier matters -- a fact with an unprivileged path too is collected
      either way, so it does not require sudo even though one of its tasks
      uses it. The ifconfig role gathers ``ifconfig_mac_addresses`` with a
      privileged task or an unprivileged one depending on what the scan user
      can do, and ``cpu_socket_count`` falls back from dmidecode to
      ``/proc/cpuinfo``. Those alternatives are an either/or.
    * a task's loop iterates a fact that itself requires sudo. That is not an
      alternative but a prerequisite: the three ``eap5_home_*`` facts are read
      by unprivileged ``cat`` and ``ls`` tasks, but only over the EAP_HOME
      candidates, and every task that can find a candidate needs sudo. No
      sudo, no candidates, no iterations, no facts.
    """
    seen = _seen if _seen is not None else set()
    if name in seen:
        return False
    seen.add(name)

    registers = _value_registers(name, parsed, processors)
    if registers and registers <= parsed.privileged:
        return True

    return any(
        _requires_sudo(prerequisite, parsed, processors, seen)
        for register in sorted(registers)
        for prerequisite in sorted(parsed.prerequisites.get(register, ()))
    )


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

    parsed = _parse_roles()

    facts = []
    for name in sorted(parsed.references):
        if name == ROLE_MARKER_FACT:
            continue

        commands = sorted(
            _clean_command(command)
            for command in _commands_for(name, parsed.registers, parsed.references)
        )
        processor = process.PROCESSORS.get(name)

        if commands:
            collected_by = "<br>".join(f"`{command}`" for command in commands)
        elif processor is not None:
            module = processor.__module__.rsplit(".", 1)[-1]
            collected_by = f"post-processed by `{module}.{processor.__name__}`"
        else:
            collected_by = _describe_expression(
                name, parsed.expressions.get(name, ""), parsed.references
            )

        facts.append(
            Fact(
                name=name,
                role=parsed.role_of[name],
                collected_by=collected_by,
                requires_sudo=_requires_sudo(name, parsed, process.PROCESSORS),
            )
        )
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
    """Collect Satellite facts from the scanner's raw facts template.

    The template is not the whole inventory: ``host_fields()`` adds the
    virtual host keys and ``host_subscriptions()`` adds the entitlements,
    and every fact a successful scan returns is persisted unfiltered
    (``scanner/satellite/api.py``). Read those from the scanner's own
    mappings so they are documented too.
    """
    from scanner.satellite.six import ENTITLEMENTS, VIRTUAL_HOST_MAPPING
    from scanner.satellite.utils import raw_facts_template

    facts = [
        Fact(name=name, role="satellite", collected_by="Satellite API")
        for name in raw_facts_template()
    ]
    facts += [
        Fact(
            name=name,
            role="satellite",
            collected_by="Satellite API (subscription facet virtual host)",
        )
        for name in VIRTUAL_HOST_MAPPING
    ]
    facts.append(
        Fact(
            name=ENTITLEMENTS,
            role="satellite",
            collected_by="Satellite API (host subscriptions)",
        )
    )
    return sorted(facts, key=lambda fact: fact.name)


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

    Two kinds of mapping are not in that top-level metadata, and both are
    collected here so the dictionary names the facts the report really has:
    the raw date facts, which post-processing replaces with
    ``system_creation_date``, and the entitlements, which carry their own
    metadata because they are a list rather than a single value.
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
            # Replaces every raw date fact with system_creation_date, exactly
            # as the fingerprinter does before the fingerprints are reported.
            runner._compute_system_creation_time(fingerprint)

            for entitlement in fingerprint.get("entitlements") or []:
                raw_fact_key = (entitlement.get("metadata") or {}).get("raw_fact_key")
                if raw_fact_key:
                    mapping.setdefault(raw_fact_key, set()).add("entitlements")

            for fingerprint_key, meta in fingerprint["metadata"].items():
                raw_fact_key = meta.get("raw_fact_key")
                if raw_fact_key:
                    mapping.setdefault(raw_fact_key, set()).add(fingerprint_key)

        mappings[source_type] = {
            raw_key: sorted(values) for raw_key, values in mapping.items()
        }
    return mappings


def _fact_for(by_name, raw_key):
    """Find the declared fact a mapping key belongs to, or None.

    A mapping key may be a nested path (``node__capacity__cpu``) whose
    top-level raw fact is ``node``, so walk up the path until a declared
    fact is found.
    """
    fact = by_name.get(raw_key)
    parts = raw_key.split("__")
    while len(parts) > 1 and fact is None:
        parts.pop()
        fact = by_name.get("__".join(parts))
    return fact


def attach_fingerprints(all_facts, mappings):
    """Attach fingerprint facts to each raw fact, in place.

    One fingerprint fact can be computed from several raw facts, which the
    fingerprinter records as a single ``a/b`` key. Attach those to every
    fact they name, so that neither one is left looking unmapped.
    """
    for source_type, facts in all_facts.items():
        mapping = dict(mappings.get(source_type, {}))
        by_name = {fact.name: fact for fact in facts}

        for raw_key, fingerprint_facts in sorted(mapping.items()):
            for component in raw_key.split("/"):
                fact = _fact_for(by_name, component)
                if fact is None:
                    continue
                # Name the whole key, so a combined mapping stays legible.
                via = "" if fact.name == raw_key else raw_key
                for fingerprint_fact in fingerprint_facts:
                    entry = (fingerprint_fact, via)
                    if entry not in fact.fingerprint_facts:
                        fact.fingerprint_facts.append(entry)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _described(described, source_type, name, attribute="description"):
    """Return one hand-written attribute of a fact, or its default."""
    entry = (described.get(source_type) or {}).get(name) or {}
    return entry.get(attribute, DESCRIBED_ATTRIBUTES[attribute])


def _check_entries(described, all_facts):
    """Check every entry names a real fact and carries known attributes.

    :returns: ``(unknown, malformed)``, each a sorted list of descriptions of
        what is wrong, empty when there is nothing to report.
    """
    unknown = []
    malformed = []

    for source_type, entries in described.items():
        if source_type not in SOURCE_LABELS:
            unknown.append(f"{source_type} (not a source type)")
            continue
        known = {fact.name for fact in all_facts[source_type]}
        for name, entry in (entries or {}).items():
            if name not in known:
                unknown.append(f"{source_type}.{name}")
            elif not isinstance(entry, dict):
                malformed.append(f"{source_type}.{name} (not an object)")
            else:
                malformed += [
                    f"{source_type}.{name}.{attribute} (not a known attribute)"
                    for attribute in entry
                    if attribute not in DESCRIBED_ATTRIBUTES
                ]

    return sorted(unknown), sorted(malformed)


def load_descriptions(all_facts):
    """Read the hand-written fact entries and check them against reality.

    The file maps ``source_type -> fact name -> {attribute: value}``, where
    the attributes are the ones in :data:`DESCRIBED_ATTRIBUTES`. These are the
    only things here that cannot be derived from the code, so they are the
    only things that can rot. The full fact list is already known, so the
    mapping is validated in both directions: a key naming a fact that does
    not exist is an error, and a public fact with no description is reported
    as a coverage gap. A gap only warns here, so that adding a fact is never
    blocked by having to describe it in the same change; the test suite is
    what requires the description before the fact ships.
    """
    if not DESCRIPTIONS_PATH.is_file():
        raise SystemExit(f"Error: {DESCRIPTIONS_PATH} is missing.")

    try:
        described = json.loads(DESCRIPTIONS_PATH.read_text()) or {}
    except json.JSONDecodeError as error:
        raise SystemExit(f"\nError: {DESCRIPTIONS_PATH} is not valid JSON: {error}\n")
    # Shown in messages; absolute when pointed outside the repo, as tests do.
    relative = (
        DESCRIPTIONS_PATH.relative_to(REPO_ROOT)
        if DESCRIPTIONS_PATH.is_relative_to(REPO_ROOT)
        else DESCRIPTIONS_PATH
    )

    unknown, malformed = _check_entries(described, all_facts)

    if unknown:
        raise SystemExit(
            f"\nError: {relative} describes facts that do not exist:\n"
            + "".join(f"  {entry}\n" for entry in unknown)
            + "Remove them, or correct the name if the fact was renamed.\n"
        )

    if malformed:
        allowed = ", ".join(sorted(DESCRIBED_ATTRIBUTES))
        raise SystemExit(
            f"\nError: {relative} has malformed entries:\n"
            + "".join(f"  {entry}\n" for entry in malformed)
            + f"Every fact maps to an object of: {allowed}.\n"
        )

    missing = [
        f"{source_type}.{fact.name}"
        for source_type, facts in all_facts.items()
        for fact in facts
        if not fact.is_internal and not _described(described, source_type, fact.name)
    ]
    if missing:
        plural = "fact" if len(missing) == 1 else "facts"
        sys.stderr.write(
            f"Warning: {len(missing)} {plural} with no description in {relative}:\n"
            + "".join(f"  {entry}\n" for entry in sorted(missing))
        )

    return described


def build_data(all_facts):
    """Build the structured document: the canonical form of the dictionary.

    Keyed by fact name with one value per field, so that a diff between two
    releases points at the fact and field that changed rather than at a
    rewritten table row. The Markdown is rendered from this, never alongside
    it, so the two artifacts cannot disagree.
    """
    described = load_descriptions(all_facts)

    sources = {}
    for source_type in SOURCE_LABELS:
        sources[source_type] = {
            fact.name: {
                "description": _described(described, source_type, fact.name),
                "role": fact.role,
                "collected_by": fact.collected_by,
                # Only the network scan runs commands on the scanned host, so
                # this is always false for the API-based source types.
                "requires_sudo": fact.requires_sudo,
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
    return {"sources": sources}


def render_json(data):
    """Serialise the structured document."""
    return json.dumps(data, indent=2) + "\n"


def _table(facts):
    """Render facts as a Markdown table of fact name and description."""
    lines = ["| Raw fact | Description |", "| --- | --- |"]
    for name, fact in facts:
        description = fact["description"].replace("|", "\\|")
        lines.append(f"| `{name}` | {description} |")
    return lines


def render_document(data):
    """Render the structured document as Markdown.

    Only the fact name and its description:
    what each fact is called and what it represents.
    All other attributes are kept in the fact-dictionary.json.
    """
    lines = [
        "# Discovery Facts Data Dictionary",
        "",
        "> **Auto-generated.** Do not edit this file by hand",
        "> -- run `make generate-fact-dictionary` and commit the result.",
        "",
        "This document lists every raw fact collected and what each fact represents.",
        "",
    ]

    for source_type, label in SOURCE_LABELS.items():
        facts = list(data["sources"][source_type].items())
        public = [item for item in facts if not item[1]["internal"]]
        internal = [item for item in facts if item[1]["internal"]]

        lines += [f"## {label}", "", f"{len(public)} facts.", ""]
        lines += _table(public)
        lines.append("")

        if internal:
            lines += [
                "<details>",
                f"<summary>{len(internal)} internal facts "
                "(intermediate values, not reported)</summary>",
                "",
            ]
            lines += _table(internal)
            lines += ["", "</details>", ""]

    return "\n".join(lines).rstrip() + "\n"


def generate_documents():
    """Generate every artifact.

    :returns: ``{suffix: <text>}`` for the Markdown and the JSON, both derived
        from the same structured data in a single pass.
    """
    setup_django()

    all_facts = collect_facts()
    attach_fingerprints(all_facts, fingerprint_mappings())
    data = build_data(all_facts)

    return {".md": render_document(data), ".json": render_json(data)}


def _paths_for(md_path):
    """Map each artifact suffix to its path, given the Markdown path."""
    base = str(Path(md_path).with_suffix(""))
    return {suffix: Path(base + suffix) for suffix in SUFFIXES}


def create_document_files(md_path):
    """Write every artifact, deriving the other paths from the Markdown one."""
    documents = generate_documents()
    for suffix, path in _paths_for(md_path).items():
        path.write_text(documents[suffix])


def _fail(summary, detail=""):
    """Report a comparison failure and exit non-zero.

    The remedy is always to run the same command, so it is stated plainly in
    the message displayed. Under GitHub Actions the summary is emitted as a
    workflow annotation so it shows up on the pull request itself.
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

    for suffix, path in _paths_for(md_path).items():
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
