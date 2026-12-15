import itertools
import json
from pathlib import Path

import jsonschema
import pytest
from prov import constants as prov_const
from prov.identifier import QualifiedName
from prov.model import Namespace, ProvDocument, ProvMembership

from tests import resources
from weaver import WEAVER_SCHEMA_DIR
from weaver.datatype import Job
from weaver.formats import ContentType, OutputFormat
from weaver.provenance import (
    ORE_NAMESPACE,
    ProvenanceFormat,
    ProvenancePathType,
    WeaverResearchObject,
    _prov_value,
    convert_to_prov_chain
)


@pytest.mark.prov
@pytest.mark.parametrize(
    ["prov_method", "kwargs", "expected"],
    [
        (ProvenancePathType.as_type, {}, None),
        (ProvenancePathType.get, {}, None),
        (ProvenancePathType.get, {"default": None}, None),
        (ProvenancePathType.get, {"default": "default"}, "default"),
        (ProvenancePathType.get, {"run_id": "1234"}, None),
        (ProvenancePathType.get, {"run_id": "1234", "default": "default"}, "default"),
    ]
)
def test_provenance_path_type_unresolved(prov_method, kwargs, expected):
    result = prov_method("random", **kwargs)
    assert result == expected


@pytest.mark.prov
@pytest.mark.parametrize(
    ["provenance", "prov_run_id", "expect_path", "expect_type"],
    [
        ("prov", None, ProvenancePathType.PROV, "prov"),
        ("/prov", None, ProvenancePathType.PROV, "prov"),
        ("info", None, ProvenancePathType.PROV_INFO, "info"),
        ("/info", None, ProvenancePathType.PROV_INFO, "info"),
        ("/prov/info", None, ProvenancePathType.PROV_INFO, "info"),
        ("run", None, ProvenancePathType.PROV_RUN, "run"),
        ("/run", None, ProvenancePathType.PROV_RUN, "run"),
        ("/prov/run", None, ProvenancePathType.PROV_RUN, "run"),
        ("run", "run-id", f"{ProvenancePathType.PROV_RUN}/run-id", "run"),
        ("/run", "run-id", f"{ProvenancePathType.PROV_RUN}/run-id", "run"),
        ("/prov/run", "run-id", f"{ProvenancePathType.PROV_RUN}/run-id", "run"),
    ]
)
def test_provenance_path_type_resolution(provenance, prov_run_id, expect_path, expect_type):
    result = ProvenancePathType.get(provenance, run_id=prov_run_id)
    assert result == expect_path
    result = ProvenancePathType.as_type(provenance)
    assert result == expect_type


@pytest.mark.prov
def test_provenance_formats():
    result = ProvenanceFormat.formats()
    expect = [
        ProvenanceFormat.PROV_JSON,
        ProvenanceFormat.PROV_JSONLD,
        ProvenanceFormat.PROV_TURTLE,
        ProvenanceFormat.PROV_N,
        ProvenanceFormat.PROV_XML,
        ProvenanceFormat.PROV_XML,
        ProvenanceFormat.PROV_NT,
        ProvenanceFormat.PROV_OGC_JSON,
        ProvenanceFormat.PROV_OGC_JSON_ACTIVITY,
    ]
    assert set(result) == set(expect)


@pytest.mark.prov
def test_provenance_media_types():
    result = ProvenanceFormat.media_types()
    expect = [
        ContentType.APP_JSON,
        ContentType.APP_JSONLD,
        ContentType.APP_PROV_JSON,
        ContentType.APP_YAML,
        ContentType.TEXT_TURTLE,
        ContentType.TEXT_PROVN,
        ContentType.TEXT_XML,
        ContentType.APP_XML,
        ContentType.APP_PROV_XML,
        ContentType.APP_NT,
    ]
    assert set(result) == set(expect)


