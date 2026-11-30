"""Tests for the fact dictionary generator script."""

import pytest

from scripts.generate_fact_dictionary import (
    ERROR_TITLE,
    FIX_COMMAND,
    SOURCE_LABELS,
    Fact,
    _clean_command,
    _commands_for,
    _describe_expression,
    attach_fingerprints,
    collect_facts,
    compare_document,
    create_document_file,
    fingerprint_mappings,
    generate_document,
    render_document,
)

ALL_SOURCE_TYPES = (
    "network",
    "satellite",
    "vcenter",
    "openshift",
    "ansible",
    "rhacs",
)


class TestCommandResolution:
    """Tests for linking Ansible facts to the command that produced them."""

    def test_follows_register_link(self):
        """A fact is linked to the command of the register it refers to."""
        registers = {"internal_cpu_count_cmd": "cat /proc/cpuinfo"}
        references = {"cpu_count": {"internal_cpu_count_cmd", "json_query"}}
        assert _commands_for("cpu_count", registers, references) == {
            "cat /proc/cpuinfo"
        }

    def test_follows_intermediate_facts(self):
        """Resolution walks transitively through intermediate set_fact vars."""
        registers = {"raw_cmd": "echo hi"}
        references = {
            "internal_middle": {"raw_cmd"},
            "public_fact": {"internal_middle"},
        }
        assert _commands_for("public_fact", registers, references) == {"echo hi"}

    def test_tolerates_reference_cycles(self):
        """A reference cycle terminates instead of recursing forever."""
        references = {"a": {"b"}, "b": {"a"}}
        assert _commands_for("a", {}, references) == set()

    def test_unlinked_fact_has_no_command(self):
        """A fact referring to nothing registered resolves to no command."""
        assert _commands_for("lonely", {"other": "cmd"}, {"lonely": {"nope"}}) == set()

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("export LANG=C LC_ALL=C; echo hi", "echo hi"),
            ("export LANG=C LC_ALL=C TERM=dumb; echo hi", "echo hi"),
            ("echo  one\n  two", "echo one two"),
        ],
    )
    def test_clean_command(self, raw, expected):
        """Locale prefixes are stripped and whitespace collapsed."""
        assert _clean_command(raw) == expected


class TestDescribeExpression:
    """Tests for facts that resolve to no command and no processor."""

    def test_reports_referenced_facts(self):
        """A fact built from other facts names them."""
        references = {"a": set(), "b": set(), "mine": {"a", "b"}}
        assert _describe_expression("mine", "{{ a }} {{ b }}", references) == (
            "derived from `a`, `b`"
        )

    def test_ignores_self_reference(self):
        """A fact referring to itself is not listed as its own source."""
        references = {"mine": {"mine"}}
        assert "derived from" not in _describe_expression(
            "mine", "{{ mine }}", references
        )

    def test_pipe_lookup_names_the_command_and_where_it_runs(self):
        """lookup('pipe') runs on the controller, not the scanned host."""
        result = _describe_expression(
            "ts", "{{lookup('pipe','date +%Y%m%d')}}", {"ts": set()}
        )
        assert "`date +%Y%m%d`" in result
        assert "Ansible controller" in result

    def test_ansible_inventory_variable(self):
        """An ansible_* variable is reported as such, not as a fact."""
        result = _describe_expression("h", "{{ ansible_host }}", {"h": set()})
        assert result == "Ansible inventory variable `ansible_host`"

    def test_literal_is_a_constant(self):
        """A value with no Jinja at all is a constant."""
        assert _describe_expression("done", "True", {"done": set()}) == "_(constant)_"

    def test_unclassified_jinja_falls_back(self):
        """Jinja that matches nothing known is not mislabelled."""
        result = _describe_expression("x", "{{ 1 + 2 }}", {"x": set()})
        assert result == "_(computed in the role)_"


class TestCollectFacts:
    """Tests for the runtime fact collection."""

    def test_every_source_type_yields_facts(self):
        """No source type silently collects zero facts."""
        all_facts = collect_facts()
        assert set(all_facts) == set(ALL_SOURCE_TYPES)
        for source_type, facts in all_facts.items():
            assert facts, f"no facts collected for {source_type}"

    def test_network_facts_have_a_role_and_provenance(self):
        """Every network fact names the role and how it is collected."""
        for fact in collect_facts()["network"]:
            assert fact.role, fact.name
            assert fact.collected_by, fact.name

    def test_known_facts_are_present(self):
        """Spot check facts that must appear for each source type."""
        all_facts = collect_facts()
        names = {
            source_type: {fact.name for fact in facts}
            for source_type, facts in all_facts.items()
        }
        assert "cpu_count" in names["network"]
        assert "vm.name" in names["vcenter"]
        assert "node__name" in names["openshift"]
        assert "instance_details" in names["ansible"]
        assert "secured_units_current" in names["rhacs"]


