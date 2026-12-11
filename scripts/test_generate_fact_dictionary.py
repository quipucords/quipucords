"""Tests for the fact dictionary generator script."""

import ast
import json

import pytest

import scripts.generate_fact_dictionary as gfd
from scripts.generate_fact_dictionary import (
    ERROR_TITLE,
    FIX_COMMAND,
    SOURCE_LABELS,
    Fact,
    _clean_command,
    _commands_for,
    _describe_expression,
    attach_fingerprints,
    build_data,
    collect_facts,
    compare_documents,
    create_document_files,
    fingerprint_mappings,
    generate_documents,
    load_descriptions,
    render_document,
    render_json,
)

ALL_SOURCE_TYPES = (
    "network",
    "satellite",
    "vcenter",
    "openshift",
    "ansible",
    "rhacs",
)

RUNNER_PATH = gfd.REPO_ROOT / "quipucords" / "fingerprinter" / "runner.py"

# A static scan finds fewer keys than running the fingerprinter does, which is
# why the generator does not use one: keys built at runtime and keys held in a
# variable are invisible to it. It is still enough to notice a call site the
# runtime pass never reaches, which is all the guard below needs.
MIN_LITERAL_CALL_SITES = 40


def _literal_raw_fact_keys():
    """Return every raw fact key passed to the fingerprinter as a literal."""
    keys = set()
    for node in ast.walk(ast.parse(RUNNER_PATH.read_text())):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "_add_fact_to_fingerprint"
        ):
            continue
        if len(node.args) >= 2:
            key = node.args[1]
        else:
            key = next(
                (kw.value for kw in node.keywords if kw.arg == "raw_fact_key"), None
            )
        if isinstance(key, ast.Constant):
            keys.add(key.value)
    return keys