@pytest.mark.prov
@pytest.mark.parametrize(
    ["provenance", "expect"],
    [
        (None, None),
        ("prov-json", ProvenanceFormat.PROV_JSON),
        ("PROV-JSON", ProvenanceFormat.PROV_JSON),
        ("PROV-JSONLD", ProvenanceFormat.PROV_JSONLD),
        ("PROV-OGC-JSON", ProvenanceFormat.PROV_OGC_JSON),
        ("PROV-OGC-JSON-ACTIVITY", ProvenanceFormat.PROV_OGC_JSON_ACTIVITY),
    ]
)
def test_provenance_format(provenance, expect):
    result = ProvenanceFormat.get(provenance)
    assert result == expect


@pytest.mark.prov
@pytest.mark.parametrize(
    ["provenance", "expect"],
    [
        (None, None),
        (ProvenanceFormat.PROV_JSON, ContentType.APP_PROV_JSON),
        (ProvenanceFormat.PROV_OGC_JSON, ContentType.APP_JSON),
        (ProvenanceFormat.PROV_OGC_JSON_ACTIVITY, ContentType.APP_JSON),
        (ProvenanceFormat.PROV_JSONLD, ContentType.APP_JSONLD),
        (ProvenanceFormat.PROV_XML, ContentType.APP_PROV_XML),
        (ProvenanceFormat.PROV_NT, ContentType.APP_NT),
        (ProvenanceFormat.PROV_N, ContentType.TEXT_PROVN),
        (ProvenanceFormat.PROV_TURTLE, ContentType.TEXT_TURTLE),
    ]
)
def test_provenance_as_media_type(provenance, expect):
    result = ProvenanceFormat.as_media_type(provenance)
    assert result == expect


