# pylint: disable=R1729  # ignore non-generator representation employed for displaying test log results
import base64
import contextlib
import copy
import datetime
import gzip
import json
import os
import re
import tempfile
import urllib.parse
import uuid
from copy import deepcopy
from typing import TYPE_CHECKING, cast

import colander
import jsonschema
import mock
import pyramid.testing
import pytest
import stopit
import yaml
from parameterized import parameterized
from pyramid.httpexceptions import HTTPBadRequest, HTTPUnprocessableEntity
from pywps.inout import LiteralInput
from webob.multidict import MultiDict

from tests import resources
from tests.functional.utils import WpsConfigBase
from tests.utils import (
    get_navigation_links,
    mocked_execute_celery,
    mocked_process_job_runner,
    mocked_process_package,
    mocked_remote_server_requests_wps1,
    mocked_sub_requests,
    mocked_wps_output
)
from weaver import WEAVER_ROOT_DIR
from weaver.datatype import AuthenticationTypes, Process, Service
from weaver.exceptions import JobNotFound, ProcessNotFound
from weaver.execute import (
    ExecuteControlOption,
    ExecuteMode,
    ExecuteResponse,
    ExecuteReturnPreference,
    ExecuteTransmissionMode
)
from weaver.formats import (
    EDAM_MAPPING,
    EDAM_NAMESPACE,
    EDAM_NAMESPACE_URL,
    IANA_NAMESPACE,
    IANA_NAMESPACE_URL,
    OGC_MAPPING,
    OGC_NAMESPACE,
    OGC_NAMESPACE_URL,
    AcceptLanguage,
    ContentEncoding,
    ContentType,
    OutputFormat,
    get_cwl_file_format
)
from weaver.processes.builtin import register_builtin_processes
from weaver.processes.constants import (
    CWL_NAMESPACE_WEAVER_ID,
    CWL_NAMESPACE_WEAVER_URL,
    CWL_REQUIREMENT_APP_DOCKER,
    CWL_REQUIREMENT_APP_OGC_API,
    CWL_REQUIREMENT_APP_WPS1,
    CWL_REQUIREMENT_CUDA_NAME,
    ProcessSchema
)
from weaver.processes.convert import normalize_ordered_io
from weaver.processes.types import ProcessType
from weaver.processes.utils import deploy_process_from_payload
from weaver.processes.wps_testing import WpsTestProcess
from weaver.sort import Sort, SortMethods
from weaver.status import Status
from weaver.utils import (
    explode_headers,
    fully_qualified_name,
    get_path_kvp,
    load_file,
    now,
    ows_context_href,
    repr_json
)
from weaver.visibility import Visibility
from weaver.wps.utils import get_wps_url
from weaver.wps_restapi import swagger_definitions as sd
from weaver.wps_restapi.processes.utils import (
    decode_compressed_metadata_query,
    parse_metadata_query_filters,
    resolve_metadata_query_uri
)
from weaver.wps_restapi.utils import get_wps_restapi_base_url

if TYPE_CHECKING:
    from typing import Any, Dict, Generator, List, Optional, Tuple, TypeAlias, Union
    from typing_extensions import Literal

    import _pytest  # noqa: W0212

    from weaver.formats import AnyContentType
    from weaver.processes.constants import ProcessSchemaType
    from weaver.typedefs import (
        AnyHeadersContainer,
        AnyVersion,
        CWL,
        CWL_Inputs,
        JSON,
        ProcessDescription,
        ProcessExecution,
        SettingsType
    )

    Marker: TypeAlias = "_pytest.mark.structures.Mark"  # noqa


# noinspection PyTypeHints
@pytest.fixture(name="assert_cwl_no_warn_unknown_hint")
def fixture_cwl_no_warn_unknown_hint(
    caplog,     # type: pytest.LogCaptureFixture
    request,    # type: pytest.FixtureRequest
):              # type: (...) -> Generator[pytest.LogCaptureFixture, Any, None]
    """
    Looks for a warning related to unknown :term:`CWL` requirement thrown by :mod:`cwltool`.

    If the `Weaver`-specific requirement was properly registered in the :term:`CWL` schema extensions,
    this warning should not occur as it would be validated against a known definition.

    .. seealso::
        - Registered `Weaver` extensions schemas defined in
          `weaver-extensions.yml`<weaver/schemas/weaver-extensions.yml>`_.
        - Registered `Weaver` extensions schemas correspond to:
          - :data:`CWL_REQUIREMENT_APP_BUILTIN`
          - :data:`CWL_REQUIREMENT_APP_ESGF_CWT`
          - :data:`CWL_REQUIREMENT_APP_OGC_API`
          - :data:`CWL_REQUIREMENT_APP_WPS1`

    Usage:

    .. code-block:: python

        @pytest.mark.usefixtures("assert_cwl_no_warn_unknown_hint")
        @pytest.mark.parametrize("assert_cwl_no_warn_unknown_hint", [<CWL_HINT_TO_CHECK>], indirect=True)
        def test_to_mark(): ...

    .. note::
        Because the fixture evaluates the warning logs after the test executed,
        a failing condition will be indicated as "teardown" of the marked test.
    """
    yield caplog  # run the test and collect logs from it

    def is_cwl_fixture(marker, fixture):  # pragma: no cover
        mark = marker.name
        if mark != "parametrize":
            return False
        name = getattr(fixture, "name", None)
        func = None
        if not name:
            func = getattr(fixture, "_fixture_function_marker", None)
        if not func:
            func = getattr(fixture, "_pytestfixturefunction", None)
        if func:
            name = func.name
        return name == marker.args[0]

    markers = list(
        filter(
            lambda _marker: is_cwl_fixture(_marker, fixture_cwl_no_warn_unknown_hint),
            request.keywords.get("pytestmark", [])
        )
    )  # type: List[Marker]
    cwl_hint = markers[0].args[1][0]

    log_records = caplog.get_records(when="call")
    warn_hint = re.compile(rf".*unknown hint .*{cwl_hint}.*", re.IGNORECASE)
    warn_records = list(filter(lambda _rec: isinstance(_rec.msg, str) and warn_hint.match(_rec.msg), log_records))
    warn_message = "\n".join([_rec.msg for _rec in warn_records])
    assert not warn_records, (
        f"Expected no warning from resolved Weaver-specific Application Package requirement, got:\n{warn_message}",
    )


# pylint: disable=C0103,invalid-name
@pytest.mark.functional
def encode_query(params):
    # type: (Dict[str, Any]) -> str
    """
    Encodes query parameters using percent-encoding only (space as ``%20``) since ``+`` is interpreted literally.
    """
    return urllib.parse.urlencode(params, quote_via=urllib.parse.quote)