class TestCommandResolution:
    """Tests for linking Ansible facts to the command that produced them."""

    def test_follows_register_link(self):
        """A fact is linked to the command of the register it refers to."""
        registers = {"internal_cpu_count_cmd": {"cat /proc/cpuinfo"}}
        references = {"cpu_count": {"internal_cpu_count_cmd", "json_query"}}
        assert _commands_for("cpu_count", registers, references) == {
            "cat /proc/cpuinfo"
        }

    def test_follows_intermediate_facts(self):
        """Resolution walks transitively through intermediate set_fact vars."""
        registers = {"raw_cmd": {"echo hi"}}
        references = {
            "internal_middle": {"raw_cmd"},
            "public_fact": {"internal_middle"},
        }
        assert _commands_for("public_fact", registers, references) == {"echo hi"}

    def test_keeps_every_command_of_a_reused_register(self):
        """Two tasks can fill one register; neither command may be dropped."""
        registers = {"internal_lsb_release": {"lsb_release -si", ". /etc/lsb-release"}}
        references = {"etc_release_name": {"internal_lsb_release"}}
        assert _commands_for("etc_release_name", registers, references) == {
            "lsb_release -si",
            ". /etc/lsb-release",
        }

    def test_reused_register_is_parsed_from_the_roles(self):
        """The etc_release role really does assign one register twice."""
        registers, _, _, _ = gfd._parse_roles()
        assert len(registers["internal_lsb_release"]) == 2

    def test_tolerates_reference_cycles(self):
        """A reference cycle terminates instead of recursing forever."""
        references = {"a": {"b"}, "b": {"a"}}
        assert _commands_for("a", {}, references) == set()

    def test_unlinked_fact_has_no_command(self):
        """A fact referring to nothing registered resolves to no command."""
        assert (
            _commands_for("lonely", {"other": {"cmd"}}, {"lonely": {"nope"}}) == set()
        )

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

    def test_satellite_facts_added_outside_the_template(self):
        """The Satellite template is not the whole collection inventory."""
        names = {fact.name for fact in collect_facts()["satellite"]}
        # host_fields() and host_subscriptions() add these at runtime, and a
        # successful scan persists every fact it returns, template or not.
        assert {"virtual_host_name", "virtual_host_uuid", "entitlements"} <= names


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

    def test_captures_satellite_alternate_branches(self):
        """Satellite picks its key from the os name and the host name."""
        satellite = fingerprint_mappings()["satellite"]
        assert "is_redhat" in satellite["os_name"]
        assert "is_redhat" in satellite["os_release"]
        assert "infrastructure_type" in satellite["hostname"]

    def test_date_facts_map_to_system_creation_date(self):
        """Post-processing replaces every raw date with one report field."""
        network = fingerprint_mappings()["network"]
        for key in ("date_anaconda_log", "date_filesystem_create", "date_machine_id"):
            assert network[key] == ["system_creation_date"], key
        assert fingerprint_mappings()["satellite"]["registration_time"] == [
            "system_creation_date"
        ]

    def test_entitlement_metadata_is_captured(self):
        """Entitlements are a list, so their metadata is not top-level."""
        assert fingerprint_mappings()["network"]["subman_consumed"] == ["entitlements"]
        assert fingerprint_mappings()["satellite"]["entitlements"] == ["entitlements"]

    def test_no_literal_call_site_is_unreachable(self):
        """A conditional added later must not silently drop a fact.

        The branch seeds are hand-maintained, so a new ``if fact.get(...)``
        in the fingerprinter would leave its key out of the dictionary with
        every other check still green. Cross-check the runtime mappings
        against the call sites a static scan can see.
        """
        keys = _literal_raw_fact_keys()
        # Without this the test passes vacuously if the method is renamed
        # or raw_fact_key stops being the second argument.
        assert len(keys) > MIN_LITERAL_CALL_SITES, (
            f"only {len(keys)} call sites found in {RUNNER_PATH.name}; "
            "the scan in _literal_raw_fact_keys() is out of date"
        )

        mappings = fingerprint_mappings()
        mapped = {key for source in mappings.values() for key in source}

        assert not keys - mapped, (
            "the fingerprinter records these raw fact keys but no generated "
            f"mapping reaches them: {sorted(keys - mapped)}. A new conditional "
            "branch likely needs a FINGERPRINT_BRANCH_SEEDS entry."
        )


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

    def test_combined_key_attaches_to_every_component(self):
        """One fingerprint fact built from two raw facts maps to both."""
        facts = {"network": [Fact(name="date_a"), Fact(name="date_b")]}
        attach_fingerprints(
            facts, {"network": {"date_a/date_b": ["system_creation_date"]}}
        )
        for fact in facts["network"]:
            assert fact.fingerprint_facts == [("system_creation_date", "date_a/date_b")]

    def test_unknown_key_is_dropped(self):
        """A mapping with no matching fact does not raise."""
        facts = {"network": [Fact(name="cpu_count")]}
        attach_fingerprints(facts, {"network": {"nope": ["whatever"]}})
        assert facts["network"][0].fingerprint_facts == []


EMPTY_DATA = {"sources": {source_type: {} for source_type in ALL_SOURCE_TYPES}}


class TestStructuredData:
    """Tests for the JSON form, which the Markdown is rendered from."""

    def test_shape(self):
        """Facts are keyed by name, one value per field."""
        data = build_data(collect_facts())
        assert set(data) == {"sources"}
        assert set(data["sources"]) == set(ALL_SOURCE_TYPES)

        fact = data["sources"]["network"]["cpu_count"]
        assert set(fact) == {
            "description",
            "role",
            "collected_by",
            "internal",
            "fingerprint_facts",
        }
        assert fact["role"] == "cpu"
        assert fact["internal"] is False
        assert fact["description"]

    def test_fingerprint_facts_is_a_mapping(self):
        """Mappings are {fingerprint fact: nested raw key}, not a blob."""
        facts = collect_facts()
        attach_fingerprints(facts, fingerprint_mappings())
        data = build_data(facts)

        assert data["sources"]["network"]["cpu_count"]["fingerprint_facts"] == {
            "cpu_count": ""
        }
        # A nested mapping records the key it actually came from.
        assert data["sources"]["openshift"]["node__capacity"]["fingerprint_facts"] == {
            "cpu_count": "node__capacity__cpu"
        }

    def test_internal_facts_are_flagged(self):
        """A consumer should not need to know the naming convention."""
        data = build_data(collect_facts())
        network = data["sources"]["network"]
        assert network["internal_have_dmidecode"]["internal"] is True
        assert network["cpu_count"]["internal"] is False

    def test_json_is_valid_and_round_trips(self):
        """The serialised form parses back to the same structure."""
        data = build_data(collect_facts())
        assert json.loads(render_json(data)) == data