@pytest.mark.prov
@pytest.mark.parametrize(
    ["prov", "prov_format", "output_format", "expect", "is_error"],
    [
        (None, None, None, ProvenanceFormat.PROV_JSON, False),
        # only main PROV path allow format variants
        (ProvenancePathType.PROV, None, None, ProvenanceFormat.PROV_JSON, False),
        (ProvenancePathType.PROV, ProvenanceFormat.PROV_JSON, None, ProvenanceFormat.PROV_JSON, False),
        (ProvenancePathType.PROV, ProvenanceFormat.PROV_JSONLD, None, ProvenanceFormat.PROV_JSONLD, False),
        (ProvenancePathType.PROV, ProvenanceFormat.PROV_XML, None, ProvenanceFormat.PROV_XML, False),
        (ProvenancePathType.PROV, ProvenanceFormat.PROV_NT, None, ProvenanceFormat.PROV_NT, False),
        (ProvenancePathType.PROV, ProvenanceFormat.PROV_N, None, ProvenanceFormat.PROV_N, False),
        (ProvenancePathType.PROV, ProvenanceFormat.PROV_TURTLE, None, ProvenanceFormat.PROV_TURTLE, False),
        # validate implicit mapping via output format
        (ProvenancePathType.PROV, None, OutputFormat.JSON, ProvenanceFormat.PROV_JSON, False),
        (ProvenancePathType.PROV, None, OutputFormat.JSON_RAW, ProvenanceFormat.PROV_JSON, False),
        (ProvenancePathType.PROV, None, OutputFormat.JSON_STR, ProvenanceFormat.PROV_JSON, False),
        (ProvenancePathType.PROV, None, OutputFormat.YAML, ProvenanceFormat.PROV_JSON, False),
        (ProvenancePathType.PROV, None, OutputFormat.YML, ProvenanceFormat.PROV_JSON, False),
        (ProvenancePathType.PROV, None, OutputFormat.XML, ProvenanceFormat.PROV_XML, False),
        (ProvenancePathType.PROV, None, OutputFormat.TEXT, ProvenanceFormat.PROV_N, False),
        (ProvenancePathType.PROV, None, OutputFormat.TXT, ProvenanceFormat.PROV_N, False),
        # check some combinations considered invalid
        (ProvenancePathType.PROV, ProvenanceFormat.PROV_N, OutputFormat.JSON, None, True),
        (ProvenancePathType.PROV, ProvenanceFormat.PROV_N, OutputFormat.XML, None, True),
        (ProvenancePathType.PROV, ProvenanceFormat.PROV_NT, OutputFormat.JSON, None, True),
        (ProvenancePathType.PROV, ProvenanceFormat.PROV_NT, OutputFormat.XML, None, True),
        (ProvenancePathType.PROV, ProvenanceFormat.PROV_XML, OutputFormat.JSON_RAW, None, True),
        (ProvenancePathType.PROV, ProvenanceFormat.PROV_JSON, OutputFormat.XML, None, True),
        (ProvenancePathType.PROV, ProvenanceFormat.PROV_TURTLE, OutputFormat.JSON, None, True),
        (ProvenancePathType.PROV, None, OutputFormat.HTML, None, True),
        (ProvenancePathType.PROV, ProvenanceFormat.PROV_JSON, OutputFormat.TEXT, None, True),
        (ProvenancePathType.PROV_INFO, None, OutputFormat.JSON, None, True),
        (ProvenancePathType.PROV_INFO, ProvenanceFormat.PROV_JSON, OutputFormat.JSON, None, True),
    ]
    +
    [
        # all but the main PROV paths are text-only
        # no output format, so it default to None resolved, and no error
        (_prov, _prov_fmt, None, None, False)
        for _prov, _prov_fmt
        in itertools.product(
            set(ProvenancePathType.types()) - {ProvenancePathType.as_type(ProvenancePathType.PROV)},
            ProvenanceFormat.values(),
        )
    ]
    +
    [
        # all but the main PROV paths are text-only
        # if anything is specified other than text, it's an error
        (_prov, _prov_fmt, _out_fmt, None, True)
        for _prov, _prov_fmt, _out_fmt
        in itertools.product(
            set(ProvenancePathType.types()) - {ProvenancePathType.as_type(ProvenancePathType.PROV)},
            ProvenanceFormat.values(),
            set(OutputFormat.values()) - {OutputFormat.TEXT, OutputFormat.TXT},
        )
    ]
    +
    [
        # all but the main PROV paths are text-only
        # valid if the output format is text
        (_prov, _prov_fmt, _out_fmt, None, False)
        for _prov, _prov_fmt, _out_fmt
        in itertools.product(
            set(ProvenancePathType.types()) - {ProvenancePathType.as_type(ProvenancePathType.PROV)},
            ProvenanceFormat.values(),
            [OutputFormat.TEXT, OutputFormat.TXT],
        )
    ]
)
def test_provenance_format_compatible(prov, prov_format, output_format, expect, is_error):
    result, error = ProvenanceFormat.resolve_compatible_formats(prov, prov_format, output_format)
    assert result == expect
    assert error if is_error else error is None, "When an error is expected, a string detailing it should be returned."


def test_convert_to_prov_list():
    prov_data = resources.load_resource("job_prov.json", text=True)
    prov_json = convert_to_prov_chain(prov_data)
    assert prov_json
    prov = json.loads(prov_json)
    # It should be a prov chain as a list
    assert isinstance(prov, list)
    assert all("id" in obj for obj in prov)
    assert all("provType" in obj for obj in prov)
    # It should not be nested
    assert all(isinstance(obj["wasGeneratedBy"], str)
               for obj in prov
               if "wasGeneratedBy" in obj)


