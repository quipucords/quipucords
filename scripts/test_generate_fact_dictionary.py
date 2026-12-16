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
    ParsedRoles,
    _clean_command,
    _commands_for,
    _describe_expression,
    _requires_sudo,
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
        assert len(gfd._parse_roles().registers["internal_lsb_release"]) == 2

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


class _FakeProcessor:
    """A post-processor that computes its fact from other facts."""

    def __init__(self, *deps):
        self.DEPS = deps


class TestRequiresSudo:
    """Tests for deciding whether a fact can only be collected with sudo."""

    def test_only_privileged_task(self):
        """A fact gathered by a single become task requires sudo."""
        parsed = ParsedRoles(
            registers={"internal_cmd": {"ls /root"}},
            privileged={"internal_cmd"},
            references={"a_fact": {"internal_cmd"}},
        )
        assert _requires_sudo("a_fact", parsed, {}) is True

    def test_unprivileged_alternative(self):
        """A fact with a non-sudo path too is collected either way."""
        parsed = ParsedRoles(
            registers={"sudo_cmd": {"ifconfig -a"}, "user_cmd": {"ifconfig -a"}},
            privileged={"sudo_cmd"},
            references={"a_fact": {"sudo_cmd", "user_cmd"}},
        )
        assert _requires_sudo("a_fact", parsed, {}) is False

    def test_no_task_at_all(self):
        """A constant or controller-side fact needs nothing on the host."""
        parsed = ParsedRoles(references={"a_fact": {"some_literal"}})
        assert _requires_sudo("a_fact", parsed, {}) is False

    def test_follows_processor_dependencies(self):
        """A post-processed fact is only a sentinel; its deps hold the data."""
        parsed = ParsedRoles(
            registers={"internal_cmd": {"cat /etc/shadow"}},
            privileged={"internal_cmd"},
            references={
                "a_fact": {"QUIPUCORDS_FORCE_POST_PROCESS"},
                "internal_dep": {"internal_cmd"},
            },
        )
        processors = {"a_fact": _FakeProcessor("internal_dep")}
        assert _requires_sudo("a_fact", parsed, processors) is True
        # Without the processor there is nothing to follow, so nothing is
        # claimed about the fact.
        assert _requires_sudo("a_fact", parsed, {}) is False

    def test_follows_processor_dependencies_transitively(self):
        """A dependency that is itself post-processed is followed on."""
        parsed = ParsedRoles(
            registers={"internal_cmd": {"dmidecode"}},
            privileged={"internal_cmd"},
            references={
                "outer": {"QUIPUCORDS_FORCE_POST_PROCESS"},
                "inner": {"QUIPUCORDS_FORCE_POST_PROCESS"},
                "internal_dep": {"internal_cmd"},
            },
        )
        processors = {
            "outer": _FakeProcessor("inner"),
            "inner": _FakeProcessor("internal_dep"),
        }
        assert _requires_sudo("outer", parsed, processors) is True

    def test_tolerates_dependency_cycles(self):
        """Two processors depending on each other terminate."""
        parsed = ParsedRoles(references={"a": set(), "b": set()})
        processors = {"a": _FakeProcessor("b"), "b": _FakeProcessor("a")}
        assert _requires_sudo("a", parsed, processors) is False

    def test_unprivileged_loop_over_a_privileged_list(self):
        """A loop over a list only sudo can fill collects nothing without it.

        The task itself needs no privileges, but a loop over an empty list
        runs zero times, so the fact is unreachable all the same.
        """
        parsed = ParsedRoles(
            registers={"find_cmd": {"locate thing"}, "read_cmd": {"cat {{ item }}"}},
            privileged={"find_cmd"},
            prerequisites={"read_cmd": {"candidates"}},
            references={"candidates": {"find_cmd"}, "a_fact": {"read_cmd"}},
        )
        assert _requires_sudo("a_fact", parsed, {}) is True

    def test_unprivileged_loop_over_an_unprivileged_list(self):
        """The prerequisite only carries a requirement it has itself."""
        parsed = ParsedRoles(
            registers={"find_cmd": {"find /opt"}, "read_cmd": {"cat {{ item }}"}},
            prerequisites={"read_cmd": {"candidates"}},
            references={"candidates": {"find_cmd"}, "a_fact": {"read_cmd"}},
        )
        assert _requires_sudo("a_fact", parsed, {}) is False

    def test_literal_loop_is_no_prerequisite(self):
        """A loop over a hard-coded list of paths can never be empty."""
        parsed = gfd._parse_roles()
        # The jboss_eap role searches a literal list of well-known paths.
        assert "internal_jboss_eap_common_files" not in parsed.prerequisites
        # ... while its sibling tasks iterate a fact.
        assert parsed.prerequisites["internal_eap_home_version_txt"] == {
            "eap_home_candidates"
        }

    def test_tolerates_prerequisite_cycles(self):
        """A loop whose list is built from the loop's own fact terminates."""
        parsed = ParsedRoles(
            registers={"a_cmd": {"echo a"}, "b_cmd": {"echo b"}},
            prerequisites={"a_cmd": {"b"}, "b_cmd": {"a"}},
            references={"a": {"a_cmd"}, "b": {"b_cmd"}},
        )
        assert _requires_sudo("a", parsed, {}) is False

    @pytest.mark.parametrize(
        "name,expected",
        [
            # Only reachable by reading /root under sudo.
            ("date_anaconda_log", True),
            # /etc/passwd is read with become, then post-processed.
            ("system_user_count", True),
            # dmidecode needs sudo, and every dmi fact comes from it.
            ("dmi_system_uuid", True),
            # Read by an unprivileged cat, but only over EAP_HOME candidates
            # that nothing but a privileged task can find.
            ("eap5_home_version_txt", True),
            ("eap5_home_readme_html", True),
            ("eap5_home_ls_jboss_as", True),
            ("eap5_home_candidates", True),
            # /proc/cpuinfo is world readable.
            ("cpu_count", False),
            # Gathered by a sudo task or an unprivileged one.
            ("ifconfig_mac_addresses", False),
            # Post-processed, but falls back to /proc/cpuinfo.
            ("cpu_socket_count", False),
            # Also a loop over candidates, but unprivileged `find` locates
            # them, so the loop runs with or without sudo.
            ("jws_home_candidates", False),
            ("jws_installed_with_rpm", False),
        ],
    )
    def test_against_the_real_roles(self, name, expected):
        """Spot check facts whose privileges are known from the roles."""
        facts = {fact.name: fact for fact in collect_facts()["network"]}
        assert facts[name].requires_sudo is expected

    def test_api_sources_never_require_sudo(self):
        """Nothing but the network scan runs commands on a scanned host."""
        all_facts = collect_facts()
        for source_type in set(ALL_SOURCE_TYPES) - {"network"}:
            for fact in all_facts[source_type]:
                assert fact.requires_sudo is False, f"{source_type}.{fact.name}"

    def test_some_network_facts_require_sudo(self):
        """A parsing change that silently flags nothing would be invisible."""
        facts = collect_facts()["network"]
        assert any(fact.requires_sudo for fact in facts)
        assert not all(fact.requires_sudo for fact in facts)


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
            "requires_sudo",
            "internal",
            "fingerprint_facts",
        }
        assert fact["role"] == "cpu"
        assert fact["internal"] is False
        assert fact["requires_sudo"] is False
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

    def test_sudo_requirement_is_flagged(self):
        """A consumer can tell which facts an unprivileged scan will miss."""
        network = build_data(collect_facts())["sources"]["network"]
        assert network["date_anaconda_log"]["requires_sudo"] is True
        assert network["cpu_count"]["requires_sudo"] is False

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
                        "requires_sudo": False,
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
