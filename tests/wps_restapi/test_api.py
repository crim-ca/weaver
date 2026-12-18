import gzip
import itertools
import json
import unittest
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit, urlunsplit

import colander
import mock
import pyramid.testing
import pytest
from parameterized import parameterized
from pyramid.httpexceptions import HTTPForbidden, HTTPFound, HTTPUnauthorized
from pyramid.request import Request
from webtest import TestApp as WebTestApp

from tests.functional.utils import WpsConfigBase
from tests.utils import get_test_weaver_app, get_test_weaver_config
from weaver.formats import ContentType, OutputFormat
from weaver.utils import get_header, request_extra
from weaver.wps_restapi import swagger_definitions as sd

if TYPE_CHECKING:
    from typing import List, Tuple

    from weaver.typedefs import JSON  # noqa


@pytest.mark.functional
class GenericApiRoutesTestCase(WpsConfigBase):
    settings = {
        "weaver.wps": True,
        "weaver.wps_restapi": True,
        "weaver.wps_restapi_path": "/",
    }

    @pytest.mark.filterwarnings("ignore::urllib3.exceptions.InsecureRequestWarning")
    def test_frontpage_format(self):
        resp = self.app.get(sd.api_frontpage_service.path, headers=self.json_headers)
        assert resp.status_code == 200
        body = cast("JSON", resp.json)
        try:
            sd.FrontpageSchema().deserialize(body)
        except colander.Invalid as ex:
            body = json.dumps(body, indent=2, ensure_ascii=False)
            self.fail(f"expected valid response format as defined in schema [{ex!s}] in\n{body}")
        refs = [(link["rel"], link["href"]) for link in body["links"]]
        assert len(body["links"]) == len(set(refs)), "Links for the same relationship and target must be unique"

        # override media-type with alternative representations for specific rel links
        expect_ctype = {
            "service-desc": ContentType.APP_OAS_JSON,
            "OpenAPI": ContentType.APP_OAS_JSON,
        }
        # FIXME: patch broken content-type from reference websites
        #  (see https://github.com/opengeospatial/NamingAuthority/issues/183)
        ctype_header_links = {
            "http://schemas.opengis.net/wps/": ContentType.APP_XML
        }

        for link in body["links"]:
            path = link["href"]
            rtype = link["type"]
            if rtype in ContentType.ANY_XML:
                rtype = ContentType.ANY_XML
            else:
                rtype = [rtype]
            rel = link["rel"]
            exact = False
            if rel in expect_ctype:
                exact = True
                rtype = [expect_ctype[rel]]

            # request endpoint to validate it is accessible
            if "localhost" in path:
                path = cast(str, urlunsplit(("", "") + urlsplit(path)[2:]))  # remove scheme/hostname
                resp = self.app.get(path, expect_errors=True)  # allow error for wps without queries
            else:
                resp = request_extra("GET", path, retries=3, retry_after=True, ssl_verify=False, allow_redirects=True)
            user_agent = get_header("user-agent", resp.request.headers)
            if resp.status_code == 403 and "python" in user_agent:
                # some sites will explicitly block bots, retry with mocked user-agent simulating human user access
                resp = request_extra("GET", path, headers={"User-Agent": "Mozilla"},
                                     retries=3, retry_after=True, ssl_verify=False, allow_redirects=True)

            # validate contents and expected media-type
            code = resp.status_code
            test = f"({rel}) [{path}]"
            assert code in [200, 400], f"Reference link expected to be found, got [{code}] for {test}"

            ctype = resp.headers.get("Content-Type", "")
            if not exact:
                ctype = ctype.split(";")[0].strip()
            if not ctype:
                for ref_link in ctype_header_links:
                    if path.startswith(ref_link):
                        ctype = ctype_header_links[ref_link]
                        break
            assert ctype in rtype, f"Reference link content does not match, [{ctype}] not in {rtype} for {test}"

    def test_version_format(self):
        resp = self.app.get(sd.api_versions_service.path, headers=self.json_headers)
        assert resp.status_code == 200
        try:
            sd.VersionsSchema().deserialize(resp.json)
        except colander.Invalid as ex:
            self.fail(f"expected valid response format as defined in schema [{ex!s}]")

    def test_conformance_format(self):
        """
        Tests that advertised conformance entries remain distinct, valid URI references.
        """
        resp = self.app.get(
            sd.api_conformance_service.path, params={"category": "all"}, headers=self.json_headers,
        )
        assert resp.status_code == 200
        try:
            sd.ConformanceSchema().deserialize(resp.json)
        except colander.Invalid as ex:
            self.fail(f"expected valid response format as defined in schema [{ex!s}]")
        conformance = resp.json["conformsTo"]
        assert conformance == sorted(set(conformance))
        assert all(uri.count("://") == 1 for uri in conformance)

    @pytest.mark.oar_part1
    def test_conformance_records_queryables(self):
        """
        Tests that discovery claims use Records catalogs rather than Common collection-based requirements.
        """
        resp = self.app.get("/conformance", params={"category": "all"}, headers=self.json_headers)
        conformance = resp.json["conformsTo"]
        records = sd.OGC_API_RECORDS_PART1_BASE_URI
        for name in ["sorting", "filtering", "cql-filter"]:
            assert f"{records}/conf/{name}" in conformance
        for requirement in [
            "req/features-filter/filtering/queryables-link",
            "req/sorting/get-sortables-op",
            "req/sorting/get-sortables-success",
            "rec/sorting/sortables-schema",
        ]:
            assert f"{records}/{requirement}" in conformance
        assert f"{sd.OGC_API_COMMON_PART3_BASE_URI}/conf/schemas" in conformance
        unsupported = (
            f"{sd.OGC_API_COMMON_PART2_BASE_URI}/conf/collections",
            f"{sd.OGC_API_COMMON_PART2_BASE_URI}/req/collections",
            f"{sd.OGC_API_COMMON_PART2_BASE_URI}/rec/collections",
            f"{sd.OGC_API_COMMON_PART3_BASE_URI}/conf/queryables",
            f"{sd.OGC_API_COMMON_PART3_BASE_URI}/req/queryables",
            f"{sd.OGC_API_COMMON_PART3_BASE_URI}/conf/sortables",
            f"{sd.OGC_API_COMMON_PART3_BASE_URI}/req/sortables",
        )
        assert not any(uri.startswith(unsupported) for uri in conformance)
        assert not any("/ogcapi-features-" in uri for uri in conformance)

    @pytest.mark.oar_part1
    def test_conformance_records_local_resources_catalog(self):
        resp = self.app.get("/conformance", headers=self.json_headers)
        records = sd.OGC_API_RECORDS_PART1_BASE_URI
        cql2 = sd.OGC_API_CQL2_BASE_URI
        expected = [f"{records}/conf/{name}" for name in [
            "autodiscovery",
            "local-resources-catalog",
            "local-resources-catalog-query-parameters",
            "local-resources-catalog-sorting",
            "local-resources-catalog-filtering",
        ]]
        expected += [f"{cql2}/conf/{name}" for name in ["basic-cql2", "cql2-json", "cql2-text"]]
        for conf in expected:
            assert conf in resp.json["conformsTo"]

    @pytest.mark.oar_part1
    def test_landing_page_catalog_links(self):
        resp = self.app.get("/", headers=self.json_headers)
        catalogs = [link["href"] for link in resp.json["links"] if link["rel"] == sd.OGC_API_REL_CATALOG_URI]
        assert any(href.endswith("/processes") for href in catalogs)
        assert any(href.endswith("/jobs") for href in catalogs)

    @pytest.mark.oar_part1
    def test_landing_page_catalog_links_resolve_to_records(self):
        """
        Tests that each ``ogc-catalog`` link resolves to a listing whose ``recordsArrayName`` names its records.
        """
        resp = self.app.get("/", headers=self.json_headers)
        catalogs = [link for link in resp.json["links"] if link["rel"] == sd.OGC_API_REL_CATALOG_URI]
        assert all(link["type"] == ContentType.APP_JSON for link in catalogs)
        found = set()
        for link in catalogs:
            listing = self.app.get(link["href"], headers=self.json_headers)
            assert listing.status_code == 200, listing.text
            name = listing.json["recordsArrayName"]
            assert isinstance(listing.json[name], list)
            found.add(name)
        assert found == {"processes", "jobs"}

    def test_conformance_html(self):
        resp = self.app.get("/conformance", headers=self.json_headers)
        assert resp.status_code == 200
        html_conformance = [conf for conf in resp.json["conformsTo"] if "html" in conf]
        assert html_conformance

    def test_swagger_api_format(self):
        """
        Tests that the runtime OpenAPI viewer exposes all tag shortcuts and compressed specifications.
        """
        resp = self.app.get(sd.api_swagger_ui_service.path)
        assert resp.status_code == 200
        assert resp.content_type == ContentType.TEXT_HTML
        assert f"<title>{sd.API_TITLE}</title>" in resp.text
        assert resp.text.index('id="swagger-ui"') < resp.text.index('id="api-tag-shortcuts"')
        assert 'document.querySelector("#swagger-ui .info .description")' in resp.text
        assert resp.text.index("Deprecated Endpoints") > resp.text.index("WPS</a>")
        assert resp.text.count('href="#operations-tag-') == 20

        resp = self.app.get(sd.openapi_json_service.path, headers=self.json_headers)
        assert resp.status_code == 200
        assert "tags" in resp.json
        assert "info" in resp.json
        assert "host" in resp.json
        assert "paths" in resp.json
        assert "openapi" in resp.json
        assert "basePath" in resp.json
        tag_names = [tag["name"] for tag in resp.json["tags"]]
        assert tag_names[-1] == sd.TAG_DEPRECATED
        assert tag_names[:-1] == sorted(tag_names[:-1])
        assert "Content-Encoding" not in resp.headers
        assert resp.headers["Vary"] == "Accept-Encoding"

        gzip_resp = Request.blank(
            sd.openapi_json_service.path,
            headers={"Accept-Encoding": "gzip"},
        ).get_response(self.app.app)
        assert gzip_resp.status_code == 200
        assert gzip_resp.headers["Content-Encoding"] == "gzip"
        assert gzip_resp.headers["Vary"] == "Accept-Encoding"
        assert len(gzip_resp.body) < len(resp.body)
        assert json.loads(gzip.decompress(gzip_resp.body))["tags"][-1]["name"] == sd.TAG_DEPRECATED

        uncompressed_resp = Request.blank(
            sd.openapi_json_service.path,
            headers={"Accept-Encoding": "gzip;q=0"},
        ).get_response(self.app.app)
        assert "Content-Encoding" not in uncompressed_resp.headers

    def test_swagger_api_redirect_format_explicit(self):
        resp = self.app.get(sd.api_swagger_ui_service.path, params={"f": OutputFormat.HTML})
        assert resp.status_code == 200
        assert resp.content_type == ContentType.TEXT_HTML
        assert f"<title>{sd.API_TITLE}</title>" in resp.text

    @parameterized.expand(["f", "format"])
    def test_swagger_api_redirect_format_query(self, format_query):
        resp = self.app.get(sd.api_swagger_ui_service.path, params={format_query: OutputFormat.JSON})
        resp = resp.maybe_follow()
        assert resp.status_code == 200
        assert "json" in resp.content_type
        assert "openapi" in resp.json

    @parameterized.expand([ContentType.APP_JSON, ContentType.APP_OAS_JSON])
    def test_swagger_api_redirect_accept_header(self, accept_header):
        resp = self.app.get(sd.api_swagger_ui_service.path, headers={"Accept": accept_header})
        resp = resp.maybe_follow()
        assert resp.status_code == 200
        assert "json" in resp.content_type
        assert "openapi" in resp.json

    def test_openapi_query_parameters_described(self):
        """
        Tests that all query parameters resolved in the generated OpenAPI provide a description.
        """
        resp = self.app.get(sd.openapi_json_service.path, headers=self.json_headers)
        params = resp.json["components"]["parameters"]
        missing = [
            name for name, param in params.items()
            if param.get("in") == "query" and not param.get("description")
            and not param.get("schema", {}).get("description")
        ]
        assert not missing

    def test_openapi_includes_schema(self):
        resp = self.app.get(sd.openapi_json_service.path, headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json
        assert "$id" in body["components"]["schemas"]["CWL"]
        assert body["components"]["schemas"]["CWL"]["$id"] == sd.CWL_SCHEMA_URL

    @pytest.mark.oap_part5
    def test_openapi_includes_processes_options(self):
        """
        Tests [OGC API Processes Part 5] that the process-listing OPTIONS operation is included in OpenAPI.
        """
        resp = self.app.get(sd.openapi_json_service.path, headers=self.json_headers)
        assert resp.status_code == 200
        operation = resp.json["paths"][sd.processes_service.path]["options"]
        assert set(operation["tags"]) == {sd.TAG_PROCESSES, sd.TAG_GETCAPABILITIES, sd.TAG_DEPLOY}

    @pytest.mark.oap_part2
    @pytest.mark.oac_part5
    def test_openapi_includes_process_options(self):
        """
        Tests *OGC API Common Part 5* that the process ``OPTIONS`` operation is included in OpenAPI.
        """
        resp = self.app.get(sd.openapi_json_service.path, headers=self.json_headers)
        assert resp.status_code == 200
        operation = resp.json["paths"][sd.process_service.path]["options"]
        assert set(operation["tags"]) == {sd.TAG_PROCESSES, sd.TAG_DESCRIBEPROCESS, sd.TAG_DEPLOY}

    @pytest.mark.oac_part1
    def test_conformance_problem_details(self):
        """
        Tests that advertised *OGC API - Common - Part 1* problem details match API error responses.
        """
        response = self.app.get(
            sd.api_conformance_service.path, params={"category": "all"}, headers=self.json_headers,
        )
        assert (
            f"{sd.OGC_API_COMMON_PART1_BASE_URI}/rec/core/problem-details"
            in response.json["conformsTo"]
        )
        for path in ["/processes/missing-common1-process", "/jobs/00000000-0000-0000-0000-000000000000"]:
            error = self.app.get(path, headers=self.json_headers, status=404)
            assert error.content_type == ContentType.APP_PROBLEM_JSON
            assert error.json["title"]
            assert error.json["type"]
            assert error.json["status"] == 404

    def test_openapi_process_patch_content_types(self):
        """
        Tests that metadata update request media types are exposed in OpenAPI.
        """
        response = self.app.get(sd.openapi_json_service.path, headers=self.json_headers)
        operation = response.json["paths"][sd.process_service.path]["patch"]
        assert set(operation["requestBody"]["content"]) == set(sd.PatchProcessContentType.validator.choices)

    @pytest.mark.oap_part2
    @pytest.mark.oac_part5
    def test_conformance_common_part5(self):
        """
        Tests *OGC API Common Part 5* that conformance of implemented requirements is advertised.
        """
        resp = self.app.get(sd.api_conformance_service.path, params={"category": "all"}, headers=self.json_headers)
        assert resp.status_code == 200
        conformance = set(resp.json["conformsTo"])
        base = sd.OGC_API_COMMON_PART5_BASE_URI
        for ref in [
            "/conf/create-replace-delete/options",
            "/conf/update/options",
            "/req/create-replace-delete/options-op",
            "/req/create-replace-delete/options-response",
            "/req/create-replace-delete/options-accept-post",
            "/req/update/options-accept-patch",
            "/conf/create-replace-delete/replace-rid",
            "/conf/create-replace-delete/replace-exceptions",
            "/conf/update/update-rid",
            "/req/create-replace-delete/put-rid",
            "/req/create-replace-delete/put-rid-exception",
            "/req/update/rid",
            "/conf/return-resource-representation-in-response/prefer",
            "/req/return-resource-representation-in-response/response",
        ]:
            assert f"{base}{ref}" in conformance

    def test_openapi_jobs_create_description(self):
        """
        Ensure the correct docstring is picked up by multiple service decorators across view functions.

        .. seealso::
            - :func:`weaver.wps_restapi.jobs.jobs.create_job`
            - :func:`weaver.wps_restapi.jobs.jobs.create_job_unsupported_media_type`
        """
        resp = self.app.get(sd.openapi_json_service.path, headers=self.json_headers)
        assert resp.status_code == 200
        body = resp.json

        for field in ["summary", "description"]:
            desc = body["paths"][sd.jobs_service.path]["post"].get(field, "")
            assert not desc or "Create a new processing job" in desc

    def test_status_unauthorized_and_forbidden(self):
        """
        Validates that 401/403 status codes are correctly handled and that the appropriate one is returned.

        Shouldn't be the default behaviour to employ 403 on both cases.
        """
        # mock any function called inside the corresponding views just so that the exception is raised
        # check for the resulting status code to see if that raised HTTP exception was correctly handled
        with mock.patch("weaver.wps_restapi.api.api_frontpage_body", side_effect=HTTPUnauthorized):
            resp = self.app.get(sd.api_frontpage_service.path, headers=self.json_headers, expect_errors=True)
            assert resp.status_code == 401
        with mock.patch("weaver.wps_restapi.api.api_frontpage_body", side_effect=HTTPForbidden):
            resp = self.app.get(sd.api_frontpage_service.path, headers=self.json_headers, expect_errors=True)
            assert resp.status_code == 403

    def test_status_not_found_and_method_not_allowed(self):
        """
        Validates that 404/405 status codes are correctly handled and that the appropriate one is returned.

        Shouldn't be the default behaviour to employ 404 on both cases.
        """
        resp = self.app.post("/random", headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 404

        # test an existing route with wrong method, shouldn't be the default '404' on both cases
        resp = self.app.post(sd.api_frontpage_service.path, headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 405


@pytest.mark.functional
class GenericApiRoutesPrefixedTestCase(WpsConfigBase):
    settings = {
        "weaver.wps_restapi": True,
        "weaver.wps_restapi_path": "/ogcapi"
    }

    def test_base_api_non_prefixed(self):
        resp = self.app.get("/")
        assert resp.status_code == 200
        assert resp.content_type == ContentType.APP_JSON
        assert resp.json["title"] == "Weaver"

    def test_base_api_prefixed_redirect(self):
        resp = self.app.get("/ogcapi/")
        assert resp.status_code == 302
        resp = resp.follow()
        assert resp.status_code == 200
        assert resp.content_type == ContentType.APP_JSON
        assert resp.json["title"] == "Weaver"

    def test_ogc_api_prefixed(self):
        resp = self.app.get("/processes", expect_errors=True)
        assert resp.status_code == 404
        resp = self.app.get("/ogcapi/processes", expect_errors=True)
        assert resp.status_code == 200

    @parameterized.expand(itertools.product(
        ["f", "format"],
        [OutputFormat.JSON, OutputFormat.YAML],
        ["/api", "/ogcapi/api"],
    ))
    def test_swagger_api_redirect_format_query(self, format_query, format_value, api_path):
        resp = self.app.get(api_path, params={format_query: format_value})
        resp = resp.maybe_follow()
        assert resp.status_code == 200
        if format_value == OutputFormat.JSON:
            assert "json" in resp.content_type
            assert "openapi" in resp.json
        else:
            assert "json" not in resp.content_type
            assert "openapi" in resp.text

    @parameterized.expand(itertools.product(
        [ContentType.APP_JSON, ContentType.APP_OAS_JSON, ContentType.APP_YAML],
        ["/api", "/ogcapi/api"],
    ))
    def test_swagger_api_redirect_accept_header(self, accept_header, api_path):
        resp = self.app.get(api_path, headers={"Accept": accept_header})
        resp = resp.maybe_follow()
        assert resp.status_code == 200
        if "json" in accept_header:
            assert "json" in resp.content_type
            assert "openapi" in resp.json
        else:
            assert resp.content_type == accept_header
            assert "openapi" in resp.text


@pytest.mark.functional
class WpsRestApiProcessesNoHTMLTest(WpsConfigBase):
    settings = {
        "weaver.url": "https://localhost",
        "weaver.wps_restapi_html": False,
    }

    def test_frontpage_html(self):
        resp = self.app.get("/", headers=self.json_headers)
        assert resp.status_code == 200
        html_param = [param for param in resp.json["parameters"] if param["name"] == "html"]
        assert len(html_param) == 1
        assert not html_param[0]["enabled"]

    def test_conformance_no_html(self):
        resp = self.app.get("/conformance", headers=self.json_headers)
        assert resp.status_code == 200
        html_conformance = [conf for conf in resp.json["conformsTo"] if "html" in conf]
        assert not html_conformance


@pytest.mark.functional
class RebasedApiRoutesTestCase(unittest.TestCase):
    proxy_calls = []        # type: List[Tuple[str, str]]
    proxy_path = None       # type: str
    app_host = None         # type: str
    app_base_url = None     # type: str

    @classmethod
    def redirect_api_view(cls, request):
        path = request.url.replace(cls.proxy_path, "")  # noqa
        cls.proxy_calls.append((request.url, path))
        return HTTPFound(location=path)

    @classmethod
    def setUpClass(cls):
        cls.proxy_path = "/weaver-proxy"
        cls.app_host = "localhost"
        cls.app_base_url = f"http://{cls.app_host}"
        cls.app_proxy_url = cls.app_base_url + cls.proxy_path
        cls.app_proxy_json = cls.proxy_path + sd.openapi_json_service.path
        cls.app_proxy_ui = cls.proxy_path + sd.api_swagger_ui_service.path
        cls.json_headers = {"Accept": ContentType.APP_JSON}

    def setUp(self):
        self.proxy_calls = []

    def test_swagger_api_request_base_path_proxied(self):
        """
        Validates that Swagger JSON properly redefines the host/path to test live requests on Swagger UI when the app's
        URI resides behind a proxy pass redirect path as specified by setting ``weaver.url``.
        """

        # fake "proxy" derived path for testing simulated server proxy pass
        # create redirect views to simulate the server proxy pass
        config = get_test_weaver_config(settings={"weaver.url": self.app_proxy_url})  # real access proxy path in config
        test_app = get_test_weaver_app(config=config)

        config = pyramid.testing.setUp(settings={})
        config.add_route(name="proxy", path=self.proxy_path, pattern=f"{self.proxy_path}/{{remain:.*}}")
        config.add_view(self.redirect_api_view, route_name="proxy")
        redirect_app = WebTestApp(config.make_wsgi_app())

        # setup environment that would define the new weaver location for the proxy pass
        resp = redirect_app.get(self.app_proxy_json, headers=self.json_headers)
        assert resp.status_code == 302, "Request should be at proxy level at this point."
        resp.test_app = test_app  # replace object to let follow redirect correctly
        resp = resp.follow()
        assert resp.status_code == 200
        assert resp.json["host"] == self.app_host
        assert resp.json["basePath"] == self.proxy_path, (
            "Proxy path specified by setting 'weaver.url' should be used in API definition to allow live requests."
        )

        # validate that swagger UI still renders and has valid URL
        resp = redirect_app.get(self.app_proxy_ui)
        assert resp.status_code == 302, "Request should be at proxy level at this point."
        resp.test_app = test_app  # replace object to let follow redirect correctly
        resp = resp.follow()
        assert resp.status_code == 200
        assert f"<title>{sd.API_TITLE}</title>" in resp.text

    def test_swagger_api_request_base_path_original(self):
        """
        Validates that Swagger JSON properly uses the original host/path to test live requests on Swagger UI when the
        app's URI results direct route access.
        """
        # base app without proxy pass
        # ensure that setting that would define the weaver's location is not defined for local app
        config = get_test_weaver_config(settings={"weaver.url": None})
        testapp = get_test_weaver_app(config)

        resp = testapp.get(sd.openapi_json_service.path, headers=self.json_headers)
        assert resp.status_code == 200, "API definition should be accessed directly"
        assert resp.json["host"] in [self.app_host, f"{self.app_host}:80"]
        assert resp.json["basePath"] == sd.api_frontpage_service.path

        resp = testapp.get(sd.api_swagger_ui_service.path)
        assert resp.status_code == 200, "API definition should be accessed directly"
        assert f"<title>{sd.API_TITLE}</title>" in resp.text