def test_convert_to_prov_object():
    prov_data = resources.load_resource("job_prov.json", text=True)
    prov_json = json.loads(prov_data)
    # Use first (only) activity as root
    root_id = next(iter(prov_json["activity"])).replace("id:", "urn:uuid:")
    prov_ogc_json = convert_to_prov_chain(prov_data, root_id)
    assert prov_ogc_json
    prov = json.loads(prov_ogc_json)
    # Make sure it is an activity
    assert isinstance(prov, dict)
    assert "id" in prov
    assert prov["id"] == root_id
    assert "provType" in prov
    assert prov["provType"] == "Activity"
    # It should use activityType for extra types
    assert "activityType" in prov
    assert isinstance(prov["activityType"], list)
    # It should use startedAtTime, not startTime
    assert "startTime" not in prov
    assert "startedAtTime" in prov
    # It should be nested
    assert "wfprov:wasEnactedBy" in prov
    assert isinstance(prov["wfprov:wasEnactedBy"], dict)
    # It should contain reverse relations for otherwise unreachable objects
    assert "generated" in prov
    assert any(isinstance(obj, dict) for obj in prov["generated"])


def test_convert_to_prov_object_failure():
    prov_data = resources.load_resource("job_prov.json", text=True)
    with pytest.raises(ValueError):
        convert_to_prov_chain(prov_data, "urn:bugs-bunny")


def test_validate_prov_list():
    prov_data = resources.load_resource("job_prov.json", text=True)
    prov_json = convert_to_prov_chain(prov_data)
    prov = json.loads(prov_json)
    with open(Path(WEAVER_SCHEMA_DIR) / "prov" / "ogc-prov.json",
              encoding="utf-8") as fh:
        prov_schema = json.load(fh)
    jsonschema.validate(prov, prov_schema)


def test_validate_prov_object():
    prov_data = resources.load_resource("job_prov.json", text=True)
    root_id = "urn:uuid:b3de0240-663b-4003-86c6-1004173fa711"
    prov_json = convert_to_prov_chain(prov_data, root_id)
    prov = json.loads(prov_json)
    with open(Path(WEAVER_SCHEMA_DIR) / "prov" / "ogc-prov.json",
              encoding="utf-8") as fh:
        prov_schema = json.load(fh)
    jsonschema.validate(prov, prov_schema)


def test_prov_value():
    ns = Namespace("example", "http://example.org/")
    ex1 = QualifiedName(ns, "ex1")
    assert _prov_value(ex1) == "http://example.org/ex1"
    ex2 = [1, 2, 3]
    assert _prov_value(ex2) == str(ex2)


@pytest.mark.prov
def test_research_object_collection_members():
    settings = {"weaver.url": "https://example.com/weaver", "weaver.wps_restapi_collection": "true"}
    job = Job(task_id="a3d7d7a1-6c5e-4f3b-9b83-2a3b1f3a8c11")
    job_urn = job.uuid.urn
    document = ProvDocument()
    document.add_namespace("urn", "urn:")
    document.add_namespace("ore", ORE_NAMESPACE)
    document.activity(job_urn)
    for name in ["results", "collection"]:
        document.entity(f"{job_urn}:{name}", {prov_const.PROV_TYPE: prov_const.PROV["Collection"]})
    ro = WeaverResearchObject.__new__(WeaverResearchObject)
    ro.job = job
    ro.settings = settings
    ro.prov_document = document

    ro.add_collection_members({"output": {"location": "file:///tmp/out.txt"}, "literal": "value", "empty": []})

    results_url = job.results_url(settings)
    member_id = f"{job_urn}:results:output"
    member = document.get_record(member_id)[0]
    assert member.get_attribute(prov_const.PROV_LOCATION) == {f"{results_url}/output"}
    assert not document.get_record(f"{job_urn}:results:literal")
    members = {(rel.args[0].localpart, rel.args[1].localpart) for rel in document.get_records(ProvMembership)}
    assert len(members) == 2
    for name in ["results", "collection"]:
        parent = document.get_record(f"{job_urn}:{name}")[0]
        aggregated = {val.uri if hasattr(val, "uri") else str(val) for val in parent.get_attribute("ore:aggregates")}
        assert len(aggregated) == 1
        assert member_id.split(":", 1)[1] in next(iter(aggregated))