class TestFingerprintMappings:
    """Tests for reading mappings out of the fingerprinter's own metadata."""

    def test_every_source_type_has_mappings(self):
        """No source type silently yields an empty mapping."""
        mappings = fingerprint_mappings()
        assert set(mappings) == set(ALL_SOURCE_TYPES)
        for source_type, mapping in mappings.items():
            assert mapping, f"no fingerprint mappings for {source_type}"

    def test_direct_mapping(self):
        """A plain raw fact maps to its fingerprint fact."""
        assert fingerprint_mappings()["network"]["cpu_count"] == ["cpu_count"]

    def test_captures_computed_raw_fact_keys(self):
        """Keys built at runtime are captured, unlike with static analysis."""
        mapping = fingerprint_mappings()["network"]
        assert mapping["ip_address_show_ipv4/ip_address_show_ipv6"] == ["ip_addresses"]

    def test_captures_alternate_branches(self):
        """Both sides of a conditional raw fact key are recorded."""
        mapping = fingerprint_mappings()["vcenter"]
        assert "name" in mapping["vm.name"]
        assert "name" in mapping["vm.dns_name"]

        network = fingerprint_mappings()["network"]
        for key in ("virt_what", "subman_virt_is_guest", "hostnamectl"):
            assert network[key] == ["infrastructure_type"], key


class TestAttachFingerprints:
    """Tests for joining mappings onto the collected facts."""

    def test_exact_match(self):
        """A mapping keyed on the fact name attaches with no `via` note."""
        facts = {"network": [Fact(name="cpu_count")]}
        attach_fingerprints(facts, {"network": {"cpu_count": ["cpu_count"]}})
        assert facts["network"][0].fingerprint_facts == [("cpu_count", "")]

    def test_nested_key_attaches_to_parent(self):
        """A nested mapping key attaches to its nearest declared parent fact."""
        facts = {"openshift": [Fact(name="node__capacity")]}
        attach_fingerprints(
            facts, {"openshift": {"node__capacity__cpu": ["cpu_count"]}}
        )
        assert facts["openshift"][0].fingerprint_facts == [
            ("cpu_count", "node__capacity__cpu")
        ]

    def test_unknown_key_is_dropped(self):
        """A mapping with no matching fact does not raise."""
        facts = {"network": [Fact(name="cpu_count")]}
        attach_fingerprints(facts, {"network": {"nope": ["whatever"]}})
        assert facts["network"][0].fingerprint_facts == []


class TestDocument:
    """Tests for rendering, writing and comparing the document."""

    def test_render_includes_version_and_sources(self):
        """The rendered doc stamps the version and covers every source."""
        document = render_document(
            {source_type: [] for source_type in ALL_SOURCE_TYPES}, "9.9.9"
        )
        assert "version: **9.9.9**" in document
        # Headings use the source type names the Discovery UI shows.
        for label in SOURCE_LABELS.values():
            assert f"## {label}" in document

    def test_generation_is_deterministic(self):
        """Generating twice produces identical output."""
        assert generate_document() == generate_document()

    def test_compare_passes_for_current_document(self, tmp_path):
        """compare exits 0 when the file matches a fresh generation."""
        path = tmp_path / "fact-dictionary.md"
        create_document_file(path)
        compare_document(path)

    def test_compare_fails_for_stale_document(self, tmp_path, capsys):
        """compare exits non-zero, naming the fix and showing the diff."""
        path = tmp_path / "fact-dictionary.md"
        path.write_text("# stale\n")
        with pytest.raises(SystemExit) as exc_info:
            compare_document(path)
        assert exc_info.value.code == 1

        stderr = capsys.readouterr().err
        assert FIX_COMMAND in stderr
        assert "Discovery Facts Data Dictionary" in stderr  # the diff

    def test_compare_fails_for_missing_document(self, tmp_path, capsys):
        """compare exits non-zero, naming the fix, when the file is absent."""
        with pytest.raises(SystemExit) as exc_info:
            compare_document(tmp_path / "nope.md")
        assert exc_info.value.code == 1
        assert FIX_COMMAND in capsys.readouterr().err

    def test_failure_is_annotated_on_github_actions(
        self, tmp_path, capsys, monkeypatch
    ):
        """Under GitHub Actions the fix also surfaces as a PR annotation."""
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        path = tmp_path / "fact-dictionary.md"
        path.write_text("# stale\n")
        with pytest.raises(SystemExit):
            compare_document(path)

        stdout = capsys.readouterr().out
        assert stdout.startswith(f"::error title={ERROR_TITLE}::")
        assert FIX_COMMAND in stdout

    def test_checked_in_document_is_current(self):
        """docs/fact-dictionary.md in the repo matches the code."""
        from scripts.generate_fact_dictionary import REPO_ROOT

        checked_in = REPO_ROOT / "docs" / "fact-dictionary.md"
        assert checked_in.read_text() == generate_document(), (
            "docs/fact-dictionary.md is out of date; "
            "run 'make generate-fact-dictionary'"
        )