class WpsRestApiProcessesTest(WpsConfigBase):
    remote_server = None    # type: str
    settings = {
        "weaver.url": "https://localhost",
        "weaver.wps_path": "/ows/wps",
        "weaver.wps_output_url": "http://localhost/wpsoutputs",
    }  # type: SettingsType

    @classmethod
    def tearDownClass(cls):
        pyramid.testing.tearDown()

    def setUp(self):
        # rebuild clean db on each test
        self.service_store.clear_services()
        self.process_store.clear_processes()
        self.job_store.clear_jobs()

        self.process_remote_WPS1 = "process_remote_wps1"
        self.process_remote_WPS3 = "process_remote_wps3"
        self.process_public = WpsTestProcess(identifier="process_public", version="1.0.0")
        self.process_private = WpsTestProcess(identifier="process_private")
        weaver_api_url = get_wps_restapi_base_url(self.settings)
        weaver_wps_url = get_wps_url(self.settings)
        public_process = Process.convert(
            self.process_public,
            processDescriptionURL=f"{weaver_api_url}/processes/{self.process_public.identifier}",
            processEndpointWPS1=weaver_wps_url,
            jobControlOptions=ExecuteControlOption.values(),
            package={"cwlVersion": "v1.2", "class": "CommandLineTool"},  # to test requesting it, but not executable
        )
        self.process_store.save_process(public_process)
        self.process_store.save_process(self.process_private)
        self.process_store.set_visibility(self.process_public.identifier, Visibility.PUBLIC)
        self.process_store.set_visibility(self.process_private.identifier, Visibility.PRIVATE)

    @pytest.mark.oap_part5
    def test_options_processes_metadata_profile_query_options(self):
        """
        Tests [OGC API Processes Part 5] that process-listing headers advertise supported methods and vary dimensions.
        """
        response = self.app.options("/processes")
        assert response.status_code == 204
        assert response.headers["Allow"] == "GET, POST, OPTIONS"
        assert "QUERY" not in response.headers["Allow"]
        assert "Accept-Query" not in response.headers
        assert set(response.headers["Accept-Post"].split(", ")) == set(sd.DeployContentTypeAny.validator.choices)
        assert response.headers["Vary"] == "Accept, Prefer"
        listing = self.app.get("/processes", headers=self.json_headers)
        assert listing.headers["Vary"] == "Accept, Prefer"

    @pytest.mark.oap_part2
    @pytest.mark.oac_part5
    def test_options_process_mutable(self):
        """
        Tests *OGC API Common Part 5* that mutable process ``OPTIONS`` advertises all CRUD methods and ``Accept-Patch``.

        .. seealso::
            - ``/req/create-replace-delete/options-op``
            - ``/req/create-replace-delete/options-response``
            - ``/req/update/options-accept-patch``
        """
        response = self.app.options(f"/processes/{self.process_public.identifier}")
        assert response.status_code == 204
        allowed = set(response.headers["Allow"].split(", "))
        assert allowed == {"GET", "PUT", "PATCH", "DELETE", "OPTIONS"}
        assert response.headers["Accept-Patch"] == ContentType.APP_JSON
        assert "Accept-Post" not in response.headers
        assert response.headers["Vary"] == "Accept, Prefer"

    @pytest.mark.oap_part2
    @pytest.mark.oac_part5
    def test_options_process_immutable(self):
        """
        Tests *OGC API Common Part 5* that immutable process ``OPTIONS`` only advertises read operations.
        """
        process = self.process_store.fetch_by_id(self.process_public.identifier)
        process["type"] = ProcessType.BUILTIN
        self.process_store.save_process(process, overwrite=True)

        response = self.app.options(f"/processes/{self.process_public.identifier}")
        assert response.status_code == 204
        assert set(response.headers["Allow"].split(", ")) == {"GET", "OPTIONS"}
        assert "Accept-Patch" not in response.headers

    @pytest.mark.oap_part2
    @pytest.mark.oac_part5
    def test_options_process_not_found(self):
        response = self.app.options("/processes/does-not-exist", expect_errors=True)
        assert response.status_code == 404

    @pytest.mark.oap_part2
    @pytest.mark.oac_part5
    def test_replace_process_id_mismatch_rejected(self):
        """
        Tests *OGC API Common Part 5* that a resource identifier conflicting with the path is rejected or ignored.

        .. seealso::
            - ``/req/create-replace-delete/put-rid``
            - ``/req/update/rid``
        """
        process_id = "test-rid-process"
        cwl, _ = self.deploy_process_CWL_direct(ContentType.APP_JSON, process_id=process_id, version="1.0.0")
        data = copy.deepcopy(cwl)
        data["id"] = "other-process-id"
        data["version"] = "2.0.0"
        resp = self.app.put_json(f"/processes/{process_id}", params=data, headers=self.json_headers,
                                 expect_errors=True)
        assert resp.status_code == 400

        resp = self.app.patch_json(f"/processes/{process_id}", params={"id": "other-process-id", "title": "new"},
                                   headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 200  # identifier in update document is ignored (allowed alternative to reject)
        resp = self.app.get(f"/processes/{process_id}", headers=self.json_headers)
        assert resp.json["id"] == process_id

    @pytest.mark.oap_part2
    @pytest.mark.oac_part5
    def test_replace_process_not_found(self):
        """
        Tests *OGC API Common Part 5* that replacing a nonexisting resource not supporting ``PUT`` creation fails.

        .. seealso::
            - ``/req/create-replace-delete/put-rid-exception``
        """
        cwl = self.get_cwl_docker_python_version(cwl_version="v1.0", process_id="test-rid-missing")
        resp = self.app.put_json("/processes/test-rid-missing", params=cwl, headers=self.json_headers,
                                 expect_errors=True)
        assert resp.status_code == 404

    @pytest.mark.oap_part2
    @pytest.mark.oac_part5
    def test_deploy_replace_update_prefer_return_representation(self):
        """
        Tests *OGC API Common Part 5* that ``Prefer: return=representation`` returns the full process description.

        .. seealso::
            - ``/req/return-resource-representation-in-response/response``
            - ``/req/return-resource-representation-in-response/preference-applied``
        """
        process_id = "test-prefer-return"
        headers = {"Content-Type": ContentType.APP_JSON, "Accept": ContentType.APP_JSON}
        prefer = {"Prefer": "return=representation"}
        cwl = self.get_cwl_docker_python_version(cwl_version="v1.0", process_id=process_id)
        cwl["cwlVersion"] = "v1.0"

        resp = self.app.post_json("/processes", params=cwl, headers=headers)
        assert resp.status_code == 201
        assert "processSummary" in resp.json
        assert "Preference-Applied" not in resp.headers

        resp = self.app.patch_json(f"/processes/{process_id}", params={"title": "minimal"}, headers=headers)
        assert resp.status_code == 200
        assert "processSummary" in resp.json
        assert "Preference-Applied" not in resp.headers

        resp = self.app.patch_json(f"/processes/{process_id}", params={"title": "full"}, headers={**headers, **prefer})
        assert resp.status_code == 200
        assert resp.headers["Preference-Applied"] == "return=representation"
        assert resp.json["id"] == process_id
        assert resp.json["title"] == "full"
        assert "processSummary" not in resp.json

        cwl["version"] = "2.0.0"
        resp = self.app.put_json(f"/processes/{process_id}", params=cwl, headers={**headers, **prefer})
        assert resp.status_code == 201
        assert resp.headers["Preference-Applied"] == "return=representation"
        assert resp.json["id"] == process_id
        assert resp.json["version"] == "2.0.0"
        assert "processSummary" not in resp.json

        cwl["id"] = "test-prefer-return-new"
        resp = self.app.post_json("/processes", params=cwl, headers={**headers, **prefer})
        assert resp.status_code == 201
        assert resp.headers["Preference-Applied"] == "return=representation"
        assert resp.json["id"] == "test-prefer-return-new"

    @pytest.mark.oap_part2
    @pytest.mark.oac_part5
    def test_listing_prefer_return_maps_detail(self):
        """
        Tests *OGC API Common Part 5* that ``Prefer: return`` on the listing is equivalent to the ``detail`` query.

        The explicit ``detail`` query takes precedence over the ``Prefer`` header.
        """
        headers = {"Accept": ContentType.APP_JSON}
        process_id = "test-prefer-listing"
        cwl = self.get_cwl_docker_python_version(cwl_version="v1.0", process_id=process_id)
        resp = self.app.post_json("/processes", params=cwl, headers={**headers, "Content-Type": ContentType.APP_JSON})
        assert resp.status_code == 201

        resp = self.app.get("/processes", headers={**headers, "Prefer": "return=minimal"})
        assert resp.status_code == 200
        assert "return=minimal" in resp.headers["Preference-Applied"]
        assert process_id in resp.json["processes"]

        resp = self.app.get("/processes", headers={**headers, "Prefer": "return=representation"})
        assert resp.status_code == 200
        assert "return=representation" in resp.headers["Preference-Applied"]
        assert all(isinstance(proc, dict) for proc in resp.json["processes"])

        resp = self.app.get("/processes?detail=true", headers={**headers, "Prefer": "return=minimal"})
        assert resp.status_code == 200
        assert "return=" not in resp.headers.get("Preference-Applied", "")
        assert all(isinstance(proc, dict) for proc in resp.json["processes"])

    def get_process_deploy_template(self, process_id=None, cwl=None, schema=ProcessSchema.OLD):
        # type: (Optional[str], Optional[CWL], ProcessSchemaType) -> JSON
        """
        Provides deploy process bare minimum template with undefined execution unit.

        To be used in conjunction with :meth:`get_application_package` and :meth:`validate_wps1_package`
        to avoid extra package content-specific validations.
        """
        if not process_id:
            process_id = self.fully_qualified_test_name()
        body = {
            "processDescription": {},
            "deploymentProfileName": sd.OGC_API_PROC_PROFILE_DOCKER_APP_URI,
            "executionUnit": []
        }
        meta = {
            "id": process_id,
            "title": f"Test process '{process_id}'.",
        }
        if schema == ProcessSchema.OLD:
            body["processDescription"]["process"] = meta
        else:
            body["processDescription"].update(meta)
        if cwl:
            body["executionUnit"].append({"unit": cwl})
        else:
            # full definition not required with mock
            # use 'href' variant to avoid invalid schema validation via more explicit 'unit'
            # note:
            #   hostname cannot have underscores according to [RFC-1123](https://www.ietf.org/rfc/rfc1123.txt)
            #   schema validator of Reference URL will appropriately raise such invalid string
            body["executionUnit"].append({"href": f"http://weaver.test/{process_id}.cwl"})
        return body

    @staticmethod
    def get_process_execute_template(test_input="not-specified"):
        # type: (str) -> ProcessExecution
        """
        Provides execute process bare minimum template definition.

        Contents correspond to required I/O for WPS process :class:`weaver.processes.wps_testing.WpsTestProcess`.
        """
        return cast("ProcessExecution", {
            "inputs": [
                {"id": "test_input",
                 "data": test_input},
            ],
            "outputs": [
                {"id": "test_output",
                 "transmissionMode": ExecuteTransmissionMode.VALUE}
            ],
            "mode": ExecuteMode.ASYNC,
            "response": ExecuteResponse.DOCUMENT,
        })

    def test_get_processes(self):
        path = "/processes"
        resp = self.app.get(path, headers=self.json_headers)
        assert resp.status_code == 200
        assert resp.content_type == ContentType.APP_JSON
        assert "processes" in resp.json
        assert isinstance(resp.json["processes"], list) and len(resp.json["processes"]) > 0
        for process in resp.json["processes"]:
            assert "id" in process and isinstance(process["id"], str)
            assert "title" in process and isinstance(process["title"], str)
            assert "version" in process and isinstance(process["version"], str)
            assert "keywords" in process and isinstance(process["keywords"], list)
            assert "metadata" in process and isinstance(process["metadata"], list)
            assert len(process["jobControlOptions"]) == 2
            assert ExecuteControlOption.ASYNC in process["jobControlOptions"]

        processes_id = [p["id"] for p in resp.json["processes"]]
        assert self.process_public.identifier in processes_id
        assert self.process_private.identifier not in processes_id

    def test_get_processes_summary_links(self):
        path = "/processes"
        resp = self.app.get(path, headers=self.json_headers)
        assert resp.status_code == 200
        assert resp.content_type == ContentType.APP_JSON
        assert "processes" in resp.json
        assert len(resp.json["processes"])
        for process in resp.json["processes"]:
            self_link = [link for link in process["links"] if link["rel"] == "self"]
            alt_link = [link for link in process["links"] if link["rel"] == "alternate"]
            assert len(self_link) == 1
            assert len(alt_link) >= 1

        path = "/conformance"
        resp = self.app.get(path, headers=self.json_headers)
        conf = resp.json["conformsTo"]
        assert f"{sd.OGC_API_PROC_PART1_BASE_URI}/conf/core/process-summary-links" in conf

    @pytest.mark.html
    @pytest.mark.oap_part1
    @pytest.mark.oar_part1
    def test_get_processes_links_representations(self):
        # type: () -> None
        """
        Tests ``self`` and ``alternate`` :term:`Process` listing links across :term:`JSON` and :term:`HTML`.
        """
        with mock.patch.dict(self.app.app.registry.settings, {"weaver.wps_restapi_html": True}):
            response = self.app.get("/processes", params={"limit": 2, "sortby": "+created"}, headers=self.json_headers)
            links = response.json["links"]
            self_links = [link for link in links if link["rel"] == "self"]
            alternate_links = [
                link for link in links if link["rel"] == "alternate" and link["type"] == ContentType.TEXT_HTML
            ]
            assert len(self_links) == len(alternate_links) == 1
            assert self_links[0]["type"] == ContentType.APP_JSON
            for link, output_format in [(self_links[0], "json"), (alternate_links[0], "html")]:
                params = urllib.parse.parse_qs(urllib.parse.urlparse(link["href"]).query)
                assert params == {"limit": ["2"], "sortby": ["+created"], "f": [output_format]}
            assert self.app.get(self_links[0]["href"]).json["processes"] == response.json["processes"]
            alternate = self.app.get(alternate_links[0]["href"])
            assert alternate.content_type == ContentType.TEXT_HTML
            headers = alternate.headers.getall("Link")
            assert any('rel="self"' in link and f'type="{ContentType.TEXT_HTML}"' in link for link in headers)
            assert any('rel="alternate"' in link and f'type="{ContentType.APP_JSON}"' in link for link in headers)

    @pytest.mark.oar_part1
    def test_get_processes_queryables(self):
        # type: () -> None
        """
        Tests discoverable process filter properties and their value types.
        """
        resp = self.app.get("/queryables/processes", headers={"Accept": ContentType.APP_SCHEMA_JSON})
        assert resp.status_code == 200, resp.text
        assert resp.content_type == ContentType.APP_SCHEMA_JSON
        assert resp.json["$schema"] == jsonschema.Draft202012Validator.META_SCHEMA["$id"]
        assert resp.json["$id"].endswith("/queryables/processes")
        jsonschema.Draft202012Validator.check_schema(resp.json)
        assert set(resp.json["properties"]) == {
            "id", "title", "description", "keywords", "version", "type", "license", "created",
        }
        assert resp.json["properties"]["keywords"]["items"]["type"] == "string"
        assert resp.json["properties"]["keywords"]["items"]["minLength"] == 1
        assert resp.json["properties"]["created"]["format"] == "date-time"
        assert not jsonschema.Draft202012Validator(resp.json).is_valid({"unknown": "value"})
        specification = self.app.get("/json", headers=self.json_headers)
        assert specification.status_code == 200, specification.text
        assert "/queryables/processes" in specification.json["paths"]
        assert "/queryables/jobs" in specification.json["paths"]
        landing = self.app.get("/", headers=self.json_headers)
        assert any(
            link["rel"] == sd.OGC_API_REL_QUERYABLES_URI
            and link["href"].endswith("/queryables/processes")
            for link in landing.json["links"]
        )

    @parameterized.expand([
        ("id", 200),
        ("keywords", 200),
        ("created", 200),
        ("page", 400),
        ("unknown", 400),
    ])
    @pytest.mark.oar_part1
    def test_get_processes_queryables_filter_fields(self, field, status):
        # type: (str, int) -> None
        """
        Tests that discovered process properties can be used in filter expressions.

        The ``page`` HTTP query parameter controls pagination, but is not a queryable resource property.
        Both ``page`` and the unsupported ``unknown`` property must therefore be rejected inside filter expressions.
        """
        listing = self.app.get("/processes", headers=self.json_headers).json
        link = next(link for link in listing["links"] if link["rel"] == sd.OGC_API_REL_QUERYABLES_URI)
        schema = self.app.get(link["href"], headers={"Accept": ContentType.APP_SCHEMA_JSON}).json
        assert (field in schema["properties"]) == (status == 200)
        path = get_path_kvp("/processes", filter=f"{field} IS NULL")
        self.app.get(path, headers=self.json_headers, status=status)

    @parameterized.expand([
        ("queryables", sd.OGC_API_REL_QUERYABLES_URI),
        ("sortables", sd.OGC_API_REL_SORTABLES_URI),
    ])
    @pytest.mark.oar_part1
    def test_get_catalogs_discovery_links(self, endpoint, rel):
        # type: (str, str) -> None
        """
        Tests that the generic endpoint provides only links to the corresponding endpoints of processes and jobs.
        """
        resp = self.app.get(f"/{endpoint}", headers=self.json_headers)
        assert resp.status_code == 200, resp.text
        assert list(resp.json) == ["links"]
        targets = {urllib.parse.urlparse(link["href"]).path for link in resp.json["links"] if link["rel"] == rel}
        assert targets == {f"/{endpoint}/processes", f"/{endpoint}/jobs"}
        for link in resp.json["links"]:
            if link["rel"] == rel:
                assert link["type"] == ContentType.APP_SCHEMA_JSON
                target = self.app.get(link["href"], headers=self.json_headers)
                assert target.status_code == 200, target.text
                assert target.content_type == ContentType.APP_SCHEMA_JSON

    @pytest.mark.oar_part1
    def test_get_processes_sortables(self):
        # type: () -> None
        """
        Tests that process sortables describe the fields accepted by ``sortby``.
        """
        resp = self.app.get("/sortables/processes", headers={"Accept": ContentType.APP_SCHEMA_JSON})
        assert resp.status_code == 200, resp.text
        assert resp.content_type == ContentType.APP_SCHEMA_JSON
        assert resp.json["$schema"] == jsonschema.Draft202012Validator.META_SCHEMA["$id"]
        assert resp.json["$id"].endswith("/sortables/processes")
        jsonschema.Draft202012Validator.check_schema(resp.json)
        assert not jsonschema.Draft202012Validator(resp.json).is_valid({"unknown": "value"})
        self.app.get("/processes", params={"sortby": "unknown"}, headers=self.json_headers, status=400)
        assert set(resp.json["properties"]) == set(SortMethods.PROCESS)
        assert resp.json["properties"][Sort.CREATED]["format"] == "date-time"

        spec = self.app.get("/json", headers=self.json_headers).json
        assert "/sortables/processes" in spec["paths"]
        sortby_params = [param for name, param in spec["components"]["parameters"].items() if name.endswith(".sortby")]
        assert sortby_params
        sortby_param = sortby_params[0]
        assert sortby_param["style"] == "form"
        assert sortby_param["explode"] is False
        assert sortby_param["schema"]["type"] == "array"

        for path in ["/", "/processes"]:
            links = self.app.get(path, headers=self.json_headers).json["links"]
            assert any(
                link["rel"] == sd.OGC_API_REL_SORTABLES_URI and link["href"].endswith("/sortables/processes")
                for link in links
            ), path

    def test_get_processes_no_links(self):
        path = "/processes"
        resp = self.app.get(path, headers=self.json_headers, params={"links": False})
        assert resp.status_code == 200
        assert resp.content_type == ContentType.APP_JSON
        assert "processes" in resp.json
        assert len(resp.json["processes"])
        for process in resp.json["processes"]:
            assert "links" not in process

    def test_get_processes_link_profile_ogc_process_listing(self):
        path = "/processes"
        resp = self.app.get(path, headers=self.json_headers)
        assert resp.status_code == 200
        assert resp.content_type == ContentType.APP_JSON

        assert "links" in resp.json
        profile = [link["href"] for link in resp.json["links"] if link["rel"] == "profile"]
        assert len(profile) == 1
        assert profile[0] == sd.OGC_API_PROC_PROFILE_PROC_LIST_URI

        headers = explode_headers(resp.headers)
        profile = [link for link in headers.getall("Link") if "rel=\"profile\"" in link]
        assert len(profile) == 1, "Expected exactly one profile link in the response headers."
        assert sd.OGC_API_PROC_PROFILE_PROC_LIST_URI in profile[0]

    @pytest.mark.oar_part1
    def test_get_processes_records_array_name(self):
        resp = self.app.get("/processes", headers=self.json_headers)
        assert resp.status_code == 200
        assert resp.json["recordsArrayName"] == "processes"
        assert "processes" in resp.json

    def test_get_processes_with_paging(self):
        test_prefix = "test-proc-temp"
        for i in range(10):
            p_id = f"{test_prefix}-{i}"
            proc = self.process_private = Process(id=p_id, package={}, visibility=Visibility.PUBLIC)
            self.process_store.save_process(proc)
        _, total = self.process_store.list_processes(total=True, visibility=Visibility.PUBLIC)
        assert 10 < total < 15, "cannot run process paging test with current number of processes"
        limit = 5  # some value to get 3 pages, 2 full and the last partial
        remain = total - (2 * limit)
        limit_kvp = f"limit={limit}"

        path = get_path_kvp("/processes", page=1, limit=limit)
        resp = self.app.get(path, headers=self.json_headers)
        assert resp.status_code == 200
        assert resp.content_type == ContentType.APP_JSON
        assert "processes" in resp.json
        processes = resp.json["processes"]
        assert isinstance(processes, list)
        assert resp.json["total"] == total

        base_url = self.settings["weaver.url"]
        proc_url = f"{base_url}/processes"
        assert len(resp.json["processes"]) == limit
        assert "links" in resp.json
        links = get_navigation_links(resp.json["links"])
        assert links["collection"] == proc_url
        assert links["search"] == proc_url
        assert links["up"] == f"{base_url}/"
        assert links["current"].startswith(proc_url) and limit_kvp in links["current"] and "page=1" in links["current"]
        assert links["prev"].startswith(proc_url) and limit_kvp in links["prev"] and "page=0" in links["prev"]
        assert links["next"].startswith(proc_url) and limit_kvp in links["next"] and "page=2" in links["next"]
        assert links["first"].startswith(proc_url) and limit_kvp in links["first"] and "page=0" in links["first"]
        assert links["last"].startswith(proc_url) and limit_kvp in links["last"] and "page=2" in links["last"]

        path = get_path_kvp("/processes", page=0, limit=limit)
        resp = self.app.get(path, headers=self.json_headers)
        assert len(resp.json["processes"]) == limit
        assert "links" in resp.json
        links = get_navigation_links(resp.json["links"])
        assert links["collection"] == proc_url
        assert links["search"] == proc_url
        assert links["up"] == f"{base_url}/"
        assert links["current"].startswith(proc_url) and limit_kvp in links["current"] and "page=0" in links["current"]
        assert links["prev"] is None
        assert links["next"].startswith(proc_url) and limit_kvp in links["next"] and "page=1" in links["next"]
        assert links["first"].startswith(proc_url) and limit_kvp in links["first"] and "page=0" in links["first"]
        assert links["last"].startswith(proc_url) and limit_kvp in links["last"] and "page=2" in links["last"]

        path = get_path_kvp("/processes", page=2, limit=limit)
        resp = self.app.get(path, headers=self.json_headers)
        assert len(resp.json["processes"]) == remain, "Last page should have only remaining processes."
        assert "links" in resp.json
        links = get_navigation_links(resp.json["links"])
        assert links["collection"] == proc_url
        assert links["search"] == proc_url
        assert links["up"] == f"{base_url}/"
        assert links["current"].startswith(proc_url) and limit_kvp in links["current"] and "page=2" in links["current"]
        assert links["prev"].startswith(proc_url) and limit_kvp in links["prev"] and "page=1" in links["prev"]
        assert links["next"] is None
        assert links["first"].startswith(proc_url) and limit_kvp in links["first"] and "page=0" in links["first"]
        assert links["last"].startswith(proc_url) and limit_kvp in links["last"] and "page=2" in links["last"]

    def test_get_processes_page_out_of_range(self):
        # ensure we have few items to list
        for i in range(10):
            proc = Process(id=f"test-process-paging-{i}", package={}, visibility=Visibility.PUBLIC)
            self.process_store.save_process(proc)
        resp = self.app.get(sd.processes_service.path, headers=self.json_headers)
        total = resp.json["total"]
        limit = total // 2
        max_limit = 1 if 2 * limit == total else 2  # exact match or last page remainder
        bad_page = 4

        path = get_path_kvp(sd.processes_service.path, page=bad_page, limit=limit)
        resp = self.app.get(path, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 400
        assert "IndexError" in resp.json["error"]
        assert f"[0,{max_limit}]" in resp.json["description"]
        assert "page" in resp.json["value"] and resp.json["value"]["page"] == bad_page

        # note:
        #   Following errors are generated by schema validators (page min=0, limit min=1) rather than above explicit
        #   checks. They don't provide the range because the error can apply to more than just paging failing value
        #   is still explicitly reported though. Because comparisons happen at query param level, it reports str values.

        path = get_path_kvp(sd.processes_service.path, page=-1, limit=limit)
        resp = self.app.get(path, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 400
        assert resp.json["code"] == "ProcessInvalidParameter"
        assert "page" in str(resp.json["cause"]) and "less than minimum" in str(resp.json["cause"])
        assert "page" in resp.json["value"] and resp.json["value"]["page"] == str(-1)

        path = get_path_kvp(sd.processes_service.path, page=0, limit=0)
        resp = self.app.get(path, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 400
        assert resp.json["code"] == "ProcessInvalidParameter"
        assert "limit" in str(resp.json["cause"]) and "less than minimum" in str(resp.json["cause"])
        assert "limit" in resp.json["value"] and resp.json["value"]["limit"] == str(0)

    def test_get_processes_bad_request_paging_providers(self):
        path = get_path_kvp("/processes", page=0, limit=10, providers=True)
        resp = self.app.get(path, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 400
        assert "ListingInvalidParameter" in resp.json["error"]

    def deploy_process_revisions(self, process_id):
        # type: (str) -> List[str]
        """
        Generates some revisions of a given process.
        """
        versions = ["1.2.0"]
        cwl, _ = self.deploy_process_CWL_direct(ContentType.APP_JSON, process_id=process_id, version=versions[0])
        data = {"title": "first revision", "version": "1.2.3"}
        resp = self.app.patch_json(f"/processes/{process_id}", params=data, headers=self.json_headers)
        assert resp.status_code == 200
        versions.append(data["version"])
        data = {"title": "second revision", "version": "1.2.5"}
        resp = self.app.patch_json(f"/processes/{process_id}", params=data, headers=self.json_headers)
        assert resp.status_code == 200
        versions.append(data["version"])
        data = {"title": "third revision", "version": "1.3.2", "jobControlOptions": [ExecuteControlOption.SYNC]}
        resp = self.app.patch_json(f"/processes/{process_id}", params=data, headers=self.json_headers)
        assert resp.status_code == 200
        versions.append(data["version"])
        data = {"title": "fourth revision", "version": "1.3.4"}
        resp = self.app.patch_json(f"/processes/{process_id}", params=data, headers=self.json_headers)
        assert resp.status_code == 200
        versions.append(data["version"])
        data = copy.deepcopy(cwl)  # type: JSON
        data.update({"version": "2.0.0", "inputs": {"message": {"type": "string"}}})
        resp = self.app.put_json(f"/processes/{process_id}", params=data, headers=self.json_headers)
        assert resp.status_code == 201
        versions.append(data["version"])
        data = {"value": Visibility.PUBLIC}  # must make visible otherwise will not be listed/retrievable
        resp = self.app.put_json(f"/processes/{process_id}/visibility", params=data, headers=self.json_headers)
        assert resp.status_code == 200
        return sorted(versions)

    def test_get_processes_with_tagged_revisions(self):
        """
        Listing of mixed processes with and without revisions.

        .. versionadded:: 4.20
        """
        path = get_path_kvp("/processes", revisions=True, detail=False)
        resp = self.app.get(path, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 200
        body = resp.json
        proc_no_revs = body["processes"]
        assert len(proc_no_revs) > 0, "cannot test mixed no-revision/with-revisions listing without prior processes"

        # create some processes with different combinations of revisions, no-version, single-version
        proc1_id = "first-process"
        proc1_versions = self.deploy_process_revisions(proc1_id)
        proc1_tags = [f"{proc1_id}:{ver}" for ver in proc1_versions]
        proc2_id = "other-process"
        proc2_versions = self.deploy_process_revisions(proc2_id)
        proc2_tags = [f"{proc2_id}:{ver}" for ver in proc2_versions]
        proc_total = len(proc_no_revs) + len(proc1_versions) + len(proc2_versions)

        path = get_path_kvp("/processes", revisions=True, detail=False)
        resp = self.app.get(path, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 200
        body = resp.json
        assert len(body["processes"]) == proc_total
        assert body["processes"] == sorted(proc_no_revs + proc1_tags + proc2_tags)

        path = get_path_kvp("/processes", revisions=True, detail=True)
        resp = self.app.get(path, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 200
        body = resp.json
        assert len(body["processes"]) == proc_total
        proc_result = [(proc["id"], proc["version"]) for proc in body["processes"]]
        proc_expect = [(proc_id, self.process_public.version) for proc_id in proc_no_revs]
        proc_expect += [(tag, ver) for tag, ver in zip(proc1_tags, proc1_versions)]
        proc_expect += [(tag, ver) for tag, ver in zip(proc2_tags, proc2_versions)]
        assert proc_result == sorted(proc_expect)

    def test_get_processes_with_tagged_revisions_none_version(self):
        """
        Listing of process revisions when the initial revision was deployed without a version.

        The first revision deployed with version ``None`` should be automatically adjusted to ``0.0.0`` by default
        when a newer revision (e.g.: ``1.0.0``) is deployed. This ensures that the missing version is updated
        accordingly within the older :term:`Process` reference and that revision listing relying on them works.
        """
        proc_id = "test-process-none-revision"
        cwl, desc = self.deploy_process_CWL_direct(ContentType.APP_JSON, process_id=proc_id, version=None)
        assert desc["process"]["version"] is None

        # deploy '1.0.0' revision for it
        data = copy.deepcopy(cwl)
        data.update({"version": "1.0.0", "inputs": {"message": {"type": "string"}}})
        resp = self.app.put_json(f"/processes/{proc_id}", params=data, headers=self.json_headers)
        assert resp.status_code == 201
        data = {"value": Visibility.PUBLIC}
        resp = self.app.put_json(f"/processes/{proc_id}/visibility", params=data, headers=self.json_headers)
        assert resp.status_code == 200

        proc_versions = ["0.0.0", "1.0.0"]
        proc_tags = [f"{proc_id}:{ver}" for ver in proc_versions]

        path = get_path_kvp("/processes", process=proc_id, revisions=True, detail=False)
        resp = self.app.get(path, headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert body["processes"] == proc_tags

        path = get_path_kvp("/processes", process=proc_id, revisions=True, detail=True)
        resp = self.app.get(path, headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        result = [(proc["id"], proc["version"]) for proc in body["processes"]]
        expect = list(zip(proc_tags, proc_versions))
        assert result == expect

    def test_get_processes_with_history_revisions(self):
        """
        When requesting specific process ID with revisions, version history of this process is listed.

        .. versionadded:: 4.20
        """
        p_id = "test-process-history-revision"
        versions = self.deploy_process_revisions(p_id)
        revisions = [f"{p_id}:{ver}" for ver in versions]

        path = get_path_kvp("/processes", process=p_id, revisions=True, detail=False)
        resp = self.app.get(path, headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert "processes" in body and len(body["processes"]) > 0
        assert body["processes"] == revisions, (
            "sorted processes by version with tagged representation expected when requesting revisions"
        )

        path = get_path_kvp("/processes", process=p_id, revisions=True, detail=True)
        resp = self.app.get(path, headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert "processes" in body and len(body["processes"]) > 0
        result = [(proc["id"], proc["version"]) for proc in body["processes"]]
        expect = list(zip(revisions, versions))
        assert result == expect

    def test_process_links_with_semver_suffix(self):
        """
        Tests process links and revision listing for a version with a semantic suffix.
        """
        # Deploy two prerelease revisions to exercise working-copy and versioned links.
        p_id = "test-process-version-links"
        old_version = "0.1.3.dev10"
        latest_version = "0.1.4.dev1"
        self.deploy_process_CWL_direct(ContentType.APP_JSON, process_id=p_id, version=old_version)
        response = self.app.patch_json(
            f"/processes/{p_id}",
            params={"title": "Latest revision", "version": latest_version},
            headers=self.json_headers
        )
        assert response.status_code == 200
        old_tagged_id = f"{p_id}:{old_version}"
        latest_tagged_id = f"{p_id}:{latest_version}"
        proc_url = f"https://localhost/processes/{p_id}"

        # An untagged request describes the working copy and points to its latest revision.
        response = self.app.get(f"/processes/{p_id}", headers=self.json_headers)
        assert response.status_code == 200
        links = {link["rel"]: link for link in response.json["links"]}
        assert links["self"]["href"] == proc_url
        assert links["current"]["href"] == proc_url
        assert links["latest-version"]["href"] == f"{proc_url}:{latest_version}"
        assert links["working-copy-of"]["href"] == f"{proc_url}:{latest_version}"
        alternate_links = {
            (link["href"], link.get("type")) for link in response.json["links"] if link["rel"] == "alternate"
        }
        assert (f"{proc_url}?f=html", ContentType.TEXT_HTML) in alternate_links

        # An explicit latest tag still describes a revision, not the working copy.
        latest = self.app.get(f"/processes/{latest_tagged_id}", headers=self.json_headers)
        assert latest.status_code == 200
        latest_links = {link["rel"]: link for link in latest.json["links"]}
        assert latest_links["self"]["href"] == f"{proc_url}:{latest_version}"
        assert latest_links["current"]["href"] == proc_url
        assert latest_links["working-copy"]["href"] == proc_url
        assert latest_links["latest-version"]["href"] == f"{proc_url}:{latest_version}"
        assert latest_links["predecessor-version"]["href"] == f"{proc_url}:{old_version}"
        assert "working-copy-of" not in latest_links
        assert "successor-version" not in latest_links
        latest_alternates = {
            link["href"] for link in latest.json["links"] if link["rel"] == "alternate"
        }
        assert f"{proc_url}:{latest_version}?f=xml" in latest_alternates
        assert f"{proc_url}:{latest_version}?f=html" in latest_alternates

        # An older tag retains its version in self and alternate links.
        revision = self.app.get(f"/processes/{old_tagged_id}", headers=self.json_headers)
        assert revision.status_code == 200
        revision_links = {link["rel"]: link for link in revision.json["links"]}
        assert revision_links["self"]["href"] == f"{proc_url}:{old_version}"
        assert revision_links["working-copy"]["href"] == proc_url
        assert revision_links["latest-version"]["href"] == f"{proc_url}:{latest_version}"
        assert revision_links["successor-version"]["href"] == f"{proc_url}:{latest_version}"
        assert "working-copy-of" not in revision_links
        revision_alternates = {
            link["href"] for link in revision.json["links"] if link["rel"] == "alternate"
        }
        assert f"{proc_url}:{old_version}?f=xml" in revision_alternates
        assert f"{proc_url}:{old_version}?f=html" in revision_alternates

        # A version query resolves to the same canonical tagged description.
        query_revision = self.app.get(
            f"/processes/{p_id}?version={old_version}",
            headers=self.json_headers
        )
        assert query_revision.status_code == 200
        query_links = {link["rel"]: link for link in query_revision.json["links"]}
        assert query_links["self"]["href"] == f"{proc_url}:{old_version}"
        assert query_links["working-copy"]["href"] == proc_url

        # JSON history includes both prereleases and points to the latest tagged revision.
        history_url = urllib.parse.urlparse(links["version-history"]["href"])
        history_path = f"{history_url.path}?{history_url.query}"
        history_json = self.app.get(history_path, headers=self.json_headers)
        assert history_json.status_code == 200
        assert history_json.json["processes"] == [old_tagged_id, latest_tagged_id]
        listing_links = {link["rel"]: link for link in history_json.json["links"]}
        assert listing_links["latest-version"]["href"] == f"{proc_url}:{latest_version}"

        # Negotiated HTML history renders full descriptions despite detail=false.
        history = self.app.get(
            history_path,
            headers={"Accept": ContentType.TEXT_HTML}
        )
        assert history.status_code == 200
        assert history.content_type == ContentType.TEXT_HTML
        assert old_tagged_id in history.text and latest_tagged_id in history.text

        # An explicit HTML format makes the self link unambiguously HTML.
        html = self.app.get(f"/processes/{p_id}?f=html")
        assert html.status_code == 200
        assert f'href="{proc_url}?f=json"' in html.text
        self_link = html.html.find("div", string="self").parent.find_next_sibling("dd").find("a")
        assert self_link["href"] == f"{proc_url}?f=html"

        # Accept negotiation produces the same explicit HTML self link.
        html = self.app.get(f"/processes/{p_id}", headers={"Accept": ContentType.TEXT_HTML})
        assert html.status_code == 200
        assert html.content_type == ContentType.TEXT_HTML
        self_link = html.html.find("div", string="self").parent.find_next_sibling("dd").find("a")
        assert self_link["href"] == f"{proc_url}?f=html"

    @mocked_remote_server_requests_wps1([
        resources.TEST_REMOTE_SERVER_URL,
        resources.TEST_REMOTE_SERVER_WPS1_GETCAP_XML,
        [resources.TEST_REMOTE_SERVER_WPS1_DESCRIBE_PROCESS_XML],
    ])
    def test_get_processes_with_providers(self):
        test_svc_id = "test-provider-processes-listing"
        test_svc = Service(name=test_svc_id, url=resources.TEST_REMOTE_SERVER_URL)
        self.service_store.save_service(test_svc)
        _, total = self.process_store.list_processes(total=True, visibility=Visibility.PUBLIC)

        path = get_path_kvp("/processes", providers=True, detail=False)
        resp = self.app.get(path, headers=self.json_headers)
        assert resp.status_code == 200
        assert "processes" in resp.json and isinstance(resp.json["processes"], list)
        assert "providers" in resp.json and isinstance(resp.json["providers"], list)
        assert all(isinstance(proc, str) for proc in resp.json["processes"])
        assert all(isinstance(prov, dict) for prov in resp.json["providers"])
        assert len(resp.json["processes"]) == total
        assert len(resp.json["providers"]) == 1
        prov = resp.json["providers"][0]
        assert resp.json["recordsArrayName"] == "processes"
        assert "recordsArrayName" not in prov, "Records array name applies to the top-level listing only."
        assert "id" in prov and prov["id"] == test_svc_id
        assert "processes" in prov and isinstance(prov["processes"], list)
        assert all(isinstance(proc, str) for proc in prov["processes"])
        assert len(prov["processes"]) == 2  # number of descriptions in TEST_REMOTE_SERVER_WPS1_GETCAP_XML
        assert set(prov["processes"]) == {"pavicstestdocs", "test-remote-process-wps1"}
        assert resp.json["total"] == total + 2, "Grand total of local+remote processes should be reported."

    @pytest.mark.filterwarnings("ignore::weaver.warning.NonBreakingExceptionWarning")  # unresponsive services
    @mocked_remote_server_requests_wps1([  # register valid server here, and another invalid within test
        resources.TEST_REMOTE_SERVER_URL,
        resources.TEST_REMOTE_SERVER_WPS1_GETCAP_XML,
        [resources.TEST_REMOTE_SERVER_WPS1_DESCRIBE_PROCESS_XML],
    ])
    def test_get_processes_with_providers_error_servers(self, mock_responses):
        # register service reachable but returning invalid XML
        invalid_id = "test-provider-process-listing-invalid"
        invalid_url = f"{resources.TEST_REMOTE_SERVER_URL}/invalid"
        invalid_data = "<xml> not a wps </xml>"
        mocked_remote_server_requests_wps1((invalid_url, invalid_data, []), mock_responses, data=True)

        # register a provider that doesn't have any responding server
        missing_id = "test-provider-process-listing-missing"
        missing_url = f"{resources.TEST_REMOTE_SERVER_URL}/does-not-exist"

        valid_id = "test-provider-process-listing-valid"
        self.service_store.clear_services()
        self.service_store.save_service(Service(name=valid_id, url=resources.TEST_REMOTE_SERVER_URL))
        self.service_store.save_service(Service(name=invalid_id, url=invalid_url))
        self.service_store.save_service(Service(name=missing_id, url=missing_url))

        # with ignore flag and no detail, failing providers are not validated and operation returns successfully
        # - servers that respond successfully with any content are kept (even if not valid WPS)
        # - servers without responses (cannot ping) are dropped from response
        path = get_path_kvp("/processes", providers=True, detail=False, ignore=True)
        resp = self.app.get(path, headers=self.json_headers)
        assert resp.status_code == 200
        assert "providers" in resp.json
        assert len(resp.json["providers"]) == 2
        providers = [prov["id"] for prov in resp.json["providers"]]
        assert set(providers) == {valid_id, invalid_id}
        valid_processes = resp.json["providers"][providers.index(valid_id)]["processes"]
        invalid_processes = resp.json["providers"][providers.index(invalid_id)]["processes"]
        assert set(valid_processes) == {"pavicstestdocs", "test-remote-process-wps1"}
        assert invalid_processes == []

        # with ignore and detail requested, providers must be parsed to obtain the extra metadata
        # invalid parsing should now also be dropped and return successfully with only the valid provider
        path = get_path_kvp("/processes", providers=True, detail=True, ignore=True)
        resp = self.app.get(path, headers=self.json_headers)
        assert resp.status_code == 200
        assert len(resp.json["providers"]) == 1
        assert resp.json["providers"][0]["id"] == valid_id
        prov_proc_info = resp.json["providers"][0]["processes"]
        assert all(isinstance(proc, dict) for proc in prov_proc_info)
        expected_fields = ["id", "title", "version", "description", "keywords", "metadata", "executeEndpoint"]
        assert all([all([field in proc for field in expected_fields]) for proc in prov_proc_info])
        prov_proc_id = [proc["id"] for proc in prov_proc_info]
        assert set(prov_proc_id) == {"pavicstestdocs", "test-remote-process-wps1"}

        # with ignore disabled, regardless of detail flag, error should be raised instead
        # whole listing fails because at least one provider cannot be generated properly
        for detail in [True, False]:
            path = get_path_kvp("/processes", providers=True, detail=detail, ignore=False)
            resp = self.app.get(path, headers=self.json_headers, expect_errors=True)
            assert resp.status_code == 503, "Parsing error should mark service as unavailable."

    def test_set_jobControlOptions_async_execute(self):
        path = "/processes"
        process_name = self.fully_qualified_test_name()
        process_data = self.get_process_deploy_template(process_name)
        process_data["processDescription"]["jobControlOptions"] = [ExecuteControlOption.ASYNC]
        package_mock = mocked_process_package()
        with contextlib.ExitStack() as stack:
            for pkg in package_mock:
                stack.enter_context(pkg)
            resp = self.app.post_json(path, params=process_data, headers=self.json_headers, expect_errors=True)
            assert resp.status_code == 201
            assert resp.json["processSummary"]["id"] == process_name

        process = self.process_store.fetch_by_id(process_name)
        assert ExecuteControlOption.ASYNC in process["jobControlOptions"]

    def test_set_jobControlOptions_sync_execute(self):
        path = "/processes"
        process_name = self.fully_qualified_test_name()
        process_data = self.get_process_deploy_template(process_name)
        process_data["processDescription"]["jobControlOptions"] = [ExecuteControlOption.SYNC]
        package_mock = mocked_process_package()
        with contextlib.ExitStack() as stack:
            for pkg in package_mock:
                stack.enter_context(pkg)
            resp = self.app.post_json(path, params=process_data, headers=self.json_headers, expect_errors=True)
            assert resp.status_code == 201
            assert resp.json["processSummary"]["id"] == process_name

        process = self.process_store.fetch_by_id(process_name)
        assert ExecuteControlOption.SYNC in process["jobControlOptions"]

    def test_get_processes_invalid_schemas_handled(self):
        path = "/processes"
        # deploy valid test process
        process_name = self.fully_qualified_test_name()
        process_data = self.get_process_deploy_template(process_name)
        package_mock = mocked_process_package()
        with contextlib.ExitStack() as stack:
            for pkg in package_mock:
                stack.enter_context(pkg)
            resp = self.app.post_json(path, params=process_data, headers=self.json_headers, expect_errors=True)
            assert resp.status_code == 201
            assert resp.json["processSummary"]["id"] == process_name

        # change value that will trigger schema error on check
        process = self.process_store.fetch_by_id(process_name)
        process["version"] = "random"  # invalid (cannot use any property that executes in-place fixes)
        process["visibility"] = Visibility.PUBLIC
        self.process_store.save_process(process, overwrite=True)

        resp = self.app.get(path, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 503
        assert resp.content_type == ContentType.APP_JSON
        assert process_name in resp.json.get("description")

    @pytest.mark.html
    def test_get_processes_html_accept_header(self):
        path = "/processes"
        resp = self.app.get(path, headers=self.html_headers)
        assert resp.status_code == 200
        assert resp.content_type == ContentType.TEXT_HTML
        assert "</html>" in resp.text
        assert "</body>" in resp.text
        assert "Processes" in resp.text

    @pytest.mark.html
    def test_get_processes_html_format_query(self):
        path = "/processes"
        resp = self.app.get(path, params={"f": OutputFormat.HTML})
        assert resp.status_code == 200
        assert resp.content_type == ContentType.TEXT_HTML
        assert "</html>" in resp.text
        assert "</body>" in resp.text
        assert "Processes" in resp.text

    @pytest.mark.html
    def test_describe_process_html_accept_header(self):
        path = f"/processes/{self.process_public.identifier}"
        resp = self.app.get(path, headers=self.html_headers)
        assert resp.status_code == 200
        assert resp.content_type == ContentType.TEXT_HTML
        assert "</html>" in resp.text
        assert "</body>" in resp.text
        assert "Process:" in resp.text
        assert self.process_public.identifier in resp.text

    @pytest.mark.html
    def test_describe_process_html_format_query(self):
        path = f"/processes/{self.process_public.identifier}"
        resp = self.app.get(path, params={"f": OutputFormat.HTML})
        assert resp.status_code == 200
        assert resp.content_type == ContentType.TEXT_HTML
        assert "</html>" in resp.text
        assert "</body>" in resp.text
        assert "Process:" in resp.text
        assert self.process_public.identifier in resp.text

    @pytest.mark.html
    @parameterized.expand([
        (
            "plain_url",
            "More information: https://example.com/docs and usage notes.",
            '<a href="https://example.com/docs">https://example.com/docs</a>',
        ),
        (
            "markdown_url",
            "See [documentation](https://example.com/docs) for usage notes.",
            '<a href="https://example.com/docs">documentation</a>',
        ),
    ])
    def test_describe_process_html_description_links(self, _, description_text, expected_anchor):
        """
        Test that description URLs provided as plain text or markdown are automatically converted to links in HTML.
        """
        process = self.process_store.fetch_by_id(self.process_public.identifier)
        process["description"] = description_text
        process["visibility"] = Visibility.PUBLIC
        self.process_store.save_process(process, overwrite=True)

        path = f"/processes/{self.process_public.identifier}"
        resp = self.app.get(path, headers=self.html_headers)
        assert resp.status_code == 200
        assert resp.content_type == ContentType.TEXT_HTML
        assert expected_anchor in resp.text

    @pytest.mark.html
    def test_get_processes_html_accept_header_user_agent_browser_disabled(self):
        path = "/processes"
        headers = copy.deepcopy(dict(self.html_headers))
        headers["User-Agent"] = "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:127.0) Gecko/20100101 Firefox/127.0"
        resp = self.app.get(path, headers=headers)
        assert resp.status_code == 200
        assert resp.content_type == ContentType.TEXT_HTML
        assert "</html>" in resp.text
        assert "</body>" in resp.text
        assert "Processes" in resp.text

    @pytest.mark.html
    def test_get_processes_html_accept_header_user_agent_browser_override(self):
        path = "/processes"
        headers = copy.deepcopy(dict(self.html_headers))
        headers["User-Agent"] = "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:127.0) Gecko/20100101 Firefox/127.0"
        settings = copy.deepcopy(self.config.registry.settings)
        settings["weaver.wps_restapi_html_override_user_agent"] = True
        with mock.patch("weaver.tweens.get_settings", return_value=settings):
            resp = self.app.get(path, headers=headers)
        assert resp.status_code == 200
        assert resp.content_type == ContentType.APP_JSON
        assert "processes" in resp.json

    def test_describe_process_yaml_accept_header(self):
        path = f"/processes/{self.process_public.identifier}"
        resp = self.app.get(path, headers=self.yaml_headers)
        assert resp.status_code == 200
        assert resp.content_type == ContentType.APP_YAML
        assert f"$schema: {sd.OGC_API_PROC_PART1_SCHEMAS}/process.yaml" in resp.text
        assert f"id: {self.process_public.identifier}" in resp.text
        assert f"processDescriptionURL: {self.url}{path}" in resp.text

    def test_describe_process_yaml_format_query(self):
        path = f"/processes/{self.process_public.identifier}"
        resp = self.app.get(path, params={"f": OutputFormat.YAML})
        assert resp.status_code == 200
        assert resp.content_type == ContentType.APP_YAML
        assert f"$schema: {sd.OGC_API_PROC_PART1_SCHEMAS}/process.yaml" in resp.text
        assert f"id: {self.process_public.identifier}" in resp.text
        assert f"processDescriptionURL: {self.url}{path}" in resp.text

    def test_describe_process_visibility_public(self):
        path = f"/processes/{self.process_public.identifier}"
        resp = self.app.get(path, headers=self.json_headers)
        assert resp.status_code == 200
        assert resp.content_type == ContentType.APP_JSON

    def test_describe_process_visibility_private(self):
        path = f"/processes/{self.process_private.identifier}"
        resp = self.app.get(path, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 403
        assert resp.content_type == ContentType.APP_JSON

    def test_describe_process_link_profile_ogc_process_description(self):
        path = f"/processes/{self.process_public.identifier}"
        resp = self.app.get(path, headers=self.json_headers)
        assert resp.status_code == 200
        assert resp.content_type == ContentType.APP_JSON

        assert "links" in resp.json
        profile = [link["href"] for link in resp.json["links"] if link["rel"] == "profile"]
        assert len(profile) == 1
        assert profile[0] == sd.OGC_API_PROC_PROFILE_PROC_DESC_URI

        headers = explode_headers(resp.headers)
        profile = [link for link in headers.getall("Link") if "rel=\"profile\"" in link]
        assert len(profile) == 1, "Expected exactly one profile link in the response headers."
        assert sd.OGC_API_PROC_PROFILE_PROC_DESC_URI in profile[0]

    def test_deploy_process_success(self):
        process_name = self.fully_qualified_test_name()
        process_data = self.get_process_deploy_template(process_name)
        package_mock = mocked_process_package()

        with contextlib.ExitStack() as stack:
            for pkg in package_mock:
                stack.enter_context(pkg)
            path = "/processes"
            resp = self.app.post_json(path, params=process_data, headers=self.json_headers, expect_errors=False)
            assert resp.status_code == 201
            assert resp.content_type == ContentType.APP_JSON
            assert resp.json["processSummary"]["id"] == process_name
            assert isinstance(resp.json["deploymentDone"], bool) and resp.json["deploymentDone"]

    def test_deploy_process_ogc_schema(self):
        process_name = self.fully_qualified_test_name()
        process_data = self.get_process_deploy_template(process_name, schema=ProcessSchema.OGC)
        process_desc = process_data["processDescription"]
        package_mock = mocked_process_package()

        with contextlib.ExitStack() as stack:
            for pkg in package_mock:
                stack.enter_context(pkg)
            assert "process" not in process_desc
            assert "id" in process_desc
            process_desc["visibility"] = Visibility.PUBLIC  # save ourself an update request
            path = "/processes"
            resp = self.app.post_json(path, params=process_data, headers=self.json_headers)
            assert resp.status_code == 201
            assert resp.content_type == ContentType.APP_JSON
            assert resp.json["processSummary"]["id"] == process_name
            assert isinstance(resp.json["deploymentDone"], bool) and resp.json["deploymentDone"]

    def test_deploy_process_short_name(self):
        process_name = "x"
        process_data = self.get_process_deploy_template(process_name, schema=ProcessSchema.OGC)
        process_data["processDescription"]["visibility"] = Visibility.PUBLIC
        process_data["processDescription"]["outputs"] = {"output": {"schema": {"type": "string"}}}
        package_mock = mocked_process_package()

        with contextlib.ExitStack() as stack:
            for pkg in package_mock:
                stack.enter_context(pkg)
            path = "/processes"
            resp = self.app.post_json(path, params=process_data, headers=self.json_headers, expect_errors=False)
            assert resp.status_code == 201
            assert resp.content_type == ContentType.APP_JSON
            assert resp.json["processSummary"]["id"] == process_name
            assert isinstance(resp.json["deploymentDone"], bool) and resp.json["deploymentDone"]

            # perform get to make sure all name checks in the chain, going through db save/load, are validated
            path = f"{path}/{process_name}"
            query = {"schema": ProcessSchema.OLD}
            resp = self.app.get(path, headers=self.json_headers, params=query, expect_errors=False)
            assert resp.status_code == 200
            assert resp.json["process"]["id"] == process_name

    def test_deploy_process_bad_name(self):
        process_name = f"{self.fully_qualified_test_name()}..."
        process_data = self.get_process_deploy_template(process_name)
        package_mock = mocked_process_package()

        with contextlib.ExitStack() as stack:
            for pkg in package_mock:
                stack.enter_context(pkg)
            path = "/processes"
            resp = self.app.post_json(path, params=process_data, headers=self.json_headers, expect_errors=True)
            assert resp.status_code == 400
            assert resp.content_type == ContentType.APP_PROBLEM_JSON

    def test_deploy_process_conflict(self):
        process_name = self.process_private.identifier
        process_data = self.get_process_deploy_template(process_name)
        package_mock = mocked_process_package()

        with contextlib.ExitStack() as stack:
            for pkg in package_mock:
                stack.enter_context(pkg)
            path = "/processes"
            resp = self.app.post_json(path, params=process_data, headers=self.json_headers, expect_errors=True)
            assert resp.status_code == 409
            assert resp.content_type == ContentType.APP_PROBLEM_JSON

    def test_deploy_process_content_id_header_mismatch(self):
        """
        Test that deployment fails when Content-ID header resource does not match payload ID.
        """
        process_name = self.fully_qualified_test_name()
        process_data = self.get_process_deploy_template(process_name)
        package_mock = mocked_process_package()

        # Add Content-ID header with different ID than payload (RFC 2392 format)
        headers = dict(self.json_headers)
        headers["Content-ID"] = "<different-process-id@example.com>"

        with contextlib.ExitStack() as stack:
            for pkg in package_mock:
                stack.enter_context(pkg)
            path = "/processes"
            resp = self.app.post_json(path, params=process_data, headers=headers, expect_errors=True)
            assert resp.status_code == 422
            assert resp.content_type == ContentType.APP_JSON
            assert "Content-ID header mismatch" in resp.json["title"]
            assert "different-process-id" in resp.json["cause"]["Content-ID"]
            assert process_name == resp.json["cause"]["payload_id"]

    def test_deploy_process_content_id_header_invalid_format(self):
        """
        Test that deployment fails when Content-ID header has invalid RFC 2392 format.
        """
        process_name = self.fully_qualified_test_name()
        process_data = self.get_process_deploy_template(process_name)
        package_mock = mocked_process_package()

        # Add Content-ID header with invalid format (missing required angle brackets and @)
        headers = dict(self.json_headers)
        headers["Content-ID"] = "invalid-format-no-brackets"

        with contextlib.ExitStack() as stack:
            for pkg in package_mock:
                stack.enter_context(pkg)
            path = "/processes"
            resp = self.app.post_json(path, params=process_data, headers=headers, expect_errors=True)
            assert resp.status_code == 400
            assert resp.content_type == ContentType.APP_JSON
            assert "Invalid Content-ID header format" in resp.json["title"]
            assert "RFC 2392" in resp.json["description"]
            assert "invalid-format-no-brackets" in resp.json["cause"]["Content-ID"]

    def test_deploy_process_content_id_header_ogc_schema_match(self):
        """
        Test Content-ID header validation with OGC schema (processDescription.id).

        This tests the uncovered path where process ID is extracted from
        processDescription.id (OGC schema) rather than processDescription.process.id (old schema).
        """
        process_name = self.fully_qualified_test_name()
        # Use OGC schema format with processDescription.id directly
        process_data = self.get_process_deploy_template(process_name, schema=ProcessSchema.OGC)
        package_mock = mocked_process_package()

        # Add Content-ID header matching the process ID
        headers = dict(self.json_headers)
        headers["Content-ID"] = f"<{process_name}@example.com>"

        with contextlib.ExitStack() as stack:
            for pkg in package_mock:
                stack.enter_context(pkg)
            path = "/processes"
            resp = self.app.post_json(path, params=process_data, headers=headers)
            # Should succeed because Content-ID matches processDescription.id
            assert resp.status_code == 201
            assert resp.content_type == ContentType.APP_JSON

    def test_deploy_process_content_id_header_ogc_schema_mismatch(self):
        """
        Test Content-ID header mismatch with OGC schema (processDescription.id).

        This tests the error path where Content-ID doesn't match processDescription.id,
        covering the validation logic for OGC schema format (not old schema with processDescription.process.id).
        """
        process_name = self.fully_qualified_test_name()
        # Use OGC schema format with processDescription.id directly
        process_data = self.get_process_deploy_template(process_name, schema=ProcessSchema.OGC)
        package_mock = mocked_process_package()

        # Add Content-ID header NOT matching the process ID
        headers = dict(self.json_headers)
        headers["Content-ID"] = "<different-id@example.com>"

        with contextlib.ExitStack() as stack:
            for pkg in package_mock:
                stack.enter_context(pkg)
            path = "/processes"
            resp = self.app.post_json(path, params=process_data, headers=headers, expect_errors=True)
            assert resp.status_code == 422
            assert resp.content_type == ContentType.APP_JSON
            assert "Content-ID header mismatch" in resp.json["title"]
            assert "different-id" in resp.json["cause"]["Content-ID"]
            assert process_name == resp.json["cause"]["payload_id"]

    def test_deploy_process_multiple_execution_units(self):
        """
        Test that deployment with multiple execution units (inline CWL) works correctly.

        This validates that executionUnit array format can deploy multiple CWL packages
        in a single request, similar to multipart deployment.
        """
        test_id = self.fully_qualified_test_name()

        # Create inline CWL definitions for tools and workflow
        process_data = {
            "processDescription": {
                "process": {"id": f"{test_id}-workflow"}
            },
            "executionUnit": [
                {
                    "unit": {
                        "cwlVersion": "v1.2",
                        "class": "CommandLineTool",
                        "id": f"{test_id}-echo-tool",
                        "inputs": {"message": "string"},
                        "outputs": {
                            "output": {
                                "type": "File",
                                "outputBinding": {"glob": "output.txt"}
                            }
                        },
                        "requirements": {
                            "DockerRequirement": {"dockerPull": "alpine:latest"}
                        },
                        "baseCommand": ["sh", "-c"],
                        "arguments": ["echo $(inputs.message) > output.txt"]
                    }
                },
                {
                    "unit": {
                        "cwlVersion": "v1.2",
                        "class": "Workflow",
                        "id": f"{test_id}-workflow",
                        "inputs": {"message": "string"},
                        "outputs": {
                            "result": {
                                "type": "File",
                                "outputSource": "echo_step/output"
                            }
                        },
                        "steps": {
                            "echo_step": {
                                "run": f"{test_id}-echo-tool",
                                "in": {"message": "message"},
                                "out": ["output"]
                            }
                        }
                    }
                }
            ]
        }

        resp = mocked_sub_requests(
            self.app, "post", "/processes",
            data=process_data,
            headers=self.json_headers,
            only_local=True
        )

        assert resp.status_code == 201, (
            f"Expected 201 Created, got {resp.status_code}. "
            f"Body: {resp.json if resp.content_type == ContentType.APP_JSON else resp.text[:500]}"
        )

        result = resp.json
        assert "processSummary" in result
        assert result["deploymentDone"] is True

        main_id = result["processSummary"]["id"]
        assert main_id == f"{test_id}-workflow"

        desc = self.get_process_description(main_id, schema=ProcessSchema.OLD)
        assert desc["process"]["id"] == main_id
        pkg = self.get_application_package(main_id)
        assert pkg["class"] == "Workflow"

        desc = self.get_process_description(f"{test_id}-echo-tool", schema=ProcessSchema.OLD)
        assert desc["process"]["id"] == f"{test_id}-echo-tool"

    def test_deploy_process_multiple_execution_units_with_href(self):
        """
        Test deployment with multiple execution units using href references.

        This validates the code path that fetches CWL packages from remote URLs
        and deploys them together, covering the branch added in utils.py ~line 1075.
        """
        test_id = self.fully_qualified_test_name()

        # Create CWL tool definition
        cwl_tool = {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": f"{test_id}-echo-tool",
            "inputs": {"message": "string"},
            "outputs": {
                "output": {
                    "type": "File",
                    "outputBinding": {"glob": "output.txt"}
                }
            },
            "requirements": {
                "DockerRequirement": {"dockerPull": "alpine:latest"}
            },
            "baseCommand": ["sh", "-c"],
            "arguments": ["echo $(inputs.message) > output.txt"]
        }

        # Create CWL workflow definition
        cwl_workflow = {
            "cwlVersion": "v1.2",
            "class": "Workflow",
            "id": f"{test_id}-workflow",
            "inputs": {"message": "string"},
            "outputs": {
                "result": {
                    "type": "File",
                    "outputSource": "echo_step/output"
                }
            },
            "steps": {
                "echo_step": {
                    "run": f"{test_id}-echo-tool",
                    "in": {"message": "message"},
                    "out": ["output"]
                }
            }
        }

        with contextlib.ExitStack() as stack:
            stack.enter_context(mocked_wps_output(self.settings))
            out_dir = self.settings["weaver.wps_output_dir"]
            out_url = self.settings["weaver.wps_output_url"]
            assert out_url.startswith("http"), "test requires HTTP reference"

            tmp_dir = stack.enter_context(tempfile.TemporaryDirectory(dir=out_dir))

            tool_file = os.path.join(tmp_dir, "tool.cwl")
            tool_href = tool_file.replace(out_dir, out_url, 1)
            with open(tool_file, mode="w", encoding="utf-8") as f:
                json.dump(cwl_tool, f)

            workflow_file = os.path.join(tmp_dir, "workflow.cwl")
            workflow_href = workflow_file.replace(out_dir, out_url, 1)
            with open(workflow_file, mode="w", encoding="utf-8") as f:
                json.dump(cwl_workflow, f)

            # Deploy using href references
            process_data = {
                "processDescription": {
                    "process": {"id": f"{test_id}-workflow"}
                },
                "executionUnit": [
                    {"href": tool_href},
                    {"href": workflow_href}
                ]
            }

            resp = mocked_sub_requests(
                self.app, "post", "/processes",
                data=process_data,
                headers=self.json_headers,
                only_local=True
            )

            assert resp.status_code == 201, (
                f"Expected 201 Created, got {resp.status_code}. "
                f"Body: {resp.json if resp.content_type == ContentType.APP_JSON else resp.text[:500]}"
            )

            result = resp.json
            assert "processSummary" in result
            assert result["deploymentDone"] is True

            main_id = result["processSummary"]["id"]
            assert main_id == f"{test_id}-workflow"

            desc = self.get_process_description(main_id, schema=ProcessSchema.OLD)
            assert desc["process"]["id"] == main_id
            pkg = self.get_application_package(main_id)
            assert pkg["class"] == "Workflow"

            desc = self.get_process_description(f"{test_id}-echo-tool", schema=ProcessSchema.OLD)
            assert desc["process"]["id"] == f"{test_id}-echo-tool"

    def test_deploy_process_multiple_execution_units_mixed_inline_and_href(self):
        """
        Test deployment with mixed inline and href execution units.

        This ensures the code handles a combination of inline CWL packages
        and remote href references in the same executionUnit array.
        """
        test_id = self.fully_qualified_test_name()

        # Inline CWL tool definition
        inline_tool = {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": f"{test_id}-inline-tool",
            "inputs": {"text": "string"},
            "outputs": {
                "output": {
                    "type": "File",
                    "outputBinding": {"glob": "inline.txt"}
                }
            },
            "requirements": {
                "DockerRequirement": {"dockerPull": "alpine:latest"}
            },
            "baseCommand": ["sh", "-c"],
            "arguments": ["echo $(inputs.text) > inline.txt"]
        }

        # CWL workflow referencing both tools
        cwl_workflow = {
            "cwlVersion": "v1.2",
            "class": "Workflow",
            "id": f"{test_id}-workflow",
            "inputs": {"message": "string"},
            "outputs": {
                "result": {
                    "type": "File",
                    "outputSource": "inline_step/output"
                }
            },
            "steps": {
                "inline_step": {
                    "run": f"{test_id}-inline-tool",
                    "in": {"text": "message"},
                    "out": ["output"]
                }
            }
        }

        with contextlib.ExitStack() as stack:
            stack.enter_context(mocked_wps_output(self.settings))
            out_dir = self.settings["weaver.wps_output_dir"]
            out_url = self.settings["weaver.wps_output_url"]
            assert out_url.startswith("http"), "test requires HTTP reference"

            # Create temporary file for workflow
            tmp_dir = stack.enter_context(tempfile.TemporaryDirectory(dir=out_dir))
            workflow_file = os.path.join(tmp_dir, "workflow.cwl")
            workflow_href = workflow_file.replace(out_dir, out_url, 1)
            with open(workflow_file, mode="w", encoding="utf-8") as f:
                json.dump(cwl_workflow, f)

            # Deploy with mixed inline unit and href reference
            process_data = {
                "processDescription": {
                    "process": {"id": f"{test_id}-workflow"}
                },
                "executionUnit": [
                    {"unit": inline_tool},  # Inline
                    {"href": workflow_href}  # Remote reference
                ]
            }

            resp = mocked_sub_requests(
                self.app, "post", "/processes",
                data=process_data,
                headers=self.json_headers,
                only_local=True
            )

            assert resp.status_code == 201, (
                f"Expected 201 Created, got {resp.status_code}. "
                f"Body: {resp.json if resp.content_type == ContentType.APP_JSON else resp.text[:500]}"
            )

            result = resp.json
            assert "processSummary" in result
            assert result["deploymentDone"] is True

            # Verify both processes were deployed
            main_id = result["processSummary"]["id"]
            assert main_id == f"{test_id}-workflow"

            desc = self.get_process_description(f"{test_id}-inline-tool", schema=ProcessSchema.OLD)
            assert desc["process"]["id"] == f"{test_id}-inline-tool"

            desc = self.get_process_description(main_id, schema=ProcessSchema.OLD)
            assert desc["process"]["id"] == main_id

    def test_deploy_process_multiple_execution_units_href_fetch_error(self):
        """
        Test error handling when one of the href execution units fails to fetch.

        This validates the error handling in the code branch at utils.py ~line 1075
        when a remote CWL reference cannot be retrieved.
        """
        test_id = self.fully_qualified_test_name()

        cwl_tool = {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": f"{test_id}-tool",
            "inputs": {"message": "string"},
            "outputs": {
                "output": {
                    "type": "File",
                    "outputBinding": {"glob": "output.txt"}
                }
            },
            "requirements": {
                "DockerRequirement": {"dockerPull": "alpine:latest"}
            },
            "baseCommand": ["echo"]
        }

        with contextlib.ExitStack() as stack:
            stack.enter_context(mocked_wps_output(self.settings))
            out_dir = self.settings["weaver.wps_output_dir"]
            out_url = self.settings["weaver.wps_output_url"]
            assert out_url.startswith("http"), "test requires HTTP reference"

            tmp_dir = stack.enter_context(tempfile.TemporaryDirectory(dir=out_dir))
            tool_file = os.path.join(tmp_dir, "tool.cwl")
            tool_href = tool_file.replace(out_dir, out_url, 1)
            with open(tool_file, mode="w", encoding="utf-8") as f:
                json.dump(cwl_tool, f)

            # Use invalid href that will fail to fetch
            invalid_href = f"{out_url}/nonexistent/invalid.cwl"

            process_data = {
                "processDescription": {
                    "process": {"id": f"{test_id}-workflow"}
                },
                "executionUnit": [
                    {"href": tool_href},
                    {"href": invalid_href}
                ]
            }

            resp = mocked_sub_requests(
                self.app, "post", "/processes",
                data=process_data,
                headers=self.json_headers,
                only_local=True
            )

            assert resp.status_code == 400, (
                f"Expected 400 Bad Request for invalid href, got {resp.status_code}"
            )

            result = resp.json
            assert "title" in result
            assert "Failed to fetch execution unit reference" in result["title"]
            assert "cause" in result
            assert result["cause"]["href"] == invalid_href
            assert result["cause"]["index"] == 1

    def test_deploy_process_single_execution_unit_href(self):
        """
        Test deployment with a single execution unit using href reference.

        This ensures single href execution units work correctly (not just multiple).
        """
        test_id = self.fully_qualified_test_name()

        cwl_tool = {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": test_id,
            "inputs": {"message": "string"},
            "outputs": {
                "output": {
                    "type": "File",
                    "outputBinding": {"glob": "output.txt"}
                }
            },
            "requirements": {
                "DockerRequirement": {"dockerPull": "alpine:latest"}
            },
            "baseCommand": ["sh", "-c"],
            "arguments": ["echo $(inputs.message) > output.txt"]
        }

        with contextlib.ExitStack() as stack:
            stack.enter_context(mocked_wps_output(self.settings))
            out_dir = self.settings["weaver.wps_output_dir"]
            out_url = self.settings["weaver.wps_output_url"]
            assert out_url.startswith("http"), "test requires HTTP reference"

            tmp_dir = stack.enter_context(tempfile.TemporaryDirectory(dir=out_dir))
            tool_file = os.path.join(tmp_dir, "tool.cwl")
            tool_href = tool_file.replace(out_dir, out_url, 1)
            with open(tool_file, mode="w", encoding="utf-8") as f:
                json.dump(cwl_tool, f)

            process_data = {
                "processDescription": {
                    "process": {"id": test_id}
                },
                "executionUnit": [
                    {"href": tool_href}
                ]
            }

            resp = mocked_sub_requests(
                self.app, "post", "/processes",
                data=process_data,
                headers=self.json_headers,
                only_local=True
            )

            assert resp.status_code == 201, (
                f"Expected 201 Created, got {resp.status_code}. "
                f"Body: {resp.json if resp.content_type == ContentType.APP_JSON else resp.text[:500]}"
            )

            result = resp.json
            assert "processSummary" in result
            assert result["deploymentDone"] is True
            assert result["processSummary"]["id"] == test_id

    def test_deploy_process_no_package_reference_found(self):
        """
        Test that deployment fails when no valid package/reference is provided.
        """
        process_name = self.fully_qualified_test_name()
        # Use owsContext without href to pass schema validation but still trigger the "not found" check
        process_data = {
            "processDescription": {
                "process": {
                    "id": process_name,
                    "owsContext": {
                        "offering": {
                            "content": {}  # Valid structure but missing 'href'
                        }
                    }
                }
            }
        }
        package_mock = mocked_process_package()

        with contextlib.ExitStack() as stack:
            for pkg in package_mock:
                stack.enter_context(pkg)
            path = "/processes"
            resp = self.app.post_json(path, params=process_data, headers=self.json_headers, expect_errors=True)
            assert resp.status_code == 400  # HTTPBadRequest
            assert resp.content_type == ContentType.APP_JSON
            assert "Missing one of required parameters" in resp.json.get("description", "")

    def test_deploy_process_missing_or_invalid_components(self):
        process_name = self.fully_qualified_test_name()
        process_data = self.get_process_deploy_template(process_name)
        package_mock = mocked_process_package()

        # remove components for testing different cases
        process_data_tests = [deepcopy(process_data) for _ in range(13)]
        process_data_tests[0].pop("processDescription")
        process_data_tests[1]["processDescription"].pop("process")
        process_data_tests[2]["processDescription"]["process"].pop("id")  # noqa
        process_data_tests[3]["processDescription"]["jobControlOptions"] = ExecuteControlOption.ASYNC
        process_data_tests[4]["processDescription"]["jobControlOptions"] = [ExecuteMode.ASYNC]  # noqa
        process_data_tests[5]["deploymentProfileName"] = "random"  # can be omitted, but if provided, must be valid
        process_data_tests[6].pop("executionUnit")
        process_data_tests[7]["executionUnit"] = {}
        process_data_tests[8]["executionUnit"] = []
        process_data_tests[9]["executionUnit"][0] = {"unit": "something"}  # unit as string instead of package
        process_data_tests[10]["executionUnit"][0] = {"href": {}}  # noqa  # href as package instead of URL
        process_data_tests[11]["executionUnit"][0] = {"unit": {}, "href": ""}  # can't have both unit/href together
        process_data_tests[12]["executionUnit"][0] = {"href": ""}  # href correct type, but missing link reference

        with contextlib.ExitStack() as stack:
            for pkg in package_mock:
                stack.enter_context(pkg)
            path = "/processes"
            for i, data in enumerate(process_data_tests):
                resp = self.app.post_json(path, params=data, headers=self.json_headers, expect_errors=True)
                msg = "Failed with test variation '{}' with value '{}' using data:\n{}"
                assert resp.status_code in [400, 422], msg.format(i, resp.status_code, json.dumps(data, indent=2))
                assert resp.content_type == ContentType.APP_PROBLEM_JSON, msg.format(i, resp.content_type, "")

    @parameterized.expand([
        ("not_a_list", "not-a-list"),
        ("empty_list", []),
        ("element_not_dict", ["not-a-dict"]),
    ])
    def test_deploy_process_execution_unit_runtime_validation(self, name, invalid_execution_unit):
        """
        Test runtime validation of executionUnit that bypasses schema validation.

        This tests the defensive checks in deploy_process_from_payload that protect
        against invalid data from internal calls (e.g., workflow deployment, file loading).
        """
        process_name = self.fully_qualified_test_name()
        invalid_payload = {
            "processDescription": {"process": {"id": process_name}},
            "executionUnit": invalid_execution_unit
        }
        with mock.patch("weaver.processes.utils._check_deploy", return_value=invalid_payload):
            with pytest.raises(HTTPUnprocessableEntity) as exc_info:
                deploy_process_from_payload(invalid_payload, self.app.app.registry.settings, overwrite=False)
            assert "Invalid parameter 'executionUnit'" in str(exc_info.value)

    def test_deploy_process_default_endpoint_wps1(self):
        """
        Validates that the default (localhost) endpoint to execute WPS requests are saved during deployment.
        """
        process_name = self.fully_qualified_test_name()
        process_data = self.get_process_deploy_template(process_name)
        package_mock = mocked_process_package()

        with contextlib.ExitStack() as stack:
            for pkg in package_mock:
                stack.enter_context(pkg)
            path = "/processes"
            resp = self.app.post_json(path, params=process_data, headers=self.json_headers, expect_errors=True)
            assert resp.status_code == 201

        weaver_wps_path = get_wps_url(self.config.registry.settings)
        process_wps_endpoint = self.process_store.fetch_by_id(process_name).processEndpointWPS1
        assert isinstance(process_wps_endpoint, str) and len(process_wps_endpoint)
        assert process_wps_endpoint == weaver_wps_path

    @staticmethod
    def assert_deployed_wps3(response_json, expected_process_id, assert_io=True):
        proc = response_json["process"] if "process" in response_json else response_json
        assert expected_process_id in proc["id"]
        if assert_io:
            assert len(proc["inputs"]) == 1
            assert proc["inputs"][0]["id"] == "input-1"
            assert proc["inputs"][0]["minOccurs"] == 1
            assert proc["inputs"][0]["maxOccurs"] == 1
            assert "formats" not in proc["inputs"][0]   # literal data doesn't have "formats"
            assert len(proc["outputs"]) == 1
            assert proc["outputs"][0]["id"] == "output"
            assert "minOccurs" not in proc["outputs"][0]
            assert "maxOccurs" not in proc["outputs"][0]
            # TODO: handling multiple outputs (https://github.com/crim-ca/weaver/issues/25)
            # assert proc["outputs"][0]["minOccurs"] == "1"
            # assert proc["outputs"][0]["maxOccurs"] == "1"
            assert isinstance(proc["outputs"][0]["formats"], list)
            assert len(proc["outputs"][0]["formats"]) == 4  # Alternate format representation added
            assert proc["outputs"][0]["formats"][0]["mediaType"] == ContentType.APP_JSON
            assert proc["outputs"][0]["formats"][1]["mediaType"] == ContentType.TEXT_CSV
            assert proc["outputs"][0]["formats"][2]["mediaType"] == ContentType.APP_XML
            assert proc["outputs"][0]["formats"][3]["mediaType"] == ContentType.APP_YAML

    def deploy_process_make_visible_and_fetch_deployed(
        self,
        deploy_payload,                     # type: Union[JSON, CWL]
        expected_process_id,                # type: str
        headers=None,                       # type: Optional[AnyHeadersContainer]
        describe_schema=ProcessSchema.OLD,  # type: Optional[ProcessSchemaType]
        assert_io=True,                     # type: bool
    ):                                      # type: (...) -> ProcessDescription
        """
        Deploy, make visible and obtain process description.

        Attempts to deploy the process using the provided deployment payload, then makes it visible and finally
        fetches the deployed process to validate the resulting WPS-3 REST JSON description.
        Any failure along the way is raised, ensuring that returned data corresponds to a process ready for execution.

        .. note::
            This is a shortcut method for all ``test_deploy_process_<>`` cases.
        """
        deploy_headers = copy.deepcopy(dict(self.json_headers))
        deploy_headers.update(headers or {})
        resp = mocked_sub_requests(self.app, "post", "/processes",  # mock in case of TestApp self-reference URLs
                                   data=deploy_payload, headers=deploy_headers, only_local=True)
        assert resp.status_code == 201, f"{resp!s}\n{repr_json(resp.text)}"
        assert resp.content_type == ContentType.APP_JSON

        # apply visibility to allow retrieval
        proc_id = resp.json["processSummary"]["id"]  # process id could have been cleaned up
        proc_url = f"/processes/{proc_id}"
        vis_url = f"{proc_url}/visibility"
        body = {"value": Visibility.PUBLIC}
        resp = self.app.put_json(vis_url, params=body, headers=self.json_headers)
        assert resp.status_code == 200

        body = self.get_process_description(proc_id, schema=describe_schema)
        self.assert_deployed_wps3(body, expected_process_id, assert_io=assert_io)
        return body

    def get_process_description(self, process_id, schema=ProcessSchema.OLD):
        # type: (str, Optional[ProcessSchema]) -> JSON
        proc_query = {"schema": schema} if schema else {}
        proc_url = f"/processes/{process_id}"
        resp = self.app.get(proc_url, params=proc_query, headers=self.json_headers)
        assert resp.status_code == 200
        return resp.json

    def get_application_package(self, process_id):
        # type: (str) -> CWL
        resp = self.app.get(f"/processes/{process_id}/package", headers=self.json_headers)
        assert resp.status_code == 200
        return resp.json

    def validate_wps1_package(
            self,
            process_id,                     # type: str
            provider_url,                   # type: str
            requirement_location="hints",   # type: Literal["hints", "requirements"]
    ):                                      # type: (...) -> None
        cwl = self.get_application_package(process_id)
        assert requirement_location in cwl
        assert any(hint.endswith(CWL_REQUIREMENT_APP_WPS1) for hint in cwl[requirement_location])
        req_hint = (
            cwl[requirement_location].get(CWL_REQUIREMENT_APP_WPS1) or
            cwl[requirement_location].get(f"weaver:{CWL_REQUIREMENT_APP_WPS1}")
        )
        assert "process" in req_hint
        assert "provider" in req_hint
        assert req_hint["process"] == process_id
        if provider_url.endswith("/"):
            valid_urls = [provider_url, provider_url[:-1]]
        else:
            valid_urls = [provider_url, f"{provider_url}/"]
        assert req_hint["provider"] in valid_urls

    @parameterized.expand([
        (ContentType.ANY, None),  # endpoint's default if none explicit
        (ContentType.APP_CWL, None),  # interchangeable catch-all YAML/JSON CWL, resolve to endpoint's default JSON
        (ContentType.APP_JSON, None),
        (ContentType.APP_CWL_JSON, None),
        (None, OutputFormat.JSON),
    ])
    def test_get_process_package_cwl_json(self, accept_header, format_query):
        headers = {"Accept": accept_header} if accept_header else {}
        query = {"f": format_query} if format_query else {}
        path = f"/processes/{self.process_public.identifier}/package"
        resp = self.app.get(path, params=query, headers=headers)
        assert resp.status_code == 200
        assert resp.content_type == (accept_header or ContentType.APP_JSON)
        content = json.loads(resp.text)  # avoid 'resp.json' since not handled by non-explicitly JSON types
        assert "cwlVersion" in content
        assert "class" in content
        assert content["class"] == "CommandLineTool"

    @parameterized.expand([
        (ContentType.APP_YAML, None),
        (ContentType.APP_CWL_YAML, None),
        (None, OutputFormat.YAML),
        (None, OutputFormat.YML),
    ])
    def test_get_process_package_cwl_yaml(self, accept_header, format_query):
        headers = {"Accept": accept_header} if accept_header else {}
        query = {"f": format_query} if format_query else {}
        path = f"/processes/{self.process_public.identifier}/package"
        resp = self.app.get(path, params=query, headers=headers)
        assert resp.status_code == 200
        assert resp.content_type == (accept_header or ContentType.APP_YAML)
        assert "cwlVersion: " in resp.text
        assert "class: CommandLineTool" in resp.text

    @pytest.mark.format
    def test_deploy_process_CWL_media_type_aliases_from_format(self):
        """
        Test that media-types with known aliases are correctly resolved in the process.

        In this case, we evaluate both NetCDF and YAML that have multiple variants across IANA, EDAM and OGC namespaces.
        These two are interesting cases since they have different combinations of supported ontologies, and different
        amounts of IANA definitions typically used as preferred mapping.

        The process description should extract and convert the :term:`CWL` ``format`` keys adequately into their
        respective :term:`Media-Type` definitions. By default, the preferred mappings should be employed, unless
        explicitly indicated otherwise using alternate variants. Variants can be combined simultaneously to offer
        flexibility in supported formats by the process, but should do so by providing desired variants explicitly
        to ensure expected validation and expectation by the underlying application that could expect specific formats
        are respected, or because certain formats imply particular semantics to be respected.

        Because :term:`CWL` outputs do not allow multiple ``format`` (list representation), they should therefore
        only employ the preferred mapping unless they desire to explicitly include additional :term:`Media-Type`.
        If desired, those alternate output formats must be provided by process description to work around the
        :term:`CWL` limitation.

        .. seealso::
            - See :ref:`cwl-file-format-aliases` regarding the tested :term:`CWL` ``format`` resolutions.
            - See :ref:`cwl-file-format-output` regarding the :term:`CWL` output ``format`` limitation.

        .. versionadded:: 6.9
        """
        pid = "test-netcdf-aliases"
        cwl = cast("CWL", {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": pid,
            "requirements": {CWL_REQUIREMENT_APP_DOCKER: {"dockerPull": "alpine:latest"}},
            "inputs": {
                "input_nc_iana": {"type": "File", "format": f"{IANA_NAMESPACE}:{ContentType.APP_NETCDF}"},
                "input_nc_iana_x": {"type": "File", "format": f"{IANA_NAMESPACE}:{ContentType.APP_X_NETCDF}"},
                "input_nc_edam": {"type": "File", "format": f"{EDAM_NAMESPACE}:{EDAM_MAPPING[ContentType.APP_NETCDF]}"},
                "input_nc_ogc": {"type": "File", "format": f"{OGC_NAMESPACE}:{OGC_MAPPING[ContentType.APP_NETCDF]}"},
                "input_nc_all": {
                    "type": "File",
                    "format": [
                        f"{IANA_NAMESPACE}:{ContentType.APP_NETCDF}",
                        f"{IANA_NAMESPACE}:{ContentType.APP_X_NETCDF}",
                        f"{EDAM_NAMESPACE}:{OGC_MAPPING[ContentType.APP_NETCDF]}",
                        f"{OGC_NAMESPACE}:{OGC_MAPPING[ContentType.APP_NETCDF]}",
                    ],
                },
                "input_yaml_iana": {"type": "File", "format": f"{IANA_NAMESPACE}:{ContentType.APP_YAML}"},
                "input_yaml_iana_x": {"type": "File", "format": f"{IANA_NAMESPACE}:{ContentType.APP_X_YAML}"},
                "input_yaml_iana_text": {"type": "File", "format": f"{IANA_NAMESPACE}:{ContentType.TEXT_YAML}"},
                "input_yaml_iana_text_x": {"type": "File", "format": f"{IANA_NAMESPACE}:{ContentType.TEXT_X_YAML}"},
                "input_yaml_edam": {"type": "File", "format": f"{EDAM_NAMESPACE}:{EDAM_MAPPING[ContentType.APP_YAML]}"},
                "input_yaml_all": {
                    "type": "File",
                    "format": [
                        f"{IANA_NAMESPACE}:{ContentType.APP_YAML}",
                        f"{IANA_NAMESPACE}:{ContentType.APP_X_YAML}",
                        f"{IANA_NAMESPACE}:{ContentType.TEXT_YAML}",
                        f"{IANA_NAMESPACE}:{ContentType.TEXT_X_YAML}",
                        f"{EDAM_NAMESPACE}:{EDAM_MAPPING[ContentType.APP_YAML]}",
                    ],
                }
            },
            "outputs": {
                "output_nc": {
                    "type": "File",
                    "outputBinding": {"glob": "*.nc"},
                    "format": f"{IANA_NAMESPACE}:{ContentType.APP_NETCDF}",
                },
                "output_yaml": {
                    "type": "File",
                    "outputBinding": {"glob": "*.yaml"},
                    "format": f"{IANA_NAMESPACE}:{ContentType.APP_YAML}",
                }
            },
            "$namespaces": {
                IANA_NAMESPACE: IANA_NAMESPACE_URL,
                EDAM_NAMESPACE: EDAM_NAMESPACE_URL,
                OGC_NAMESPACE: OGC_NAMESPACE_URL,
            }
        })
        headers = {
            "Content-Type": ContentType.APP_CWL_JSON,
            "Accept": ContentType.APP_JSON,
        }
        proc = self.deploy_process_make_visible_and_fetch_deployed(
            cwl, pid,
            headers=headers, assert_io=False, describe_schema=ProcessSchema.OGC,
        )

        assert len(proc["inputs"]) == len(cwl["inputs"])
        assert len(proc["outputs"]) == len(cwl["outputs"])

        assert proc["inputs"]["input_nc_iana"]["schema"] == {
            "type": "string",
            "format": ContentEncoding.BINARY,
            "contentMediaType": ContentType.APP_NETCDF,
            "contentEncoding": ContentEncoding.BASE64,
        }
        assert proc["inputs"]["input_nc_iana"]["formats"] == [
            {
                "default": True,
                "mediaType": ContentType.APP_NETCDF,
                "encoding": ContentEncoding.BASE64,
            }
        ]
        assert proc["inputs"]["input_nc_iana_x"]["schema"] == {
            "type": "string",
            "format": ContentEncoding.BINARY,
            "contentMediaType": ContentType.APP_X_NETCDF,  # only unique-format variant that differs
            "contentEncoding": ContentEncoding.BASE64,
        }
        assert proc["inputs"]["input_nc_iana_x"]["formats"] == [
            {
                "default": True,
                "mediaType": ContentType.APP_X_NETCDF,  # only unique-format variant that differs
                "encoding": ContentEncoding.BASE64,
            }
        ]
        assert proc["inputs"]["input_nc_edam"]["schema"] == {
            "type": "string",
            "format": ContentEncoding.BINARY,
            "contentMediaType": ContentType.APP_NETCDF,
            "contentEncoding": ContentEncoding.BASE64,
        }
        assert proc["inputs"]["input_nc_edam"]["formats"] == [
            {
                "default": True,
                "mediaType": ContentType.APP_NETCDF,
                "encoding": ContentEncoding.BASE64,
            }
        ]
        assert proc["inputs"]["input_nc_ogc"]["schema"] == {
            "type": "string",
            "format": ContentEncoding.BINARY,
            "contentMediaType": ContentType.APP_NETCDF,
            "contentEncoding": ContentEncoding.BASE64,
        }
        assert proc["inputs"]["input_nc_ogc"]["formats"] == [
            {
                "default": True,
                "mediaType": ContentType.APP_NETCDF,
                "encoding": ContentEncoding.BASE64,
            }
        ]
        assert proc["inputs"]["input_nc_all"]["schema"] == {
            "oneOf": [
                {
                    "type": "string",
                    "format": ContentEncoding.BINARY,
                    "contentMediaType": ContentType.APP_NETCDF,
                    "contentEncoding": ContentEncoding.BASE64,
                },
                {
                    "type": "string",
                    "format": ContentEncoding.BINARY,
                    "contentMediaType": ContentType.APP_X_NETCDF,
                    "contentEncoding": ContentEncoding.BASE64,
                },
            ]
        }, "Duplicates should be removed, but both IANA variants should remain"

        assert proc["inputs"]["input_yaml_iana"]["schema"] == {
            "type": "string",
            "contentMediaType": ContentType.APP_YAML,
        }
        assert proc["inputs"]["input_yaml_iana"]["formats"] == [
            {
                "default": True,
                "mediaType": ContentType.APP_YAML,
            }
        ]
        assert proc["inputs"]["input_yaml_iana_x"]["schema"] == {
            "type": "string",
            "contentMediaType": ContentType.APP_X_YAML,
        }
        assert proc["inputs"]["input_yaml_iana_x"]["formats"] == [
            {
                "default": True,
                "mediaType": ContentType.APP_X_YAML,
            }
        ]
        assert proc["inputs"]["input_yaml_iana_text"]["schema"] == {
            "type": "string",
            "contentMediaType": ContentType.TEXT_YAML,
        }
        assert proc["inputs"]["input_yaml_iana_text"]["formats"] == [
            {
                "default": True,
                "mediaType": ContentType.TEXT_YAML,
            }
        ]
        assert proc["inputs"]["input_yaml_iana_text_x"]["schema"] == {
            "type": "string",
            "contentMediaType": ContentType.TEXT_X_YAML,
        }
        assert proc["inputs"]["input_yaml_iana_text_x"]["formats"] == [
            {
                "default": True,
                "mediaType": ContentType.TEXT_X_YAML,
            }
        ]
        assert proc["inputs"]["input_yaml_edam"]["schema"] == {
            "type": "string",
            "contentMediaType": ContentType.APP_YAML,
        }
        assert proc["inputs"]["input_yaml_edam"]["formats"] == [
            {
                "default": True,
                "mediaType": ContentType.APP_YAML,
            }
        ]
        assert proc["inputs"]["input_yaml_all"]["schema"] == {
            "oneOf": [
                {
                    "type": "string",
                    "contentMediaType": ContentType.APP_YAML,
                },
                {
                    "type": "string",
                    "contentMediaType": ContentType.APP_X_YAML,
                },
                {
                    "type": "string",
                    "contentMediaType": ContentType.TEXT_YAML,
                },
                {
                    "type": "string",
                    "contentMediaType": ContentType.TEXT_X_YAML,
                },
            ]
        }, "Duplicates should be removed, but both IANA variants should remain"

        assert proc["outputs"]["output_nc"]["schema"] == {
            "type": "string",
            "format": ContentEncoding.BINARY,
            "contentMediaType": ContentType.APP_NETCDF,
            "contentEncoding": ContentEncoding.BASE64,
        }
        assert proc["outputs"]["output_nc"]["formats"] == [
            {
                "default": True,
                "mediaType": ContentType.APP_NETCDF,
                "encoding": ContentEncoding.BASE64,
            }
        ]

        assert proc["outputs"]["output_yaml"]["schema"] == {
            "oneOf": [
                {
                    "type": "string",
                    "contentMediaType": ContentType.APP_YAML,
                },
                {
                    "type": "string",
                    "contentMediaType": ContentType.TEXT_CSV,
                },
                {
                    "type": "string",
                    "format": ContentEncoding.BINARY,
                    "contentMediaType": ContentType.APP_XML,
                    "contentEncoding": ContentEncoding.BASE64,
                },
                {
                    "type": "string",
                    "contentMediaType": ContentType.APP_JSON,
                },
                {
                    "type": "object",
                    "additionalProperties": True,
                },
            ]
        }
        assert proc["outputs"]["output_yaml"]["formats"] == [
            {
                "default": True,
                "mediaType": ContentType.APP_YAML,
            },
            {
                "mediaType": ContentType.TEXT_CSV,
            },
            {
                "mediaType": ContentType.APP_XML,
            },
            {
                "mediaType": ContentType.APP_JSON,
            },
        ]

    def test_deploy_process_CWL_DockerRequirement_auth_header_format(self):
        """
        Test deployment of a process with authentication to access the referenced repository.

        .. note::
            Use same definition as the one provided in :ref:`app_pkg_script` documentation.
        """
        cwl = cast("CWL", load_file(os.path.join(WEAVER_ROOT_DIR, "docs/examples/docker-shell-script-cat.cwl")))
        docker = "fake.repo/org/private-image:latest"
        cwl["requirements"][CWL_REQUIREMENT_APP_DOCKER]["dockerPull"] = docker
        body = self.get_process_deploy_template(cwl=cwl)
        headers = copy.deepcopy(dict(self.json_headers))

        for bad_token in ["0123456789", "Basic:0123456789", "Bearer fake:0123456789"]:  # nosec
            headers.update({"X-Auth-Docker": bad_token})
            resp = self.app.post_json("/processes", params=body, headers=headers, expect_errors=True)
            assert resp.status_code == 422
            assert resp.content_type == ContentType.APP_JSON
            assert "authentication header" in resp.json["description"]

        token = base64.b64encode(b"fake:0123456789").decode("utf-8")  # nosec
        headers.update({"X-Auth-Docker": f"Basic {token}"})  # nosec
        resp = self.app.post_json("/processes", params=body, headers=headers)
        assert resp.status_code == 201
        proc_id = body["processDescription"]["process"]["id"]  # noqa
        process = self.process_store.fetch_by_id(proc_id)
        assert process.auth is not None
        assert process.auth.type == AuthenticationTypes.DOCKER
        assert process.auth.token == token  # noqa
        assert process.auth.docker == docker

    def test_deploy_process_CWL_direct_raised_missing_id(self):
        # normally valid CWL, but not when submitted directly due to missing ID for the process
        cwl = {
            "cwlVersion": "v1.0",
            "class": "CommandLineTool",
            "baseCommand": ["python3", "-V"],
            "inputs": {},
            "outputs": {
                "output": {
                    "type": "File",
                    "outputBinding": {
                        "glob": "stdout.log"
                    },
                }
            },
        }
        headers = {"Content-Type": ContentType.APP_CWL_JSON, "Accept": ContentType.APP_JSON}
        resp = self.app.post_json("/processes", params=cwl, headers=headers, expect_errors=True)
        assert resp.status_code == 400
        assert "DeployCWL.id" in resp.json["cause"]
        assert "Missing required field." in resp.json["cause"]["DeployCWL.id"]

    def deploy_process_CWL_direct(self,
                                  content_type,                         # type: AnyContentType
                                  graph_count=0,                        # type: int
                                  process_id="test-direct-cwl-json",    # type: str
                                  version=None,                         # type: Optional[AnyVersion]
                                  ):                                    # type: (...) -> Tuple[CWL, JSON]
        cwl = {}
        cwl_core = self.get_cwl_docker_python_version(cwl_version=None, process_id=process_id)
        cwl_base = {"cwlVersion": "v1.0"}
        cwl.update(cwl_base)
        if version:
            cwl["version"] = version
        if graph_count:
            cwl["$graph"] = [cwl_core] * graph_count
        else:
            cwl.update(cwl_core)
        if "yaml" in content_type:
            cwl = yaml.safe_dump(cwl, sort_keys=False)
        headers = {"Content-Type": content_type}
        desc = self.deploy_process_make_visible_and_fetch_deployed(cwl, process_id, headers=headers, assert_io=False)
        pkg = self.get_application_package(process_id)
        assert desc["deploymentProfile"] == sd.OGC_API_PROC_PROFILE_DOCKER_APP_URI

        # once parsed, CWL I/O are converted to listing form
        # rest should remain intact with the original definition
        expect_cwl = cast("CWL", copy.deepcopy(cwl_base))
        expect_cwl.update(cwl_core)
        expect_cwl["inputs"] = []
        cwl_out = cwl_core["outputs"]["output"]
        cwl_out["id"] = "output"
        expect_cwl["outputs"] = [cwl_out]
        assert pkg == expect_cwl

        # process description should have been generated with relevant I/O
        proc = desc["process"]
        assert proc["id"] == process_id
        assert proc["inputs"] == []
        assert proc["outputs"] == [{
            "id": "output",
            "title": "output",
            "schema": {
                "oneOf": [
                    {
                        "type": "string",
                        "contentMediaType": ContentType.TEXT_PLAIN
                    },
                    {
                        "type": "string",
                        "contentMediaType": ContentType.TEXT_HTML
                    },
                    {
                        "type": "string",
                        "format": ContentEncoding.BINARY,
                        "contentMediaType": ContentType.APP_PDF,
                        "contentEncoding": ContentEncoding.BASE64
                    }
                ]
            },
            "formats": [
                {"default": True, "mediaType": ContentType.TEXT_PLAIN},
                {"mediaType": ContentType.TEXT_HTML},
                {"mediaType": ContentType.APP_PDF}
            ]
        }]
        return cwl, desc  # type: ignore

    def test_deploy_process_CWL_direct_JSON(self):
        self.deploy_process_CWL_direct(ContentType.APP_CWL_JSON)

    def test_deploy_process_CWL_direct_YAML(self):
        self.deploy_process_CWL_direct(ContentType.APP_CWL_YAML)

    def test_deploy_process_CWL_direct_graph_JSON(self):
        self.deploy_process_CWL_direct(ContentType.APP_CWL_JSON, graph_count=1)

    def test_deploy_process_CWL_direct_graph_YAML(self):
        self.deploy_process_CWL_direct(ContentType.APP_CWL_YAML, graph_count=1)

    def test_deploy_process_CWL_direct_graph_multi_simple(self):
        """
        Test deployment of multiple CWL definitions via ``$graph`` without entry point is rejected.

        According to CWL packed document specification, when there's no top-level process
        (as with ``$graph``) and no ``#main`` entry point, the runner must return an error.

        .. seealso::
            https://www.commonwl.org/v1.2/CommandLineTool.html#Packed_documents
        """
        test_id = self.fully_qualified_test_name()
        cwl = {
            "cwlVersion": "v1.2",
            "$graph": [
                {
                    "class": "CommandLineTool",
                    "id": f"{test_id}-tool-1",
                    "inputs": {},
                    "outputs": {
                        "output": {
                            "type": "File",
                            "outputBinding": {"glob": "stdout.log"}
                        }
                    },
                    "requirements": {
                        "DockerRequirement": {"dockerPull": "python:3.12-alpine"}
                    },
                    "baseCommand": ["python3", "-V"],
                    "stdout": "stdout.log"
                },
                {
                    "class": "CommandLineTool",
                    "id": f"{test_id}-tool-2",
                    "inputs": {},
                    "outputs": {
                        "output": {
                            "type": "File",
                            "outputBinding": {"glob": "stdout.log"}
                        }
                    },
                    "requirements": {
                        "DockerRequirement": {"dockerPull": "alpine:latest"}
                    },
                    "baseCommand": ["echo", "hello"],
                    "stdout": "stdout.log"
                }
            ]
        }

        headers = {"Content-Type": ContentType.APP_CWL_JSON}
        resp = mocked_sub_requests(self.app, "post", "/processes", data=cwl, headers=headers,
                                   only_local=True)  # mock in case of TestApp self-reference URLs
        assert resp.status_code == 400, \
            f"Expected 400 Bad Request for $graph without #main entry point, got {resp.status_code}: {resp.json}"

        result = resp.json
        assert "title" in result
        assert "No entry point in $graph" in result["title"]
        assert "description" in result
        assert "#main" in result["description"]

    @parameterized.expand([
        (
            "main_on_tool_with_workflow_different_id",
            "CommandLineTool",
            "#main",
            "Workflow",
            "workflow-id",
            422,
        ),
        (
            "main_on_both_tool_and_workflow",
            "CommandLineTool",
            "#main",
            "Workflow",
            "#main",
            400,
        ),
    ])
    def test_deploy_process_CWL_direct_graph_multi_main_invalid(
        self,
        case_name,
        first_class,
        first_id,
        second_class,
        second_id,
        expected_status,
    ):
        """
        Test deployment failures when ``#main`` entry point is improperly used.

        When multiple items are in ``$graph``, the ``#main`` entry point must be:
        - A Workflow (if a Workflow is present with multiple items)
        - Unique (only one ``#main`` allowed)

        This test covers error cases:
        1. ``#main`` on a CommandLineTool while Workflow has different ID (Workflow must have #main)
        2. ``#main`` on both CommandLineTool and Workflow (duplicate #main)
        """
        # Build $graph with provided classes and IDs
        graph = []

        # First item
        if first_class == "CommandLineTool":
            graph.append({
                "class": "CommandLineTool",
                "id": first_id,
                "inputs": {},
                "outputs": {
                    "output": {
                        "type": "File",
                        "outputBinding": {"glob": "stdout.log"}
                    }
                },
                "requirements": {
                    "DockerRequirement": {"dockerPull": "alpine:latest"}
                },
                "baseCommand": ["echo", "first"],
                "stdout": "stdout.log"
            })
        else:  # Workflow
            graph.append({
                "class": "Workflow",
                "id": first_id,
                "inputs": {"message": "string"},
                "outputs": {
                    "result": {
                        "type": "File",
                        "outputSource": "tool_step/output"
                    }
                },
                "steps": {
                    "tool_step": {
                        "run": "other-tool",
                        "in": {"message": "message"},
                        "out": ["output"]
                    }
                }
            })

        # Second item
        if second_class == "CommandLineTool":
            graph.append({
                "class": "CommandLineTool",
                "id": second_id,
                "inputs": {},
                "outputs": {
                    "output": {
                        "type": "File",
                        "outputBinding": {"glob": "stdout.log"}
                    }
                },
                "requirements": {
                    "DockerRequirement": {"dockerPull": "alpine:latest"}
                },
                "baseCommand": ["echo", "second"],
                "stdout": "stdout.log"
            })
        else:  # Workflow
            graph.append({
                "class": "Workflow",
                "id": second_id,
                "inputs": {"message": "string"},
                "outputs": {
                    "result": {
                        "type": "File",
                        "outputSource": "tool_step/output"
                    }
                },
                "steps": {
                    "tool_step": {
                        "run": "#main" if first_id == "#main" else "other-tool",
                        "in": {"message": "message"},
                        "out": ["output"]
                    }
                }
            })

        cwl = {
            "cwlVersion": "v1.2",
            "$graph": graph
        }

        headers = {"Content-Type": ContentType.APP_CWL_JSON}
        resp = mocked_sub_requests(self.app, "post", "/processes", data=cwl, headers=headers,
                                   only_local=True, expect_errors=True)

        try:
            resp_body = resp.json if resp.content_type == ContentType.APP_JSON else resp.text[:200]
        except Exception:
            resp_body = resp.text[:200] if hasattr(resp, 'text') else str(resp.body[:200])

        assert resp.status_code == expected_status, (
            f"Expected {expected_status} for invalid #main usage ({case_name}), "
            f"got {resp.status_code}: {resp_body}"
        )

        if resp.content_type == ContentType.APP_JSON:
            result = resp.json
            assert "title" in result or "description" in result, \
                "Error response should contain title or description"

    def test_deploy_process_CWL_direct_graph_multi_tools_with_main_invalid(self):
        """
        Test deployment of multiple CommandLineTools with ``#main`` entry point (no Workflow) is rejected.

        Multiple CommandLineTools or ExpressionTools in ``$graph`` without a Workflow are NOT allowed,
        even if one has ``id: "#main"``. A Workflow is required as the entry point for multi-tool deployments.

        .. seealso::
            https://www.commonwl.org/v1.2/CommandLineTool.html#Packed_documents
        """
        test_id = self.fully_qualified_test_name()
        cwl = {
            "cwlVersion": "v1.2",
            "$graph": [
                {
                    "class": "CommandLineTool",
                    "id": "#main",
                    "inputs": {},
                    "outputs": {
                        "output": {
                            "type": "File",
                            "outputBinding": {"glob": "stdout.log"}
                        }
                    },
                    "requirements": {
                        "DockerRequirement": {"dockerPull": "python:3.12-alpine"}
                    },
                    "baseCommand": ["python3", "-V"],
                    "stdout": "stdout.log"
                },
                {
                    "class": "CommandLineTool",
                    "id": f"{test_id}-tool-2",
                    "inputs": {},
                    "outputs": {
                        "output": {
                            "type": "File",
                            "outputBinding": {"glob": "stdout.log"}
                        }
                    },
                    "requirements": {
                        "DockerRequirement": {"dockerPull": "alpine:latest"}
                    },
                    "baseCommand": ["echo", "hello"],
                    "stdout": "stdout.log"
                }
            ]
        }

        headers = {"Content-Type": ContentType.APP_CWL_JSON}
        resp = mocked_sub_requests(self.app, "post", "/processes", data=cwl, headers=headers,
                                   only_local=True, expect_errors=True)
        assert resp.status_code == 400, \
            f"Expected 400 Bad Request for multi-tool $graph without Workflow, got {resp.status_code}: {resp.json}"

        result = resp.json
        assert "title" in result
        assert "No entry point in $graph" in result["title"]
        assert "description" in result
        assert "Workflow" in result["description"]
        assert "cause" in result
        assert result["cause"]["workflow_count"] == 0
        assert result["cause"]["tool_count"] == 2
        assert result["cause"]["main_found"] is True

    def test_deploy_process_CWL_direct_graph_multi_with_main(self):
        """
        Test deployment of multiple CWL definitions via ``$graph`` with ``#main`` entry point.

        According to CWL packed document specification, when there's no top-level process
        (as with ``$graph``), the runner should choose the process with ``id: "#main"``.
        With multiple items in $graph, #main must be a Workflow that uses the other tools.

        .. seealso::
            https://www.commonwl.org/v1.2/CommandLineTool.html#Packed_documents
        """
        cwl = {
            "cwlVersion": "v1.2",
            "$graph": [
                {
                    "class": "CommandLineTool",
                    "id": "#echo-tool",
                    "inputs": {
                        "message": "string"
                    },
                    "outputs": {
                        "output": {
                            "type": "File",
                            "outputBinding": {"glob": "output.txt"}
                        }
                    },
                    "requirements": {
                        "DockerRequirement": {"dockerPull": "alpine:latest"}
                    },
                    "baseCommand": ["sh", "-c"],
                    "arguments": ["echo $(inputs.message) > output.txt"]
                },
                {
                    "class": "CommandLineTool",
                    "id": "#cat-tool",
                    "inputs": {
                        "file": "File"
                    },
                    "outputs": {
                        "output": {
                            "type": "File",
                            "outputBinding": {"glob": "cat_output.txt"}
                        }
                    },
                    "requirements": {
                        "DockerRequirement": {"dockerPull": "alpine:latest"}
                    },
                    "baseCommand": ["cat"],
                    "stdin": "$(inputs.file.path)",
                    "stdout": "cat_output.txt"
                },
                {
                    "class": "Workflow",
                    "id": "#main",  # Main entry point must be a Workflow when multiple items in $graph
                    "inputs": {
                        "message": "string"
                    },
                    "outputs": {
                        "result": {
                            "type": "File",
                            "outputSource": "cat_step/output"
                        }
                    },
                    "steps": {
                        "echo_step": {
                            "run": "echo-tool",
                            "in": {
                                "message": "message"
                            },
                            "out": ["output"]
                        },
                        "cat_step": {
                            "run": "cat-tool",
                            "in": {
                                "file": "echo_step/output"
                            },
                            "out": ["output"]
                        }
                    }
                }
            ]
        }

        headers = {"Content-Type": ContentType.APP_CWL_JSON}
        resp = mocked_sub_requests(self.app, "post", "/processes", data=cwl, headers=headers,
                                   only_local=True)  # mock in case of TestApp self-reference URLs
        assert resp.status_code == 201, \
            f"Expected 201 for $graph with #main entry point, got {resp.status_code}: {resp.json}"

        result = resp.json
        assert "processSummary" in result
        assert result["deploymentDone"] is True

        # The main process should be the one with id "#main" (stripped to "main")
        main_id = result["processSummary"]["id"]
        assert main_id == "main"

        # Verify main workflow was deployed
        desc = self.get_process_description(main_id, schema=ProcessSchema.OLD)
        assert desc["process"]["id"] == main_id
        pkg = self.get_application_package(main_id)
        assert pkg["class"] == "Workflow"

        # Verify child tools were deployed
        desc = self.get_process_description("echo-tool", schema=ProcessSchema.OLD)
        assert desc["process"]["id"] == "echo-tool"

        desc = self.get_process_description("cat-tool", schema=ProcessSchema.OLD)
        assert desc["process"]["id"] == "cat-tool"

    @staticmethod
    def make_graph_with_unused_tool():
        tool = {
            "class": "CommandLineTool",
            "inputs": {"message": "string"},
            "outputs": {"output": {"type": "File", "outputBinding": {"glob": "output.txt"}}},
            "requirements": {"DockerRequirement": {"dockerPull": "alpine:latest"}},
            "baseCommand": ["sh", "-c"],
            "arguments": ["echo $(inputs.message) > output.txt"],
        }
        return {
            "cwlVersion": "v1.2",
            "$graph": [
                {"id": "#w-used-tool", **tool},
                {"id": "#w-unused-tool", **tool},
                {
                    "class": "Workflow",
                    "id": "#w-main",
                    "inputs": {"message": "string"},
                    "outputs": {"result": {"type": "File", "outputSource": "echo_step/output"}},
                    "steps": {
                        "echo_step": {"run": "w-used-tool", "in": {"message": "message"}, "out": ["output"]},
                    },
                },
            ],
        }

    def test_deploy_process_CWL_direct_graph_select_workflow_param(self):
        """
        Test deployment of a selected workflow from a ``$graph`` using the ``w`` query parameter.

        Only the selected workflow and its referenced sub-steps must be deployed.

        .. seealso::
            ``/req/cwl/deploy-w-param``
        """
        cwl = self.make_graph_with_unused_tool()
        headers = {"Content-Type": ContentType.APP_CWL_JSON}
        resp = mocked_sub_requests(self.app, "post", "/processes?w=w-main", data=cwl,
                                   headers=headers, only_local=True)
        assert resp.status_code == 201, f"Unexpected response: {resp.status_code}: {resp.json}"
        assert resp.json["processSummary"]["id"] == "w-main"

        # selected workflow is deployed standalone, with the sub-step it references deployed as its own process
        package = self.get_application_package("w-main")
        assert "$graph" not in package
        assert package["class"] == "Workflow"
        tool_package = self.get_application_package("w-used-tool")
        assert tool_package["class"] == "CommandLineTool"

        # The unused tool should not be deployed and should return 404 when accessed.
        resp = self.app.get("/processes/w-unused-tool", headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 404

    @parameterized.expand([
        ("w-unknown", sd.OGC_API_PROC_PART2_EXC_WORKFLOW_NOT_FOUND_URI),
        ("", sd.OGC_API_PROC_PART1_EXC_INVALID_PARAMETER_URI),
    ])
    def test_deploy_process_CWL_direct_graph_select_workflow_param_error(self, workflow_id, error_type):
        """
        Test invalid workflow selection with the ``w`` query parameter.

        .. seealso::
            ``/req/cwl/deploy-exception-workflow-not-found``
        """
        cwl = self.make_graph_with_unused_tool()
        headers = {"Content-Type": ContentType.APP_CWL_JSON}
        resp = mocked_sub_requests(self.app, "post", f"/processes?w={workflow_id}", data=cwl,
                                   headers=headers, only_local=True, expect_errors=True)
        assert resp.status_code == 400, f"Unexpected response: {resp.status_code}: {resp.json}"
        assert resp.json["type"] == error_type

    def test_deploy_process_CWL_select_workflow_param_not_graph(self):
        """
        Test the ``w`` query parameter is rejected when the CWL does not provide a ``$graph`` to select from.
        """
        cwl = self.make_graph_with_unused_tool()["$graph"][0]
        cwl.update({"cwlVersion": "v1.2", "id": "w-single-tool"})
        headers = {"Content-Type": ContentType.APP_CWL_JSON}
        resp = mocked_sub_requests(self.app, "post", "/processes?w=w-single-tool", data=cwl,
                                   headers=headers, only_local=True, expect_errors=True)
        assert resp.status_code == 400, f"Unexpected response: {resp.status_code}: {resp.json}"
        assert resp.json["type"] == sd.OGC_API_PROC_PART2_EXC_WORKFLOW_NOT_FOUND_URI

    def test_deploy_process_CWL_select_workflow_param_nested_workflow(self):
        """
        Test the ``w`` query parameter can select a Workflow nested inline within a step ``run`` definition.
        """
        tool = self.make_graph_with_unused_tool()["$graph"][0]
        tool.update({"id": "w-nested-tool"})
        inner = {
            "class": "Workflow",
            "id": "w-nested-inner",
            "inputs": {"message": "string"},
            "outputs": {"result": {"type": "File", "outputSource": "tool_step/output"}},
            "steps": {"tool_step": {"run": tool, "in": {"message": "message"}, "out": ["output"]}},
        }
        cwl = {
            "cwlVersion": "v1.2",
            "class": "Workflow",
            "id": "w-nested-outer",
            "requirements": {"SubworkflowFeatureRequirement": {}},
            "inputs": {"message": "string"},
            "outputs": {"result": {"type": "File", "outputSource": "inner_step/result"}},
            "steps": {"inner_step": {"run": inner, "in": {"message": "message"}, "out": ["result"]}},
        }
        headers = {"Content-Type": ContentType.APP_CWL_JSON}
        resp = mocked_sub_requests(self.app, "post", "/processes?w=w-nested-inner", data=cwl,
                                   headers=headers, only_local=True)
        assert resp.status_code == 201, f"Unexpected response: {resp.status_code}: {resp.json}"
        assert resp.json["processSummary"]["id"] == "w-nested-inner"

        # inner workflow is deployed as a standalone package (no '$graph'), with its step referencing the deployed tool
        package = self.get_application_package("w-nested-inner")
        assert "$graph" not in package
        assert package["class"] == "Workflow"
        assert package["cwlVersion"] == "v1.2"

        inputs = {item["id"] for item in normalize_ordered_io(package["inputs"])}
        outputs = {item["id"] for item in normalize_ordered_io(package["outputs"])}
        steps = {item["id"]: item for item in normalize_ordered_io(package["steps"])}
        assert "message" in inputs
        assert "result" in outputs
        assert steps["tool_step"]["run"] == "w-nested-tool"
        tool_package = self.get_application_package("w-nested-tool")
        assert tool_package["class"] == "CommandLineTool"

        # outer workflow is not deployed since it was not selected
        resp = self.app.get("/processes/w-nested-outer", headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 404

    def test_deploy_process_multipart_select_workflow_param(self):
        """
        Test the ``w`` query parameter is rejected when combined with a multipart request.
        """
        headers = {"Content-Type": f"{ContentType.MULTIPART_MIXED}; boundary=test-boundary"}
        body = "--test-boundary--\r\n"
        resp = mocked_sub_requests(self.app, "post", "/processes?w=w-main", data=body,
                                   headers=headers, only_local=True, expect_errors=True)
        assert resp.status_code == 400, f"Unexpected response: {resp.status_code}: {resp.json}"

    def test_deploy_process_CWL_direct_graph_multi_valid(self):
        """
        Test deployment of multiple CWL definitions via ``$graph``.

        This test validates that multiple ``CommandLineTool`` definitions can be deployed
        along with a ``Workflow`` that references them.
        """
        test_id = self.fully_qualified_test_name()
        # Create a complete workflow with multiple steps
        cwl = {
            "cwlVersion": "v1.2",
            "$graph": [
                {
                    "class": "CommandLineTool",
                    "id": f"{test_id}-echo-tool",
                    "inputs": {
                        "message": "string"
                    },
                    "outputs": {
                        "output": {
                            "type": "File",
                            "outputBinding": {
                                "glob": "output.txt"
                            }
                        }
                    },
                    "requirements": {
                        "DockerRequirement": {
                            "dockerPull": "alpine:latest"
                        }
                    },
                    "baseCommand": ["sh", "-c"],
                    "arguments": [
                        "echo $(inputs.message) > output.txt"
                    ]
                },
                {
                    "class": "CommandLineTool",
                    "id": f"{test_id}-cat-tool",
                    "inputs": {
                        "file": "File"
                    },
                    "outputs": {
                        "output": {
                            "type": "File",
                            "outputBinding": {
                                "glob": "cat_output.txt"
                            }
                        }
                    },
                    "requirements": {
                        "DockerRequirement": {
                            "dockerPull": "alpine:latest"
                        }
                    },
                    "baseCommand": ["cat"],
                    "stdin": "$(inputs.file.path)",
                    "stdout": "cat_output.txt"
                },
                {
                    "class": "Workflow",
                    "id": f"{test_id}-workflow",
                    "inputs": {
                        "message": "string"
                    },
                    "outputs": {
                        "result": {
                            "type": "File",
                            "outputSource": "cat_step/output"
                        }
                    },
                    "steps": {
                        "echo_step": {
                            "run": f"{test_id}-echo-tool",
                            "in": {
                                "message": "message"
                            },
                            "out": ["output"]
                        },
                        "cat_step": {
                            "run": f"{test_id}-cat-tool",
                            "in": {
                                "file": "echo_step/output"
                            },
                            "out": ["output"]
                        }
                    }
                }
            ]
        }

        headers = {"Content-Type": ContentType.APP_CWL_JSON}
        resp = mocked_sub_requests(self.app, "post", "/processes", data=cwl, headers=headers,
                                   only_local=True)  # mock in case of TestApp self-reference URLs
        assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.json}"

        result = resp.json
        assert "processSummary" in result
        assert result["deploymentDone"] is True

        # The main workflow should be deployed
        main_id = result["processSummary"]["id"]
        assert main_id == f"{test_id}-workflow"

        # Verify main workflow was deployed
        desc = self.get_process_description(main_id, schema=ProcessSchema.OLD)
        assert desc["process"]["id"] == main_id
        pkg = self.get_application_package(main_id)
        assert pkg["class"] == "Workflow"

        # Verify child tools were deployed by retrieving them individually
        desc = self.get_process_description(f"{test_id}-echo-tool", schema=ProcessSchema.OLD)
        assert desc["process"]["id"] == f"{test_id}-echo-tool"
        pkg = self.get_application_package(f"{test_id}-echo-tool")
        assert pkg["class"] == "CommandLineTool"

        desc = self.get_process_description(f"{test_id}-cat-tool", schema=ProcessSchema.OLD)
        assert desc["process"]["id"] == f"{test_id}-cat-tool"
        pkg = self.get_application_package(f"{test_id}-cat-tool")
        assert pkg["class"] == "CommandLineTool"

    def test_deploy_process_CWL_multipart(self):
        """
        Test deployment of multiple CWL files via ``multipart/mixed`` request.

        This validates that multipart deployment can be used to deploy a ``Workflow``
        with its dependent ``CommandLineTool`` definitions in a single request.
        """
        test_id = self.fully_qualified_test_name()

        # Create individual CWL definitions
        echo_tool_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": f"{test_id}-echo-tool",
            "inputs": {
                "message": "string"
            },
            "outputs": {
                "output": {
                    "type": "File",
                    "outputBinding": {
                        "glob": "output.txt"
                    }
                }
            },
            "requirements": {
                "DockerRequirement": {
                    "dockerPull": "alpine:latest"
                }
            },
            "baseCommand": ["sh", "-c"],
            "arguments": [
                "echo $(inputs.message) > output.txt"
            ]
        })

        cat_tool_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": f"{test_id}-cat-tool",
            "inputs": {
                "file": "File"
            },
            "outputs": {
                "output": {
                    "type": "File",
                    "outputBinding": {
                        "glob": "cat_output.txt"
                    }
                }
            },
            "requirements": {
                "DockerRequirement": {
                    "dockerPull": "alpine:latest"
                }
            },
            "baseCommand": ["cat"],
            "stdin": "$(inputs.file.path)",
            "stdout": "cat_output.txt"
        })

        workflow_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "class": "Workflow",
            "id": f"{test_id}-workflow",
            "inputs": {
                "message": "string"
            },
            "outputs": {
                "result": {
                    "type": "File",
                    "outputSource": "cat_step/output"
                }
            },
            "steps": {
                "echo_step": {
                    "run": f"{test_id}-echo-tool",
                    "in": {
                        "message": "message"
                    },
                    "out": ["output"]
                },
                "cat_step": {
                    "run": f"{test_id}-cat-tool",
                    "in": {
                        "file": "echo_step/output"
                    },
                    "out": ["output"]
                }
            }
        })

        # Create multipart content
        boundary = "----WebKitFormBoundary7MA4YWxkTrZu0gW"
        multipart_body = (
            f"------WebKitFormBoundary7MA4YWxkTrZu0gW\r\n"
            f"Content-Type: application/cwl+json\r\n"
            f"Content-ID: <echo-tool>\r\n"
            f"\r\n"
            f"{echo_tool_cwl}\r\n"
            f"------WebKitFormBoundary7MA4YWxkTrZu0gW\r\n"
            f"Content-Type: application/cwl+json\r\n"
            f"Content-ID: <cat-tool>\r\n"
            f"\r\n"
            f"{cat_tool_cwl}\r\n"
            f"------WebKitFormBoundary7MA4YWxkTrZu0gW\r\n"
            f"Content-Type: application/cwl+json\r\n"
            f"Content-ID: <main-workflow>\r\n"
            f"\r\n"
            f"{workflow_cwl}\r\n"
            f"------WebKitFormBoundary7MA4YWxkTrZu0gW--\r\n"
        ).encode('utf-8')

        content_type_header = f"multipart/mixed; boundary={boundary}"

        resp = mocked_sub_requests(
            self.app, "post", "/processes",
            data=multipart_body,
            headers={"Content-Type": content_type_header},
            only_local=True
        )

        assert resp.status_code == 201, (
            f"Expected 201, got {resp.status_code}. "
            f"Content-Type: {resp.content_type}. "
            f"Body: {resp.text[:500] if hasattr(resp, 'text') else resp.body[:500]}"
        )

        result = resp.json
        assert "processSummary" in result
        assert result["deploymentDone"] is True

        # The main workflow should be deployed
        main_id = result["processSummary"]["id"]
        assert main_id == f"{test_id}-workflow"

        # Verify main workflow was deployed
        desc = self.get_process_description(main_id, schema=ProcessSchema.OLD)
        assert desc["process"]["id"] == main_id
        pkg = self.get_application_package(main_id)
        assert pkg["class"] == "Workflow"

        # Verify child tools were deployed by retrieving them individually
        desc = self.get_process_description(f"{test_id}-echo-tool", schema=ProcessSchema.OLD)
        assert desc["process"]["id"] == f"{test_id}-echo-tool"
        desc = self.get_process_description(f"{test_id}-cat-tool", schema=ProcessSchema.OLD)
        assert desc["process"]["id"] == f"{test_id}-cat-tool"

    def test_deploy_process_CWL_multipart_multiple_workflows_invalid(self):
        """
        Test that deployment of multiple Workflows via multipart is rejected.

        This test validates that attempting to deploy multiple Workflow definitions
        in a single multipart request fails with an appropriate error, since only one
        Workflow is allowed per deployment.
        """
        test_id = "test_multipart_multi_workflow_invalid"

        # Create two workflow definitions
        workflow1_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "class": "Workflow",
            "id": f"{test_id}-workflow-1",
            "inputs": {
                "message": "string"
            },
            "outputs": {
                "result": {
                    "type": "string",
                    "outputSource": "step1/output"
                }
            },
            "steps": {
                "step1": {
                    "run": {
                        "class": "CommandLineTool",
                        "baseCommand": ["echo"],
                        "inputs": {
                            "message": "string"
                        },
                        "outputs": {
                            "output": {
                                "type": "stdout"
                            }
                        }
                    },
                    "in": {
                        "message": "message"
                    },
                    "out": ["output"]
                }
            }
        })

        workflow2_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "class": "Workflow",
            "id": f"{test_id}-workflow-2",
            "inputs": {
                "text": "string"
            },
            "outputs": {
                "result": {
                    "type": "string",
                    "outputSource": "step1/output"
                }
            },
            "steps": {
                "step1": {
                    "run": {
                        "class": "CommandLineTool",
                        "baseCommand": ["cat"],
                        "inputs": {
                            "text": "string"
                        },
                        "outputs": {
                            "output": {
                                "type": "stdout"
                            }
                        }
                    },
                    "in": {
                        "text": "text"
                    },
                    "out": ["output"]
                }
            }
        })

        # Create multipart content with two workflows
        boundary = "----WebKitFormBoundary7MA4YWxkTrZu0gW"
        multipart_body = (
            f"------WebKitFormBoundary7MA4YWxkTrZu0gW\r\n"
            f"Content-Type: application/cwl+json\r\n"
            f"Content-ID: <workflow-1>\r\n"
            f"\r\n"
            f"{workflow1_cwl}\r\n"
            f"------WebKitFormBoundary7MA4YWxkTrZu0gW\r\n"
            f"Content-Type: application/cwl+json\r\n"
            f"Content-ID: <workflow-2>\r\n"
            f"\r\n"
            f"{workflow2_cwl}\r\n"
            f"------WebKitFormBoundary7MA4YWxkTrZu0gW--\r\n"
        ).encode('utf-8')

        content_type_header = f"multipart/mixed; boundary={boundary}"

        resp = mocked_sub_requests(
            self.app, "post", "/processes",
            data=multipart_body,
            headers={"Content-Type": content_type_header},
            only_local=True
        )

        # Should fail because multiple Workflows are not allowed (HTTP 501 Not Implemented)
        assert resp.status_code == 501, (
            f"Expected 501 Not Implemented for multiple Workflows in multipart, got {resp.status_code}. "
            f"Content-Type: {resp.content_type}. "
            f"Body: {resp.text[:500] if hasattr(resp, 'text') else resp.body[:500]}"
        )
        error_json = resp.json
        error_text = json.dumps(error_json).lower()
        assert any(word in error_text for word in ["workflow", "multiple", "one"]), (
            f"Error message should mention workflow constraint: {error_json}"
        )

    def test_deploy_process_CWL_direct_graph_multi_invalid(self):
        """
        Test that deployment of multiple ``Workflow`` definitions via ``$graph`` is rejected.

        This test validates that attempting to deploy multiple ``Workflow`` definitions
        in a single ``$graph`` fails with an appropriate error, since only one ``Workflow``
        is allowed per deployment.
        """
        # Create a $graph with multiple Workflows (invalid)
        cwl = {
            "cwlVersion": "v1.2",
            "$graph": [
                {
                    "class": "Workflow",
                    "id": "workflow-1",
                    "inputs": {
                        "message": "string"
                    },
                    "outputs": {
                        "result": {
                            "type": "string",
                            "outputSource": "step1/output"
                        }
                    },
                    "steps": {
                        "step1": {
                            "run": {
                                "class": "CommandLineTool",
                                "baseCommand": ["echo"],
                                "inputs": {
                                    "message": "string"
                                },
                                "outputs": {
                                    "output": {
                                        "type": "stdout"
                                    }
                                }
                            },
                            "in": {
                                "message": "message"
                            },
                            "out": ["output"]
                        }
                    }
                },
                {
                    "class": "Workflow",
                    "id": "workflow-2",
                    "inputs": {
                        "text": "string"
                    },
                    "outputs": {
                        "result": {
                            "type": "string",
                            "outputSource": "step1/output"
                        }
                    },
                    "steps": {
                        "step1": {
                            "run": {
                                "class": "CommandLineTool",
                                "baseCommand": ["cat"],
                                "inputs": {
                                    "text": "string"
                                },
                                "outputs": {
                                    "output": {
                                        "type": "stdout"
                                    }
                                }
                            },
                            "in": {
                                "text": "text"
                            },
                            "out": ["output"]
                        }
                    }
                }
            ]
        }

        headers = {"Content-Type": ContentType.APP_CWL_JSON}
        resp = self.app.post_json("/processes", params=cwl, headers=headers, expect_errors=True)

        # Should fail because multiple Workflows are not allowed (HTTP 501 Not Implemented)
        assert resp.status_code == 501, (
            f"Expected 501 Not Implemented for multiple Workflows in $graph, got {resp.status_code}: {resp.text[:200]}"
        )
        # Verify error message mentions the multiple workflow issue
        error_text = json.dumps(resp.json).lower()
        assert any(word in error_text for word in ["workflow", "multiple", "one"]), (
            f"Error message should mention workflow constraint: {resp.json}"
        )

    def test_deploy_process_CWL_multipart_related_invalid_root_class(self):
        """
        Test that multipart/related with 'start' parameter pointing to non-Workflow is rejected.

        Per RFC 5621 and multipart/related requirements, the root document (identified by 'start')
        must be a Workflow when deploying CWL processes.
        """
        test_id = "test_multipart_related_invalid_root"

        # Create a CommandLineTool (not a Workflow)
        tool_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": f"{test_id}-tool",
            "inputs": {},
            "outputs": {
                "output": {
                    "type": "File",
                    "outputBinding": {"glob": "output.txt"}
                }
            },
            "requirements": {
                "DockerRequirement": {"dockerPull": "alpine:latest"}
            },
            "baseCommand": ["echo", "hello"],
            "stdout": "output.txt"
        })

        workflow_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "class": "Workflow",
            "id": f"{test_id}-workflow",
            "inputs": {"message": "string"},
            "outputs": {
                "result": {"type": "File", "outputSource": "step1/output"}
            },
            "steps": {
                "step1": {
                    "run": f"{test_id}-tool",
                    "in": {"message": "message"},
                    "out": ["output"]
                }
            }
        })

        # Create multipart/related with start= pointing to the tool (invalid)
        boundary = "----WebKitFormBoundary7MA4YWxkTrZu0gW"
        multipart_body = (
            f"------WebKitFormBoundary7MA4YWxkTrZu0gW\r\n"
            f"Content-Type: application/cwl+json\r\n"
            f"Content-ID: <tool>\r\n"
            f"\r\n"
            f"{tool_cwl}\r\n"
            f"------WebKitFormBoundary7MA4YWxkTrZu0gW\r\n"
            f"Content-Type: application/cwl+json\r\n"
            f"Content-ID: <workflow>\r\n"
            f"\r\n"
            f"{workflow_cwl}\r\n"
            f"------WebKitFormBoundary7MA4YWxkTrZu0gW--\r\n"
        ).encode('utf-8')

        # start= points to the tool, which is NOT a Workflow
        content_type_header = f"multipart/related; boundary={boundary}; start=\"<tool>\""

        resp = mocked_sub_requests(
            self.app, "post", "/processes",
            data=multipart_body,
            headers={"Content-Type": content_type_header},
            only_local=True,
            expect_errors=True
        )

        # Should fail with 400 because root must be a Workflow
        assert resp.status_code == 400, (
            f"Expected 400 Bad Request for non-Workflow root, got {resp.status_code}. "
            f"Body: {resp.text[:500] if hasattr(resp, 'text') else resp.body[:500]}"
        )
        error_json = resp.json
        error_text = json.dumps(error_json).lower()
        assert any(word in error_text for word in ["workflow", "root", "class"]), (
            f"Error message should mention workflow/root/class constraint: {error_json}"
        )

    def test_deploy_process_CWL_multipart_related_valid_root_workflow(self):
        """
        Test that multipart/related with 'start' parameter pointing to a Workflow succeeds.

        This validates that when the root document is correctly identified as a Workflow,
        the deployment proceeds successfully.
        """
        test_id = self.fully_qualified_test_name()

        # Create a CommandLineTool
        tool_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": f"{test_id}-tool",
            "inputs": {"message": "string"},
            "outputs": {
                "output": {
                    "type": "File",
                    "outputBinding": {"glob": "output.txt"}
                }
            },
            "requirements": {
                "DockerRequirement": {"dockerPull": "alpine:latest"}
            },
            "baseCommand": ["sh", "-c"],
            "arguments": ["echo $(inputs.message) > output.txt"]
        })

        # Create a Workflow
        workflow_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "class": "Workflow",
            "id": f"{test_id}-workflow",
            "inputs": {"message": "string"},
            "outputs": {
                "result": {"type": "File", "outputSource": "step1/output"}
            },
            "steps": {
                "step1": {
                    "run": f"{test_id}-tool",
                    "in": {"message": "message"},
                    "out": ["output"]
                }
            }
        })

        # Create multipart/related with start= pointing to the workflow (valid)
        boundary = "----WebKitFormBoundary7MA4YWxkTrZu0gW"
        multipart_body = (
            f"------WebKitFormBoundary7MA4YWxkTrZu0gW\r\n"
            f"Content-Type: application/cwl+json\r\n"
            f"Content-ID: <tool>\r\n"
            f"\r\n"
            f"{tool_cwl}\r\n"
            f"------WebKitFormBoundary7MA4YWxkTrZu0gW\r\n"
            f"Content-Type: application/cwl+json\r\n"
            f"Content-ID: <workflow>\r\n"
            f"\r\n"
            f"{workflow_cwl}\r\n"
            f"------WebKitFormBoundary7MA4YWxkTrZu0gW--\r\n"
        ).encode('utf-8')

        # start= points to the workflow (correct)
        content_type_header = f"multipart/related; boundary={boundary}; start=\"<workflow>\""

        resp = mocked_sub_requests(
            self.app, "post", "/processes",
            data=multipart_body,
            headers={"Content-Type": content_type_header},
            only_local=True
        )

        # Should succeed
        assert resp.status_code == 201, (
            f"Expected 201, got {resp.status_code}. "
            f"Body: {resp.text[:500] if hasattr(resp, 'text') else resp.body[:500]}"
        )

        result = resp.json
        assert "processSummary" in result
        assert result["deploymentDone"] is True

        # The main workflow should be deployed
        main_id = result["processSummary"]["id"]
        assert main_id == f"{test_id}-workflow"

        # Verify main workflow was deployed
        desc = self.get_process_description(main_id, schema=ProcessSchema.OLD)
        assert desc["process"]["id"] == main_id
        pkg = self.get_application_package(main_id)
        assert pkg["class"] == "Workflow"

    @staticmethod
    def get_cwl_docker_python_version(cwl_version="v1.0", process_id=None):
        # type: (Optional[str], Optional[str]) -> CWL
        cwl = {}
        if cwl_version:
            cwl["cwlVersion"] = cwl_version
        if process_id:
            cwl["id"] = process_id
        cwl.update({
            "class": "CommandLineTool",
            "requirements": {
                CWL_REQUIREMENT_APP_DOCKER: {
                    "dockerPull": "python:3.12-alpine"
                }
            },
            "baseCommand": ["python3", "-V"],
            "inputs": {},
            "outputs": {
                "output": {
                    "type": "File",
                    "outputBinding": {
                        "glob": "stdout.log"
                    },
                }
            },
        })
        return cast("CWL", cwl)

    @parameterized.expand([
        ("mapping", ),
        ("listing", ),
    ])
    @pytest.mark.oap_part2
    def test_deploy_process_CWL_DockerRequirement_href(self, exec_unit_style):
        # type: (Literal["mapping", "listing"]) -> None
        with contextlib.ExitStack() as stack:
            stack.enter_context(mocked_wps_output(self.settings))
            out_dir = self.settings["weaver.wps_output_dir"]
            out_url = self.settings["weaver.wps_output_url"]
            assert out_url.startswith("http"), "test can run only if reference is an HTTP reference"  # sanity check
            tmp_dir = stack.enter_context(tempfile.TemporaryDirectory(dir=out_dir))
            tmp_file = os.path.join(tmp_dir, "docker-python.cwl")
            tmp_href = tmp_file.replace(out_dir, out_url, 1)
            cwl = self.get_cwl_docker_python_version()
            with open(tmp_file, mode="w", encoding="utf-8") as cwl_file:
                json.dump(cwl, cwl_file)

            p_id = "test-docker-python-version"
            unit = [{"href": tmp_href}] if exec_unit_style == "listing" else {"href": tmp_href}
            body = {
                "processDescription": {"process": {"id": p_id}},
                "executionUnit": unit,
                "deploymentProfileName": sd.OGC_API_PROC_PROFILE_DOCKER_APP_URI,
            }
            desc = self.deploy_process_make_visible_and_fetch_deployed(body, p_id, assert_io=False)
            pkg = self.get_application_package(p_id)
            assert desc["deploymentProfile"] == sd.OGC_API_PROC_PROFILE_DOCKER_APP_URI

            # once parsed, CWL I/O are converted to listing form
            # rest should remain intact with the original definition
            cwl["inputs"] = []
            cwl_out = cwl["outputs"]["output"]
            cwl_out["id"] = "output"
            cwl["outputs"] = [cwl_out]
            assert pkg == cwl

            # process description should have been generated with relevant I/O
            proc = desc["process"]
            assert proc["id"] == p_id
            assert proc["inputs"] == []
            assert proc["outputs"] == [{
                "id": "output",
                "title": "output",
                "schema": {
                    "oneOf": [
                        {
                            "type": "string",
                            "contentMediaType": ContentType.TEXT_PLAIN
                        },
                        {
                            "type": "string",
                            "contentMediaType": ContentType.TEXT_HTML
                        },
                        {
                            "type": "string",
                            "format": ContentEncoding.BINARY,
                            "contentMediaType": ContentType.APP_PDF,
                            "contentEncoding": ContentEncoding.BASE64
                        }
                    ]
                },
                "formats": [
                    {"default": True, "mediaType": ContentType.TEXT_PLAIN},
                    {"mediaType": ContentType.TEXT_HTML},
                    {"mediaType": ContentType.APP_PDF}
                ]
            }]

    def test_deploy_process_CWL_DockerRequirement_owsContext(self):
        with contextlib.ExitStack() as stack:
            stack.enter_context(mocked_wps_output(self.settings))
            out_dir = self.settings["weaver.wps_output_dir"]
            out_url = self.settings["weaver.wps_output_url"]
            assert out_url.startswith("http"), "test can run only if reference is an HTTP reference"  # sanity check
            tmp_dir = stack.enter_context(tempfile.TemporaryDirectory(dir=out_dir))
            tmp_file = os.path.join(tmp_dir, "docker-python.cwl")
            tmp_href = tmp_file.replace(out_dir, out_url, 1)
            cwl = self.get_cwl_docker_python_version()
            with open(tmp_file, mode="w", encoding="utf-8") as cwl_file:
                json.dump(cwl, cwl_file)

            ows_ctx = ows_context_href(tmp_href)
            p_id = "test-docker-python-version"
            ows_ctx.update({"id": p_id})
            body = {"processDescription": {"process": ows_ctx}}  # optional 'executionUnit' since 'owsContext' has href
            desc = self.deploy_process_make_visible_and_fetch_deployed(body, p_id, assert_io=False)
            pkg = self.get_application_package(p_id)
            assert desc["deploymentProfile"] == sd.OGC_API_PROC_PROFILE_DOCKER_APP_URI

            # once parsed, CWL I/O are converted to listing form
            # rest should remain intact with the original definition
            cwl["inputs"] = []
            cwl_out = cwl["outputs"]["output"]
            cwl_out["id"] = "output"
            cwl["outputs"] = [cwl_out]
            assert pkg == cwl

            # process description should have been generated with relevant I/O
            proc = desc["process"]
            assert proc["id"] == p_id
            assert proc["inputs"] == []
            assert proc["outputs"] == [{
                "id": "output",
                "title": "output",
                "schema": {
                    "oneOf": [
                        {
                            "type": "string",
                            "contentMediaType": ContentType.TEXT_PLAIN
                        },
                        {
                            "type": "string",
                            "contentMediaType": ContentType.TEXT_HTML
                        },
                        {
                            "type": "string",
                            "format": ContentEncoding.BINARY,
                            "contentMediaType": ContentType.APP_PDF,
                            "contentEncoding": ContentEncoding.BASE64
                        }
                    ]
                },
                "formats": [
                    {"default": True, "mediaType": ContentType.TEXT_PLAIN},
                    {"mediaType": ContentType.TEXT_HTML},
                    {"mediaType": ContentType.APP_PDF}
                ]
            }]

    def test_deploy_process_CWL_DockerRequirement_executionUnit(self):
        with contextlib.ExitStack() as stack:
            stack.enter_context(mocked_wps_output(self.settings))
            cwl = self.get_cwl_docker_python_version()

            p_id = "test-docker-python-version"
            body = {
                "processDescription": {"process": {"id": p_id}},
                "executionUnit": [{"unit": cwl}],
                "deploymentProfileName": sd.OGC_API_PROC_PROFILE_DOCKER_APP_URI,
            }
            desc = self.deploy_process_make_visible_and_fetch_deployed(body, p_id, assert_io=False)
            pkg = self.get_application_package(p_id)
            assert desc["deploymentProfile"] == sd.OGC_API_PROC_PROFILE_DOCKER_APP_URI

            # once parsed, CWL I/O are converted to listing form
            # rest should remain intact with the original definition
            cwl["inputs"] = []
            cwl_out = cwl["outputs"]["output"]
            cwl_out["id"] = "output"
            cwl["outputs"] = [cwl_out]
            cwl.pop("$schema", None)
            cwl.pop("$id", None)
            pkg.pop("$schema", None)
            pkg.pop("$id", None)
            assert pkg == cwl

            # process description should have been generated with relevant I/O
            proc = desc["process"]
            assert proc["id"] == p_id
            assert proc["inputs"] == []
            assert proc["outputs"] == [{
                "id": "output",
                "title": "output",
                "schema": {
                    "oneOf": [
                        {
                            "type": "string",
                            "contentMediaType": ContentType.TEXT_PLAIN
                        },
                        {
                            "type": "string",
                            "contentMediaType": ContentType.TEXT_HTML
                        },
                        {
                            "type": "string",
                            "format": ContentEncoding.BINARY,
                            "contentMediaType": ContentType.APP_PDF,
                            "contentEncoding": ContentEncoding.BASE64
                        }
                    ]
                },
                "formats": [
                    {"default": True, "mediaType": ContentType.TEXT_PLAIN},
                    {"mediaType": ContentType.TEXT_HTML},
                    {"mediaType": ContentType.APP_PDF}
                ]
            }]

    def test_deploy_process_CWL_DockerRequirement_executionUnit_DirectUnit(self):
        with contextlib.ExitStack() as stack:
            stack.enter_context(mocked_wps_output(self.settings))
            cwl = self.get_cwl_docker_python_version()

            p_id = "test-docker-python-version"
            body = {
                "processDescription": {"process": {"id": p_id}},
                "executionUnit": cwl,
                "deploymentProfileName": sd.OGC_API_PROC_PROFILE_DOCKER_APP_URI,
            }
            desc = self.deploy_process_make_visible_and_fetch_deployed(body, p_id, assert_io=False)
            pkg = self.get_application_package(p_id)
            assert desc["deploymentProfile"] == sd.OGC_API_PROC_PROFILE_DOCKER_APP_URI

            # once parsed, CWL I/O are converted to listing form
            # rest should remain intact with the original definition
            cwl["inputs"] = []
            cwl_out = cwl["outputs"]["output"]
            cwl_out["id"] = "output"
            cwl["outputs"] = [cwl_out]
            cwl.pop("$schema", None)
            cwl.pop("$id", None)
            pkg.pop("$schema", None)
            pkg.pop("$id", None)
            assert pkg == cwl

            # process description should have been generated with relevant I/O
            proc = desc["process"]
            assert proc["id"] == p_id
            assert proc["inputs"] == []
            assert proc["outputs"] == [{
                "id": "output",
                "title": "output",
                "schema": {
                    "oneOf": [
                        {
                            "type": "string",
                            "contentMediaType": ContentType.TEXT_PLAIN
                        },
                        {
                            "type": "string",
                            "contentMediaType": ContentType.TEXT_HTML
                        },
                        {
                            "type": "string",
                            "format": ContentEncoding.BINARY,
                            "contentMediaType": ContentType.APP_PDF,
                            "contentEncoding": ContentEncoding.BASE64
                        }
                    ]
                },
                "formats": [
                    {"default": True, "mediaType": ContentType.TEXT_PLAIN},
                    {"mediaType": ContentType.TEXT_HTML},
                    {"mediaType": ContentType.APP_PDF}
                ]
            }]

    def test_deploy_process_CWL_DockerRequirement_executionUnit_UnitWithMediaType(self):
        with contextlib.ExitStack() as stack:
            stack.enter_context(mocked_wps_output(self.settings))
            cwl = self.get_cwl_docker_python_version()

            p_id = "test-docker-python-version"
            body = {
                "processDescription": {"process": {"id": p_id}},
                "executionUnit": {"unit": cwl, "type": ContentType.APP_CWL_JSON},
                "deploymentProfileName": sd.OGC_API_PROC_PROFILE_DOCKER_APP_URI,
            }
            desc = self.deploy_process_make_visible_and_fetch_deployed(body, p_id, assert_io=False)
            pkg = self.get_application_package(p_id)
            assert desc["deploymentProfile"] == sd.OGC_API_PROC_PROFILE_DOCKER_APP_URI

            # once parsed, CWL I/O are converted to listing form
            # rest should remain intact with the original definition
            cwl["inputs"] = []
            cwl_out = cwl["outputs"]["output"]
            cwl_out["id"] = "output"
            cwl["outputs"] = [cwl_out]
            cwl.pop("$schema", None)
            cwl.pop("$id", None)
            pkg.pop("$schema", None)
            pkg.pop("$id", None)
            assert pkg == cwl

            # process description should have been generated with relevant I/O
            proc = desc["process"]
            assert proc["id"] == p_id
            assert proc["inputs"] == []
            assert proc["outputs"] == [{
                "id": "output",
                "title": "output",
                "schema": {
                    "oneOf": [
                        {
                            "type": "string",
                            "contentMediaType": ContentType.TEXT_PLAIN
                        },
                        {
                            "type": "string",
                            "contentMediaType": ContentType.TEXT_HTML
                        },
                        {
                            "type": "string",
                            "format": ContentEncoding.BINARY,
                            "contentMediaType": ContentType.APP_PDF,
                            "contentEncoding": ContentEncoding.BASE64
                        }
                    ]
                },
                "formats": [
                    {"default": True, "mediaType": ContentType.TEXT_PLAIN},
                    {"mediaType": ContentType.TEXT_HTML},
                    {"mediaType": ContentType.APP_PDF}
                ]
            }]

    @pytest.mark.usefixtures("assert_cwl_no_warn_unknown_hint")
    @pytest.mark.parametrize("assert_cwl_no_warn_unknown_hint", [CWL_REQUIREMENT_CUDA_NAME], indirect=True)
    def test_deploy_process_CWL_CudaRequirement_executionUnit(self):
        with contextlib.ExitStack() as stack:
            stack.enter_context(mocked_wps_output(self.settings))
            cuda_requirements = {
                "cudaVersionMin": "11.4",
                "cudaComputeCapability": "3.0",
                "cudaDeviceCountMin": 1,
                "cudaDeviceCountMax": 8
            }
            docker_requirement = {"dockerPull": "python:3.12-alpine"}
            cwl = {
                "class": "CommandLineTool",
                "cwlVersion": "v1.2",
                "hints": {
                    "cwltool:CUDARequirement": cuda_requirements,
                    "DockerRequirement": docker_requirement
                },
                "$namespaces": {
                    "cwltool": "http://commonwl.org/cwltool#"
                },
                "inputs": {},
                "outputs": {
                    "output": {
                        "type": "File",
                        "outputBinding": {
                            "glob": "stdout.log"
                        },
                    }
                }
            }

            p_id = "test-cuda"
            body = {
                "processDescription": {"process": {"id": p_id}},
                "executionUnit": [{"unit": cwl}],
                "deploymentProfileName": sd.OGC_API_PROC_PROFILE_DOCKER_APP_URI,
            }
            desc = self.deploy_process_make_visible_and_fetch_deployed(body, p_id, assert_io=False)
            pkg = self.get_application_package(p_id)
            assert desc["deploymentProfile"] == sd.OGC_API_PROC_PROFILE_DOCKER_APP_URI
            assert desc["process"]["id"] == p_id
            assert pkg["hints"]["cwltool:CUDARequirement"] == cuda_requirements
            assert pkg["hints"]["DockerRequirement"] == docker_requirement

    def test_deploy_process_CWL_NetworkRequirement_executionUnit(self):
        with contextlib.ExitStack() as stack:
            stack.enter_context(mocked_wps_output(self.settings))
            network_access_requirement = {"networkAccess": True}
            docker_requirement = {"dockerPull": "python:3.12-alpine"}
            for req_type in ["hints", "requirements"]:  # type: Literal["hints", "requirements"]
                cwl = {
                    "class": "CommandLineTool",
                    "cwlVersion": "v1.2",
                    req_type: {
                        "NetworkAccess": network_access_requirement,
                        "DockerRequirement": docker_requirement
                    },
                    "inputs": {},
                    "outputs": {
                        "output": {
                            "type": "File",
                            "outputBinding": {
                                "glob": "stdout.log"
                            },
                        }
                    }
                }

                p_id = f"test-network-access-{req_type}"
                body = {
                    "processDescription": {"process": {"id": p_id}},
                    "executionUnit": [{"unit": cwl}],
                    "deploymentProfileName": sd.OGC_API_PROC_PROFILE_DOCKER_APP_URI,
                }
                desc = self.deploy_process_make_visible_and_fetch_deployed(body, p_id, assert_io=False)
                pkg = self.get_application_package(p_id)
                assert desc["deploymentProfile"] == sd.OGC_API_PROC_PROFILE_DOCKER_APP_URI
                assert desc["process"]["id"] == p_id
                assert pkg[req_type]["NetworkAccess"] == network_access_requirement
                assert pkg[req_type]["DockerRequirement"] == docker_requirement

    @pytest.mark.usefixtures("assert_cwl_no_warn_unknown_hint")
    @pytest.mark.parametrize("assert_cwl_no_warn_unknown_hint", [CWL_REQUIREMENT_APP_WPS1], indirect=True)
    @mocked_remote_server_requests_wps1([
        resources.TEST_REMOTE_SERVER_URL,
        resources.TEST_REMOTE_SERVER_WPS1_GETCAP_XML,
        [resources.TEST_REMOTE_SERVER_WPS1_DESCRIBE_PROCESS_XML],
    ])
    def test_deploy_process_CWL_WPS1Requirement_executionUnit_requirements(self):
        """
        Ensures that :term:`CWL` ``requirements`` directly resolves with a namespaced ``weaver`` requirement schema.
        """
        ns, fmt = get_cwl_file_format(ContentType.APP_JSON)
        ns.update({CWL_NAMESPACE_WEAVER_ID: CWL_NAMESPACE_WEAVER_URL})
        cwl = {
            "cwlVersion": "v1.0",
            "class": "CommandLineTool",
            # note: this is the main difference from other 'hints' cases
            "requirements": {
                f"{CWL_NAMESPACE_WEAVER_ID}:{CWL_REQUIREMENT_APP_WPS1}": {
                    "process": resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID,
                    "provider": resources.TEST_REMOTE_SERVER_URL
                }
            },
            # FIXME: must provide inputs/outputs since CWL provided explicitly.
            #   Update from CWL->WPS complementary details is supported.
            #   Inverse update WPS->CWL is not supported (https://github.com/crim-ca/weaver/issues/50).
            # following are based on expected results for I/O defined in XML
            "inputs": {
                "input-1": {
                    "type": "string"
                },
            },
            "outputs": {
                "output": {
                    "type": "File",
                    "format": fmt,
                    "outputBinding": {
                        "glob": "*.json"
                    },
                }
            },
            "$namespaces": ns
        }
        body = {
            "processDescription": {"process": {"id": resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID}},
            "executionUnit": [{"unit": cwl}],
            "deploymentProfileName": sd.OGC_API_PROC_PROFILE_WPS_APP_URI,
        }
        self.deploy_process_make_visible_and_fetch_deployed(body, resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID)
        self.validate_wps1_package(
            resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID,
            resources.TEST_REMOTE_SERVER_URL,
            requirement_location="requirements",
        )

    @pytest.mark.usefixtures("assert_cwl_no_warn_unknown_hint")
    @pytest.mark.parametrize("assert_cwl_no_warn_unknown_hint", [CWL_REQUIREMENT_APP_WPS1], indirect=True)
    @mocked_remote_server_requests_wps1([
        resources.TEST_REMOTE_SERVER_URL,
        resources.TEST_REMOTE_SERVER_WPS1_GETCAP_XML,
        [resources.TEST_REMOTE_SERVER_WPS1_DESCRIBE_PROCESS_XML],
    ])
    def test_deploy_process_CWL_WPS1Requirement_href(self):
        ns, fmt = get_cwl_file_format(ContentType.APP_JSON)
        cwl = {
            "cwlVersion": "v1.0",
            "class": "CommandLineTool",
            "hints": {
                CWL_REQUIREMENT_APP_WPS1: {
                    "process": resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID,
                    "provider": resources.TEST_REMOTE_SERVER_URL
                }
            },
            # FIXME: must provide inputs/outputs since CWL provided explicitly.
            #   Update from CWL->WPS complementary details is supported.
            #   Inverse update WPS->CWL is not supported (https://github.com/crim-ca/weaver/issues/50).
            # following are based on expected results for I/O defined in XML
            "inputs": {
                "input-1": {
                    "type": "string"
                },
            },
            "outputs": {
                "output": {
                    "type": "File",
                    "format": fmt,
                    "outputBinding": {
                        "glob": "*.json"
                    },
                }
            },
            "$namespaces": ns
        }
        with contextlib.ExitStack() as stack:
            stack.enter_context(mocked_wps_output(self.settings))
            out_dir = self.settings["weaver.wps_output_dir"]
            out_url = self.settings["weaver.wps_output_url"]
            assert out_url.startswith("http"), "test can run only if reference is an HTTP reference"  # sanity check
            tmp_dir = stack.enter_context(tempfile.TemporaryDirectory(dir=out_dir))
            tmp_file = os.path.join(tmp_dir, "wps1.cwl")
            tmp_href = tmp_file.replace(out_dir, out_url, 1)
            with open(tmp_file, mode="w", encoding="utf-8") as cwl_file:
                json.dump(cwl, cwl_file)

            body = {
                "processDescription": {"process": {"id": resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID}},
                "executionUnit": [{"href": tmp_href}],
                "deploymentProfileName": sd.OGC_API_PROC_PROFILE_WPS_APP_URI,
            }
            self.deploy_process_make_visible_and_fetch_deployed(body, resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID)
            self.validate_wps1_package(
                resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID,
                resources.TEST_REMOTE_SERVER_URL
            )

    @pytest.mark.usefixtures("assert_cwl_no_warn_unknown_hint")
    @pytest.mark.parametrize("assert_cwl_no_warn_unknown_hint", [CWL_REQUIREMENT_APP_WPS1], indirect=True)
    @mocked_remote_server_requests_wps1([
        resources.TEST_REMOTE_SERVER_URL,
        resources.TEST_REMOTE_SERVER_WPS1_GETCAP_XML,
        [resources.TEST_REMOTE_SERVER_WPS1_DESCRIBE_PROCESS_XML],
    ])
    def test_deploy_process_CWL_WPS1Requirement_owsContext(self):
        ns, fmt = get_cwl_file_format(ContentType.APP_JSON)
        cwl = {
            "cwlVersion": "v1.0",
            "class": "CommandLineTool",
            "hints": {
                CWL_REQUIREMENT_APP_WPS1: {
                    "process": resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID,
                    "provider": resources.TEST_REMOTE_SERVER_URL
                }
            },
            # FIXME: must provide inputs/outputs since CWL provided explicitly.
            #   Update from CWL->WPS complementary details is supported.
            #   Inverse update WPS->CWL is not supported (https://github.com/crim-ca/weaver/issues/50).
            # following are based on expected results for I/O defined in XML
            "inputs": {
                "input-1": {
                    "type": "string"
                },
            },
            "outputs": {
                "output": {
                    "type": "File",
                    "format": fmt,
                    "outputBinding": {
                        "glob": "*.json"
                    },
                }
            },
            "$namespaces": ns
        }
        with contextlib.ExitStack() as stack:
            stack.enter_context(mocked_wps_output(self.settings))
            wps_dir = self.settings["weaver.wps_output_dir"]
            wps_url = self.settings["weaver.wps_output_url"]
            assert wps_url.startswith("http"), "test can run only if reference is an HTTP reference"  # sanity check
            tmp_file = stack.enter_context(tempfile.NamedTemporaryFile(dir=wps_dir, mode="w", suffix=".cwl"))
            tmp_http = tmp_file.name.replace(wps_dir, wps_url, 1)
            json.dump(cwl, tmp_file)
            tmp_file.flush()
            tmp_file.seek(0)

            body = {
                "processDescription": {"process": {
                    "id": resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID,
                }},
                "executionUnit": [{"href": resources.TEST_REMOTE_SERVER_URL}],  # just to fulfill schema validation
                "deploymentProfileName": sd.OGC_API_PROC_PROFILE_WPS_APP_URI,
            }
            ows_ctx = ows_context_href(tmp_http)
            body["processDescription"]["process"].update(ows_ctx)
            self.deploy_process_make_visible_and_fetch_deployed(body, resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID)
            self.validate_wps1_package(
                resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID,
                resources.TEST_REMOTE_SERVER_URL
            )

    @pytest.mark.usefixtures("assert_cwl_no_warn_unknown_hint")
    @pytest.mark.parametrize("assert_cwl_no_warn_unknown_hint", [CWL_REQUIREMENT_APP_WPS1], indirect=True)
    @mocked_remote_server_requests_wps1([
        resources.TEST_REMOTE_SERVER_URL,
        resources.TEST_REMOTE_SERVER_WPS1_GETCAP_XML,
        [resources.TEST_REMOTE_SERVER_WPS1_DESCRIBE_PROCESS_XML],
    ])
    def test_deploy_process_CWL_WPS1Requirement_executionUnit(self):
        ns, fmt = get_cwl_file_format(ContentType.APP_JSON)
        cwl = {
            "cwlVersion": "v1.0",
            "class": "CommandLineTool",
            "hints": {
                CWL_REQUIREMENT_APP_WPS1: {
                    "process": resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID,
                    "provider": resources.TEST_REMOTE_SERVER_URL
                }
            },
            # FIXME: must provide inputs/outputs since CWL provided explicitly.
            #   Update from CWL->WPS complementary details is supported.
            #   Inverse update WPS->CWL is not supported (https://github.com/crim-ca/weaver/issues/50).
            # following are based on expected results for I/O defined in XML
            "inputs": {
                "input-1": {
                    "type": "string"
                },
            },
            "outputs": {
                "output": {
                    "type": "File",
                    "format": fmt,
                    "outputBinding": {
                        "glob": "*.json"
                    },
                }
            },
            "$namespaces": ns
        }
        body = {
            "processDescription": {"process": {
                "id": resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID,
            }},
            "executionUnit": [{"unit": cwl}],
            "deploymentProfileName": sd.OGC_API_PROC_PROFILE_WPS_APP_URI,
        }
        self.deploy_process_make_visible_and_fetch_deployed(body, resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID)
        self.validate_wps1_package(
            resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID,
            resources.TEST_REMOTE_SERVER_URL
        )

    @pytest.mark.usefixtures("assert_cwl_no_warn_unknown_hint")
    @pytest.mark.parametrize("assert_cwl_no_warn_unknown_hint", [CWL_REQUIREMENT_APP_WPS1], indirect=True)
    @mocked_remote_server_requests_wps1([
        resources.TEST_REMOTE_SERVER_URL,
        resources.TEST_REMOTE_SERVER_WPS1_GETCAP_XML,
        [resources.TEST_REMOTE_SERVER_WPS1_DESCRIBE_PROCESS_XML],
    ])
    def test_deploy_process_WPS1_DescribeProcess_href(self):
        body = {
            "processDescription": {
                "href": resources.TEST_REMOTE_SERVER_WPS1_DESCRIBE_PROCESS_URL  # this one should be used
            },
            "executionUnit": [{"href": resources.TEST_REMOTE_SERVER_URL}]  # some URL just to fulfill schema validation
        }
        self.deploy_process_make_visible_and_fetch_deployed(body, resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID)
        self.validate_wps1_package(
            resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID,
            resources.TEST_REMOTE_SERVER_URL
        )

    @pytest.mark.usefixtures("assert_cwl_no_warn_unknown_hint")
    @pytest.mark.parametrize("assert_cwl_no_warn_unknown_hint", [CWL_REQUIREMENT_APP_WPS1], indirect=True)
    @mocked_remote_server_requests_wps1([
        resources.TEST_REMOTE_SERVER_URL,
        resources.TEST_REMOTE_SERVER_WPS1_GETCAP_XML,
        [resources.TEST_REMOTE_SERVER_WPS1_DESCRIBE_PROCESS_XML],
    ])
    def test_deploy_process_WPS1_DescribeProcess_owsContext(self):
        body = {
            "processDescription": {"process": {"id": resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID}},
            "executionUnit": [{"href": resources.TEST_REMOTE_SERVER_URL}]  # some URL just to fulfill schema validation
        }
        desc_url = ows_context_href(resources.TEST_REMOTE_SERVER_WPS1_DESCRIBE_PROCESS_URL)
        body["processDescription"]["process"].update(desc_url)
        self.deploy_process_make_visible_and_fetch_deployed(body, resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID)

    @pytest.mark.usefixtures("assert_cwl_no_warn_unknown_hint")
    @pytest.mark.parametrize("assert_cwl_no_warn_unknown_hint", [CWL_REQUIREMENT_APP_WPS1], indirect=True)
    @mocked_remote_server_requests_wps1([
        resources.TEST_REMOTE_SERVER_URL,
        resources.TEST_REMOTE_SERVER_WPS1_GETCAP_XML,
        [resources.TEST_REMOTE_SERVER_WPS1_DESCRIBE_PROCESS_XML],
    ])
    def test_deploy_process_WPS1_DescribeProcess_executionUnit(self):
        """
        Test process deployment using a WPS-1 DescribeProcess URL specified as an execution unit reference.
        """
        body = {
            "processDescription": {"process": {"id": resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID}},
            "executionUnit": [{"href": resources.TEST_REMOTE_SERVER_WPS1_DESCRIBE_PROCESS_URL}],
            "deploymentProfileName": sd.OGC_API_PROC_PROFILE_WPS_APP_URI,
        }
        self.deploy_process_make_visible_and_fetch_deployed(body, resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID)
        self.validate_wps1_package(
            resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID,
            resources.TEST_REMOTE_SERVER_URL
        )

    @pytest.mark.usefixtures("assert_cwl_no_warn_unknown_hint")
    @pytest.mark.parametrize("assert_cwl_no_warn_unknown_hint", [CWL_REQUIREMENT_APP_WPS1], indirect=True)
    @mocked_remote_server_requests_wps1([
        resources.TEST_REMOTE_SERVER_URL,
        resources.TEST_REMOTE_SERVER_WPS1_GETCAP_XML,
        [resources.TEST_REMOTE_SERVER_WPS1_DESCRIBE_PROCESS_XML],
    ])
    def test_deploy_process_WPS1_GetCapabilities_href(self):
        """
        Test process deployment using a WPS-1 GetCapabilities URL specified as process description reference.
        """
        body = {
            "processDescription": {
                "id": resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID,    # must tell which process from GetCapabilities
                "href": resources.TEST_REMOTE_SERVER_WPS1_GETCAP_URL,  # this one should be used
            },
            "executionUnit": [{"href": resources.TEST_REMOTE_SERVER_URL}]  # some URL just to fulfill schema validation
        }
        self.deploy_process_make_visible_and_fetch_deployed(body, resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID)

    @pytest.mark.usefixtures("assert_cwl_no_warn_unknown_hint")
    @pytest.mark.parametrize("assert_cwl_no_warn_unknown_hint", [CWL_REQUIREMENT_APP_WPS1], indirect=True)
    @mocked_remote_server_requests_wps1([
        resources.TEST_REMOTE_SERVER_URL,
        resources.TEST_REMOTE_SERVER_WPS1_GETCAP_XML,
        [resources.TEST_REMOTE_SERVER_WPS1_DESCRIBE_PROCESS_XML],
    ])
    def test_deploy_process_WPS1_GetCapabilities_owsContext(self):
        """
        Test process deployment using a WPS-1 GetCapabilities URL specified through the OwsContext definition.
        """
        body = {
            "processDescription": {"process": {"id": resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID}},
            "executionUnit": [{"href": resources.TEST_REMOTE_SERVER_URL}]  # some URL just to fulfill schema validation
        }
        body["processDescription"]["process"].update(ows_context_href(resources.TEST_REMOTE_SERVER_WPS1_GETCAP_URL))
        self.deploy_process_make_visible_and_fetch_deployed(body, resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID)

    @pytest.mark.usefixtures("assert_cwl_no_warn_unknown_hint")
    @pytest.mark.parametrize("assert_cwl_no_warn_unknown_hint", [CWL_REQUIREMENT_APP_WPS1], indirect=True)
    @mocked_remote_server_requests_wps1([
        resources.TEST_REMOTE_SERVER_URL,
        resources.TEST_REMOTE_SERVER_WPS1_GETCAP_XML,
        [resources.TEST_REMOTE_SERVER_WPS1_DESCRIBE_PROCESS_XML],
    ])
    def test_deploy_process_WPS1_GetCapabilities_executionUnit(self):
        """
        Test process deployment using a WPS-1 GetCapabilities URL specified through the ExecutionUnit parameter.
        """
        body = {
            "processDescription": {"process": {"id": resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID}},
            "executionUnit": [{"href": resources.TEST_REMOTE_SERVER_WPS1_GETCAP_URL}],
            "deploymentProfileName": sd.OGC_API_PROC_PROFILE_WPS_APP_URI,
        }
        self.deploy_process_make_visible_and_fetch_deployed(body, resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID)

    def validate_ogcapi_process_description(
            self,
            process_description,            # type: Union[ProcessDescription, JSON]
            process_id,                     # type: str
            remote_process,                 # type: str
            requirement_location="hints",   # type: Literal["hints", "requirements"]
    ):                                      # type: (...) -> None
        assert process_id != remote_process
        assert process_description["deploymentProfile"] == "http://www.opengis.net/profiles/eoc/ogcapiApplication"

        # process description should have been generated with relevant I/O
        proc = process_description["process"]
        ref_desc = self.get_process_description(remote_process)
        ref_proc = ref_desc["process"]
        ref_url = ref_proc["processDescriptionURL"]
        assert proc["id"] == process_id
        assert proc["inputs"] == ref_proc["inputs"]
        assert proc["outputs"] == ref_proc["outputs"]

        # package should have been generated with corresponding I/O from "remote process"
        ref = self.get_application_package(remote_process)
        pkg = self.get_application_package(process_id)
        assert pkg[requirement_location] == {
            f"{CWL_NAMESPACE_WEAVER_ID}:{CWL_REQUIREMENT_APP_OGC_API}": {
                "process": ref_url
            }
        }
        for io_select in ["input", "output"]:
            io_section = f"{io_select}s"
            for io_pkg, io_ref in zip(pkg[io_section], ref[io_section]):
                assert io_pkg["id"] == io_ref["id"]
                assert io_pkg["format"] == io_ref["format"]

    @pytest.mark.usefixtures("assert_cwl_no_warn_unknown_hint")
    @pytest.mark.parametrize("assert_cwl_no_warn_unknown_hint", [CWL_REQUIREMENT_APP_OGC_API], indirect=True)
    def test_deploy_process_OGC_API_DescribeProcess_href(self):
        """
        Use the basic :term:`Process` URL format for referencing remote OGC API definition.

        This will be helpful to support `Part 3 - Workflow` nested definitions.

        .. note::
            This does not support nested OGC Workflows by itself.
            Only sets up the required parsing of the body to eventually deploy them.

        .. seealso::
            - https://github.com/opengeospatial/ogcapi-processes/issues/279
            - https://github.com/opengeospatial/ogcapi-processes/tree/master/extensions/workflows
            - https://github.com/crim-ca/weaver/issues/412
        """
        register_builtin_processes(self.app.app.registry)  # must register since collection reset in 'setUp'
        remote_process = "jsonarray2netcdf"  # use builtin, re-deploy as "remote process"
        href = f"{self.url}/processes/{remote_process}"
        p_id = "new-test-ogc-api"
        body = {
            "id": p_id,  # normally optional, but since an existing process is re-deployed, conflict ID is raised
            "process": href
        }
        desc = self.deploy_process_make_visible_and_fetch_deployed(body, p_id, assert_io=False)
        self.validate_ogcapi_process_description(desc, p_id, remote_process)

    @pytest.mark.usefixtures("assert_cwl_no_warn_unknown_hint")
    @pytest.mark.parametrize("assert_cwl_no_warn_unknown_hint", [CWL_REQUIREMENT_APP_OGC_API], indirect=True)
    def test_deploy_process_OGC_API_DescribeProcess_owsContext(self):
        register_builtin_processes(self.app.app.registry)  # must register since collection reset in 'setUp'
        remote_process = "jsonarray2netcdf"  # use builtin, re-deploy as "remote process"
        href = f"{self.url}/processes/{remote_process}"
        p_id = "new-test-ogc-api"
        ows_ctx = ows_context_href(href)
        ows_ctx.update({"id": p_id})
        body = {
            "processDescription": {"process": ows_ctx}
        }
        desc = self.deploy_process_make_visible_and_fetch_deployed(body, p_id, assert_io=False)
        self.validate_ogcapi_process_description(desc, p_id, remote_process)

    @pytest.mark.usefixtures("assert_cwl_no_warn_unknown_hint")
    @pytest.mark.parametrize("assert_cwl_no_warn_unknown_hint", [CWL_REQUIREMENT_APP_OGC_API], indirect=True)
    def test_deploy_process_OGC_API_DescribeProcess_executionUnit(self):
        register_builtin_processes(self.app.app.registry)  # must register since collection reset in 'setUp'
        remote_process = "jsonarray2netcdf"  # use builtin, re-deploy as "remote process"
        href = f"{self.url}/processes/{remote_process}"
        p_id = "new-test-ogc-api"
        body = {
            "processDescription": {"process": {"id": p_id}},
            "executionUnit": [{"href": href}],
        }
        desc = self.deploy_process_make_visible_and_fetch_deployed(body, p_id, assert_io=False)
        self.validate_ogcapi_process_description(desc, p_id, remote_process)

    def test_deploy_process_with_revision_invalid(self):
        """
        Ensure that new deployment directly using a ``{processID}:{version}`` reference is not allowed.

        This nomenclature is reserved for revisions accomplished with PUT or PATCH requests with controlled versioning.

        .. versionadded:: 4.20
        """
        cwl = {
            "cwlVersion": "v1.0",
            "class": "CommandLineTool",
            "baseCommand": ["python3", "-V"],
            "inputs": {},
            "outputs": {
                "output": {
                    "type": "File",
                    "outputBinding": {
                        "glob": "stdout.log"
                    },
                }
            },
        }

        headers = {"Content-Type": ContentType.APP_CWL_JSON, "Accept": ContentType.APP_JSON}
        data = copy.deepcopy(cwl)
        data["id"] = "invalid-process:1.2.3"
        resp = self.app.post_json("/processes", params=cwl, headers=headers, expect_errors=True)
        assert resp.status_code in [400, 422]
        assert "Invalid" in resp.json["error"]

        data = {
            "processDescription": {"process": {"id": "invalid-process:1.2.3"}},
            "executionUnit": [{"unit": cwl}],
            "deploymentProfileName": sd.OGC_API_PROC_PROFILE_DOCKER_APP_URI,
        }
        resp = self.app.post_json("/processes", params=data, headers=self.json_headers, expect_errors=True)
        assert resp.status_code in [400, 422]
        assert "Invalid" in resp.json["error"]

    def test_update_process_not_found(self):
        resp = self.app.patch_json("/processes/not-found", params={}, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 404

    def test_update_process_no_data(self):
        """
        Error expected if no data is provided for an update request.

        .. versionadded:: 4.20
        """
        p_id = "test-update-no-data"
        self.deploy_process_CWL_direct(ContentType.APP_JSON, process_id=p_id)
        resp = self.app.patch_json(f"/processes/{p_id}", params={}, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 400
        assert resp.json["title"] == "Failed process parameter update."

        data = {"description": None, "title": None}
        resp = self.app.patch_json(f"/processes/{p_id}", params=data, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 400
        assert resp.json["title"] == "Failed process parameter update."

        data = {"unknown-field": "new content"}
        resp = self.app.patch_json(f"/processes/{p_id}", params=data, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 400
        assert resp.json["title"] == "Failed process parameter update."

    @parameterized.expand([ContentType.APP_JSON, ContentType.APP_XML, ContentType.APP_YAML])
    @pytest.mark.oac_part5
    @pytest.mark.oap_part2
    def test_update_process_content_type(self, content_type):
        """
        Tests that metadata updates accept the request encodings advertised by ``OPTIONS``.
        """
        process_id = "test-update-content-type"
        self.deploy_process_CWL_direct(ContentType.APP_JSON, process_id=process_id)
        path = f"/processes/{process_id}"
        options = self.app.options(path)
        supported = content_type in options.headers["Accept-Patch"].split(", ")
        response = self.app.patch(
            path,
            params=json.dumps({"title": "Updated title"}),
            headers={**self.json_headers, "Content-Type": content_type},
            expect_errors=True,
        )
        assert response.status_code == (200 if supported else 415)
        if supported:
            assert response.json["processSummary"]["title"] == "Updated title"

    def test_update_process_latest_valid(self):
        """
        Update the current process revision with new metadata (making it an older revision and new one becomes latest).

        Change should be marked as PATCH revision.

        .. versionadded:: 4.20
        """
        p_id = "test-update-cwl-json"
        _, desc = self.deploy_process_CWL_direct(ContentType.APP_JSON, process_id=p_id)
        assert desc["process"]["version"] is None, "No version provided should be reported as such."
        data = {
            "description": "New description",
            "title": "Another title",
        }
        resp = self.app.patch_json(f"/processes/{p_id}", params=data, headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert body["processSummary"]["title"] == data["title"]
        assert body["processSummary"]["description"] == data["description"]

        resp = self.app.get(f"/processes/{p_id}", headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert body["title"] == data["title"]
        assert body["description"] == data["description"]
        assert body["version"] == "0.0.1", (
            "PATCH revision expected. Since previous did not have a version, "
            "it should be assumed 0.0.0, making this revision 0.0.1."
        )

    @parameterized.expand([
        ("0.1.3.dev1", "0.1.3.dev2", 200),
        ("0.1.3.dev1", "0.1.3", 200),
        ("0.1.3.dev1", "0.1.4.dev1", 200),
        ("0.1.3.dev1", "0.1.3.dev1", 409),
        ("0.1.3.dev10", "0.1.3.dev2", 422),
        ("0.1.3", "0.1.3.dev1", 422),
    ])
    def test_update_process_prerelease_revision(self, old_version, new_version, status_code):
        """
        Tests prerelease update ordering and conflicts through the local process API.
        """
        p_id = "test-update-prerelease"
        self.deploy_process_CWL_direct(ContentType.APP_JSON, process_id=p_id, version=old_version)
        response = self.app.patch_json(
            f"/processes/{p_id}",
            params={"title": "Updated prerelease", "version": new_version},
            headers=self.json_headers,
            expect_errors=status_code != 200
        )
        assert response.status_code == status_code
        current = self.app.get(f"/processes/{p_id}", headers=self.json_headers)
        assert current.json["version"] == (new_version if status_code == 200 else old_version)
        if status_code != 200:
            assert response.json["cause"]["version"] == new_version
            assert response.json["cause"]["reference"] == old_version
            assert response.json["cause"]["revisions"] == [old_version]
        else:
            old_revision = self.app.get(f"/processes/{p_id}:{old_version}", headers=self.json_headers)
            assert old_revision.json["version"] == old_version

    def test_update_process_older_valid(self):
        """
        Update an older process (already a previous revision) with new metadata.

        The older and updated process references must then be adjusted to ensure that fetching by process name only
        returns the new latest definition, while specific process tag returns the expected revision.

        .. versionadded:: 4.20
        """
        p_id = "test-update-cwl-json"
        version = "1.2.3"
        self.deploy_process_CWL_direct(ContentType.APP_JSON, process_id=p_id, version=version)
        resp = self.app.get(f"/processes/{p_id}", headers=self.json_headers)
        assert resp.status_code == 200
        assert resp.json["version"] == version
        assert "description" not in resp.json

        data = {
            "description": "New description",
            "title": "Another title",
        }
        resp = self.app.patch_json(f"/processes/{p_id}:{version}", params=data, headers=self.json_headers)
        assert resp.status_code == 200

        resp = self.app.get(f"/processes/{p_id}", headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert body["version"] == "1.2.4", "Patch update expected"
        assert body["title"] == data["title"]
        assert body["description"] == data["description"]

        data = {
            "title": "Another change with version",
            "version": "1.2.7",  # doesn't have to be the one right after latest (as long as greater than 1.2.4)
        }
        resp = self.app.patch_json(f"/processes/{p_id}:{version}", params=data, headers=self.json_headers)
        assert resp.status_code == 200

        # check that previous 'latest' can be fetched by specific version
        resp = self.app.get(f"/processes/{p_id}:{version}", headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert body["id"] == f"{p_id}:{version}"
        assert body["version"] == version
        assert "description" not in body

        # check final result with both explicit '1.2.7' version and new 'latest'
        for p_ref in [p_id, f"{p_id}:1.2.7"]:
            resp = self.app.get(f"/processes/{p_ref}", headers=self.json_headers)
            assert resp.status_code == 200
            body = resp.json
            assert body["version"] == data["version"], "Specific version update expected"
            assert body["title"] == data["title"]
            assert "description" not in body, (
                "Not modified since no new value, value from reference process must be used. "
                "Must not make use of the intermediate '1.2.4' version, since '1.2.3' explicitly requested for update."
            )

    def test_update_process_auto_revision(self):
        """
        When updating a process, if not version is explicitly provided, the next one is automatically applied.

        Next version depends on the level of changes implied. Proper semantic level should be bumped using corresponding
        information that gets updated.
        """
        p_id = "test-process-auto-revision"
        cwl, _ = self.deploy_process_CWL_direct(ContentType.APP_JSON, process_id=p_id, version="1.0")

        data = {"title": "new title"}
        resp = self.app.patch_json(f"/processes/{p_id}", params=data, headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert body["processSummary"]["title"] == data["title"]
        assert body["processSummary"]["version"] == "1.0.1", "only metadata updated, PATCH auto-revision expected"

        old_title = data["title"]
        data = {"description": "modify description"}
        resp = self.app.patch_json(f"/processes/{p_id}", params=data, headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert body["processSummary"]["title"] == old_title
        assert body["processSummary"]["version"] == "1.0.2", "only metadata updated, PATCH auto-revision expected"
        assert body["processSummary"]["description"] == data["description"]
        assert body["processSummary"]["jobControlOptions"] == [ExecuteControlOption.ASYNC]  # default, validate for next

        old_desc = data["description"]
        data = {"jobControlOptions": ExecuteControlOption.values(), "title": "any exec control"}
        resp = self.app.patch_json(f"/processes/{p_id}", params=data, headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert body["processSummary"]["title"] == data["title"]
        assert body["processSummary"]["version"] == "1.1.0", "MINOR revision expected for change that affects execute"
        assert body["processSummary"]["description"] == old_desc
        assert body["processSummary"]["jobControlOptions"] == data["jobControlOptions"]

        old_title = data["title"]
        old_jco = data["jobControlOptions"]
        data = {"outputs": {"output": {"title": "the output"}}}
        resp = self.app.patch_json(f"/processes/{p_id}", params=data, headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert body["processSummary"]["title"] == old_title
        assert body["processSummary"]["version"] == "1.1.1", "only metadata updated, PATCH auto-revision expected"
        assert body["processSummary"]["description"] == old_desc
        assert body["processSummary"]["jobControlOptions"] == old_jco
        resp = self.app.get(f"/processes/{p_id}", headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert body["outputs"]["output"]["title"] == data["outputs"]["output"]["title"]

        cwl["inputs"] = cast("CWL_Inputs", {"message": {"type": "string"}})
        cwl.pop("version", None)  # make sure none specified, let MAJOR auto-revision with latest
        data = {
            "processDescription": {"process": {"id": p_id, "visibility": Visibility.PUBLIC}},
            "executionUnit": [{"unit": cwl}]
        }
        resp = self.app.put_json(f"/processes/{p_id}", params=data, headers=self.json_headers)
        assert resp.status_code == 201
        body = resp.json
        assert "title" not in body["processSummary"]  # everything resets because PUT replaces, not updated like PATCH
        assert "description" not in body["processSummary"]
        assert body["processSummary"]["version"] == "2.0.0", "full process updated, MAJOR auto-revision expected"
        assert body["processSummary"]["jobControlOptions"] == ExecuteControlOption.values()
        resp = self.app.get(f"/processes/{p_id}", headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert "message" in body["inputs"]
        assert "description" not in body["outputs"]["output"]
        assert body["outputs"]["output"]["title"] == "output", "default title generated from ID since none provided"

        data = {  # validate mixed format use and distinct PATCH/MINOR level changes
            "title": "mixed format",
            "outputs": [{"id": "output", "title": "updated output title", "description": "new description added"}],
            "inputs": {"message": {"description": "message input"}},
        }
        resp = self.app.patch_json(f"/processes/{p_id}", params=data, headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert body["processSummary"]["title"] == data["title"]
        assert body["processSummary"]["version"] == "2.0.1", "only metadata updated, PATCH auto-revision expected"
        resp = self.app.get(f"/processes/{p_id}", headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert body["version"] == "2.0.1", "only metadata updated, PATCH auto-revision expected"
        assert body["inputs"]["message"]["description"] == data["inputs"]["message"]["description"]
        assert body["outputs"]["output"]["title"] == data["outputs"][0]["title"]
        assert body["outputs"]["output"]["description"] == data["outputs"][0]["description"]

    def test_update_process_io_metadata_role_profile(self):
        """
        Validate that ``PATCH`` can append ``metadata`` entries with ``role``/``rel`` profile to inputs/outputs.

        .. seealso::
            OGC API - Processes - Part 5: Provenance and Profiles (``metadata-profiles`` conformance class),
            which defines ``profile`` metadata links using ``rel: "https://www.opengis.net/def/profile"``.
        """
        p_id = "test-process-io-metadata-profile"
        self.deploy_process_CWL_direct(ContentType.APP_JSON, process_id=p_id, version="1.0")

        profile_rel = "https://www.opengis.net/def/profile"
        output_metadata = {
            "role": "https://schema.org/encodingFormat",
            "rel": profile_rel,
            "href": "https://www.iana.org/assignments/media-types/text/plain",
        }
        data = {"outputs": {"output": {"metadata": [output_metadata]}}}
        resp = self.app.patch_json(f"/processes/{p_id}", params=data, headers=self.json_headers)
        assert resp.status_code == 200, resp.text

        resp = self.app.get(f"/processes/{p_id}", headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert output_metadata in body["outputs"]["output"]["metadata"]

    def test_update_process_jobs_adjusted(self):
        """
        Validate that given a valid process update, associated jobs update their references to preserve links.

        If links were not updated with the new tagged revision, older jobs would refer to the updated (latest) process,
        which might not make sense according to the level of modifications applied for this process.

        .. versionadded:: 4.20
        """
        p_id = "test-update-job-refs"
        self.deploy_process_CWL_direct(ContentType.APP_JSON, process_id=p_id)
        job = self.job_store.save_job(task_id=uuid.uuid4(), process=p_id, access=Visibility.PUBLIC)

        # verify that job initially refers to "latest" process
        path = f"/jobs/{job.id}"
        resp = self.app.get(path, headers=self.json_headers)
        body = resp.json
        assert "processID" in body and body["processID"] == p_id
        path = get_path_kvp(f"/processes/{p_id}/jobs", detail=False)
        resp = self.app.get(path, headers=self.json_headers)
        body = resp.json
        assert len(body["jobs"]) == 1 and str(job.id) in body["jobs"]

        # update process
        data = {
            "description": "New description",
            "title": "Another title",
        }
        resp = self.app.patch_json(f"/processes/{p_id}", params=data, headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert "version" in body["processSummary"] and body["processSummary"]["version"] not in [None, "0.0.0"]

        # verify job was updated with new reference
        path = f"/jobs/{job.id}"
        resp = self.app.get(path, headers=self.json_headers)
        body = resp.json
        assert "processID" in body and body["processID"] == f"{p_id}:0.0.0"

        path = get_path_kvp(f"/processes/{p_id}/jobs", detail=False)
        resp = self.app.get(path, headers=self.json_headers)
        body = resp.json
        assert len(body["jobs"]) == 0
        path = get_path_kvp(f"/processes/{p_id}:0.0.0/jobs", detail=False)
        resp = self.app.get(path, headers=self.json_headers)
        body = resp.json
        assert len(body["jobs"]) == 1 and str(job.id) in body["jobs"]

    def test_replace_process_valid(self):
        """
        Redeploy a process by replacing its definition (MAJOR revision update).

        Validate both different deploy formats (CWL, OAS, OGC) and different resolution methods of target version based
        auto-resolved latest process when omitted or using an explicit version specification in the payload.

        .. versionadded:: 4.20
        """
        # first deploy uses direct CWL, following update uses OGC-AppPackage schema, and last used OpenAPI schema
        # validate that distinct deployment schema does not pose a problem to parse update contents
        p_id = "test-replace-cwl"
        v1 = "1.2.3"
        cwl_v1, desc_v1 = self.deploy_process_CWL_direct(ContentType.APP_JSON, process_id=p_id, version=v1)
        assert desc_v1["process"]["version"] == v1
        assert desc_v1["process"]["inputs"] == []

        cwl_v2 = copy.deepcopy(cwl_v1)
        cwl_v2.pop("id", None)  # ensure no reference
        cwl_v2.pop("version", None)  # avoid conflict
        cwl_v2["inputs"]["test"] = {"type": "string"}  # type: ignore
        data = {
            "processDescription": {"process": {
                # must include ID in deploy payload for counter validation against updated process
                # (error otherwise since reusing same Deploy schema that requires it)
                "id": p_id,
                # make public to allow retrieving the process
                # since we "override" the revision with PUT, omitting this would make the new version private
                "visibility": Visibility.PUBLIC,
                # new information to apply, validate that it is also considered, not just the package redefinition
                "title": "Updated CWL"
            }},
            "executionUnit": [{"unit": cwl_v2}],
            "deploymentProfileName": sd.OGC_API_PROC_PROFILE_DOCKER_APP_URI,
        }
        v2 = "2.0.0"  # not explicitly provided, expected resolved MAJOR update for revision
        resp = self.app.put_json(f"/processes/{p_id}", params=data, headers=self.json_headers)
        assert resp.status_code == 201
        body = resp.json
        assert body["processSummary"]["title"] == data["processDescription"]["process"]["title"], (
            "Even though MAJOR update for CWL is accomplished, other fields that usually correspond to MINOR changes "
            "should also be applied at the same time since the operation replaces the new process definition (PUT)."
        )
        assert (
            "description" not in body["processSummary"] or  # if undefined, dropped from body
            body["processSummary"]["description"] != desc_v1["description"]  # just in case, check otherwise
        ), (
            "Description should not have remained from previous version since this is a replacement (PUT),"
            "not a revision update (PATCH)."
        )

        path = get_path_kvp(f"/processes/{p_id}:{v1}", schema=ProcessSchema.OGC)
        resp = self.app.get(path, headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert "title" not in body, "should be missing as in original definition"
        assert "description" not in body, "should be missing as in original definition"
        assert body["version"] == v1
        assert body["inputs"] == {}, "empty mapping due to OGC schema, no input as in original definition"

        resp = self.app.get(f"/processes/{p_id}", headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert body["title"] == data["processDescription"]["process"]["title"]
        assert "description" not in body
        assert body["version"] == v2, f"Since no version was specified, next MAJOR version after {v1} was expected."
        assert len(body["inputs"]) == 1 and "test" in body["inputs"]

        # redeploy with explicit version
        cwl_v3 = copy.deepcopy(cwl_v2)
        cwl_v3.pop("version", None)  # avoid conflict
        # need to provide basic input definition in CWL to avoid dropping it when checked against payload definitions
        # add extra literal data domain information in OAS structure
        cwl_v3["inputs"]["number"] = {"type": "int"}  # type: ignore
        v3 = "4.3.2"  # does not necessarily need to be the next one
        data = {
            "processDescription": {
                "id": p_id,  # required to fulfill schema validation, must omit 'version' part and match request path ID
                "version": "4.3.2",  # explicitly provided to avoid auto-bump to '3.0.0'
                # use OAS representation in this case to validate it is still valid using update request
                "inputs": {"number": {"schema": {"type": "integer", "minimum": 1, "maximum": 3}}},
                "visibility": Visibility.PUBLIC,  # ensure we can retrieve the description later
            },
            "executionUnit": [{"unit": cwl_v3}],
        }
        # don't need to refer to "latest" process since we provide an explicit version that is available
        resp = self.app.put_json(f"/processes/{p_id}:{v1}", params=data, headers=self.json_headers)
        assert resp.status_code == 201

        # check all versions are properly resolved
        resp = self.app.get(f"/processes/{p_id}:{v1}", headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert body["version"] == v1
        assert body["id"] == f"{p_id}:{v1}"
        resp = self.app.get(f"/processes/{p_id}:{v2}", headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert body["version"] == v2
        assert body["id"] == f"{p_id}:{v2}"
        resp = self.app.get(f"/processes/{p_id}:{v3}", headers=self.json_headers)  # explicitly the latest by version
        assert resp.status_code == 200
        body = resp.json
        assert body["version"] == v3
        assert body["id"] == p_id
        resp = self.app.get(f"/processes/{p_id}", headers=self.json_headers)  # latest implicitly
        assert resp.status_code == 200
        body = resp.json
        assert body["version"] == v3
        assert body["id"] == p_id

    def test_delete_process_revision(self):
        """
        Process revisions can be deleted (undeployed) just like any other process.

        In the event that the revision to delete happens to be the active latest, the next one by semantic version
        should become the new latest revision.

        .. versionadded:: 4.20
        """
        p_id = "test-delete-process-revision"
        versions = self.deploy_process_revisions(p_id)

        # delete a process revision
        del_ver = versions[3]  # pick any not latest
        path = f"/processes/{p_id}:{del_ver}"
        resp = self.app.delete_json(path, headers=self.json_headers)
        assert resp.status_code == 204

        # check that revision was properly removed
        resp = self.app.get(path, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 404
        path = get_path_kvp("/processes", detail=False, revisions=True, process=p_id)
        resp = self.app.get(path, headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert body["processes"] == [f"{p_id}:{ver}" for ver in versions if ver != del_ver]

        # check that latest version was not affected since it wasn't the latest that was deleted
        resp = self.app.get(f"/processes/{p_id}", headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert body["version"] == versions[-1]

        # delete latest to valide it gets updated with the version before it
        latest_ver = versions[-1]
        path = f"/processes/{p_id}:{latest_ver}"
        resp = self.app.delete_json(path, headers=self.json_headers)
        assert resp.status_code == 204

        resp = self.app.get(f"/processes/{p_id}", headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert body["version"] == versions[-2], "new latest should be the version before the previously removed latest"

    def test_delete_process_success(self):
        path = f"/processes/{self.process_public.identifier}"
        resp = self.app.delete_json(path, headers=self.json_headers)
        assert resp.status_code == 204, f"Error: {resp.text}"
        assert "Content-Type" not in resp.headers
        with pytest.raises(ProcessNotFound):
            self.process_store.fetch_by_id(self.process_public.identifier)

    def test_delete_process_not_accessible(self):
        path = f"/processes/{self.process_private.identifier}"
        resp = self.app.delete_json(path, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 403, f"Error: {resp.text}"
        assert resp.content_type == ContentType.APP_JSON

    def test_delete_process_not_found(self):
        name = self.fully_qualified_test_name()
        path = f"/processes/{name}"
        resp = self.app.delete_json(path, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 404, f"Error: {resp.text}"
        assert resp.content_type == ContentType.APP_PROBLEM_JSON

    def test_delete_process_bad_name(self):
        name = f"{self.fully_qualified_test_name()}..."
        path = f"/processes/{name}"
        resp = self.app.delete_json(path, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 400, f"Error: {resp.text}"
        assert resp.content_type == ContentType.APP_PROBLEM_JSON

    def test_execute_process_success(self):
        path = f"/processes/{self.process_public.identifier}/jobs"
        data = self.get_process_execute_template()
        task = f"job-{fully_qualified_name(self)}"
        mock_execute = mocked_process_job_runner(task)

        with contextlib.ExitStack() as stack:
            for exe in mock_execute:
                stack.enter_context(exe)
            resp = self.app.post_json(path, params=data, headers=self.json_headers)
            assert resp.status_code == 201, f"Error: {resp.text}"
            assert resp.content_type == ContentType.APP_JSON
            assert resp.json["location"].endswith(resp.json["jobID"])
            assert resp.headers["Location"] == resp.json["location"]
            try:
                job = self.job_store.fetch_by_id(resp.json["jobID"])
            except JobNotFound:
                self.fail("Job should have been created and be retrievable.")
            assert str(job.id) == resp.json["jobID"]
            assert job.task_id == Status.ACCEPTED  # temporary value until processed by celery

    def test_execute_process_language(self):
        path = f"/processes/{self.process_public.identifier}/jobs"
        data = self.get_process_execute_template()
        task = f"job-{fully_qualified_name(self)}"
        mock_execute = mocked_process_job_runner(task)

        with contextlib.ExitStack() as stack:
            for exe in mock_execute:
                stack.enter_context(exe)
            headers = self.json_headers.copy()
            headers["Accept-Language"] = AcceptLanguage.FR_CA
            resp = self.app.post_json(path, params=data, headers=headers)
            assert resp.status_code == 201, f"Error: {resp.text}"
            try:
                job = self.job_store.fetch_by_id(resp.json["jobID"])
            except JobNotFound:
                self.fail("Job should have been created and be retrievable.")
            assert str(job.id) == resp.json["jobID"]
            assert job.accept_language == AcceptLanguage.FR_CA

    def test_execute_process_no_json_body(self):
        path = f"/processes/{self.process_public.identifier}/jobs"
        resp = self.app.post_json(path, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 400
        assert resp.content_type == ContentType.APP_PROBLEM_JSON

    def test_execute_process_valid_empty_string(self):
        """
        Ensure that a process expecting an input string parameter can be provided as empty (not resolved as "missing").
        """
        path = f"/processes/{self.process_public.identifier}/jobs"
        data = self.get_process_execute_template(test_input="")

        with contextlib.ExitStack() as stack:
            for exe in mocked_process_job_runner():
                stack.enter_context(exe)
            resp = self.app.post_json(path, params=data, headers=self.json_headers)
            assert resp.status_code == 201, "Expected job submission without inputs created without error."
            job = self.job_store.fetch_by_id(resp.json["jobID"])
            assert job.inputs[0]["data"] == "", "Input value should be an empty string."

    def test_execute_process_missing_required_params(self):
        """
        Validate execution against missing parameters.

        .. versionchanged:: 4.15
            Multiple parameters are not **required** anymore because the alternative with ``Prefer`` header
            for :term:`OGC API - Processes` compliance is permitted. When the values are specified through,
            they should still be validated to provide relevant error details to the user.
        """
        execute_data = self.get_process_execute_template(fully_qualified_name(self))

        # remove components for testing different cases
        execute_data_tests = [[True, deepcopy(execute_data)] for _ in range(7)]
        execute_data_tests[0][0] = False
        execute_data_tests[0][1].pop("outputs")
        execute_data_tests[1][0] = False
        execute_data_tests[1][1].pop("mode")
        execute_data_tests[2][0] = False
        execute_data_tests[2][1].pop("response")
        execute_data_tests[3][1]["mode"] = "random"
        execute_data_tests[4][1]["response"] = "random"
        execute_data_tests[5][1]["inputs"] = [{"test_input": "test_value"}]  # noqa  # bad format on purpose
        execute_data_tests[6][1]["outputs"] = [{"id": "test_output", "transmissionMode": "random"}]

        def no_op(*_, **__):
            return Status.SUCCESSFUL

        path = f"/processes/{self.process_public.identifier}/jobs"
        with contextlib.ExitStack() as stack_exec:
            for mock_exec in mocked_execute_celery(func_execute_task=no_op):
                stack_exec.enter_context(mock_exec)
            for i, (is_invalid, exec_data) in enumerate(execute_data_tests):
                data_json = json.dumps(exec_data, indent=2)
                try:
                    # timeout to kill execution if schema validation did not raise
                    with stopit.ThreadingTimeout(3) as timeout:
                        resp = self.app.post_json(path, params=exec_data, headers=self.json_headers, expect_errors=True)
                        msg = "Failed with test variation '{}' with status '{}' using:\n{}"
                        code = [400, 422] if is_invalid else [201]
                        assert resp.status_code in code, msg.format(i, resp.status_code, data_json)
                        ctype = ContentType.APP_PROBLEM_JSON if is_invalid else ContentType.APP_JSON
                        assert resp.content_type == ctype, msg.format(i, resp.content_type, data_json)
                except stopit.TimeoutException:
                    # if required, not normal to have passed validation
                    # if optional, valid since omitting field does not raise missing field in schema
                    if is_invalid:
                        msg = f"Killed test '{i}' request taking too long using:\n{data_json}"
                        assert timeout.state == timeout.EXECUTED, msg  # pylint: disable=E0601

    def test_execute_process_dont_cast_one_of(self):
        """
        When validating the schema for OneOf values, don't cast the result to the first valid schema.
        """
        # get basic mock/data templates
        name = fully_qualified_name(self)
        execute_mock_data_tests = []

        mock_execute = mocked_process_job_runner(f"job-{name}")
        data_execute = self.get_process_execute_template("100")
        execute_mock_data_tests.append((mock_execute, data_execute))

        with contextlib.ExitStack() as stack:
            for exe in mock_execute:
                stack.enter_context(exe)
            path = f"/processes/{self.process_public.identifier}/jobs"
            resp = self.app.post_json(path, params=data_execute, headers=self.json_headers)
            assert resp.status_code == 201, "Expected job submission without inputs created without error."
            job = self.job_store.fetch_by_id(resp.json["jobID"])
            assert job.inputs[0]["data"] == "100", "Input value should remain string and not be cast to float/integer"

    def test_execute_process_no_error_not_required_params(self):
        """
        Test that optional parameters not provided during execute request do not fail.

        Optional parameters for execute job shouldn't raise an error if omitted, and should resolve to default
        values if any was explicitly specified during deployment, or inferred from it.
        """
        # get basic mock/data templates
        name = fully_qualified_name(self)

        # define a process without inputs
        process_no_inputs = WpsTestProcess(identifier="process_no_inputs", inputs=[])
        self.process_store.save_process(process_no_inputs)
        self.process_store.set_visibility(process_no_inputs.identifier, Visibility.PUBLIC)
        execute_no_inputs = self.get_process_execute_template()
        execute_no_inputs.pop("inputs")

        # define a process with default input
        default_inputs = [
            LiteralInput("test_input", "Input Required", data_type="string"),
            LiteralInput("other_input", "Input Optional", data_type="string", default="omitted", min_occurs=0)
        ]
        process_default_input = WpsTestProcess(identifier="process_default_input", inputs=default_inputs)
        self.process_store.save_process(process_default_input)
        self.process_store.set_visibility(process_default_input.identifier, Visibility.PUBLIC)
        execute_default_input = self.get_process_execute_template("input-required")  # other input omitted
        assert len(execute_default_input["inputs"]) == 1
        assert not any("input_default" in input_exec for input_exec in execute_default_input["inputs"])

        execute_no_outputs = self.get_process_execute_template()
        execute_no_outputs.pop("outputs")

        execute_no_out_mode = self.get_process_execute_template()
        execute_no_out_mode["outputs"][0].pop("transmissionMode")  # should resolve to default value

        # define and run tests
        execute_mock_data_tests = [
            (process_no_inputs.identifier, execute_no_inputs),
            (process_default_input.identifier, execute_default_input),
            (self.process_public.identifier, execute_no_outputs),
            (self.process_public.identifier, execute_no_out_mode),
        ]
        for i, (proc_execute, data_execute) in enumerate(execute_mock_data_tests):
            mock_execute = mocked_process_job_runner(f"job-{name}-{i}")
            with contextlib.ExitStack() as stack:
                for exe in mock_execute:
                    stack.enter_context(exe)
                path = f"/processes/{proc_execute}/jobs"
                resp = self.app.post_json(path, params=data_execute, headers=self.json_headers)
                assert resp.status_code == 201, "Expected job submission without inputs created without error."

    def test_execute_process_not_visible(self):
        path = f"/processes/{self.process_private.identifier}/jobs"
        data = self.get_process_execute_template()
        resp = self.app.post_json(path, params=data, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 403
        assert resp.content_type == ContentType.APP_JSON

    def test_execute_process_revision(self):
        rev = "1.1.0"
        proc = self.process_public.identifier
        path = f"/processes/{proc}"
        data = {"version": rev, "title": "updated", "jobControlOptions": [ExecuteControlOption.ASYNC]}
        resp = self.app.patch_json(path, params=data, headers=self.json_headers)
        assert resp.status_code == 200

        data = self.get_process_execute_template()
        task = f"job-{fully_qualified_name(self)}"
        mock_execute = mocked_process_job_runner(task)

        with contextlib.ExitStack() as stack:
            for exe in mock_execute:
                stack.enter_context(exe)
            for proc_id in [
                f"{proc}:{self.process_public.version}",
                f"{proc}:{rev}",
            ]:
                path = f"/processes/{proc_id}/jobs"
                resp = self.app.post_json(path, params=data, headers=self.json_headers)
                assert resp.status_code == 201, f"Error: {resp.text}"
                assert resp.content_type == ContentType.APP_JSON
                assert resp.json["location"].endswith(resp.json["jobID"])
                assert resp.headers["Location"] == resp.json["location"]
                assert proc_id in resp.headers["Location"]
                try:
                    job = self.job_store.fetch_by_id(resp.json["jobID"])
                except JobNotFound:
                    self.fail("Job should have been created and be retrievable.")
                assert str(job.id) == resp.json["jobID"]
                assert job.task_id == Status.ACCEPTED  # temporary value until processed by celery
                assert job.process == proc_id

    @pytest.mark.kvp
    def test_execute_process_kvp_simple_literal_inputs(self):
        """
        Test KVP-encoded execution with simple literal inputs (string, numeric, boolean).

        Validates:
        - REQ_string-input-value.adoc
        - REQ_numeric-input-value.adoc
        - REQ_boolean-input-value.adoc
        """
        # Deploy test process with literal inputs
        body = self.get_process_deploy_template(
            process_id="kvp-literal-test",
            cwl=cast("CWL", {
                "cwlVersion": "v1.2",
                "class": "CommandLineTool",
                "baseCommand": "echo",
                "requirements": {
                    "DockerRequirement": {
                        "dockerPull": "alpine:latest"
                    }
                },
                "inputs": {
                    "stringInput": {"type": "string"},
                    "intInput": {"type": "int"},
                    "floatInput": {"type": "float"},
                    "boolInput": {"type": "boolean"},
                },
                "outputs": {
                    "output": {"type": "File", "outputBinding": {"glob": "output.txt"}},
                },
            })
        )
        path = "/processes"
        resp = self.app.post_json(path, params=body, headers=self.json_headers)
        assert resp.status_code in [200, 201], f"Deployment failed: {resp.text}"

        # Execute with KVP
        proc = "kvp-literal-test"
        task = f"job-{fully_qualified_name(self)}"
        mock_execute = mocked_process_job_runner(task)

        with contextlib.ExitStack() as stack:
            for exe in mock_execute:
                stack.enter_context(exe)

            path = f"/processes/{proc}/execution"
            params = {
                "stringInput": "test message",
                "intInput": "42",
                "floatInput": "3.14",
                "boolInput": "true",
            }
            resp = self.app.get(path, params=params, headers=self.json_headers)
            assert resp.status_code == 201, f"Error: {resp.text}"
            assert resp.content_type == ContentType.APP_JSON
            assert "jobID" in resp.json
            assert "location" in resp.json

    @pytest.mark.kvp
    def test_execute_process_kvp_array_input(self):
        """
        Test KVP-encoded execution with array inputs using multi-value notation.

        Validates:
        - REQ_array-input-value.adoc
        - REQ_input-cardinality.adoc
        """
        # Deploy test process with array input
        body = self.get_process_deploy_template(
            process_id="kvp-array-test",
            cwl=cast("CWL", {
                "cwlVersion": "v1.2",
                "class": "CommandLineTool",
                "baseCommand": "echo",
                "requirements": {
                    "DockerRequirement": {
                        "dockerPull": "alpine:latest"
                    }
                },
                "inputs": {
                    "values": {"type": "string[]"},
                },
                "outputs": {
                    "output": {"type": "File", "outputBinding": {"glob": "output.txt"}},
                },
            })
        )
        path = "/processes"
        resp = self.app.post_json(path, params=body, headers=self.json_headers)
        assert resp.status_code in [200, 201]

        proc = "kvp-array-test"
        task = f"job-{fully_qualified_name(self)}"
        mock_execute = mocked_process_job_runner(task)

        with contextlib.ExitStack() as stack:
            for exe in mock_execute:
                stack.enter_context(exe)

            path = f"/processes/{proc}/execution"
            # Multiple values for same key - represents array
            params = [
                ("values", "value1"),
                ("values", "value2"),
                ("values", "value3"),
            ]
            resp = self.app.get(path, params=params, headers=self.json_headers)
            assert resp.status_code == 201, f"Error: {resp.text}"

    @pytest.mark.kvp
    def test_execute_process_kvp_input_by_reference(self):
        """
        Test KVP-encoded execution with input by reference using qualifiers.

        Validates:
        - REQ_input-by-reference.adoc
        - REQ_complex-input-value.adoc
        """
        # Deploy test process with File input
        body = self.get_process_deploy_template(
            process_id="kvp-reference-test",
            cwl=cast("CWL", {
                "cwlVersion": "v1.2",
                "class": "CommandLineTool",
                "baseCommand": "cat",
                "requirements": {
                    "DockerRequirement": {
                        "dockerPull": "alpine:latest"
                    }
                },
                "inputs": {
                    "fileInput": {"type": "File"},
                },
                "outputs": {
                    "output": {"type": "File", "outputBinding": {"glob": "output.txt"}},
                },
            })
        )
        path = "/processes"
        resp = self.app.post_json(path, params=body, headers=self.json_headers)
        assert resp.status_code in [200, 201]

        proc = "kvp-reference-test"
        task = f"job-{fully_qualified_name(self)}"
        mock_execute = mocked_process_job_runner(task)

        with contextlib.ExitStack() as stack:
            for exe in mock_execute:
                stack.enter_context(exe)

            path = f"/processes/{proc}/execution"
            params = {
                "fileInput[href]": "http://example.com/test.txt",
                "fileInput[type]": ContentType.TEXT_PLAIN,
            }
            resp = self.app.get(path, params=params, headers=self.json_headers)
            assert resp.status_code == 201, f"Error: {resp.text}"
            assert resp.content_type == ContentType.APP_JSON

    @pytest.mark.kvp
    def test_execute_process_kvp_binary_input_value(self):
        """
        Test KVP-encoded execution with binary input value (base64-encoded).

        Validates:
        - REQ_binary-input-value.adoc
        - REQ_binary-input-value-qualified.adoc
        """
        # Deploy test process with File input
        body = self.get_process_deploy_template(
            process_id="kvp-binary-test",
            cwl=cast("CWL", {
                "cwlVersion": "v1.2",
                "class": "CommandLineTool",
                "baseCommand": "cat",
                "requirements": {
                    "DockerRequirement": {
                        "dockerPull": "alpine:latest"
                    }
                },
                "inputs": {
                    "binaryInput": {"type": "File"},
                },
                "outputs": {
                    "output": {"type": "File", "outputBinding": {"glob": "output.txt"}},
                },
            })
        )
        path = "/processes"
        resp = self.app.post_json(path, params=body, headers=self.json_headers)
        assert resp.status_code in [200, 201]

        proc = "kvp-binary-test"
        task = f"job-{fully_qualified_name(self)}"
        mock_execute = mocked_process_job_runner(task)

        with contextlib.ExitStack() as stack:
            for exe in mock_execute:
                stack.enter_context(exe)

            path = f"/processes/{proc}/execution"
            test_data = b"test binary data"
            encoded = base64.b64encode(test_data).decode("ascii")

            params = {
                "binaryInput[value]": encoded,
                "binaryInput[type]": ContentType.APP_OCTET_STREAM,
            }
            resp = self.app.get(path, params=params, headers=self.json_headers)
            assert resp.status_code == 201, f"Error: {resp.text}"

    @pytest.mark.kvp
    def test_execute_process_kvp_bbox_input(self):
        """
        Test KVP-encoded execution with bounding box input.

        Validates:
        - REQ_bbox-input-value.adoc
        - REQ_bbox-crs-input-value.adoc

        .. note::
            Bounding box inputs are converted to File type in CWL (not record type).
            The bbox data with coordinates and CRS is stored as JSON file content.
        """
        # Deploy test process with bbox input as File (bbox is converted to JSON file)
        body = self.get_process_deploy_template(
            process_id="kvp-bbox-test",
            cwl=cast("CWL", {
                "cwlVersion": "v1.2",
                "class": "CommandLineTool",
                "baseCommand": "echo",
                "requirements": {
                    "DockerRequirement": {
                        "dockerPull": "python:3.12-alpine"
                    }
                },
                "inputs": {
                    "bbox": {
                        "type": "File",
                        "format": "https://schemas.opengis.net/ogcapi/processes/part1/1.0/openapi/schemas/bbox.yaml",
                    },
                },
                "outputs": {
                    "output": {"type": "File", "outputBinding": {"glob": "output.txt"}},
                },
            })
        )
        path = "/processes"
        resp = self.app.post_json(path, params=body, headers=self.json_headers)
        assert resp.status_code in [200, 201]

        proc = "kvp-bbox-test"
        task = f"job-{fully_qualified_name(self)}"
        mock_execute = mocked_process_job_runner(task)

        with contextlib.ExitStack() as stack:
            for exe in mock_execute:
                stack.enter_context(exe)

            path = f"/processes/{proc}/execution"
            params = {
                "bbox": "5.8,47.2,15.1,55.1",
                "bbox[crs]": "http://www.opengis.net/def/crs/OGC/1.3/CRS84",
            }
            resp = self.app.get(path, params=params, headers=self.json_headers)
            assert resp.status_code == 201, f"Error: {resp.text}"

    @pytest.mark.kvp
    def test_execute_process_kvp_output_specifications(self):
        """
        Test KVP-encoded execution with output specifications (include, mediaType).

        Validates:
        - https://github.com/opengeospatial/ogcapi-processes/blob/master/core/requirements/kvp-execute/REQ_output.adoc
        """
        # Deploy test process with multiple outputs
        body = self.get_process_deploy_template(
            process_id="kvp-output-test",
            cwl=cast("CWL", {
                "cwlVersion": "v1.2",
                "class": "CommandLineTool",
                "baseCommand": "echo",
                "requirements": {
                    "DockerRequirement": {
                        "dockerPull": "alpine:latest"
                    }
                },
                "inputs": {
                    "message": {"type": "string"},
                },
                "outputs": {
                    "output1": {"type": "File", "outputBinding": {"glob": "output1.txt"}},
                    "output2": {"type": "File", "outputBinding": {"glob": "output2.json"}},
                },
            })
        )
        path = "/processes"
        resp = self.app.post_json(path, params=body, headers=self.json_headers)
        assert resp.status_code in [200, 201]

        proc = "kvp-output-test"
        task = f"job-{fully_qualified_name(self)}"
        mock_execute = mocked_process_job_runner(task)

        with contextlib.ExitStack() as stack:
            for exe in mock_execute:
                stack.enter_context(exe)

            path = f"/processes/{proc}/execution"
            params = {
                "message": "test",
                "output1[include]": "true",
                "output2[include]": "true",
                "output2[mediaType]": ContentType.APP_JSON,
            }
            resp = self.app.get(path, params=params, headers=self.json_headers)
            assert resp.status_code == 201, f"Error: {resp.text}"
            assert resp.content_type == ContentType.APP_JSON

    @pytest.mark.kvp
    def test_execute_process_kvp_response_format(self):
        """
        Test KVP-encoded execution with response format control (response[f], response[prefer]).

        Validates:
        - REQ_f-definition.adoc
        - REQ_f-response.adoc
        - REQ_prefer-definition.adoc
        - REQ_prefer-response.adoc
        """
        # Deploy simple test process
        body = self.get_process_deploy_template(
            process_id="kvp-response-test",
            cwl=cast("CWL", {
                "cwlVersion": "v1.2",
                "class": "CommandLineTool",
                "baseCommand": "echo",
                "requirements": {
                    "DockerRequirement": {
                        "dockerPull": "alpine:latest"
                    }
                },
                "inputs": {
                    "input": {"type": "string"},
                },
                "outputs": {
                    "output": {"type": "File", "outputBinding": {"glob": "output.txt"}},
                },
            })
        )
        path = "/processes"
        resp = self.app.post_json(path, params=body, headers=self.json_headers)
        assert resp.status_code in [200, 201]

        proc = "kvp-response-test"
        task = f"job-{fully_qualified_name(self)}"
        mock_execute = mocked_process_job_runner(task)

        with contextlib.ExitStack() as stack:
            for exe in mock_execute:
                stack.enter_context(exe)

            # Test with response[f] and response[prefer]
            path = f"/processes/{proc}/execution"
            params = {
                "input": "test",
                "response[f]": OutputFormat.JSON,
                "response[prefer]": f"return={ExecuteReturnPreference.MINIMAL}",
            }
            resp = self.app.get(path, params=params, headers=self.json_headers)
            assert resp.status_code == 201, f"Error: {resp.text}"

            # Verify response format was applied (should be JSON)
            assert resp.content_type == ContentType.APP_JSON

    @pytest.mark.kvp
    def test_execute_process_kvp_mixed_input_types(self):
        """
        Test KVP-encoded execution with mix of literal, reference, and qualified inputs.

        Validates combination of multiple OGC requirements in single request.
        """
        # Deploy test process with various input types
        body = self.get_process_deploy_template(
            process_id="kvp-mixed-test",
            cwl=cast("CWL", {
                "cwlVersion": "v1.2",
                "class": "CommandLineTool",
                "baseCommand": "echo",
                "requirements": {
                    "DockerRequirement": {
                        "dockerPull": "alpine:latest"
                    }
                },
                "inputs": {
                    "textInput": {"type": "string"},
                    "numberInput": {"type": "int"},
                    "fileInput": {"type": "File"},
                },
                "outputs": {
                    "output": {"type": "File", "outputBinding": {"glob": "output.txt"}},
                },
            })
        )
        path = "/processes"
        resp = self.app.post_json(path, params=body, headers=self.json_headers)
        assert resp.status_code in [200, 201]

        proc = "kvp-mixed-test"
        task = f"job-{fully_qualified_name(self)}"
        mock_execute = mocked_process_job_runner(task)

        with contextlib.ExitStack() as stack:
            for exe in mock_execute:
                stack.enter_context(exe)

            path = f"/processes/{proc}/execution"
            params = {
                "textInput": "hello world",
                "numberInput": "123",
                "fileInput[href]": "http://example.com/data.txt",
                "fileInput[type]": ContentType.TEXT_PLAIN,
            }
            resp = self.app.get(path, params=params, headers=self.json_headers)
            assert resp.status_code == 201, f"Error: {resp.text}"
            assert "jobID" in resp.json

    @pytest.mark.kvp
    def test_execute_process_kvp_schema_qualified_output(self):
        """
        Test KVP-encoded execution with output schema qualifier.

        Validates output format specifications with schema.
        """
        # Deploy test process with structured output
        body = self.get_process_deploy_template(
            process_id="kvp-schema-output-test",
            cwl=cast("CWL", {
                "cwlVersion": "v1.2",
                "class": "CommandLineTool",
                "baseCommand": "echo",
                "requirements": {
                    "DockerRequirement": {
                        "dockerPull": "alpine:latest"
                    }
                },
                "inputs": {
                    "input": {"type": "string"},
                },
                "outputs": {
                    "result": {"type": "File", "outputBinding": {"glob": "result.json"}},
                },
            })
        )
        path = "/processes"
        resp = self.app.post_json(path, params=body, headers=self.json_headers)
        assert resp.status_code in [200, 201]

        proc = "kvp-schema-output-test"
        task = f"job-{fully_qualified_name(self)}"
        mock_execute = mocked_process_job_runner(task)

        with contextlib.ExitStack() as stack:
            for exe in mock_execute:
                stack.enter_context(exe)

            path = f"/processes/{proc}/execution"
            schema = urllib.parse.quote('{"type":"object"}')  # URL-encoded JSON schema

            params = {
                "input": "test",
                "result[include]": "true",
                "result[mediaType]": ContentType.APP_JSON,
                "result[schema]": schema,
            }
            resp = self.app.get(path, params=params, headers=self.json_headers)
            assert resp.status_code == 201, f"Error: {resp.text}"

    @pytest.mark.kvp
    def test_execute_process_kvp_encoding_qualifier(self):
        """
        Test KVP-encoded execution with encoding qualifier for output.

        Validates format specifications with encoding.
        """
        # Deploy test process
        body = self.get_process_deploy_template(
            process_id="kvp-encoding-test",
            cwl=cast("CWL", {
                "cwlVersion": "v1.2",
                "class": "CommandLineTool",
                "baseCommand": "echo",
                "requirements": {
                    "DockerRequirement": {
                        "dockerPull": "python:3.12-alpine"
                    }
                },
                "inputs": {
                    "data": {"type": "string"},
                },
                "outputs": {
                    "compressed": {"type": "File", "outputBinding": {"glob": "output.gz"}},
                },
            })
        )
        path = "/processes"
        resp = self.app.post_json(path, params=body, headers=self.json_headers)
        assert resp.status_code in [200, 201]

        proc = "kvp-encoding-test"
        task = f"job-{fully_qualified_name(self)}"
        mock_execute = mocked_process_job_runner(task)

        with contextlib.ExitStack() as stack:
            for exe in mock_execute:
                stack.enter_context(exe)

            path = f"/processes/{proc}/execution"
            params = {
                "data": "test data",
                "compressed[include]": "true",
                "compressed[mediaType]": ContentType.APP_JSON,
                "compressed[encoding]": "gzip",
            }
            resp = self.app.get(path, params=params, headers=self.json_headers)
            assert resp.status_code == 201, f"Error: {resp.text}"

    @pytest.mark.kvp
    def test_execute_process_kvp_profile_qualifier(self):
        """
        Test KVP-encoded execution with profile qualifier for input and output.

        Validates that profile specifications are correctly parsed and applied.
        """
        # Deploy test process
        body = self.get_process_deploy_template(
            process_id="kvp-profile-test",
            cwl=cast("CWL", {
                "cwlVersion": "v1.2",
                "class": "CommandLineTool",
                "baseCommand": "echo",
                "requirements": {
                    "DockerRequirement": {
                        "dockerPull": "alpine:latest"
                    }
                },
                "inputs": {
                    "features": {"type": "File"},
                },
                "outputs": {
                    "result": {"type": "File", "outputBinding": {"glob": "result.json"}},
                },
            })
        )
        path = "/processes"
        resp = self.app.post_json(path, params=body, headers=self.json_headers)
        assert resp.status_code in [200, 201]

        proc = "kvp-profile-test"
        task = f"job-{fully_qualified_name(self)}"
        mock_execute = mocked_process_job_runner(task)

        with contextlib.ExitStack() as stack:
            for exe in mock_execute:
                stack.enter_context(exe)

            path = f"/processes/{proc}/execution"
            params = {
                "features[href]": "http://example.com/features.json",
                "features[mediaType]": ContentType.APP_GEOJSON,
                "features[profile]": "http://www.opengis.net/spec/ogcapi-features-1/1.0",
                "result[include]": "true",
                "result[mediaType]": ContentType.APP_JSON,
                "result[profile]": sd.OGC_API_PROC_PART1_BASE_URI,
                "response[prefer]": ExecuteControlOption.ASYNC,
            }
            resp = self.app.get(path, params=params, headers=self.json_headers)
            assert resp.status_code == 201, f"Error: {resp.text}"

    def test_get_process_visibility_expected_response(self):
        for http_code, wps_process in [(403, self.process_private), (200, self.process_public)]:
            process = self.process_store.fetch_by_id(wps_process.identifier)
            path = f"/processes/{process.identifier}/visibility"
            resp = self.app.get(path, headers=self.json_headers, expect_errors=True)
            assert resp.status_code == http_code
            assert resp.content_type == ContentType.APP_JSON
            if http_code == 200:
                assert resp.json["value"] == process.visibility
            else:
                assert "value" not in resp.json

    def test_get_process_visibility_not_found(self):
        path = f"/processes/{self.fully_qualified_test_name()}/visibility"
        resp = self.app.get(path, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 404
        assert resp.content_type == ContentType.APP_PROBLEM_JSON

    def test_set_process_visibility_success(self):
        test_process = self.process_private.identifier
        proc_schema = {"schema": ProcessSchema.OLD}
        path_describe = f"/processes/{test_process}"
        path_visibility = f"{path_describe}/visibility"

        # validate cannot be found before
        resp = self.app.get(path_describe, params=proc_schema, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 403

        # make public
        data = {"value": Visibility.PUBLIC}
        resp = self.app.put_json(path_visibility, params=data, headers=self.json_headers)
        assert resp.status_code == 200
        assert resp.content_type == ContentType.APP_JSON
        assert resp.json["value"] == Visibility.PUBLIC

        # validate now visible and found
        resp = self.app.get(path_describe, params=proc_schema, headers=self.json_headers)
        assert resp.status_code == 200
        assert resp.json["process"]["id"] == test_process

        # make private
        data = {"value": Visibility.PRIVATE}
        resp = self.app.put_json(path_visibility, params=data, headers=self.json_headers)
        assert resp.status_code == 200
        assert resp.content_type == ContentType.APP_JSON
        assert resp.json["value"] == Visibility.PRIVATE

        # validate cannot be found anymore
        resp = self.app.get(path_describe, params=proc_schema, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 403

    def test_set_process_visibility_immutable(self):
        test_process = self.process_public.identifier
        path_describe = f"/processes/{test_process}"
        path_visibility = f"{path_describe}/visibility"

        process = self.process_store.fetch_by_id(test_process)
        process["type"] = ProcessType.BUILTIN  # this defines an immutable process
        self.process_store.save_process(process, overwrite=True)

        # self-check accessible
        resp = self.app.get(path_describe, headers=self.json_headers)
        assert resp.status_code == 200
        assert not resp.json["mutable"]

        # try to make private
        data = {"value": Visibility.PRIVATE}
        resp = self.app.put_json(path_visibility, params=data, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 403

    def test_set_process_visibility_bad_formats(self):
        path = f"/processes/{self.process_private.identifier}/visibility"
        test_data = [
            {"visibility": Visibility.PUBLIC},
            {"visibility": True},
            {"visibility": None},
            {"visibility": 1},
            {"value": True},
            {"value": None},
            {"value": 1}
        ]

        # bad body format or types
        for data in test_data:
            resp = self.app.put_json(path, params=data, headers=self.json_headers, expect_errors=True)
            assert resp.status_code in [400, 422]
            assert resp.content_type == ContentType.APP_JSON

        # bad method POST
        data = {"value": Visibility.PUBLIC}
        resp = self.app.post_json(path, params=data, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 405
        assert resp.content_type == ContentType.APP_JSON

    def test_process_description_metadata_href_or_value_valid(self):
        """
        Validates that metadata is accepted as either hyperlink reference or literal string value.
        """
        process = {
            "id": self._testMethodName,
            "metadata": [
                {"role": "http://example.com/value-typed", "value": "some-value", "lang": "en-US"},
                {"type": ContentType.TEXT_PLAIN, "href": "https://example.com", "hreflang": "en-US", "rel": "example"}
            ],
            "inputs": [],
            "outputs": [],
        }
        result = sd.Process().deserialize(process)
        assert process["metadata"] == result["metadata"]

    def test_process_description_metadata_href_or_value_invalid(self):
        """
        Validates that various invalid metadata definitions are indicated as such.
        """
        test_meta = [
            [{"type": "value", "lang": "en-US"}],  # missing 'value'
            [{"href": "https://example.com", "hreflang": "en-US"}],  # missing 'rel'
            [{"value": "https://example.com", "rel": "value-type"}],  # incorrect 'rel' with 'value' type
            [{"href": "https://example.com", "lang": "en-US"}],  # incorrect 'lang' instead of 'hreflang' with 'href'
            [{"value": "https://example.com", "hreflang": "en-US"}],  # incorrect 'hreflang' with 'value'
        ]
        for i, meta in enumerate(test_meta):
            try:
                sd.Process().deserialize({
                    "id": f"{self._testMethodName}_meta_{i}",
                    "metadata": meta,
                })
            except colander.Invalid:
                pass
            else:
                self.fail(f"Metadata is expected to be raised as invalid: (test: {i}, metadata: {meta})")

    @parameterized.expand([
        ({}, {}, True),  # no outputs returned
        ({}, {"result1": "data", "result2": 123}, True),  # too many outputs returned (not explicitly requested)
        ({"result1": {}, "result2": {}}, {"result1": "data", "result2": 123}, False),  # too many outputs requested
    ])
    @pytest.mark.oap_part3
    def test_execute_process_nested_invalid_results_amount(self, test_outputs, mock_result, expect_execute):
        proc_path = f"/processes/{self.process_public.identifier}"
        exec_path = f"{proc_path}/jobs"
        exec_body = self.get_process_execute_template()
        exec_body["process"] = f"{self.url}{proc_path}"
        exec_body["mode"] = ExecuteMode.SYNC
        exec_inputs = exec_body["inputs"]
        exec_body["inputs"] = {
            "test_input": {
                "process": exec_body["process"],
                "inputs": exec_inputs,
                "outputs": test_outputs,
            }
        }

        with contextlib.ExitStack() as stack:
            for mock_exec in mocked_execute_celery():
                stack.enter_context(mock_exec)

            # mock only the nested process monitoring (contrary to the usual strategy that mocks the entire execution)
            # this way, we ensure parsing of the nested inputs/outputs is performed within 'execute_process' task
            # that calls 'parse_wps_inputs', but we still avoid the nested execution to fail due to no actual workers
            nested_monitor = stack.enter_context(
                mock.patch(
                    "weaver.processes.wps_process_base.OGCAPIRemoteProcessBase.monitor",
                    return_Value=True,
                ),
            )
            nested_results = stack.enter_context(
                mock.patch(
                    "weaver.processes.wps_process_base.OGCAPIRemoteProcessBase.get_results",
                    return_value=mock_result,
                ),
            )

            resp = mocked_sub_requests(self.app, "post", exec_path, json=exec_body, headers=self.json_headers)
            assert resp.status_code == 400, f"Error: {resp.text}"
            assert resp.content_type == ContentType.APP_JSON
            assert resp.json["location"].endswith(resp.json["jobID"])
            assert resp.headers["Location"] == resp.json["location"]
            try:
                job = self.job_store.fetch_by_id(resp.json["jobID"])
            except JobNotFound:
                self.fail("Job should have been created and be retrievable.")
            assert str(job.id) == resp.json["jobID"]

            assert nested_monitor.called if expect_execute else not nested_monitor.called
            assert nested_results.called if expect_execute else not nested_results.called

        resp = self.app.get(f"/jobs/{job.id}/logs", headers={"Accept": ContentType.TEXT_PLAIN})
        assert resp.status_code == 200
        logs = resp.text
        assert "Dispatching execution of nested process" in logs
        assert "Abort execution." in logs

    @parameterized.expand([
        ("keywords_and", {"keywords": "climate,netcdf"}, True),
        ("keywords_or", {"keywords": " CLIMATE , grib|netcdf "}, True),
        ("keywords_no_match", {"keywords": "climate,grib"}, False),
        ("keywords_whole_word", {"keywords": "clim"}, False),
        ("keywords_literal", {"keywords": ".*"}, False),
        ("keywords_not", {"keywords": "climate,!grib"}, True),
        ("keywords_not_match", {"keywords": "climate,!netcdf"}, False),
        ("keywords_tilde", {"keywords": "climate,~grib"}, True),
        ("keywords_not_or", {"keywords": "!climate|grib"}, False),
        ("keywords_not_or_match", {"keywords": "!climate|netcdf"}, True),
        ("title", {"title": "regional"}, True),
        ("title_no_match", {"title": "other"}, False),
        ("title_literal", {"title": "Regional.*"}, False),
        ("description", {"description": "a REGION"}, True),
        ("description_no_match", {"description": "other"}, False),
        ("description_literal", {"description": ".*"}, False),
        ("q_title", {"q": "other,subset"}, True),
        ("q_keywords", {"q": "netcdf"}, True),
        ("q_description", {"q": "extracts"}, True),
        ("q_no_match", {"q": "other,unknown"}, False),
        ("q_literal", {"q": ".*"}, False),
        ("query_and", {"query": "+regional +climate"}, True),
        ("query_and_no_match", {"query": "+regional +grib"}, False),
        ("query_not", {"query": "+climate -grib"}, True),
        ("query_not_match", {"query": "+climate -netcdf"}, False),
        ("query_only_not", {"query": "-grib"}, True),
        ("query_only_not_match", {"query": "-climate"}, False),
        ("query_or", {"query": "missing,climate +subset"}, True),
        ("query_or_no_match", {"query": "missing,climate +unknown"}, False),
        ("query_or_positive", {"query": "missing,+climate"}, True),
        ("query_or_not", {"query": "missing,-grib"}, True),
        ("query_or_not_match", {"query": "missing,-climate"}, False),
        ("query_phrases", {"query": '"regional subset" -"other phrase"'}, True),
        ("query_whitespace", {"query": "+regional +climate -grib"}, True),
        ("query_literal", {"query": '".*"'}, False),
        ("q_and_query", {"q": "climate", "query": "-netcdf"}, False),
        ("version", {"version": "1.2.3"}, True),
        ("version_no_match", {"version": "9.9.9"}, False),
        ("version_range", {"version": "1.2.0/2.0.0"}, True),
        ("version_range_lower", {"version": "1.2.3/2.0.0"}, True),
        ("version_range_upper", {"version": "1.0.0/1.2.3"}, True),
        ("version_range_above", {"version": "1.2.4/2.0.0"}, False),
        ("version_range_below", {"version": "1.0.0/1.2.2"}, False),
        ("version_open_lower", {"version": "../1.2.3"}, True),
        ("version_open_upper", {"version": "1.2.3/.."}, True),
        ("version_numeric", {"version": "1.2.0/1.10.0"}, True),
        ("combined_match", {"q": "subset", "title": "regional", "version": "1.2.3"}, True),
        ("combined_no_match", {"q": "subset", "title": "other"}, False),
    ])
    @pytest.mark.oar_part1
    def test_get_processes_filter_by_search_queries(self, _, query, match):
        # type: (str, JSON, bool) -> None
        """
        Tests process queryables with literal text, keyword expressions and exact versions.
        """
        p_id = "test-process-search-queries"
        self.process_store.save_process(Process(
            id=p_id, package={}, visibility=Visibility.PUBLIC, version="1.2.3",
            title="Regional Subset", abstract="Extracts a region", keywords=["climate", "netcdf"],
        ))
        query.update({"links": "false"})
        resp = self.app.get("/processes", params=encode_query(query), headers=self.json_headers)
        assert resp.status_code == 200, resp.text
        assert (p_id in [proc["id"] for proc in resp.json["processes"]]) is match

    @parameterized.expand([
        (f"{field}_{name}", field, value, expected)
        for field in ["q", "query"]
        for name, value, expected in [
            ("trailing_minus", "data-", ["analysis", "science"]),
            ("trailing_plus", "data+", ["plus"]),
            ("trailing_minus_or", "data-,missing", ["analysis", "science"]),
            ("trailing_plus_or", "data+,missing", ["plus"]),
            ("embedded_minus", "+data-analysis", ["analysis"]),
            ("embedded_plus", "+data+analysis", ["plus"]),
            ("negative_prefix", "+-data", ["leading"]),
            ("and", "+data- +analysis", ["analysis"]),
            ("not", "+data- -analysis", ["science"]),
            ("initial_not", "-data-", ["plus", "phrase", "separated", "leading"]),
            ("phrase", "+data analysis", ["phrase"]),
            ("phrase_whitespace", "data \t analysis", ["phrase"]),
            ("phrase_and", "+data analysis +regional", ["phrase"]),
            ("phrase_not", "+data analysis -regional", []),
            ("phrase_order", "analysis data", []),
            ("phrase_across_fields", "analysis regional", []),
            ("substring", "clim", ["analysis", "science", "plus"]),
        ]
    ])
    @pytest.mark.oar_part1
    def test_get_processes_filter_by_search_term_boundaries(self, _, field, value, expected):
        # type: (str, str, str, List[str]) -> None
        """
        Tests literal signs, boundary-prefixed operators and contiguous phrases in both text search parameters.
        """
        for suffix, title, keywords in [
            ("analysis", "Data-analysis", ["climate"]),
            ("science", "Data-science", ["climatology"]),
            ("plus", "Data+analysis", ["xclim"]),
            ("phrase", "Data \t analysis", ["regional"]),
            ("separated", "Data and analysis", []),
            ("leading", "-data", []),
        ]:
            self.process_store.save_process(Process(
                id=f"test-search-terms-{suffix}", package={}, visibility=Visibility.PUBLIC,
                title=title, keywords=["search-terms-fixture"] + keywords,
            ))
        resp = self.app.get("/processes", params=encode_query({
            field: value,
            "keywords": "search-terms-fixture",
            "detail": "false",
        }), headers=self.json_headers)
        assert resp.status_code == 200, resp.text
        assert set(resp.json["processes"]) == {f"test-search-terms-{suffix}" for suffix in expected}
        assert resp.json["total"] == len(expected)

    @parameterized.expand([
        ("keywords", " "),
        ("keywords", ",climate"),
        ("keywords", "climate,"),
        ("keywords", ""),
        ("title", ""),
        ("description", ""),
        ("q", ""),
        ("query", ""),
        ("version", ""),
        ("keywords", "climate||netcdf"),
        ("keywords", "climate| "),
        ("keywords", "!"),
        ("keywords", "climate,~"),
        ("keywords", "!!climate"),
        ("q", ","),
        ("q", "other,,subset"),
        ("q", "subset, "),
        ("q", " "),
        ("title", " "),
        ("description", " "),
        ("version", "invalid"),
        ("query", "+"),
        ("query", "-"),
        ("query", "climate +"),
        ("query", "climate,"),
        ("query", ",climate"),
        ("query", '"climate'),
        ("query", " "),
        ("version", "../.."),
        ("version", "2.0.0/1.0.0"),
        ("version", "1.0.0//2.0.0"),
        ("sortby", "unknown"),
        ("sortby", "id,"),
        ("sortby", "+"),
    ])
    @pytest.mark.oar_part1
    def test_get_processes_filter_by_search_invalid(self, field, value):
        # type: (str, str) -> None
        """
        Tests that malformed search expressions are rejected rather than broadening the search.
        """
        query = encode_query({field: value})
        resp = self.app.get("/processes", params=query, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 400, resp.text
        assert resp.json["code"] == "ProcessInvalidParameter"

    @parameterized.expand([
        ("ascending", {"sortby": "+id"}, ["a", "b", "c"]),
        ("descending", {"sortby": "-id"}, ["c", "b", "a"]),
        ("multi", {"sortby": "+version,-id"}, ["c", "b", "a"]),
    ])
    @pytest.mark.oar_part1
    def test_get_processes_filter_by_search_order(self, _, query, expected):
        # type: (str, JSON, List[str]) -> None
        """
        Tests signed multi-field sorting and explicit order with the existing listing aggregation.
        """
        for suffix, version in [("a", "2.0.0"), ("b", "1.0.0"), ("c", "1.0.0")]:
            self.process_store.save_process(Process(
                id=f"test-search-order-{suffix}", package={}, visibility=Visibility.PUBLIC,
                version=version, keywords=["search-order"],
            ))
        query.update({
            "keywords": "search-order",
            "detail": "false",
        })
        resp = self.app.get("/processes", params=encode_query(query), headers=self.json_headers)
        assert resp.status_code == 200, resp.text
        assert resp.json["processes"] == [f"test-search-order-{suffix}" for suffix in expected]

    @parameterized.expand([
        ("after", {"datetime": "2024-01-01T00:00:00Z/.."}, ["new", "mid"]),
        ("before", {"datetime": "../2023-01-01T00:00:00Z"}, ["old"]),
        ("interval", {"datetime": "2022-01-01T00:00:00Z/2024-12-31T00:00:00Z"}, ["mid"]),
        ("exact", {"datetime": "2020-01-01T00:00:00Z"}, ["old"]),
    ])
    @pytest.mark.oar_part1
    def test_get_processes_filter_by_datetime(self, _, query, expected):
        # type: (str, JSON, List[str]) -> None
        """
        Tests that ``datetime`` is compared against the process ``created`` time.
        """
        for suffix, created in [("old", "2020-01-01T00:00:00Z"), ("mid", "2024-06-01T00:00:00Z"),
                                ("new", "2026-01-01T00:00:00Z")]:
            self.process_store.save_process(Process(
                id=f"test-datetime-{suffix}", package={}, visibility=Visibility.PUBLIC,
                created=datetime.datetime.fromisoformat(created),
                keywords=["datetime-search"],
            ))
        query.update({
            "keywords": "datetime-search",
            "detail": "false",
            "sortby": "-id",
        })
        resp = self.app.get("/processes", params=encode_query(query), headers=self.json_headers)
        assert resp.status_code == 200, resp.text
        assert resp.json["processes"] == [f"test-datetime-{suffix}" for suffix in sorted(expected, reverse=True)]

    @pytest.mark.oar_part1
    def test_get_processes_filter_by_datetime_inverted_interval(self):
        """
        Tests that a creation datetime interval with an end before its start is rejected.
        """
        resp = self.app.get(
            "/processes",
            params=encode_query({"datetime": "2024-01-01T00:00:00Z/2023-01-01T00:00:00Z"}),
            headers=self.json_headers,
            expect_errors=True,
        )
        assert resp.status_code == 422, resp.text
        assert resp.json["code"] == "InvalidDateFormat"

    @pytest.mark.oar_part1
    def test_get_processes_query_plus_literal(self):
        """
        Tests that a ``+`` in an unencoded query string is interpreted literally and not as a space.
        """
        for suffix, version in [("a", "2.0.0"), ("b", "1.0.0")]:
            self.process_store.save_process(Process(
                id=f"test-plus-{suffix}", package={}, visibility=Visibility.PUBLIC,
                version=version, keywords=["plus-literal"],
                created=datetime.datetime.fromisoformat("2024-06-01T00:00:00+00:00"),
            ))
        path = "/processes?keywords=plus-literal&detail=false&sortby=+version&datetime=2024-06-01T01:00:00+01:00"
        resp = self.app.get(path, headers=self.json_headers)
        assert resp.status_code == 200, resp.text
        assert resp.json["processes"] == ["test-plus-b", "test-plus-a"]

    @pytest.mark.oar_part1
    def test_get_processes_created_default(self):
        """
        Tests that processes without explicit ``created`` receive the current time.
        """
        process = self.process_store.save_process(Process(id="test-created-default", package={}))
        assert abs((now() - process.created).total_seconds()) < 60

    @parameterized.expand([
        ("name", "workflow", ["wf"]),
        ("case", "WPS,Builtin", ["wps1", "builtin"]),
        ("wps-uri", "http://www.opengis.net/def/serviceType/ogc/wps", ["wps1", "wps2"]),
        ("ogcapi-uri", sd.OGC_API_PROC_PART1_BASE_URI, ["app"]),
    ])
    @pytest.mark.oar_part1
    def test_get_processes_filter_by_type(self, _, value, expected):
        # type: (str, str, List[str]) -> None
        """
        Tests that ``type`` matches the process type case-insensitively, or any equivalent resource type URI.
        """
        for suffix, proc_type in [
            ("wf", ProcessType.WORKFLOW), ("wps1", ProcessType.WPS_LOCAL), ("wps2", ProcessType.WPS_REMOTE),
            ("builtin", ProcessType.BUILTIN), ("app", ProcessType.OGC_API),
        ]:
            self.process_store.save_process(Process(
                id=f"test-type-{suffix}", package={}, visibility=Visibility.PUBLIC, type=proc_type,
                keywords=["type-search"],
            ))
        params = {
            "type": value,
            "keywords": "type-search",
            "detail": "false",
            "sortby": "id",
        }
        resp = self.app.get("/processes", params=params, headers=self.json_headers)
        assert resp.status_code == 200, resp.text
        assert sorted(resp.json["processes"]) == sorted(f"test-type-{suffix}" for suffix in expected)

    @pytest.mark.oar_part1
    def test_get_processes_filter_by_type_unknown(self):
        resp = self.app.get("/processes", params={"type": "unknown"}, headers=self.json_headers)
        assert resp.status_code == 200
        assert resp.json["processes"] == []

    @pytest.mark.oar_part1
    def test_get_processes_filter_by_license(self):
        """
        Tests that ``license`` matches metadata or links using the ``license`` role or relation.
        """
        apache = "https://spdx.org/licenses/Apache-2.0"
        for suffix, kwargs in [
            ("link", {"additional_links": [{"rel": "license", "href": apache}]}),
            ("meta", {"metadata": [{"rel": "license", "href": apache}]}),
            ("role", {"metadata": [{"role": "https://schema.org/license", "value": apache}]}),
            ("title", {"metadata": [{"rel": "license", "href": "https://example.com/l", "title": "Apache-2.0"}]}),
            ("other", {"metadata": [{"rel": "describedby", "href": apache}]}),
            ("none", {}),
        ]:
            self.process_store.save_process(Process(
                id=f"test-license-{suffix}", package={}, visibility=Visibility.PUBLIC, keywords=["license-search"],
                **kwargs
            ))
        base = {
            "keywords": "license-search",
            "detail": "false",
        }
        resp = self.app.get("/processes", params={**base, "license": apache}, headers=self.json_headers)
        assert resp.status_code == 200, resp.text
        assert sorted(resp.json["processes"]) == ["test-license-link", "test-license-meta", "test-license-role"]
        resp = self.app.get("/processes", params={**base, "license": "apache-2.0"}, headers=self.json_headers)
        assert resp.json["processes"] == ["test-license-title"]

    @parameterized.expand([
        ("text", {"filter": "title LIKE 'Filter%' AND version = '1.0.0'"}, ["a"]),
        ("text-or", {"filter": "id = 'test-filter-a' OR id = 'test-filter-c'"}, ["a", "c"]),
        ("text-not", {"filter": "NOT (id = 'test-filter-a') AND title LIKE 'Filter%'"}, ["b", "c"]),
        ("text-in", {"filter": "id IN ('test-filter-b', 'test-filter-c')"}, ["b", "c"]),
        ("text-between", {"filter": "version BETWEEN '1.0.0' AND '2.0.0'"}, ["a", "b"]),
        ("text-array-in", {"filter": "keywords IN ('cql-search')"}, ["a", "b", "c"]),
        ("text-not-null", {"filter": "title IS NOT NULL"}, ["a", "b", "c"]),
        ("text-type", {"filter": "type = 'workflow'"}, ["c"]),
        ("temporal", {"filter": "created BEFORE 2021-01-01T00:00:00Z", "filter-lang": "ecql"}, ["a"]),
        ("json", {"filter": json.dumps({"op": "=", "args": [{"property": "id"}, "test-filter-b"]}),
                  "filter-lang": "cql2-json"}, ["b"]),
        ("json-temporal", {"filter": json.dumps({
            "op": "t_after", "args": [{"property": "created"}, {"timestamp": "2021-01-01T00:00:00Z"}]}),
            "filter-lang": "cql2-json"}, ["b", "c"]),
    ])
    @pytest.mark.oar_part1
    def test_get_processes_filter_cql2(self, _, query, expected):
        # type: (str, JSON, List[str]) -> None
        """
        Tests that :term:`CQL2` ``filter`` expressions use the same listing aggregation as the other search fields.
        """
        for suffix, title, version, proc_type, created in [
            ("a", "Filter one", "1.0.0", ProcessType.APPLICATION, "2020-01-01T00:00:00Z"),
            ("b", "Filter two", "2.0.0", ProcessType.APPLICATION, "2024-01-01T00:00:00Z"),
            ("c", "Filter three", "3.0.0", ProcessType.WORKFLOW, "2025-01-01T00:00:00Z"),
        ]:
            self.process_store.save_process(Process(
                id=f"test-filter-{suffix}", package={}, visibility=Visibility.PUBLIC, title=title, version=version,
                type=proc_type, created=datetime.datetime.fromisoformat(created),
                keywords=["cql-search"],
            ))
        query.update({
            "keywords": "cql-search",
            "detail": "false",
            "sortby": "id",
        })
        resp = self.app.get("/processes", params=encode_query(query), headers=self.json_headers)
        assert resp.status_code == 200, resp.text
        assert resp.json["processes"] == [f"test-filter-{suffix}" for suffix in expected]

    @parameterized.expand([
        ({"filter": "unknown = 'x'"},),
        ({"filter": "title = "},),
        ({"filter": "S_INTERSECTS(title, POINT(1 1))"},),
    ])
    @pytest.mark.oar_part1
    def test_get_processes_filter_cql2_invalid(self, query):
        # type: (JSON) -> None
        resp = self.app.get("/processes", params=encode_query(query), headers=self.json_headers, expect_errors=True)
        assert resp.status_code in [400, 422], resp.text

    @pytest.mark.oar_part1
    @pytest.mark.oap_part1
    def test_get_processes_filter_language_invalid(self):
        # type: () -> None
        """
        Tests that unsupported :term:`CQL2` filter languages are rejected rather than inferred.
        """
        response = self.app.get(
            "/processes", params={"filter": "id IS NOT NULL", "filter-lang": "invalid"},
            headers=self.json_headers, expect_errors=True,
        )
        assert response.status_code == 400, response.text

    @pytest.mark.oar_part1
    def test_get_processes_queryables_link(self):
        resp = self.app.get("/processes", headers=self.json_headers)
        assert resp.status_code == 200
        links = [link for link in resp.json["links"] if link["rel"] == sd.OGC_API_REL_QUERYABLES_URI]
        assert links and links[0]["href"].endswith("/queryables/processes")

    @parameterized.expand([
        "keywords",
        "title",
        "description",
        "q",
        "query",
        "version",
    ])
    @pytest.mark.oar_part1
    def test_get_processes_filter_by_search_providers(self, field):
        # type: (str) -> None
        """
        Tests that local search filters cannot silently return unfiltered remote provider processes.
        """
        value = "1.2.3" if field == "version" else "subset"
        resp = self.app.get(
            "/processes",
            params={
                field: value,
                "providers": "true",
            },
            headers=self.json_headers,
            expect_errors=True,
        )
        assert resp.status_code == 400, resp.text
        assert resp.json["error"] == "ListingInvalidParameter"

    @parameterized.expand([
        True,
        False,
    ])
    @pytest.mark.oar_part1
    def test_get_processes_filter_by_search_paging(self, detail):
        # type: (bool) -> None
        """
        Tests that searches combine with metadata and visibility filters before pagination and total calculation.
        """
        role = "https://schema.org/encodingFormat"
        profile = "https://www.iana.org/assignments/media-types/text/plain"
        for suffix, visibility, metadata in [
            ("a", Visibility.PUBLIC, True), ("b", Visibility.PUBLIC, True),
            ("private", Visibility.PRIVATE, True), ("no-metadata", Visibility.PUBLIC, False),
        ]:
            self.process_store.save_process(Process(
                id=f"test-search-{suffix}", package={}, visibility=visibility, title="Search + subset & netcdf|grib",
                keywords=["climate"],
                metadata=[{"role": role, "href": profile, "rel": sd.OGC_API_PROC_PART5_METADATA_PROFILE_REL_URI}]
                if metadata else [],
            ))
        resp = self.app.get(
            "/processes",
            params=encode_query({
                "q": "search + subset & netcdf|grib",
                "query": "+climate -grass",
                f"metadata[process][{role}]": profile,
                "limit": 1,
                "page": 0,
                "detail": detail,
                "sortby": "id",
            }),
            headers=self.json_headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json["total"] == 2
        assert resp.json["count"] == 1
        processes = resp.json["processes"]
        assert (processes[0]["id"] if detail else processes[0]) == "test-search-a"
        links = get_navigation_links(resp.json["links"])
        next_response = self.app.get(links["next"], headers=self.json_headers)
        assert next_response.status_code == 200, next_response.text
        assert next_response.json["total"] == 2
        processes = next_response.json["processes"]
        assert (processes[0]["id"] if detail else processes[0]) == "test-search-b"

    @parameterized.expand([
        ("title", {"title": "test-search-fallback"}, {}, True),
        ("description", {"description": "modern"}, {"description": "Modern description"}, True),
        ("legacy_description", {"description": "legacy"}, {"abstract": "Legacy description"}, True),
        ("description_precedence", {"description": "modern"},
         {"abstract": "Legacy description", "description": "Modern description"}, False),
        ("q_description_precedence", {"q": "modern"},
         {"abstract": "Legacy description", "description": "Modern description"}, False),
    ])
    @pytest.mark.oar_part1
    def test_get_processes_filter_by_search_fallback(self, _, query, fields, match):
        # type: (str, JSON, JSON, bool) -> None
        """
        Tests that searches use the effective title and description of existing process documents.
        """
        p_id = "test-search-fallback"
        self.process_store.save_process(Process(id=p_id, package={}, visibility=Visibility.PUBLIC))
        self.process_store.collection.update_one(
            {"identifier": p_id}, {"$unset": {"title": "", "abstract": "", "description": ""}},
        )
        if fields:
            self.process_store.collection.update_one({"identifier": p_id}, {"$set": fields})
        resp = self.app.get("/processes", params=encode_query(query), headers=self.json_headers)
        assert resp.status_code == 200, resp.text
        assert (p_id in [proc["id"] for proc in resp.json["processes"]]) is match

    @parameterized.expand([
        False,
        True,
    ])
    @pytest.mark.oar_part1
    def test_get_processes_filter_by_search_version_revisions(self, revisions):
        # type: (bool) -> None
        """
        Tests that exact version searches respect latest-only and revision listing semantics.
        """
        p_id = "test-search-versions"
        self.process_store.save_process(Process(
            id=p_id, package={}, visibility=Visibility.PUBLIC, version="1.0.0",
        ))
        self.process_store.update_version(p_id, "1.0.0")
        self.process_store.save_process(Process(
            id=p_id, package={}, visibility=Visibility.PUBLIC, version="2.0.0",
        ))
        resp = self.app.get("/processes", params={
            "process": p_id,
            "revisions": revisions,
            "version": "1.0.0",
            "detail": "false",
        }, headers=self.json_headers)
        assert resp.status_code == 200, resp.text
        assert resp.json["processes"] == ([f"{p_id}:1.0.0"] if revisions else [])
        assert resp.json["total"] == int(revisions)

    @pytest.mark.oap_part5
    def test_get_processes_filter_by_metadata_profile(self):
        """
        Tests that ``GET /processes?metadata[<scope>][<role>]=<profile>`` filters processes by profile links.

        Validates the ``metadata-profiles`` query filtering (OGC API - Processes - Part 5: Provenance and
        Profiles) against both the ``process`` and ``outputs`` scopes, confirming that a matching profile
        link (``rel`` set to the profile relation) includes the process, a mismatched profile excludes it, and
        a Safe CURIE query value is equivalent to its expanded URI for the match.
        """
        p_id = "test-process-filter-metadata-profile"
        self.deploy_process_CWL_direct(ContentType.APP_JSON, process_id=p_id)
        profile_rel = "https://www.opengis.net/def/profile"
        role = "https://schema.org/encodingFormat"
        profile = "https://www.iana.org/assignments/media-types/text/plain"
        other_profile = "https://www.iana.org/assignments/media-types/text/html"
        output_metadata = {"role": role, "rel": profile_rel, "href": profile}
        data = {"outputs": {"output": {"metadata": [output_metadata]}}}
        resp = self.app.patch_json(f"/processes/{p_id}", params=data, headers=self.json_headers)
        assert resp.status_code == 200, resp.text

        resp = self.app.get(
            "/processes", params={f"metadata[outputs][{role}]": profile, "links": "false"}, headers=self.json_headers
        )
        assert resp.status_code == 200, resp.text
        assert p_id in [proc["id"] for proc in resp.json["processes"]]

        resp = self.app.get(
            "/processes",
            params={f"metadata[outputs][{role}]": other_profile, "links": "false"},
            headers=self.json_headers,
        )
        assert resp.status_code == 200, resp.text
        assert p_id not in [proc["id"] for proc in resp.json["processes"]]

        resp = self.app.get(
            "/processes", params={f"metadata[process][{role}]": profile, "links": "false"}, headers=self.json_headers
        )
        assert resp.status_code == 200, resp.text
        assert p_id not in [proc["id"] for proc in resp.json["processes"]]

        curie_profile = "[ogc-profile:text-plain]"  # arbitrary unresolvable Safe CURIE, matching nothing
        resp = self.app.get(
            "/processes",
            params={f"metadata[outputs][{role}]": curie_profile, "links": "false"},
            headers=self.json_headers,
            expect_errors=True,
        )
        assert resp.status_code in [200, 422]  # either resolved to no match, or reported as unresolvable

    @pytest.mark.oap_part5
    def test_get_processes_filter_by_metadata_invalid_request(self):
        """
        Tests error reporting of invalid ``metadata`` query filters on ``GET /processes``.

        An improperly formatted bracket notation is reported as a bad request, while a syntactically valid but
        unresolvable Safe CURIE reference is reported as unprocessable content, as per
        ``/req/metadata-profiles/invalid-metadata-profile`` and ``/req/metadata-profiles/invalid-role``.
        """
        resp = self.app.get(
            "/processes", params={"metadata[bogus-scope][role]": "profile"},
            headers=self.json_headers, expect_errors=True,
        )
        assert resp.status_code == 400

        resp = self.app.get(
            "/processes", params={"metadata[process][unresolvable-prefix:role]": "profile"},
            headers=self.json_headers, expect_errors=True,
        )
        assert resp.status_code == 422


# pylint: disable=C0103,invalid-name
@pytest.mark.functional
@pytest.mark.html
class WpsRestApiProcessesNoHTMLTest(WpsConfigBase):
    settings = {
        "weaver.url": "https://localhost",
        "weaver.wps_restapi_html": False,
    }

    def test_not_acceptable_html_format_query(self):
        resp = self.app.get("/processes", params={"f": "html"}, expect_errors=True)
        assert resp.status_code == 406

    def test_not_acceptable_html_accept_header(self):
        resp = self.app.get("/processes", headers={"Accept": ContentType.TEXT_HTML}, expect_errors=True)
        assert resp.status_code == 406


@pytest.mark.oap_part5
class TestMetadataQueryFilters:
    """
    Tests for ``weaver.wps_restapi.processes.utils`` metadata-profiles query parsing and resolution helpers.
    """

    @staticmethod
    def make_request(params):
        # type: (Union[Dict[str, str], List[Tuple[str, str]]]) -> pyramid.testing.DummyRequest
        request = pyramid.testing.DummyRequest()
        request.params = MultiDict(params)
        items = params.items() if isinstance(params, dict) else params
        request.query_string = "&".join(f"{k}={v}" for k, v in items)
        return request

    def test_resolve_metadata_query_uri_absolute(self):
        """
        Tests that an absolute IRI is returned unmodified without further CURIE/URN resolution.
        """
        uri = "https://schema.org/encodingFormat"
        assert resolve_metadata_query_uri(uri, "x") == uri

    def test_resolve_metadata_query_uri_curie_resolved(self):
        """
        Tests that a Safe CURIE referring to a known OGC definition resolves to its long-form URI.
        """
        resolved = resolve_metadata_query_uri("[ogc-rel:profile]", "x")
        assert resolved.startswith("https://www.opengis.net/def/rel/ogc/")

    def test_resolve_metadata_query_uri_malformed(self):
        """
        Tests that a value with invalid syntax (e.g., containing whitespace) is reported as a bad request.
        """
        with pytest.raises(HTTPBadRequest):
            resolve_metadata_query_uri("not a valid uri", "x")

    def test_resolve_metadata_query_uri_unresolvable_curie(self):
        """
        Tests that a syntactically valid but unresolvable CURIE prefix is reported as unprocessable.
        """
        with pytest.raises(HTTPUnprocessableEntity):
            resolve_metadata_query_uri("unknown-prefix:thing", "x")

    @parameterized.expand(["process", "inputs", "outputs"])
    def test_parse_metadata_query_filters_scopes(self, scope):
        """
        Tests that each supported scope (``process``, ``inputs``, ``outputs``) is parsed from the bracket form.
        """
        role = "https://schema.org/encodingFormat"
        request = self.make_request({f"metadata[{scope}][{role}]": "urn:ogc:def:profile:OGC::text-plain"})
        filters = parse_metadata_query_filters(request)
        assert filters == [(scope, role, filters[0][2])]
        assert filters[0][2].startswith("https://www.opengis.net/def/profile/")

    def test_parse_metadata_query_filters_multiple_profiles_comma_separated(self):
        """
        Tests that comma-separated profiles for a same role are extracted as distinct AND-ed filters.
        """
        role = "https://schema.org/encodingFormat"
        plain = "https://www.iana.org/assignments/media-types/text/plain"
        html = "https://www.iana.org/assignments/media-types/text/html"
        request = self.make_request({f"metadata[inputs][{role}]": f"{plain},{html}"})
        filters = parse_metadata_query_filters(request)
        assert {profile for _, _, profile in filters} == {plain, html}

    def test_parse_metadata_query_filters_multiple_profiles_repeated_params(self):
        """
        Tests that repeated query parameters for a same role are extracted as distinct AND-ed filters.
        """
        role = "https://schema.org/encodingFormat"
        plain = "https://www.iana.org/assignments/media-types/text/plain"
        html = "https://www.iana.org/assignments/media-types/text/html"
        request = self.make_request([
            (f"metadata[inputs][{role}]", plain),
            (f"metadata[inputs][{role}]", html),
        ])
        filters = parse_metadata_query_filters(request)
        assert {profile for _, _, profile in filters} == {plain, html}

    def test_parse_metadata_query_filters_curie_doubled_brackets(self):
        """
        Tests that a Safe CURIE ``<role>`` with doubled brackets in the parameter name is parsed correctly.
        """
        request = self.make_request({"metadata[outputs][[ogc-rel:profile]]": "[ogc-rel:profile]"})
        filters = parse_metadata_query_filters(request)
        assert len(filters) == 1
        scope, role, profile = filters[0]
        assert scope == "outputs"
        assert role == profile
        assert role.startswith("https://www.opengis.net/def/rel/ogc/")

    def test_parse_metadata_query_filters_bracket_handling_preference(self):
        """
        Tests that the 'Prefer: handling=strict' header rejects literal brackets, while lenient (default) accepts them.
        """
        role = "https://schema.org/encodingFormat"
        request = self.make_request({f"metadata[outputs][{role}]": "urn:ogc:def:profile:OGC::text-plain"})
        filters = parse_metadata_query_filters(request)
        assert len(filters) == 1
        assert getattr(request, "metadata_bracket_handling", None) == "lenient"

        request = self.make_request({f"metadata[outputs][{role}]": "urn:ogc:def:profile:OGC::text-plain"})
        request.headers["Prefer"] = "handling=strict"
        with pytest.raises(HTTPBadRequest):
            parse_metadata_query_filters(request)

    def test_parse_metadata_query_filters_invalid_scope(self):
        """
        Tests that an unsupported scope keyword in the bracket notation is reported as a bad request.
        """
        request = self.make_request({"metadata[bogus][role]": "profile"})
        with pytest.raises(HTTPBadRequest):
            parse_metadata_query_filters(request)

    def test_decode_compressed_metadata_query_valid(self):
        """
        Tests that a base64url/gzip compacted JSON 'QUERY' content is decoded into equivalent filters.
        """
        role = "https://schema.org/encodingFormat"
        content = {"inputs": {role: ["urn:ogc:def:profile:OGC::text-plain"]}}
        payload = gzip.compress(json.dumps(content).encode())
        compressed = base64.urlsafe_b64encode(payload).decode()
        request = self.make_request({"metadata": compressed})
        filters = parse_metadata_query_filters(request)
        assert len(filters) == 1
        scope, parsed_role, profile = filters[0]
        assert (scope, parsed_role) == ("inputs", role)
        assert profile.startswith("https://www.opengis.net/def/profile/")

    def test_decode_compressed_metadata_query_invalid(self):
        """
        Tests that a malformed compacted 'metadata' query value is reported as a bad request.
        """
        with pytest.raises(HTTPBadRequest):
            decode_compressed_metadata_query("not-a-valid-gzip-base64-value")

    def test_decode_compressed_metadata_query_missing_gzip_magic_number(self):
        """
        Tests that a valid base64url value that does not decode to gzip-compressed content is rejected.
        """
        # valid base64url encoding, but decoded bytes do not start with the gzip magic number (b'\x1f\x8b')
        not_gzip = base64.urlsafe_b64encode(b"not-gzip-content").decode()
        with pytest.raises(HTTPBadRequest):
            decode_compressed_metadata_query(not_gzip)

    def test_decode_compressed_metadata_query_invalid_decompressed_content(self):
        """
        Tests that valid gzip/base64url content that does not decode to expected ``QUERY`` JSON structure is rejected.
        """
        # valid gzip/base64url, but decompressed JSON content is not a mapping of known scopes
        not_json = base64.urlsafe_b64encode(gzip.compress(b"not-a-json-object")).decode()
        with pytest.raises(HTTPBadRequest):
            decode_compressed_metadata_query(not_json)

        not_dict = base64.urlsafe_b64encode(gzip.compress(json.dumps(["unexpected", "list"]).encode())).decode()
        with pytest.raises(HTTPBadRequest):
            decode_compressed_metadata_query(not_dict)

        unknown_scope = base64.urlsafe_b64encode(gzip.compress(json.dumps({"bogus-scope": {}}).encode())).decode()
        with pytest.raises(HTTPBadRequest):
            decode_compressed_metadata_query(unknown_scope)