class TestDescriptions:
    """Tests for the one hand-written input, docs/fact-descriptions.json."""

    def test_every_public_fact_is_described(self, capsys):
        """The checked-in descriptions cover every reported fact.

        Generating the dictionary only warns about a gap, so that adding a
        fact is never blocked by having to write its description in the same
        change. CI is deliberately stricter: this test is what requires the
        description to land before the release the fact ships in. The
        non-blocking behaviour of the generator itself is pinned separately
        by test_missing_description_warns_without_failing.
        """
        load_descriptions(collect_facts())
        assert "no description" not in capsys.readouterr().err

    def test_describing_a_nonexistent_fact_is_an_error(self, tmp_path, monkeypatch):
        """A stale key is a rename nobody propagated; fail rather than ignore."""
        path = tmp_path / "fact-descriptions.json"
        path.write_text('{"network": {"no_such_fact": {"description": "nope"}}}')
        monkeypatch.setattr(gfd, "DESCRIPTIONS_PATH", path)

        with pytest.raises(SystemExit) as exc_info:
            load_descriptions(collect_facts())
        assert "network.no_such_fact" in str(exc_info.value)

    def test_unknown_source_type_is_an_error(self, tmp_path, monkeypatch):
        """A key that is not a source type at all is also caught."""
        path = tmp_path / "fact-descriptions.json"
        path.write_text('{"nosuchsource": {"a_fact": {"description": "nope"}}}')
        monkeypatch.setattr(gfd, "DESCRIPTIONS_PATH", path)

        with pytest.raises(SystemExit) as exc_info:
            load_descriptions(collect_facts())
        assert "nosuchsource" in str(exc_info.value)

    def test_missing_description_warns_without_failing(
        self, tmp_path, monkeypatch, capsys
    ):
        """Coverage gaps are reported but must not block the build."""
        path = tmp_path / "fact-descriptions.json"
        path.write_text('{"network": {}}')
        monkeypatch.setattr(gfd, "DESCRIPTIONS_PATH", path)

        load_descriptions(collect_facts())
        assert "no description" in capsys.readouterr().err

    def test_missing_file_is_an_error(self, tmp_path, monkeypatch):
        """The descriptions file is required input, not optional."""
        monkeypatch.setattr(gfd, "DESCRIPTIONS_PATH", tmp_path / "absent.json")
        with pytest.raises(SystemExit):
            load_descriptions(collect_facts())

    def test_internal_facts_need_no_description(self, tmp_path, monkeypatch, capsys):
        """Intermediate values are not reported, so they are not expected."""
        path = tmp_path / "fact-descriptions.json"
        path.write_text('{"network": {}}')
        monkeypatch.setattr(gfd, "DESCRIPTIONS_PATH", path)

        load_descriptions(collect_facts())
        assert "internal_have_dmidecode" not in capsys.readouterr().err

    def test_unparseable_file_is_an_error(self, tmp_path, monkeypatch):
        """A hand-edited file with a stray comma must not fail obscurely."""
        path = tmp_path / "fact-descriptions.json"
        path.write_text('{"network": {},}')
        monkeypatch.setattr(gfd, "DESCRIPTIONS_PATH", path)

        with pytest.raises(SystemExit) as exc_info:
            load_descriptions(collect_facts())
        assert "not valid JSON" in str(exc_info.value)

    def test_a_bare_string_entry_is_an_error(self, tmp_path, monkeypatch):
        """Every fact maps to an object, never to the description alone."""
        path = tmp_path / "fact-descriptions.json"
        path.write_text('{"network": {"cpu_count": "a bare description"}}')
        monkeypatch.setattr(gfd, "DESCRIPTIONS_PATH", path)

        with pytest.raises(SystemExit) as exc_info:
            load_descriptions(collect_facts())
        assert "network.cpu_count (not an object)" in str(exc_info.value)

    def test_an_unknown_attribute_is_an_error(self, tmp_path, monkeypatch):
        """A misspelled attribute would otherwise be silently dropped."""
        path = tmp_path / "fact-descriptions.json"
        path.write_text('{"network": {"cpu_count": {"descriptionn": "x"}}}')
        monkeypatch.setattr(gfd, "DESCRIPTIONS_PATH", path)

        with pytest.raises(SystemExit) as exc_info:
            load_descriptions(collect_facts())
        assert "network.cpu_count.descriptionn" in str(exc_info.value)


class TestDocument:
    """Tests for rendering, writing and comparing the artifacts."""

    def test_render_includes_every_source(self):
        """The rendered doc covers every source."""
        document = render_document(EMPTY_DATA)
        # Headings use the source type names the Quipucords UI shows.
        for label in SOURCE_LABELS.values():
            assert f"## {label}" in document

    def test_markdown_is_rendered_from_the_structured_data(self):
        """The table reflects the JSON, so the two cannot disagree."""
        data = {
            "sources": {
                **EMPTY_DATA["sources"],
                "network": {
                    "a_fact": {
                        "description": "A described fact",
                        "role": "a_role",
                        "collected_by": "`echo hi`",
                        "internal": False,
                        "fingerprint_facts": {"fp": "", "fp2": "nested__key"},
                    }
                },
            },
        }
        document = render_document(data)
        assert "| `a_fact` | A described fact |" in document

    def test_markdown_carries_only_name_and_description(self):
        """Provenance stays in the JSON; the document is the vocabulary."""
        documents = generate_documents()
        assert "| Raw fact | Description |" in documents[".md"]
        # A command that is in the JSON must not have leaked into a table row.
        command = json.loads(documents[".json"])["sources"]["network"]["cpu_count"][
            "collected_by"
        ]
        assert command
        assert command not in documents[".md"]

    def test_generation_is_deterministic(self):
        """Generating twice produces identical output for both artifacts."""
        assert generate_documents() == generate_documents()

    def test_compare_passes_for_current_documents(self, tmp_path):
        """compare exits 0 when both files match a fresh generation."""
        path = tmp_path / "fact-dictionary.md"
        create_document_files(path)
        assert (tmp_path / "fact-dictionary.json").is_file()
        compare_documents(path)

    @pytest.mark.parametrize("stale_suffix", [".md", ".json"])
    def test_compare_fails_when_either_is_stale(self, tmp_path, capsys, stale_suffix):
        """Staleness in either artifact fails, naming the fix."""
        path = tmp_path / "fact-dictionary.md"
        create_document_files(path)
        (tmp_path / f"fact-dictionary{stale_suffix}").write_text("stale\n")

        with pytest.raises(SystemExit) as exc_info:
            compare_documents(path)
        assert exc_info.value.code == 1

        stderr = capsys.readouterr().err
        assert FIX_COMMAND in stderr
        assert f"fact-dictionary{stale_suffix}" in stderr

    @pytest.mark.parametrize("missing_suffix", [".md", ".json"])
    def test_compare_fails_when_either_is_missing(
        self, tmp_path, capsys, missing_suffix
    ):
        """A missing artifact fails, naming the fix."""
        path = tmp_path / "fact-dictionary.md"
        create_document_files(path)
        (tmp_path / f"fact-dictionary{missing_suffix}").unlink()

        with pytest.raises(SystemExit) as exc_info:
            compare_documents(path)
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
            compare_documents(path)

        stdout = capsys.readouterr().out
        assert stdout.startswith(f"::error title={ERROR_TITLE}::")
        assert FIX_COMMAND in stdout

    @pytest.mark.parametrize("suffix", [".md", ".json"])
    def test_checked_in_documents_are_current(self, suffix):
        """Both checked-in artifacts match the code."""
        from scripts.generate_fact_dictionary import REPO_ROOT

        checked_in = REPO_ROOT / "docs" / f"fact-dictionary{suffix}"
        assert checked_in.read_text() == generate_documents()[suffix], (
            f"docs/fact-dictionary{suffix} is out of date; run '{FIX_COMMAND}'"
        )
