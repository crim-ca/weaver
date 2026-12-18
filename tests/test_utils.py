# pylint: disable=C0103,invalid-name
import base64
import contextlib
import functools
import inspect
import io
import itertools
import json
import os
import random
import re
import shutil
import tempfile
import uuid
from datetime import datetime
from typing import TYPE_CHECKING
from urllib.parse import quote, urlparse

import mock
import pytest
import pytz
import responses
from beaker.cache import cache_region
from mypy_boto3_s3.literals import RegionName
from packaging.version import InvalidVersion, Version as PackageVersion
from pyramid.httpexceptions import (
    HTTPConflict,
    HTTPCreated,
    HTTPError as PyramidHTTPError,
    HTTPGatewayTimeout,
    HTTPInternalServerError,
    HTTPNotFound,
    HTTPOk
)
from pyramid.request import Request as PyramidRequest
from pywps.response.status import WPS_STATUS
from requests import Response
from requests.exceptions import HTTPError as RequestsHTTPError
from werkzeug import Request as WerkzeugRequest

from tests.utils import (
    MOCK_AWS_REGION,
    mocked_aws_config,
    mocked_aws_s3,
    mocked_aws_s3_bucket_test_file,
    mocked_file_response,
    mocked_file_server,
    setup_test_file_hierarchy
)
from weaver import ogc_definitions as ogc_def, xml_util
from weaver.formats import ContentEncoding, ContentType, repr_json
from weaver.status import JOB_STATUS_CATEGORIES, STATUS_PYWPS_IDS, STATUS_PYWPS_MAP, Status, StatusCompliant, map_status
from weaver.utils import (
    AWS_S3_BUCKET_REFERENCE_PATTERN,
    AWS_S3_REGIONS,
    Lazify,
    NullType,
    OutputMethod,
    PathMatchingMethod,
    Version,
    VersionFormat,
    VersionLevel,
    accepts_gzip_encoding,
    apply_number_with_unit,
    assert_sane_name,
    bytes2str,
    compute_file_digest_multibase,
    create_metalink,
    datetime_rfc3339,
    explode_headers,
    fetch_directory,
    fetch_file,
    find_datetimes,
    get_any_value,
    get_base_url,
    get_coordinates_bbox,
    get_path_kvp,
    get_request_args,
    get_request_options,
    get_response_profile,
    get_sane_name,
    get_secure_directory_name,
    get_secure_filename,
    get_secure_path,
    get_ssl_verify_option,
    get_url_without_query,
    get_value_bbox,
    is_crs_wgs84,
    is_valid_url,
    localize_datetime,
    make_dirs,
    make_link_header,
    merge_bbox,
    null,
    parse_bbox_values,
    parse_content_id,
    parse_datetime,
    parse_kvp,
    parse_link_header,
    parse_number_with_unit,
    pass_http_error,
    request_extra,
    resolve_s3_from_http,
    resolve_s3_http_options,
    resolve_s3_reference,
    retry_on_condition,
    str2bytes,
    validate_bbox_wgs84,
    validate_s3,
    xml_path_elements,
    xml_strip_ns
)

# WARNING: make sure to reset cache after use since state is applied globally, could break other tests
from weaver.utils import get_caller_name, setup_cache  # isort:skip # noqa: E402

if TYPE_CHECKING:
    from typing import Any, Dict, List, Optional, Tuple, Type

    from responses import _Body as BodyType  # noqa: W0212

    from tests.utils import S3Scheme
    from weaver.typedefs import AnyRequestType, HeadersType, SettingsType
    from weaver.utils import AnyDownloadOutputMethod, AnyRequestMethod, RequestOptions

AWS_S3_REGION_SUBSET = set(random.choices(AWS_S3_REGIONS, k=4))
AWS_S3_REGION_SUBSET_WITH_MOCK = {MOCK_AWS_REGION} | AWS_S3_REGION_SUBSET
AWS_S3_REGION_NON_DEFAULT = list(AWS_S3_REGION_SUBSET_WITH_MOCK - {MOCK_AWS_REGION})[0]

KNOWN_STATUSES = set(Status.values()) - {Status.UNKNOWN}

# pylint: disable=R1732,W1514  # not using with open + encoding


@pytest.fixture(autouse=True)
def reset_cache():
    """
    Fixture automatically applied for all test combinations in this module to reset caches and their configurations.

    This is to minimize the impact of caches incorrectly reset, which could cause invalid initial states between tests
    or between distinct parametrization values for a same test.

    .. seealso::
        See the ``WARNING`` note on :func:`setup_cache` import.
    """
    setup_cache({})
    yield  # test
    setup_cache({})


def test_lazify():
    called_counter = [0]

    def call():
        called_counter[0] += 1
        return "test"

    # validate handling of caching/lazy formatting
    text = Lazify(call)
    assert isinstance(text, str)
    assert isinstance(text, Lazify)
    assert text != "test"
    assert called_counter[0] == 0
    assert repr(text) == "Lazify(tests.test_utils.call) <lazy>"
    assert called_counter[0] == 0
    assert f"{text!s}" == "test"
    assert called_counter[0] == 1
    assert repr(text) == "Lazify(tests.test_utils.call) <computed>"
    assert f"{text!s}" == "test"  # expect cached value reused
    assert called_counter[0] == 1, "computed value should have been cached and reused"

    # validate core string methods
    msg = "other string operations are expected to work seamlessly as any normal string"
    assert text.upper() == "TEST", msg
    assert text.lower() == "test", msg
    assert text.title() == "Test", msg
    assert text.title().join([text.lower(), text.upper()]) == "testTestTEST", msg


def test_null_operators():
    if null:
        raise AssertionError("null should not pass if clause")
    n = null.__class__
    assert null == n
    assert null == n()
    assert null.__class__ == n
    assert null.__class__ == n()
    # pylint: disable=C0121,singleton-comparison
    assert null != None     # noqa: E711
    assert null is not None
    assert bool(null) is False
    assert (null or "not-null") == "not-null"


def test_null_singleton():
    n1 = NullType()
    n2 = NullType()
    # pylint: disable=C0123,unidiomatic-typecheck
    assert type(null) is NullType
    assert null is n1
    assert null is n2
    assert n1 is n2


def test_is_url_valid():
    assert is_valid_url("http://somewhere.org") is True
    assert is_valid_url("https://somewhere.org/my/path") is True
    assert is_valid_url("file:///my/path") is True
    assert is_valid_url("/my/path") is False
    assert is_valid_url(None) is False


@pytest.mark.parametrize("version,expected,parts", [
    (None, "0.0.0", (0, 0, 0)),
    (0, "0.0.0", (0, 0, 0)),
    (1, "1.0.0", (1, 0, 0)),
    (1.2, "1.2.0", (1, 2, 0)),
    ("1", "1.0.0", (1, 0, 0)),
    ("1.2", "1.2.0", (1, 2, 0)),
    ("1.2.3", "1.2.3", (1, 2, 3)),
    ([], "0.0.0", (0, 0, 0)),
    ((), "0.0.0", (0, 0, 0)),
    ([1], "1.0.0", (1, 0, 0)),
    ((1, 2), "1.2.0", (1, 2, 0)),
    ([1, 2, 3], "1.2.3", (1, 2, 3)),
    ((1, 2, 3), "1.2.3", (1, 2, 3)),
    (PackageVersion("1.2"), "1.2.0", (1, 2, 0)),
    (Version("1.2"), "1.2.0", (1, 2, 0)),
    ("0.1.3.dev10", "0.1.3.dev10", (0, 1, 3)),
    ("v1.2-dev1", "1.2.0.dev1", (1, 2, 0)),
    ("1.2rc1", "1.2.0rc1", (1, 2, 0)),
    ("1!2.3rc1", "1!2.3.0rc1", (2, 3, 0)),
    ("1.2.post1.dev2+LOCAL", "1.2.0.post1.dev2+local", (1, 2, 0)),
    (PackageVersion("1.2.dev1"), "1.2.0.dev1", (1, 2, 0)),
    (Version("1.2.dev1"), "1.2.0.dev1", (1, 2, 0)),
])
def test_version_representations(version, expected, parts):
    """
    Tests normalization of supported input representations and suffix-preserving output formats.
    """
    result = Version(version)
    assert str(result) == expected
    assert result.as_format(VersionFormat.STRING) == expected
    assert result.as_format(VersionFormat.OBJECT) is result
    assert result.as_format(VersionFormat.PARTS) == parts
    assert Version(result) == result


@pytest.mark.parametrize("version", ["not-a-version", "1.2.invalid", object()])
def test_version_invalid(version):
    """
    Tests that invalid versions are rejected rather than silently defaulted.
    """
    with pytest.raises(InvalidVersion):
        Version(version)


@pytest.mark.parametrize("version,level,expected", [
    ("0.1.0", VersionLevel.PATCH, False),
    ("1.0.1", VersionLevel.PATCH, False),
    ("1.2.1", VersionLevel.PATCH, False),
    ("1.2.3", VersionLevel.PATCH, False),
    ("1.3.0", VersionLevel.PATCH, False),
    ("1.3.1", VersionLevel.PATCH, False),
    ("1.4.5", VersionLevel.PATCH, False),  # no 1.4.x to update from
    ("0.1.0", VersionLevel.MINOR, False),
    ("0.1.4", VersionLevel.MINOR, False),
    ("1.2.5", VersionLevel.MINOR, False),
    ("1.3.2", VersionLevel.MINOR, False),
    ("2.0.0", VersionLevel.MINOR, False),  # no 2.x to update from
    ("2.1.3", VersionLevel.MINOR, False),
    ("0.1.0", VersionLevel.MAJOR, False),
    ("0.1.4", VersionLevel.MAJOR, False),
    ("0.2.0", VersionLevel.MAJOR, False),
    ("0.2.9", VersionLevel.MAJOR, False),
    ("1.2.5", VersionLevel.MAJOR, False),
    ("1.3.2", VersionLevel.MAJOR, False),
    ("1.4.0", VersionLevel.MAJOR, False),
    ("0.1.3", VersionLevel.PATCH, True),
    ("1.2.5", VersionLevel.PATCH, True),
    ("1.3.2", VersionLevel.PATCH, True),
    ("0.2.0", VersionLevel.MINOR, True),
    ("0.2.1", VersionLevel.MINOR, True),
    ("0.3.0", VersionLevel.MINOR, True),
    ("1.4.0", VersionLevel.MINOR, True),
    ("1.5.0", VersionLevel.MINOR, True),
    ("2.0.0", VersionLevel.MAJOR, True),
    ("2.1.3", VersionLevel.MAJOR, True),
])
@pytest.mark.parametrize("version_format", VersionFormat.values())
def test_version_is_update(version, level, expected, version_format):
    """
    Tests semantic update levels for existing release branches across supported representations.
    """
    versions = [
        "0.1.2",
        "1.0.3",
        "1.2.0",
        "1.2.3",
        "1.2.4",
        "1.3.1",
    ]
    random.shuffle(versions)  # method must not depend on input order
    versions = [Version(value).as_format(version_format) for value in versions]
    version = Version(version).as_format(version_format)
    assert Version(version).is_update(iter(versions), level) is expected


@pytest.mark.parametrize("version,taken_versions,level,expected", [
    ("0.1.3.dev1", [], VersionLevel.PATCH, True),
    ("0.1.3.dev1", ["0.1.3.dev1"], VersionLevel.PATCH, False),
    ("0.1.3.dev2", ["0.1.3.dev1"], VersionLevel.PATCH, True),
    ("0.1.3.dev10", ["0.1.3.dev2"], VersionLevel.PATCH, True),
    ("0.1.3.dev2", ["0.1.3.dev10"], VersionLevel.PATCH, False),
    ("0.1.3.dev2", ["0.1.3.dev1", "0.1.3.dev10"], VersionLevel.PATCH, False),
    ("0.1.3", ["0.1.3.dev1"], VersionLevel.PATCH, True),
    ("0.1.3.dev1", ["0.1.3"], VersionLevel.PATCH, False),
    ("0.1.3rc1", ["0.1.3.dev1"], VersionLevel.PATCH, True),
    ("0.1.4.dev1", ["0.1.3"], VersionLevel.PATCH, True),
    ("0.1.3.dev2", ["0.1.3.dev1", "0.2.0"], VersionLevel.PATCH, True),
    ("0.1.3.dev2", ["0.1.3.dev1", "0.1.4.dev1"], VersionLevel.PATCH, False),
    ("0.1.3.dev2", ["0.1.3.dev1"], VersionLevel.MINOR, False),
    ("0.1.3.dev2", ["0.1.3.dev1"], VersionLevel.MAJOR, False),
    ("0.2.0.dev1", ["0.1.3.dev1"], VersionLevel.MINOR, True),
    ("0.2.0.dev2", ["0.2.0.dev1"], VersionLevel.MINOR, False),
    ("1.0.0.dev1", ["0.1.3.dev1"], VersionLevel.MAJOR, True),
    ("1.0.0.dev2", ["1.0.0.dev1"], VersionLevel.MAJOR, False),
])
@pytest.mark.parametrize("version_format", [VersionFormat.STRING, VersionFormat.OBJECT])
def test_version_is_update_with_suffix(version, taken_versions, level, expected, version_format):
    """
    Tests that update validation respects suffix ordering without bypassing required release-level changes.
    """
    version = Version(version).as_format(version_format)
    versions = [Version(value).as_format(version_format) for value in taken_versions]
    assert Version(version).is_update(versions, level) is expected


def test_get_url_without_query():
    url_h = "http://some-host.com/wps"
    url_q = f"{url_h}?service=WPS"
    url_p = urlparse(url_q)
    assert get_url_without_query(url_q) == url_h
    assert get_url_without_query(url_p) == url_h
    assert get_url_without_query(url_h) == url_h


def test_get_base_url():
    assert get_base_url("http://localhost:8094/wps") == "http://localhost:8094/wps"
    assert get_base_url("http://localhost:8094/wps?service=wps&request=getcapabilities") == \
        "http://localhost:8094/wps"
    assert get_base_url("https://localhost:8094/wps?service=wps&request=getcapabilities") == \
        "https://localhost:8094/wps"
    with pytest.raises(ValueError):
        get_base_url("ftp://localhost:8094/wps")


def test_xml_path_elements():
    assert xml_path_elements("/ows/proxy/lovely_bird") == ["ows", "proxy", "lovely_bird"]
    assert xml_path_elements("/ows/proxy/lovely_bird/") == ["ows", "proxy", "lovely_bird"]
    assert xml_path_elements("/ows/proxy/lovely_bird/ ") == ["ows", "proxy", "lovely_bird"]


def test_xml_strip_ns():
    wps_xml = """
<wps100:Execute
xmlns:wps100="http://www.opengis.net/wps/1.0.0"
xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
service="WPS"
version="1.0.0"
xsi:schemaLocation="http://www.opengis.net/wps/1.0.0 http://schemas.opengis.net/wps/1.0.0/wpsExecute_request.xsd"/>"""

    doc = xml_util.fromstring(wps_xml)
    assert doc.tag == "{http://www.opengis.net/wps/1.0.0}Execute"
    xml_strip_ns(doc)
    assert doc.tag == "Execute"


class MockRequest(object):
    def __init__(self, url, headers=None):
        self.url = url
        self.headers = headers or {}

    @property
    def query_string(self):
        return urlparse(self.url).query


def raise_http_error(http):
    raise http("Excepted raise HTTPError")


def make_http_error(http):
    # type: (PyramidHTTPError) -> Type[RequestsHTTPError]
    err = RequestsHTTPError
    err.status_code = http.code
    return err


def test_pass_http_error_doesnt_raise_single_pyramid_error():
    http_errors = [HTTPNotFound, HTTPInternalServerError]
    for err in http_errors:
        # test try/except
        try:
            # normal usage try/except
            try:
                raise_http_error(err)
            except Exception as ex:
                pass_http_error(ex, err)
        except PyramidHTTPError:
            pytest.fail("PyramidHTTPError should be ignored but was raised.")


def test_pass_http_error_doesnt_raise_multi_pyramid_error():
    http_errors = [HTTPNotFound, HTTPInternalServerError]
    for err in http_errors:
        # test try/except
        try:
            # normal usage try/except
            try:
                raise_http_error(err)
            except Exception as ex:
                pass_http_error(ex, http_errors)
        except PyramidHTTPError:
            pytest.fail("PyramidHTTPError should be ignored but was raised.")


def test_pass_http_error_doesnt_raise_requests_error():
    http_errors = [HTTPNotFound, HTTPInternalServerError]
    for err in http_errors:
        req_err = make_http_error(err)  # noqa
        # test try/except
        try:
            # normal usage try/except
            try:
                raise_http_error(req_err)
            except Exception as ex:
                pass_http_error(ex, err)
        except RequestsHTTPError:
            pytest.fail("RequestsHTTPError should be ignored but was raised.")


def test_pass_http_error_raises_pyramid_error_with_single_pyramid_error():
    with pytest.raises(HTTPNotFound):
        try:
            raise_http_error(HTTPNotFound)
        except Exception as ex:
            pass_http_error(ex, HTTPConflict)


def test_pass_http_error_raises_pyramid_error_with_multi_pyramid_error():
    with pytest.raises(HTTPNotFound):
        try:
            raise_http_error(HTTPNotFound)
        except Exception as ex:
            pass_http_error(ex, [HTTPConflict, HTTPInternalServerError])


def test_pass_http_error_raises_requests_error_with_single_pyramid_error():
    with pytest.raises(RequestsHTTPError):
        try:
            raise_http_error(make_http_error(HTTPNotFound))  # noqa
        except Exception as ex:
            pass_http_error(ex, HTTPConflict)


def test_pass_http_error_raises_requests_error_with_multi_pyramid_error():
    with pytest.raises(RequestsHTTPError):
        try:
            raise_http_error(make_http_error(HTTPNotFound))  # noqa
        except Exception as ex:
            pass_http_error(ex, [HTTPConflict, HTTPInternalServerError])


def test_pass_http_error_raises_other_error_with_single_pyramid_error():
    with pytest.raises(ValueError):
        try:
            raise ValueError("Test Error")
        except Exception as ex:
            pass_http_error(ex, HTTPConflict)


def test_pass_http_error_raises_other_error_with_multi_pyramid_error():
    with pytest.raises(ValueError):
        try:
            raise ValueError("Test Error")
        except Exception as ex:
            pass_http_error(ex, [HTTPConflict, HTTPInternalServerError])


@pytest.mark.parametrize(
    ["compliance", "status"],
    itertools.product(
        list(StatusCompliant),
        itertools.chain.from_iterable(
            [
                status.lower(),
                status.upper(),
                status.capitalize(),
                f"Process{status.capitalize()}"
            ]
            for status in KNOWN_STATUSES
        )
    )
)
def test_map_status_compliant(compliance, status):
    # type: (StatusCompliant, str) -> None
    assert map_status(status, compliance) in JOB_STATUS_CATEGORIES[compliance]


@pytest.mark.parametrize(
    ["compliance", "status", "expected"],
    list(
        itertools.product(
            [StatusCompliant.OGC],
            [Status.SUCCESSFUL, Status.SUCCEEDED, Status.FINISHED],
            [Status.SUCCESSFUL],
        )
    ) + list(
        itertools.product(
            [StatusCompliant.OWSLIB, StatusCompliant.PYWPS],
            [Status.SUCCESSFUL, Status.SUCCEEDED, Status.FINISHED],
            [Status.SUCCEEDED],
        )
    ) + list(
        itertools.product(
            [StatusCompliant.OPENEO],
            [Status.SUCCESSFUL, Status.SUCCEEDED, Status.FINISHED],
            [Status.FINISHED],
        )
    )
)
def test_map_status_back_compatibility_and_special_cases(compliance, status, expected):
    result = map_status(status, compliance)
    assert result == expected


@pytest.mark.parametrize(
    ["status_index"],
    [[idx] for idx in range(len(WPS_STATUS)) if STATUS_PYWPS_MAP[idx] != Status.UNKNOWN],
)
def test_map_status_pywps_compliant_as_int_statuses(status_index):
    status = map_status(status_index, StatusCompliant.PYWPS)
    assert status in JOB_STATUS_CATEGORIES[StatusCompliant.PYWPS]
    assert status == STATUS_PYWPS_MAP[status_index]


def test_map_status_pywps_back_and_forth():
    for s, i in STATUS_PYWPS_MAP.items():
        assert STATUS_PYWPS_IDS[i] == s


def test_get_sane_name_replace():
    kw = {"assert_invalid": False, "max_len": 25}
    assert get_sane_name("Hummingbird", **kw) == "Hummingbird"
    assert get_sane_name("MapMint Demo Instance", **kw) == "MapMint_Demo_Instance"
    assert get_sane_name(None, **kw) is None  # noqa
    assert get_sane_name("12", **kw) is None
    assert get_sane_name(" ab c ", **kw) == "ab_c"
    assert get_sane_name("a_much_to_long_name_for_this_test", **kw) == "a_much_to_long_name_for_t"


def test_assert_sane_name():
    test_cases_invalid = [
        None,
        "12",   # too short
        " ab c ",
        "MapMint Demo Instance",
        "double--dashes_not_ok",
        "-start_dash_not_ok",
        "end_dash_not_ok-",
        "no_exclamation!point",
        "no_interrogation?point",
        "no_slashes/allowed",
        "no_slashes\\allowed",
    ]
    for test in test_cases_invalid:
        with pytest.raises(ValueError):
            assert_sane_name(test)

    test_cases_valid = [
        "Hummingbird",
        "short",
        "a_very_long_name_for_this_test_is_ok_if_max_len_is_none",
        "AlTeRnAtInG_cApS"
        "middle-dashes-are-ok",
        "underscores_also_ok",
    ]
    for test in test_cases_valid:
        assert_sane_name(test)


def test_str2bytes():
    # pylint: disable=W1406,redundant-u-string-prefix  # left for readability
    assert str2bytes(b"test-bytes") == b"test-bytes"
    assert str2bytes(u"test-unicode") == b"test-unicode"


def test_bytes2str():
    # pylint: disable=W1406,redundant-u-string-prefix  # left for readability
    assert bytes2str(b"test-bytes") == u"test-bytes"
    assert bytes2str(u"test-unicode") == u"test-unicode"


class PseudoRequest(object):
    query_string = ""

    def __init__(self, *_):
        ...


class BadQueryStringTypeRequest(PseudoRequest):
    @property
    def args(self):
        raise AttributeError

    @property
    def params(self):
        raise AttributeError


@pytest.mark.parametrize(
    ["request_cls", "converter", "query_string_expect_params"],
    itertools.product(
        [PyramidRequest, WerkzeugRequest, PseudoRequest, BadQueryStringTypeRequest],
        [str, str2bytes],
        [
            ("", {}),
            ("param=", {"param": ""}),
            ("param=value", {"param": "value"}),
            ("param=val1,val2", {"param": "val1,val2"}),
            ("param1=val1,val2&param2=val3", {"param1": "val1,val2", "param2": "val3"}),
        ]
    )
)
def test_get_request_args(request_cls, converter, query_string_expect_params):
    query_string, expect_params = query_string_expect_params
    request = request_cls({})
    request.query_string = converter(query_string)
    result = get_request_args(request)
    assert dict(result) == expect_params


def test_get_ssl_verify_option():
    assert get_ssl_verify_option("get", "http://test.com", {}) is True
    assert get_ssl_verify_option("get", "http://test.com", {"weaver.ssl_verify": False}) is False
    assert get_ssl_verify_option("get", "http://test.com", {"weaver.ssl_verify": True}) is True
    assert get_ssl_verify_option("get", "http://test.com", {"weaver.request_options": {
        "requests": [{"url": "http://test.com/", "method": "get"}]}
    }) is True
    assert get_ssl_verify_option("get", "http://test.com", {"weaver.request_options": {
        "requests": [{"url": "http://test.com/", "method": "get", "verify": False}]}
    }) is False
    assert get_ssl_verify_option("get", "http://test.com", {"weaver.request_options": {
        "requests": [{"url": "http://other.com/", "method": "get", "verify": False}]}
    }) is True
    assert get_ssl_verify_option("get", "http://test.com/valid-path", {"weaver.request_options": {
        "requests": [{"url": "http://test.com/*", "method": "get", "verify": False}]}
    }) is False
    assert get_ssl_verify_option("get", "http://test.com/invalid", {"weaver.request_options": {
        "requests": [{"url": "http://test.com/valid*", "method": "get", "verify": False}]}
    }) is True
    assert get_ssl_verify_option("get", "http://test.com/invalid/other", {"weaver.request_options": {
        "requests": [{"url": ["http://test.com/valid*", "http://test.com/*/other"], "method": "get", "verify": False}]}
    }) is False
    assert get_ssl_verify_option("get", "http://test.com/valid", {"weaver.request_options": {
        "requests": [{"url": ["http://test.com/valid*"], "method": "post", "verify": False}]}
    }) is True
    assert get_ssl_verify_option("get", "http://test.com/invalid", {
        "weaver.ssl_verify": False,
        "weaver.request_options": {
            "requests": [{"url": "http://test.com/valid*", "method": "get", "verify": True}]}
    }) is False
    assert get_ssl_verify_option("get", "http://test.com/invalid", {
        "weaver.ssl_verify": True,
        "weaver.request_options": {
            "requests": [{"url": "http://test.com/valid*", "method": "get", "verify": False}]}
    }) is True
    assert get_ssl_verify_option("get", "http://test.com/valid/good-path", {
        "weaver.ssl_verify": True,
        "weaver.request_options": {
            "requests": [{"url": "http://test.com/valid/*", "method": "get", "verify": False}]}
    }) is False
    any_wps_url = "http://test.com/wps"
    any_wps_conf = {
        "weaver.ssl_verify": True,
        "weaver.request_options": {
            "requests": [{"url": any_wps_url, "verify": False}]
        }
    }
    tests = [
        ("GET", "service=WPS&request=GetCapabilities&version=1.0.0"),
        ("GET", "service=WPS&request=DescribeProcess&version=1.3.0&identifier=test"),
        ("POST", "service=WPS&request=Execute&version=2.0.0&identifier=test"),
    ]
    for method, queries in tests:
        url = f"{any_wps_url}?{queries}"
        assert get_ssl_verify_option(method, url, any_wps_conf)


@pytest.mark.parametrize(
    ["method", "url", "request_options_spec", "expect_request_options"],
    [
        (
            "GET",
            "http://test.com",
            {
                "weaver.request_options": {
                    "requests": [
                        {"url": "http://*", "verify": False}
                    ]
                }
            },
            {"verify": False}
        ),
        (
            "GET",
            "http://test.com",
            {
                "weaver.request_options": {
                    "requests": [
                        {"url": "http://*", "timeout": 10, "method": "POST"},
                        {"url": "http://*", "timeout": 20, "method": "*"},
                    ]
                }
            },
            {"timeout": 20}
        ),
        (
            "POST",
            "http://test.com",
            {
                "weaver.request_options": {
                    "requests": [
                        {"url": "http://*", "timeout": 10, "method": "POST"},
                        {"url": "http://*", "timeout": 20, "method": "*"},
                    ]
                }
            },
            {"timeout": 10}
        ),
        (
            "GET",
            "http://test.com",
            {
                "weaver.request_options": {
                    "requests": [
                        {"url": "http://test.com/*", "verify": False}
                    ]
                }
            },
            {"verify": False}
        ),
        (
            "GET",
            "http://test.com",
            {
                "weaver.request_options": {
                    "requests": [
                        {"url": "http://test.com/*", "verify": False, "timeout": 10}
                    ]
                }
            },
            {"verify": False, "timeout": 10}
        ),
        (
            "GET",
            "http://test.com",
            {
                "weaver.request_options": {
                    "requests": [
                        {"url": "http://other.com/*", "verify": False},
                        {"url": "http://test.com/*", "verify": True, "timeout": 30}
                    ]
                }
            },
            {"verify": True, "timeout": 30}
        ),
        (
            "GET",
            "http://test.com/random",
            {
                "weaver.request_options": {
                    "requests": [
                        {"url": "http://*/random", "verify": False},  # stop at first match
                        {"url": "http://test.com/*", "verify": True, "timeout": 30}
                    ]
                }
            },
            {"verify": False}
        ),
        (
            "GET",
            "http://test.com/random",
            {
                "weaver.request_options": {
                    "requests": [
                        {"url": "http://*.com", "method": "post", "verify": False},
                        {"url": "http://test.com/*", "timeout": 30}
                    ]
                }
            },
            {"timeout": 30}
        ),
    ],
)
def test_get_request_options(method, url, request_options_spec, expect_request_options):
    # type: (AnyRequestMethod, str, SettingsType, RequestOptions) -> None
    assert get_request_options(method, url, request_options_spec) == expect_request_options


def test_request_extra_allowed_codes():
    """
    Verifies that ``allowed_codes`` only are considered as valid status instead of any non-error HTTP code.
    """
    mocked_codes = {"codes": [HTTPCreated.code, HTTPOk.code, HTTPCreated.code]}  # note: used in reverse order

    def mocked_request(*_, **__):
        mocked_resp = Response()
        mocked_resp.status_code = mocked_codes["codes"].pop()
        return mocked_resp

    with mock.patch("requests.Session.request", side_effect=mocked_request) as mocked:
        resp = request_extra("get", "http://whatever", retries=3, allowed_codes=[HTTPOk.code])
        assert resp.status_code == HTTPOk.code
        assert mocked.call_count == 2


def test_request_extra_intervals():
    """
    Verifies that ``intervals`` are used for calling the retry operations instead of ``backoff``/``retries``.
    """

    def mock_request(*_, **__):
        m_resp = Response()
        m_resp.status_code = HTTPNotFound.code
        return m_resp

    sleep_counter = {"called_count": 0, "called_with": []}

    def mock_sleep(delay):
        if delay > 1e5:
            sleep_counter["called_count"] += 1
            sleep_counter["called_with"].append(delay)

    with mock.patch("weaver.utils.get_settings", return_value={"cache.request.enabled": "false"}):
        with mock.patch("requests.Session.request", side_effect=mock_request) as mocked_request:
            with mock.patch("weaver.utils.time.sleep", side_effect=mock_sleep):
                intervals = [1e6, 3e6, 5e6]  # random values that shouldn't normally be used with sleep() (too big)
                # values will not match if backoff/retries are not automatically corrected by internals parameter
                resp = request_extra("get", "http://whatever",
                                     only_server_errors=False, intervals=intervals,
                                     backoff=1000, retries=10)  # backoff/retries must be ignored here
                assert resp.status_code == HTTPGatewayTimeout.code
                assert mocked_request.call_count == 4  # first called directly, then 3 times, one for each interval
                # WARNING:
                #   cannot safely use mock counter since everything can increase it
                #   notably debugger/breakpoints that uses more calls to sleep()
                #   instead use our custom counter that employs unrealistic values
                assert sleep_counter["called_count"] == 3  # first direct call doesn't have any sleep interval
                assert all(called == expect for called, expect in zip(sleep_counter["called_with"], intervals))


@pytest.mark.flaky(retries=2, delay=1)
def test_request_extra_zero_values():
    """
    Test that zero-value ``retries`` and ``backoff`` are not ignored.
    """
    def mock_request(*_, **__):
        mocked_resp = Response()
        mocked_resp.status_code = HTTPNotFound.code
        return mocked_resp

    with mock.patch("requests.Session.request", side_effect=mock_request) as mocked_request:
        resp = request_extra("get", "http://whatever", retries=0, allowed_codes=[HTTPOk.code])
        assert resp.status_code == HTTPGatewayTimeout.code, "failing request with no retry should produce timeout"
        assert mocked_request.call_count == 1

    sleep_counter = {"called_count": 0, "called_with": []}

    def mock_sleep(delay):
        sleep_counter["called_count"] += 1
        sleep_counter["called_with"].append(delay)

    with mock.patch("weaver.utils.get_settings", return_value={"cache.request.enabled": "false"}):
        with mock.patch("requests.Session.request", side_effect=mock_request) as mocked_request:
            with mock.patch("weaver.utils.time.sleep", side_effect=mock_sleep):
                # if backoff is not correctly handled as explicit zero, the default backoff value would be used
                # to calculate the delay between requests which should increase with backoff formula and retry count
                resp = request_extra("get", "http://whatever", backoff=0, retries=3, allowed_codes=[HTTPOk.code])
                assert resp.status_code == HTTPGatewayTimeout.code
                assert mocked_request.call_count == 4  # first called directly, then 3 times for each retry

    # since backoff factor multiplies all incrementally increasing delays between requests,
    # proper detection of input backoff=0 makes all sleep calls equal to zero
    assert all([backoff == 0 for backoff in sleep_counter["called_with"]])
    assert sleep_counter["called_count"] == 3  # first direct call doesn't have any sleep from retry


@pytest.mark.parametrize("cache_enabled", [False, True])
def test_request_extra_cache_requests_applied(cache_enabled):
    def mock_request(*_, **__):
        mocked_resp = Response()
        mocked_resp.status_code = HTTPOk.code
        return mocked_resp

    try:
        cache_settings = {"cache.request.enabled": str(cache_enabled)}
        with mock.patch("weaver.utils.get_settings", return_value=cache_settings):
            setup_cache(cache_settings)
            with mock.patch("requests.Session.request", side_effect=mock_request) as mocked_request:
                resp = request_extra("GET", "https://valid.com")
                assert resp.status_code == HTTPOk.code
                assert mocked_request.called
                resp = request_extra("GET", "https://valid.com")
                assert resp.status_code == HTTPOk.code
                assert mocked_request.call_count == 1 if cache_enabled else 2
    finally:
        setup_cache({})  # ensure reset since globally applied


@pytest.mark.parametrize("cache_enabled", [False, True])
def test_request_extra_cache_non_default_func(cache_enabled):
    test_region = "result"
    test_called = [0]

    @cache_region(test_region)
    def mock_request(*_):
        test_called[0] += 1
        mocked_resp = Response()
        mocked_resp.status_code = HTTPOk.code
        return mocked_resp

    try:
        cache_settings = {f"cache.{test_region}.enabled": str(cache_enabled)}
        with mock.patch("weaver.utils.get_settings", return_value=cache_settings):
            setup_cache(cache_settings)
            with mock.patch("requests.Session.request", side_effect=mock_request) as mocked_request:
                resp = request_extra("GET", "https://valid.com", cache_request=mock_request)
                assert resp.status_code == HTTPOk.code
                assert test_called[0]
                assert not mocked_request.called
                resp = request_extra("GET", "https://valid.com", cache_request=mock_request)
                assert resp.status_code == HTTPOk.code
                assert test_called[0] == 1 if cache_enabled else 2
                assert not mocked_request.called
    finally:
        setup_cache({})  # ensure reset since globally applied


def test_request_extra_cached_stream_iter_content():
    test_called = [0]
    test_json = {"test": "DATA", "number": 123}
    test_text = json.dumps(test_json)
    test_content = str2bytes(test_text)

    class ChunkedSteam(io.BytesIO):
        def stream(self, chunk=1, **_):
            chunk = chunk or 1
            while True:
                data = self.read(chunk)
                if not data:
                    return
                yield data

    def mock_request(*_, **__):
        test_called[0] += 1
        mocked_resp = Response()
        mocked_resp.status_code = HTTPOk.code
        mocked_resp.raw = ChunkedSteam(test_content)
        return mocked_resp

    try:
        cache_settings = {"cache.request.enabled": str(True)}
        with mock.patch("weaver.utils.get_settings", return_value=cache_settings):
            setup_cache(cache_settings)

            # WARNING:
            #   Very important to have 'autospec' to replicate the 'stream' argument here,
            #   since the signature is used to filter valid params of 'requests.Session.request'.
            #   Otherwise, 'MagicMock' checked instead, and the 'stream' argument gets dropped.
            with mock.patch("requests.Session.request", side_effect=mock_request, autospec=True):
                for _ in range(5):
                    resp = request_extra("GET", "https://mocked.com", stream=True)
                    assert resp.status_code == 200
                    # below fails with StreamConsumedError if cached request did not transfer content properly
                    body = b""
                    for part in resp.iter_content(5):
                        body += part
                    assert body == test_content
                    # other handlers should also be valid
                    assert resp.json() == test_json
                    assert resp.text == test_text
                    assert resp.content == test_content

        # NOTE: if this check fails, its probably due to the debugger causing a second call
        assert test_called[0] == 1, "Caching should have been applied."

    finally:
        setup_cache({})  # ensure reset since globally applied


def test_get_caller_name():

    def decorator(func):
        @functools.wraps(func)
        def wrapped(**__):
            return func(**__)
        return wrapped

    def func3(**__):
        return get_caller_name(**__)

    @decorator
    def func2(**__):
        return func3(**__)

    def func1(**__):
        return func2(**__)

    def func0(**__):
        return func1(**__)

    assert func0() == "tests.test_utils.func3"

    assert func0(skip=0, unwrap=False) == "tests.test_utils.func3"
    assert func0(skip=1, unwrap=False) == "tests.test_utils.func2"
    assert func0(skip=2, unwrap=False) == "tests.test_utils.wrapped"
    assert func0(skip=3, unwrap=False) == "tests.test_utils.func1"
    assert func0(skip=4, unwrap=False) == "tests.test_utils.func0"

    assert func0(skip=0, unwrap=True) == "tests.test_utils.func3"
    assert func0(skip=1, unwrap=True) == "tests.test_utils.func2"
    assert func0(skip=2, unwrap=True) == "tests.test_utils.func1"

    # here, 'func1' is obtained because 'skip=2' is actually the 'decorator(func2)(...)' call implied by 'func2(...)'
    # unwrapping happens only on the specific index specified by 'skip', not on intermediate levels
    # therefore, going 1 level above the 'decorator' call ends up at the 'func1' that called the decorated 'func2'
    assert func0(skip=3, unwrap=True) == "tests.test_utils.func1"


def test_get_caller_name_multi_decorator():

    def decorator(func):
        @functools.wraps(func)
        def wrapped(**__):
            return func(**__)
        return wrapped

    def func2(**__):
        return get_caller_name(**__)

    @decorator
    @decorator
    @decorator
    @decorator
    @decorator
    def func1(**__):
        return func2(**__)

    def func0(**__):
        return func1(**__)

    assert func0(skip=0) == "tests.test_utils.func2"
    assert func0(skip=1) == "tests.test_utils.func1"
    assert func0(skip=2) == "tests.test_utils.func0"

    assert func0(skip=1, unwrap=False) == "tests.test_utils.func1"
    assert func0(skip=2, unwrap=False) == "tests.test_utils.wrapped"
    assert func0(skip=3, unwrap=False) == "tests.test_utils.wrapped"
    assert func0(skip=4, unwrap=False) == "tests.test_utils.wrapped"
    assert func0(skip=5, unwrap=False) == "tests.test_utils.wrapped"
    assert func0(skip=6, unwrap=False) == "tests.test_utils.wrapped"
    assert func0(skip=7, unwrap=False) == "tests.test_utils.func0"


@pytest.mark.parametrize(
    ["name", "expected"],
    [
        ("file.txt", "file.txt"),
        ("file_.txt", "file_.txt"),
        ("file__.txt", "file__.txt"),
        ("_file_.txt", "_file_.txt"),
        ("__file.txt", "__file.txt"),
        ("_file_text_.txt", "_file_text_.txt"),
        ("_.file_text_.txt", "_file_text_.txt"),
        ("__.file_text_.txt", "__file_text_.txt"),
        ("__.file.text_.txt", "__file.text_.txt"),
        ("_file.text_.txt", "_file.text_.txt"),
        (".file.text_.txt", "file.text_.txt"),
        (".file.text.txt", "file.text.txt"),
        ("./.file.text.txt", "file.text.txt"),
        ("../.file.text.txt", "file.text.txt"),
    ]
)
def test_get_secure_filename(name, expected):
    result = get_secure_filename(name)
    assert result == expected


@pytest.mark.parametrize(
    ["location", "expected"],
    [
        ("https://mocked-file-server.com/dir/", "dir"),
        ("https://mocked-file-server.com/dir/sub/", "sub"),
        ("https://mocked-file-server.com/dir/../", "dir"),
        ("https://mocked-file-server.com/dir/../../", "dir"),
        ("https://mocked-file-server.com/../", "mocked-file-server.com",)
    ]
)
def test_get_secure_directory_name(location, expected):
    result = get_secure_directory_name(location)
    assert result == expected


def test_get_secure_directory_name_uuid():
    invalid_location = "/../../"
    fake_uuid = "fe9c497e-811f-4bf8-b1a8-63005cea8e99"

    def mock_uuid():
        return fake_uuid

    with mock.patch("uuid.uuid4", side_effect=mock_uuid):
        result = get_secure_directory_name(invalid_location)
        assert result == fake_uuid


@pytest.mark.parametrize(
    ["test_path", "expect_path"],
    [
        ("/tmp/././/../.././test.txt", "/tmp/test.txt"),
        ("./../../../../../tmp/test.txt", "tmp/test.txt"),
        ("file://./../../../../../tmp/test.txt", "file://tmp/test.txt"),
    ]
)
def test_get_secure_path(test_path, expect_path):
    # type: (str, str) -> None
    result = get_secure_path(test_path)
    assert result == expect_path


@pytest.mark.parametrize(
    [
        "include_dir_heading",
        "include_separators",
        "include_code_format",
        "include_table_format",
        "include_modified_date",
    ],
    itertools.product((True, False), repeat=5)
)
def test_fetch_directory_html(include_dir_heading,       # type: bool
                              include_separators,        # type: bool
                              include_code_format,       # type: bool
                              include_table_format,      # type: bool
                              include_modified_date,     # type: bool
                              ):                         # type: (...) -> None
    with contextlib.ExitStack() as stack:
        tmp_host = "https://mocked-file-server.com"  # must match in 'Execute_WorkflowSelectCopyNestedOutDir.json'
        tmp_dir = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(mocked_file_server(
            tmp_dir, tmp_host,
            settings={},
            mock_browse_index=True,
            include_dir_heading=include_dir_heading,
            include_separators=include_separators,
            include_code_format=include_code_format,
            include_table_format=include_table_format,
            include_modified_date=include_modified_date,
        ))
        test_http_dir_files = [
            "main.txt",
            "dir/file.txt",
            "dir/sub/file.tmp",
            "dir/sub/nested/file.cfg",
            "dir/other/meta.txt",
            "another/info.txt",
            "another/nested/data.txt",
        ]
        test_dir_files = setup_test_file_hierarchy(test_http_dir_files, tmp_dir)

        out_dir = stack.enter_context(tempfile.TemporaryDirectory())
        out_files = fetch_directory(f"{tmp_host}/dir/", out_dir)
        expect_files = filter(lambda _f: _f.startswith("dir/"), test_http_dir_files)
        expect_files = [os.path.join(out_dir, file) for file in expect_files]
        assert list(out_files) == sorted(expect_files), (
            f"Out dir: [{out_dir}], Test dir:\n{repr_json(test_dir_files, indent=2)}"
        )


def test_fetch_directory_host_html():
    with contextlib.ExitStack() as stack:
        tmp_host = "https://mocked-file-server.com"  # must match in 'Execute_WorkflowSelectCopyNestedOutDir.json'
        tmp_dir = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(mocked_file_server(tmp_dir, tmp_host, settings={}, mock_browse_index=True))
        test_http_dir_files = [
            "main.txt",
            "dir/file.txt",
            "dir/sub/file.tmp",
            "dir/sub/nested/file.cfg",
            "dir/other/meta.txt",
            "another/info.txt",
            "another/nested/data.txt",
        ]
        test_dir_files = setup_test_file_hierarchy(test_http_dir_files, tmp_dir)
        out_dir = stack.enter_context(tempfile.TemporaryDirectory())
        out_files = fetch_directory(f"{tmp_host}/", out_dir)
        expect_files = [os.path.join(out_dir, f"mocked-file-server.com/{file}") for file in test_http_dir_files]
        assert list(out_files) == sorted(expect_files), (
            f"Out dir: [{out_dir}], Test dir:\n{repr_json(test_dir_files, indent=2)}"
        )


def test_fetch_directory_zarr_v2_names_preserved():
    """
    Zarr v2 metadata dot-files and extensionless chunks must keep their exact names for the store to remain readable.
    """
    with contextlib.ExitStack() as stack:
        tmp_host = "https://mocked-file-server.com"
        tmp_dir = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(mocked_file_server(tmp_dir, tmp_host, settings={}, mock_browse_index=True))
        test_zarr_files = [
            "store.zarr/.zgroup",
            "store.zarr/.zattrs",
            "store.zarr/.zmetadata",
            "store.zarr/var/.zarray",
            "store.zarr/var/0.0",
            "store.zarr/var/1",
        ]
        setup_test_file_hierarchy(test_zarr_files, tmp_dir)
        out_dir = stack.enter_context(tempfile.TemporaryDirectory())
        out_files = fetch_directory(f"{tmp_host}/store.zarr/", out_dir)
        expect_files = [os.path.join(out_dir, file) for file in test_zarr_files]
        assert list(out_files) == sorted(expect_files)


def test_fetch_directory_json():
    with contextlib.ExitStack() as stack:
        tmp_host = "https://mocked-file-server.com"
        tmp_dir = stack.enter_context(tempfile.TemporaryDirectory())
        test_http_dir_files = [
            "main.txt",
            "dir/file.txt",
            "dir/sub/file.tmp",
            "dir/sub/nested/file.cfg",
            "dir/other/meta.txt",
            "another/info.txt",
            "another/nested/data.txt",
        ]
        test_dir_files = setup_test_file_hierarchy(test_http_dir_files, tmp_dir)

        def mock_json_dir(request):
            # type: (AnyRequestType) -> Tuple[int, HeadersType, BodyType]
            _dir = request.path_url.split("?")[0].lstrip("/")
            _files = [
                os.path.join(tmp_host, _file)
                for _file in test_http_dir_files
                if _file.startswith(_dir)
            ]
            return 200, {"Content-Type": ContentType.APP_JSON}, json.dumps(_files)

        req_mock = responses.RequestsMock(assert_all_requests_are_fired=False)
        req_mock.add_callback(responses.GET, f"{tmp_host}/dir/?f=json", callback=mock_json_dir)
        stack.enter_context(mocked_file_server(
            tmp_dir, tmp_host,
            settings={},
            mock_browse_index=True,
            requests_mock=req_mock,
        ))

        out_dir = stack.enter_context(tempfile.TemporaryDirectory())
        out_files = fetch_directory(f"{tmp_host}/dir/?f=json", out_dir)
        expect_files = filter(lambda _f: _f.startswith("dir/"), test_http_dir_files)
        expect_files = [os.path.join(out_dir, file) for file in expect_files]
        assert list(out_files) == sorted(expect_files), (
            f"Out dir: [{out_dir}], Test dir:\n{repr_json(test_dir_files, indent=2)}"
        )


@pytest.mark.parametrize("invalid_json_listing", [
    {},
    [],
    {"file": "https://somewhere.com/test.txt"},
    [{"file": "https://somewhere.com/test.txt"}],
])
def test_fetch_directory_json_invalid_listing(invalid_json_listing):
    with contextlib.ExitStack() as stack:
        tmp_host = "https://mocked-file-server.com"
        tmp_dir = stack.enter_context(tempfile.TemporaryDirectory())

        def mock_json_dir(__request):
            # type: (AnyRequestType) -> Tuple[int, HeadersType, BodyType]
            return 200, {"Content-Type": ContentType.APP_JSON}, json.dumps(invalid_json_listing)

        req_mock = responses.RequestsMock(assert_all_requests_are_fired=False)
        req_mock.add_callback(responses.GET, f"{tmp_host}/dir/?f=json", callback=mock_json_dir)
        stack.enter_context(mocked_file_server(
            tmp_dir, tmp_host,
            settings={},
            mock_browse_index=True,
            requests_mock=req_mock,
        ))
        out_dir = stack.enter_context(tempfile.TemporaryDirectory())

        with pytest.raises(ValueError):  # error expected since JSON response is not a list of files
            fetch_directory(f"{tmp_host}/dir/?f=json", out_dir)


class TemporaryLinkableDirectory(tempfile.TemporaryDirectory):
    # avoids error in case the temp dir was replaced by a link
    def cleanup(self) -> None:
        try:
            super(TemporaryLinkableDirectory, self).cleanup()
        except OSError:
            if not os.path.islink(self.name):
                raise
            os.remove(self.name)


# expect_files[i] = (Path, IsLink)
@pytest.mark.parametrize(["listing_dir", "out_method", "include", "exclude", "matcher", "expect_files"], [
    ("dir/", OutputMethod.LINK, None, None, PathMatchingMethod.REGEX, [
        ("dir/", True),
        ("dir/file.txt", False),
        ("dir/sub/file.tmp", False),
        ("dir/sub/nested/file.cfg", False),
        ("dir/other/meta.txt", False),
        ("dir/other/link.lnk", True),
    ]),
    ("dir/", OutputMethod.COPY, None, None, PathMatchingMethod.REGEX, [
        ("dir/", False),
        ("dir/file.txt", False),
        ("dir/sub/file.tmp", False),
        ("dir/sub/nested/file.cfg", False),
        ("dir/other/meta.txt", False),
        ("dir/other/link.lnk", False),
    ]),
    ("dir/", OutputMethod.MOVE, None, None, PathMatchingMethod.REGEX, [
        ("dir/", False),
        ("dir/file.txt", False),
        ("dir/sub/file.tmp", False),
        ("dir/sub/nested/file.cfg", False),
        ("dir/other/meta.txt", False),
        ("dir/other/link.lnk", True),
    ]),
    ("dir/", OutputMethod.AUTO, None, None, PathMatchingMethod.REGEX, [
        ("dir/", False),
        ("dir/file.txt", False),
        ("dir/sub/file.tmp", False),
        ("dir/sub/nested/file.cfg", False),
        ("dir/other/meta.txt", False),
        ("dir/other/link.lnk", True),
    ]),
    ("another/", OutputMethod.LINK, None, None, PathMatchingMethod.REGEX, [
        ("another/", True),
        ("another/info.txt", False),
        ("another/nested/data.txt", False),
        ("another/nested/link.txt", True),
        ("another/link-dir/", True),
        ("another/link-dir/file.txt", False),
        ("another/link-dir/sub/file.tmp", False),
        ("another/link-dir/sub/nested/file.cfg", False),
        ("another/link-dir/other/meta.txt", False),
        ("another/link-dir/other/link.lnk", True),
    ]),
    ("another/", OutputMethod.COPY, None, None, PathMatchingMethod.REGEX, [
        ("another/", False),
        ("another/info.txt", False),
        ("another/nested/data.txt", False),
        ("another/nested/link.txt", False),
        ("another/link-dir/", False),
        ("another/link-dir/file.txt", False),
        ("another/link-dir/sub/file.tmp", False),
        ("another/link-dir/sub/nested/file.cfg", False),
        ("another/link-dir/other/meta.txt", False),
        ("another/link-dir/other/link.lnk", False),
    ]),
    ("another/", OutputMethod.MOVE, None, None, PathMatchingMethod.REGEX, [
        ("another/", False),
        ("another/info.txt", False),
        ("another/nested/data.txt", False),
        ("another/nested/link.txt", True),
        ("another/link-dir/", True),
        ("another/link-dir/file.txt", False),
        ("another/link-dir/sub/file.tmp", False),
        ("another/link-dir/sub/nested/file.cfg", False),
        ("another/link-dir/other/meta.txt", False),
        ("another/link-dir/other/link.lnk", True),
    ]),
    ("another/", OutputMethod.AUTO, None, None, PathMatchingMethod.REGEX, [
        ("another/", False),
        ("another/info.txt", False),
        ("another/nested/data.txt", False),
        ("another/nested/link.txt", True),
        ("another/link-dir/", True),
        ("another/link-dir/file.txt", False),
        ("another/link-dir/sub/file.tmp", False),
        ("another/link-dir/sub/nested/file.cfg", False),
        ("another/link-dir/other/meta.txt", False),
        ("another/link-dir/other/link.lnk", True),
    ]),
    ("link/", OutputMethod.LINK, None, None, PathMatchingMethod.REGEX, [
        ("link/", True),
        ("link/another/", True),
        ("link/another/info.txt", False),
        ("link/another/nested/data.txt", False),
        ("link/another/nested/link.txt", True),
        ("link/another/link-dir/", True),
        ("link/another/link-dir/file.txt", False),
        ("link/another/link-dir/sub/file.tmp", False),
        ("link/another/link-dir/sub/nested/file.cfg", False),
        ("link/another/link-dir/other/meta.txt", False),
        ("link/another/link-dir/other/link.lnk", True),
    ]),
    ("link/", OutputMethod.COPY, None, None, PathMatchingMethod.REGEX, [
        ("link/", False),
        ("link/another/", False),
        ("link/another/info.txt", False),
        ("link/another/nested/data.txt", False),
        ("link/another/nested/link.txt", False),
        ("link/another/link-dir/", False),
        ("link/another/link-dir/file.txt", False),
        ("link/another/link-dir/sub/file.tmp", False),
        ("link/another/link-dir/sub/nested/file.cfg", False),
        ("link/another/link-dir/other/meta.txt", False),
        ("link/another/link-dir/other/link.lnk", False),
    ]),
    ("link/", OutputMethod.MOVE, None, None, PathMatchingMethod.REGEX, [
        ("link/", False),
        ("link/another/", True),
        ("link/another/info.txt", False),
        ("link/another/nested/data.txt", False),
        ("link/another/nested/link.txt", True),
        ("link/another/link-dir/", True),
        ("link/another/link-dir/file.txt", False),
        ("link/another/link-dir/sub/file.tmp", False),
        ("link/another/link-dir/sub/nested/file.cfg", False),
        ("link/another/link-dir/other/meta.txt", False),
        ("link/another/link-dir/other/link.lnk", True),
    ]),
    ("link/", OutputMethod.AUTO, None, None, PathMatchingMethod.REGEX, [
        ("link/", False),
        ("link/another/", True),
        ("link/another/info.txt", False),
        ("link/another/nested/data.txt", False),
        ("link/another/nested/link.txt", True),
        ("link/another/link-dir/", True),
        ("link/another/link-dir/file.txt", False),
        ("link/another/link-dir/sub/file.tmp", False),
        ("link/another/link-dir/sub/nested/file.cfg", False),
        ("link/another/link-dir/other/meta.txt", False),
        ("link/another/link-dir/other/link.lnk", True),
    ]),
])
def test_fetch_directory_local(listing_dir,     # type: str
                               out_method,      # type: AnyDownloadOutputMethod
                               include,         # type: Optional[List[str]]
                               exclude,         # type: Optional[List[str]]
                               matcher,         # type: PathMatchingMethod
                               expect_files,    # type: List[Tuple[str, bool]]
                               ):               # type: (...) -> None
    with contextlib.ExitStack() as stack:
        tmp_dir = stack.enter_context(tempfile.TemporaryDirectory())
        test_dir_files = [
            ("main.txt", None),
            ("dir/file.txt", None),
            ("dir/sub/file.tmp", None),
            ("dir/sub/nested/file.cfg", None),
            ("dir/other/meta.txt", None),
            ("dir/other/link.lnk", "main.txt"),
            ("another/info.txt", None),
            ("another/nested/data.txt", None),
            ("another/nested/link.txt", "dir/file.txt"),
            ("another/link-dir/", "dir/"),
            ("link/another/", "another/"),
        ]
        test_dir_files = setup_test_file_hierarchy(test_dir_files, tmp_dir)

        # test
        out_dir = stack.enter_context(TemporaryLinkableDirectory())  # must exist, but can be replaced by link if needed
        out_files = fetch_directory(f"file://{tmp_dir}/{listing_dir}", out_dir,
                                    out_method=out_method, include=include, exclude=exclude, matcher=matcher)
        out_files = [(out, os.path.islink(out)) for out in out_files]
        # get dirs only for link checks, they are not expected from output listing
        expect_dirs = [path for path in expect_files if path[0].endswith("/")]
        # add the original relative dirs without the out dir path adjustment to help debug/compare results,
        # since the requested sub-dir location will not be nested as the input anymore (subset is extracted)
        expect_dirs = [(os.path.join(out_dir, path[0].split("/", 1)[-1]), path[1], path[0]) for path in expect_dirs]
        expect_files = [file for file in expect_files if not file[0].endswith("/")]
        expect_files = [(os.path.join(out_dir, file[0].split("/", 1)[-1]), file[1]) for file in expect_files]
        assert list(out_files) == sorted(expect_files), (
            f"Out dir: [{out_dir}], Test dir:\n{repr_json(test_dir_files, indent=2)}"
        )
        out_dirs = [(path[0], os.path.islink(path[0].rstrip("/")), path[2]) for path in expect_dirs]
        assert out_dirs == expect_dirs, f"Out dir: [{out_dir}], Test dir:\n{repr_json(test_dir_files, indent=2)}"


@pytest.mark.parametrize(["listing_dir", "include", "exclude", "matcher", "expect_files"], [
    ("dir/", None, None, PathMatchingMethod.REGEX, [
        "dir/file.txt",
        "dir/sub/file.tmp",
        "dir/sub/nested/file.cfg",
        "dir/other/meta.txt",
    ]),
    ("dir/", None, [r".*/.*\.txt"], PathMatchingMethod.REGEX, [
        # 'dir/file.txt' becomes 'file.txt' (at root of out-dir) after resolution with 'dir/' listing
        # since the exclude pattern has a '/' in it, it is not matched with relative path resolution
        "dir/file.txt",
        "dir/sub/file.tmp",
        "dir/sub/nested/file.cfg",
    ]),
    ("dir/", None, [r"*/*.txt"], PathMatchingMethod.GLOB, [
        # 'dir/file.txt' becomes 'file.txt' (at root of out-dir) after resolution with 'dir/' listing
        # since the exclude pattern has a '/' in it, it is not matched with relative path resolution
        "dir/file.txt",
        "dir/sub/file.tmp",
        "dir/sub/nested/file.cfg",
    ]),
    ("dir/", None, [r".*\.txt"], PathMatchingMethod.REGEX, [
        "dir/sub/file.tmp",
        "dir/sub/nested/file.cfg",
    ]),
    ("dir/", None, [r"*.txt"], PathMatchingMethod.GLOB, [
        "dir/sub/file.tmp",
        "dir/sub/nested/file.cfg",
    ]),
    ("dir/", [r".*/.*\.txt"], None, PathMatchingMethod.REGEX, [
        # adding include does not 'force' only those to be matched, only to "add back" excluded
        "dir/file.txt",
        "dir/sub/file.tmp",
        "dir/sub/nested/file.cfg",
        "dir/other/meta.txt",
    ]),
    ("dir/", [r"*/*.txt"], None, PathMatchingMethod.GLOB, [
        # adding include does not 'force' only those to be matched, only to "add back" excluded
        "dir/file.txt",
        "dir/sub/file.tmp",
        "dir/sub/nested/file.cfg",
        "dir/other/meta.txt",
    ]),
    ("dir/", [r".*\.txt"], None, PathMatchingMethod.REGEX, [
        "dir/file.txt",
        "dir/sub/file.tmp",
        "dir/sub/nested/file.cfg",
        "dir/other/meta.txt",
    ]),
    ("dir/", [r"*.txt"], None, PathMatchingMethod.GLOB, [
        "dir/file.txt",
        "dir/sub/file.tmp",
        "dir/sub/nested/file.cfg",
        "dir/other/meta.txt",
    ]),
    ("dir/", [r".*file\.txt"], [r".*\.txt"], PathMatchingMethod.REGEX, [
        "dir/file.txt",  # initially excluded, but the added back due to include
        "dir/sub/file.tmp",
        "dir/sub/nested/file.cfg",
    ]),
    ("dir/", [r"*file.txt"], [r"*.txt"], PathMatchingMethod.GLOB, [
        "dir/file.txt",  # initially excluded, but the added back due to include
        "dir/sub/file.tmp",
        "dir/sub/nested/file.cfg",
    ]),
    ("", None, [r"dir/.*", r".*info\..*"], PathMatchingMethod.REGEX, [
        "main.txt",
        "another/nested/data.txt",
    ]),
    ("", None, [r"dir/*", r"*info.*"], PathMatchingMethod.GLOB, [
        "main.txt",
        "another/nested/data.txt",
    ]),
])
def test_fetch_directory_filters(listing_dir, include, exclude, matcher, expect_files):
    # type: (str, Optional[List[str]], Optional[List[str]], PathMatchingMethod, List[str]) -> None
    with contextlib.ExitStack() as stack:
        tmp_dir = stack.enter_context(tempfile.TemporaryDirectory())
        test_dir_files = [
            "main.txt",
            "dir/file.txt",
            "dir/sub/file.tmp",
            "dir/sub/nested/file.cfg",
            "dir/other/meta.txt",
            "another/info.txt",
            "another/nested/data.txt",
        ]
        test_dir_files = setup_test_file_hierarchy(test_dir_files, tmp_dir)

        out_dir = stack.enter_context(tempfile.TemporaryDirectory())
        out_files = fetch_directory(f"file://{tmp_dir}/{listing_dir}", out_dir,
                                    include=include, exclude=exclude, matcher=matcher)
        expect_files = [os.path.join(out_dir, file.split("/", 1)[-1] if listing_dir else file) for file in expect_files]
        assert list(out_files) == sorted(expect_files), (
            f"Out dir: [{out_dir}], Test dir:\n{repr_json(test_dir_files, indent=2)}"
        )


def test_fetch_directory_raise_missing_trailing_slash():
    with tempfile.TemporaryDirectory() as tmp_dir:  # make sure missing dir is not the error
        with pytest.raises(ValueError):
            fetch_directory(f"file://{tmp_dir}", "/tmp")  # input location with no trailing slash


def test_fetch_directory_unknown_scheme():
    with tempfile.TemporaryDirectory() as tmpdir:
        with pytest.raises(ValueError):
            fetch_directory("unknown://random.location.com/dir/", tmpdir)


def test_fetch_directory_unknown_content_type():
    dir_http = "https://random.location.com/dir/"
    req_mock = responses.RequestsMock(assert_all_requests_are_fired=False)
    req_mock.add_callback(responses.GET, dir_http, callback=lambda _: (200, {"Content-Type": "application/random"}, ""))
    with req_mock:
        with tempfile.TemporaryDirectory() as tmpdir:
            with pytest.raises(ValueError):
                fetch_directory("https://random.location.com/dir/", tmpdir)


@pytest.mark.parametrize(["source_link", "out_method", "result_link"], [
    (False, OutputMethod.LINK, True),
    (False, OutputMethod.COPY, False),
    (False, OutputMethod.MOVE, False),
    (False, OutputMethod.AUTO, False),
    (True, OutputMethod.LINK, True),
    (True, OutputMethod.COPY, False),
    (True, OutputMethod.MOVE, False),
    (True, OutputMethod.AUTO, True),
])
def test_fetch_file_local_links(source_link, out_method, result_link):
    # type: (bool, OutputMethod, bool) -> None
    """
    Test handling of symbolic links by function :func:`weaver.utils.fetch_file` for local files.

    .. note::
        Because :attr:`OutputMethod.MOVE` is expected to "remove" the original temporary file, an :class:`OSError` is
        generated when :func:`tempfile.NamedTemporaryFile` attempts to delete it when closed on ``with`` exit, since
        it does not exist anymore (it was moved). Avoid the error by manually performing any necessary cleanup.
    """
    tmp_file = None
    tmp_dir = tempfile.gettempdir()
    src_dir = os.path.join(tmp_dir, str(uuid.uuid4()))
    dst_dir = os.path.join(tmp_dir, str(uuid.uuid4()))
    try:
        make_dirs(src_dir, exist_ok=True)
        make_dirs(dst_dir, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=src_dir, mode="w", suffix=".json", delete=False) as tmp_json:
            tmp_data = {"message": "fetch-file-link"}
            tmp_json.write(json.dumps(tmp_data))
            tmp_json.seek(0)
            tmp_file = tmp_json.name
            tmp_path, tmp_name = os.path.split(tmp_file)
            tmp_link = os.path.join(tmp_path, "link.json")
            os.symlink(tmp_file, tmp_link)
            dst_path = os.path.join(dst_dir, tmp_name)
            src_path = tmp_link if source_link else tmp_file
            if os.path.exists(dst_path):
                os.remove(dst_path)
            fetch_file(src_path, dst_dir, out_method=out_method)
            assert os.path.isfile(dst_path), (
                f"File [{tmp_file}] should be accessible under [{dst_path}]. "
                f"Failed with: {(src_path, out_method, result_link)}"
            )
            if result_link:
                assert os.path.islink(dst_path), "Result is not a link when it is expected to be one."
            else:
                assert not os.path.islink(dst_path), "Result is a link when it is expected not to be one."
            exists = os.path.exists(src_path)
            assert not exists if out_method == OutputMethod.MOVE else exists
            with open(dst_path, mode="r", encoding="utf-8") as dst_file:
                dst_data = json.load(dst_file)
            assert dst_data == tmp_data, "File should be properly copied/referenced from original"
    except OSError as exc:
        pytest.fail(f"Unexpected error raised during test: [{exc!s}]")
    finally:
        shutil.rmtree(src_dir, ignore_errors=True)
        shutil.rmtree(dst_dir, ignore_errors=True)
        if tmp_file and os.path.isfile(tmp_file) or os.path.islink(tmp_file):
            os.remove(tmp_file)


@pytest.mark.parametrize("protocol", ["", "file://"])
def test_fetch_file_local_with_protocol(protocol):
    # type: (str) -> None
    """
    Test function :func:`weaver.utils.fetch_file` when the reference is a pre-fetched local file.
    """
    tmp_dir = tempfile.gettempdir()
    with tempfile.NamedTemporaryFile(dir=tmp_dir, mode="w", suffix=".json") as tmp_json:
        tmp_data = {"message": "fetch-file-protocol"}
        tmp_json.write(json.dumps(tmp_data))
        tmp_json.seek(0)
        tmp_name = os.path.split(tmp_json.name)[-1]
        res_dir = os.path.join(tmp_dir, inspect.currentframe().f_code.co_name)
        res_path = os.path.join(res_dir, tmp_name)
        try:
            make_dirs(res_dir, exist_ok=True)
            tmp_path = protocol + tmp_json.name
            fetch_file(tmp_path, res_dir)
            assert os.path.isfile(res_path), f"File [{tmp_path}] should be accessible under [{res_path}]"
            assert json.load(open(res_path)) == tmp_data, "File should be properly copied/referenced from original"
        except Exception:
            raise
        finally:
            shutil.rmtree(res_dir, ignore_errors=True)


def test_fetch_file_remote_with_request():
    """
    Test function :func:`weaver.utils.fetch_file` when the reference is an URL.

    Also validates retries of the failing request.
    """
    tmp_dir = tempfile.gettempdir()
    with contextlib.ExitStack() as stack:
        tmp_json = stack.enter_context(tempfile.NamedTemporaryFile(dir=tmp_dir, mode="w", suffix=".json"))  # noqa
        tmp_data = {"message": "fetch-file-request"}
        tmp_json.write(json.dumps(tmp_data))
        tmp_json.seek(0)
        tmp_name = os.path.split(tmp_json.name)[-1]
        tmp_http = f"http://weaver.mock{tmp_json.name}"
        tmp_retry = 2

        # share in below mocked_request, 'nonlocal' back compatible with Python 2
        tmp = {"retry": tmp_retry, "json": tmp_json, "http": tmp_http}

        def mocked_request(*_, **__):
            tmp["retry"] -= 1
            if not tmp["retry"]:
                return mocked_file_response(tmp["json"].name, tmp["http"])
            resp = HTTPInternalServerError()  # internal retry expect at least a 5xx code to retry
            return resp  # will be available on next call (to test retries)

        stack.enter_context(mock.patch("requests.request", side_effect=mocked_request))
        stack.enter_context(mock.patch("requests.sessions.Session.request", side_effect=mocked_request))
        m_request = stack.enter_context(mock.patch("requests.Session.request", side_effect=mocked_request))

        res_dir = os.path.join(tmp_dir, inspect.currentframe().f_code.co_name)
        res_path = os.path.join(res_dir, tmp_name)
        try:
            make_dirs(res_dir, exist_ok=True)
            fetch_file(tmp_http, res_dir, retry=tmp_retry + 1, cache=False)
            assert os.path.isfile(res_path), f"File [{tmp_http}] should be accessible under [{res_path}]"
            assert m_request.call_count == 2, "Request method should have been called twice because of retries"
            assert json.load(open(res_path)) == tmp_data, "File should be properly generated from HTTP reference"
        except Exception:
            raise
        finally:
            shutil.rmtree(res_dir, ignore_errors=True)


# use string format specifiers to fill computed test values generated after parametrized test instantiation
@pytest.mark.parametrize(
    ["index", "parameters"],
    enumerate([
        ("{tmp_file}", {
            "Content-Disposition": "attachment; filename=\"{tmp_file}\";filename*=UTF-8''{tmp_file}"
        }),
        ("{tmp_file}", {  # unusual spacing/order does not matter
            "Content-Disposition": " filename*=UTF-8''{tmp_file};   filename=\"{tmp_file}\";attachment;"
        }),
        ("{tmp_file}", {
            "Content-Disposition": "attachment; filename=\"{tmp_file}\""
        }),
        ("{tmp_file}", {
            "Content-Disposition": "attachment; filename={tmp_file}"
        }),
        # Special cases where 'werkzeug.utils.secure_filename' called within the fetch function
        # normally drops any leading or trailing underscores, although they are perfectly valid.
        # Tests would sporadically fail if not added explicitly depending on whether the temporary
        # file created by 'tempfile.NamedTemporaryFile' used a name with trailing underscore or not.
        ("{tmp_name}_.{tmp_ext}", {
            "Content-Disposition": "attachment; filename={tmp_name}_.{tmp_ext}"
        }),
        ("_{tmp_name}.{tmp_ext}", {
            "Content-Disposition": "attachment; filename=_{tmp_name}.{tmp_ext}"
        }),
        ("__{tmp_name}__.{tmp_ext}", {
            "Content-Disposition": "attachment; filename=__{tmp_name}__.{tmp_ext}"
        }),
        ("{tmp_ascii}", {  # valid character, but normalized UTF-8 into ASCII equivalent (e.g.: no accent)
            "Content-Disposition": "attachment; filename=\"{tmp_normal}\";filename*=UTF-8''{tmp_escape}"
        }),
        ("{tmp_ascii}", {  # disallowed escape character in 'filename', but 'filename*' is valid and used first
            "Content-Disposition": "attachment; filename=\"{tmp_escape}\";filename*=UTF-8''{tmp_normal}"
        }),
        ("{tmp_ascii}", {  # disallowed escape character in 'filename' (ASCII-only), reject since no alternative
            "Content-Disposition": "attachment; filename=\"{tmp_normal}\""
        }),
        ("{tmp_default}", {  # disallowed escape character in 'filename' (ASCII-only), reject since no alternative
            "Content-Disposition": "attachment; filename=\"{tmp_escape}\""
        }),
        ("{tmp_default}", {  # disallowed character
            "Content-Disposition": "attachment; filename*=UTF-8''火"
        }),
        ("fire.txt", {
            "Content-Disposition": "attachment; filename=\"fire.txt\"; filename*=UTF-8''火.txt"
        }),
        ("fire", {  # disallowed character and missing extension
            "Content-Type": ContentType.TEXT_PLAIN,
            "Content-Disposition": "attachment; filename=\"fire\"; filename*=UTF-8''火"
        }),
        ("{tmp_default}", {  # disallowed character and missing extension even if partial characters allowed
            "Content-Disposition": "attachment; filename*=UTF-8''large_火"
        }),
        ("{tmp_default}", {  # disallowed character
            "Content-Disposition": "attachment; filename*=UTF-8''large_火.txt"
        }),
        ("{tmp_txt_ext}", {  # disallowed character and missing extension even if partial characters allowed
            "Content-Type": ContentType.TEXT_PLAIN,
            "Content-Disposition": "attachment; filename*=UTF-8''large_火"
        }),
        ("{tmp_txt_ext}", {  # disallowed character
            "Content-Type": ContentType.TEXT_PLAIN,
            "Content-Disposition": "attachment; filename*=UTF-8''large_火.txt"
        }),
        ("{tmp_txt_ext}", {  # disallowed character
            "Content-Type": ContentType.TEXT_PLAIN,
            "Content-Disposition": f"attachment; filename=\"{quote('火')}\""
        }),
        ("{tmp_txt_ext}", {  # disallowed character
            "Content-Type": ContentType.TEXT_PLAIN,
            "Content-Disposition": f"attachment; filename=\"{quote('火')}.txt\""
        }),
        ("{tmp_txt_ext}", {  # disallowed character
            "Content-Type": ContentType.TEXT_PLAIN,
            "Content-Disposition": f"attachment; filename=\"large_{quote('火')}.txt\""
        }),
        ("{tmp_default}", {  # disallowed character
            "Content-Disposition": f"attachment; filename=\"{quote('火')}\""
        }),
        ("{tmp_default}", {  # disallowed character
            "Content-Disposition": f"attachment; filename=\"{quote('火')}.txt\""
        }),
        ("{tmp_default}", {  # disallowed character
            "Content-Disposition": f"attachment; filename=\"large_{quote('火')}.txt\""
        }),
        ("{tmp_default}", {  # disallowed character
            "Content-Type": ContentType.APP_JSON,
            "Content-Disposition": "attachment; filename=\"large_火\""
        }),
        ("simple", {  # valid characters, with no extension
            "Content-Type": ContentType.APP_JSON,
            "Content-Disposition": "attachment; filename=\"simple\""
        }),
        ("simple", {  # valid characters, with no extension
            "Content-Type": ContentType.APP_JSON,
            "Content-Disposition": "attachment; filename*=UTF-8''simple"
        }),
        ("{tmp_default}", {  # valid characters, with no extension
            "Content-Type": ContentType.APP_JSON,
            "Content-Disposition": "attachment; filename=UTF-8''simple"  # missing the '*'
        }),
        ("simple", {  # valid characters, with no extension
            "Content-Type": ContentType.TEXT_PLAIN,
            "Content-Disposition": "attachment; filename=\"simple\""
        }),
        ("simple", {  # valid characters, with no extension
            "Content-Type": ContentType.TEXT_PLAIN,
            "Content-Disposition": "attachment; filename*=UTF-8''simple"
        }),
        ("simple-encode", {  # valid characters, with no extension
            "Content-Type": ContentType.APP_JSON,
            "Content-Disposition": "attachment; filename=\"simple\"; filename*=UTF-8''simple-encode"
        }),
        ("simple.txt", {  # valid characters, extension takes precedence over content-type
            "Content-Type": ContentType.APP_JSON,
            "Content-Disposition": "attachment; filename=\"simple.txt\""
        }),
        ("{tmp_default}", {  # empty header
            "Content-Disposition": ""
        }),
        ("{tmp_default}", {  # missing header
        }),
        ("{tmp_default}", {  # missing filename
            "Content-Disposition": "attachment"
        }),
        ("{tmp_default}", {  # invalid filename
            "Content-Disposition": "attachment; filename*=UTF-8''exec%20'echo%20test'"
        }),
        ("{tmp_default}", {  # invalid filename
            "Content-Disposition": "attachment; filename*=UTF-8''exec(print(\"test\"))"
        }),
        ("{tmp_default}", {  # invalid encoding
            "Content-Disposition": "attachment; filename*=random''%47%4F%4F%44.json"
        }),
        ("GOOD.json", {  # valid encoding and allowed characters after escape
            "Content-Disposition": "attachment; filename*=UTF-8''%47%4F%4F%44.json"
        }),
    ])
)
def test_fetch_file_http_content_disposition_filename(index, parameters):
    # type: (int, Tuple[str, HeadersType]) -> None

    tmp_dir = tempfile.gettempdir()
    with contextlib.ExitStack() as stack:
        tmp_json = stack.enter_context(tempfile.NamedTemporaryFile(dir=tmp_dir, mode="w", suffix=".json"))  # noqa
        tmp_data = {"message": "fetch-file-request"}
        tmp_text = json.dumps(tmp_data)
        tmp_json.write(tmp_text)
        tmp_json.seek(0)

        tmp_random = "123456"
        tmp_default = f"{tmp_random}.json"
        tmp_txt_ext = f"{tmp_random}.txt"
        tmp_normal = "spécial.json"
        tmp_escape = quote(tmp_normal)  # % characters
        tmp_ascii = "special.json"
        tmp_file = os.path.split(tmp_json.name)[-1]
        tmp_name, tmp_ext = tmp_file.rsplit(".", 1)
        tmp_http = f"http://weaver.mock/{tmp_random}"  # pseudo endpoint where file name is not directly visible

        test_params = {
            "tmp_dir": tmp_dir,
            "tmp_json": tmp_json.name,
            "tmp_data": tmp_data,
            "tmp_text": tmp_text,
            "tmp_random": tmp_random,
            "tmp_default": tmp_default,
            "tmp_txt_ext": tmp_txt_ext,
            "tmp_normal": tmp_normal,
            "tmp_escape": tmp_escape,
            "tmp_ascii": tmp_ascii,
            "tmp_file": tmp_file,
            "tmp_name": tmp_name,
            "tmp_ext": tmp_ext,
            "tmp_http": tmp_http,
        }
        target, headers = parameters
        target = target.format(**test_params)
        for hdr, val in headers.items():
            headers[hdr] = val.format(**test_params)

        def mock_response(__request, test_headers):
            # type: (AnyRequestType, HeadersType) -> Tuple[int, HeadersType, str]
            test_headers["Content-Length"] = str(len(tmp_text))
            test_headers.setdefault("Content-Type", ContentType.APP_JSON)
            return 200, headers, tmp_text

        res_dir = os.path.join(tmp_dir, str(uuid.uuid4()))
        req_mock = stack.enter_context(responses.RequestsMock())
        try:
            make_dirs(res_dir, exist_ok=True)
            req_mock.remove("GET", tmp_http)  # reset previous iter
            req_mock.add_callback("GET", tmp_http, callback=lambda req: mock_response(req, headers))
            try:
                res_path = fetch_file(tmp_http, res_dir)
            except Exception as exc:
                raise AssertionError(f"Unexpected exception for test [{index}] with: [{headers}]. Exception: [{exc}]")
            assert res_path == os.path.join(res_dir, target), f"Not expected name for test [{index}] with: [{headers}]"
            assert os.path.isfile(res_path), f"File [{tmp_http}] should be accessible under [{res_path}]"
            assert json.load(open(res_path)) == tmp_data, "File should be properly generated from HTTP reference"
        except Exception:
            raise
        finally:
            shutil.rmtree(res_dir, ignore_errors=True)


@mocked_aws_config
@mocked_aws_s3
@pytest.mark.parametrize(["s3_scheme", "s3_region"], [
    ("s3", "ca-central-1"),
    ("s3", "us-east-2"),
    ("s3", "eu-west-1"),
    ("https", "ca-central-1"),
    ("https", "us-east-2"),
    ("https", "eu-west-1"),
])
def test_fetch_file_remote_s3_bucket(s3_scheme, s3_region):
    # type: (S3Scheme, RegionName) -> None
    with tempfile.TemporaryDirectory() as tmpdir:
        test_file_name = "test-file.txt"
        test_file_data = "dummy file"
        test_bucket_name = "test-fake-bucket"
        test_bucket_ref = mocked_aws_s3_bucket_test_file(
            test_bucket_name, test_file_name, test_file_data,
            s3_region=s3_region, s3_scheme=s3_scheme
        )
        result = fetch_file(test_bucket_ref, tmpdir)
        assert result == os.path.join(tmpdir, test_file_name)
        assert os.path.isfile(result)
        with open(result, mode="r") as test_file:
            assert test_file.read() == test_file_data


def test_fetch_file_unknown_scheme():
    with tempfile.TemporaryDirectory() as tmpdir:
        with pytest.raises(ValueError):
            fetch_file("unknown://random.location.com/dir/file.txt", tmpdir)


@pytest.mark.parametrize(["options", "parameters", "configuration"], [
    (
        {"timeout": 10},
        {},
        {"connect_timeout": 10, "read_timeout": 10},
    ),
    (
        {"timeout": 10, "connect_timeout": 5},
        {},
        {"connect_timeout": 5, "read_timeout": 10},
    ),
    (
        {"timeout": 10, "read_timeout": 5},
        {},
        {"connect_timeout": 10, "read_timeout": 5},
    ),
    (
        {"timeout": 10, "connect_timeout": 5, "read_timeout": 20, "retries": 3},
        {},
        {"connect_timeout": 5, "read_timeout": 20, "retries": {"max_attempts": 3}},
    ),
    (
        {"retry": 5},  # alt name
        {},
        {"retries": {"max_attempts": 5}},
    ),
    (
        {"max_retries": 2},  # alt name
        {},
        {"retries": {"max_attempts": 2}},
    ),
    (
        {"cert": "some.crt", "verify": True},
        {"verify": True},
        {"client_cert": "some.crt"},
    ),
    (
        {"cert": ("some.crt", "some.pem")},
        {},
        {"client_cert": ("some.crt", "some.pem")},
    ),
    (
        {"cert": None, "verify": False},
        {"verify": False},
        {"client_cert": None},
    ),
    (
        {"headers": {"Content-Type": "ignore", "user-agent": "test"}},
        {},
        {"user_agent": "test"},
    )
])
def test_resolve_s3_http_options(options, parameters, configuration):
    # type: (Dict[str, Any], Dict[str, Any], Dict[str, Any]) -> None
    params = resolve_s3_http_options(**options)
    config = params.pop("config")
    assert params == parameters
    assert not isinstance(config, dict)
    for cfg, val in configuration.items():
        assert getattr(config, cfg) == val  # no None default because expected value
    for cfg in parameters:
        assert not hasattr(config, cfg)


@mocked_aws_config(default_region=MOCK_AWS_REGION)  # check that URL can be different from default
@mocked_aws_s3
@pytest.mark.parametrize(
    ["s3_url", "expect_region", "expect_url"],
    [
        (f"https://s3.{region}.amazonaws.com/test/file.txt", region, "s3://test/file.txt")
        for region in AWS_S3_REGION_SUBSET_WITH_MOCK
    ] + [
        (f"https://s3.{region}.amazonaws.com/test/dir/nested/file.txt", region, "s3://test/dir/nested/file.txt")
        for region in AWS_S3_REGION_SUBSET_WITH_MOCK
    ] + [
        (f"https://test.s3.{region}.amazonaws.com/dir/nested/file.txt", region, "s3://test/dir/nested/file.txt")
        for region in AWS_S3_REGION_SUBSET_WITH_MOCK
    ] + [
        (f"https://test.s3.{region}.amazonaws.com/dir/only/", region, "s3://test/dir/only/")
        for region in AWS_S3_REGION_SUBSET_WITH_MOCK
    ] + [
        (f"https://s3.{region}.amazonaws.com/test/dir/only/", region, "s3://test/dir/only/")
        for region in AWS_S3_REGION_SUBSET_WITH_MOCK
    ] + [
        (
            f"https://access-111122223333.s3-accesspoint.{region}.amazonaws.com/test/",
            region, f"s3://arn:aws:s3:{region}:111122223333:accesspoint/access/test/"
        )
        for region in AWS_S3_REGION_SUBSET_WITH_MOCK
    ] + [
        (
            f"https://test-location-123456789012.s3-accesspoint.{region}.amazonaws.com/dir/file.txt",
            region, f"s3://arn:aws:s3:{region}:123456789012:accesspoint/test-location/dir/file.txt"
        )
        for region in AWS_S3_REGION_SUBSET_WITH_MOCK
    ] + [
        (
            f"https://test-location-123456789012.s3-accesspoint.{region}.amazonaws.com/",
            region, f"s3://arn:aws:s3:{region}:123456789012:accesspoint/test-location/"
        )
        for region in AWS_S3_REGION_SUBSET_WITH_MOCK
    ] + [
        (
            f"https://test-location-123456789012.s3-accesspoint.{region}.amazonaws.com/nested/dir/",
            region, f"s3://arn:aws:s3:{region}:123456789012:accesspoint/test-location/nested/dir/"
        )
        for region in AWS_S3_REGION_SUBSET_WITH_MOCK
    ] + [
        (
            f"https://test-location-123456789012.outpost-123.s3-outposts.{region}.amazonaws.com/nested/dir/",
            region,
            f"s3://arn:aws:s3-outposts:{region}:123456789012:outpost/outpost-123/accesspoint/test-location/nested/dir/"
        )
        for region in AWS_S3_REGION_SUBSET_WITH_MOCK
    ]
)
def test_resolve_s3_from_http(s3_url, expect_region, expect_url):
    # type: (str, RegionName, str) -> None
    s3_location, s3_region = resolve_s3_from_http(s3_url)
    assert s3_region == expect_region
    assert s3_location == expect_url


@mocked_aws_config
@mocked_aws_s3
@pytest.mark.parametrize("s3_url_invalid", [
    f"https://s3.{MOCK_AWS_REGION}.amazonaws.com/",        # missing bucket and dir/file reference
    f"https://s3.{MOCK_AWS_REGION}.amazonaws.com/bucket",  # missing trailing slash (dir reference)
    f"https://bucket.s3.{MOCK_AWS_REGION}.amazonaws.com",  # missing trailing slash (dir reference)
    f"https://123456789012.s3-accesspoint.{MOCK_AWS_REGION}.amazonaws.com",  # missing access-point
    f"https://s3.{AWS_S3_REGION_NON_DEFAULT}.amazonaws.com/",        # missing bucket and dir/file reference
    f"https://s3.{AWS_S3_REGION_NON_DEFAULT}.amazonaws.com/bucket",  # missing trailing slash (dir reference)
    f"https://bucket.s3.{AWS_S3_REGION_NON_DEFAULT}.amazonaws.com",  # missing trailing slash (dir reference)
    f"https://123456789012.s3-accesspoint.{AWS_S3_REGION_NON_DEFAULT}.amazonaws.com",  # missing access-point
    "https://access-111122223333.s3-accesspoint.amazonaws.com/test/",  # missing region
])
def test_resolve_s3_from_http_invalid(s3_url_invalid):
    with pytest.raises(ValueError, match=r"^Invalid AWS S3 reference format.*"):
        resolve_s3_from_http(s3_url_invalid)


@pytest.mark.parametrize(["s3_reference", "expect_region", "expect_bucket", "expect_path"], [
    (
        "s3://some-bucket/",
        None,
        "some-bucket",
        "/"
    ),
    (
        "s3://some-bucket/dir/",
        None,
        "some-bucket",
        "dir/"
    ),
    (
        "s3://some-bucket/dir/file.txt",
        None,
        "some-bucket",
        "dir/file.txt"
    ),
    (
        "s3://arn:aws:s3:ca-central-1:12345:accesspoint/location/",
        "ca-central-1",
        "arn:aws:s3:ca-central-1:12345:accesspoint/location",
        "/"
    ),
    (
        "s3://arn:aws:s3:ca-central-1:12345:accesspoint/location/file-key",
        "ca-central-1",
        "arn:aws:s3:ca-central-1:12345:accesspoint/location",
        "file-key"
    ),
    (
        "s3://arn:aws:s3-outposts:ca-central-1:12345:outpost/11235/bucket/here/some-dir/some-file.txt",
        "ca-central-1",
        "arn:aws:s3-outposts:ca-central-1:12345:outpost/11235/bucket/here",
        "some-dir/some-file.txt"
    ),
    (
        "s3://arn:aws:s3-outposts:us-east-2:12345:outpost/11235/accesspoint/thing/dir/stuff.txt",
        "us-east-2",
        "arn:aws:s3-outposts:us-east-2:12345:outpost/11235/accesspoint/thing",
        "dir/stuff.txt"
    ),
    (
        "s3://arn:aws:s3-outposts:us-east-2:12345:outpost/11235/accesspoint/thing/much/nested/stuff.txt",
        "us-east-2",
        "arn:aws:s3-outposts:us-east-2:12345:outpost/11235/accesspoint/thing",
        "much/nested/stuff.txt"
    ),
    (
        "s3://arn:aws:s3-outposts:us-east-2:12345:outpost/11235/accesspoint/thing/only-file.txt",
        "us-east-2",
        "arn:aws:s3-outposts:us-east-2:12345:outpost/11235/accesspoint/thing",
        "only-file.txt"
    ),
])
def test_resolve_s3_reference(s3_reference, expect_region, expect_bucket, expect_path):
    # type: (str, Optional[RegionName], str, str) -> None
    s3_bucket, s3_path, s3_region = resolve_s3_reference(s3_reference)
    assert s3_region == expect_region
    assert s3_bucket == expect_bucket
    assert s3_path == expect_path


@pytest.mark.parametrize(["s3_reference", "valid"], [
    ("s3://", False),
    ("s3://test", False),
    ("s3://test/", True),
    ("s3://test/file.txt", True),
    ("s3://test/test/item", True),
    ("s3://test/test/item/", True),
    ("s3://-test/test/item/", False),
    ("s3://_test/test/item/", False),
    ("s3://.test/test/item/", False),
    ("s3://test-/test/item/", False),
    ("s3://test_/test/item/", False),
    ("s3://test./test/item/", False),
    ("s3://test/test/item//", False),
    ("s3://test/test/item//asm1112123-----....._____!xyz//", False),
    ("s3://test/test/item/sm1112123-----....._____!xyz//", False),
    ("s3://test/test/item/sm1112123-----....._____xyz//", False),
    ("s3://test/test/item//asm1112123-----....._____!xyz/", False),
    ("s3://test/test/item/sm1112123-----....._____!xyz/", False),
    ("s3://test/test/item/sm111//2123-----....._____xyz/", False),
    ("s3://test/test/item/sm1112123-----....._____xyz", True),
    ("s3://test/test/item/sm1112123-----....._____xyz.txt", True),
    ("s3://test/test/item/sm111/2123-----....._____xyz/", True),
])
def test_validate_s3_reference(s3_reference, valid):
    # type: (str, bool) -> None
    match = re.match(AWS_S3_BUCKET_REFERENCE_PATTERN, s3_reference)
    assert bool(match) is valid


@pytest.mark.parametrize(
    "combo",
    itertools.chain(
        # invalid combinations
        itertools.product(
            # invalid bucket combinations
            [
                "a123--..__!xyz",
                "as!xyz",
                "sxyz-",
                "-sxyz",
                ".sxyz",
                "sxyz-",
                "sxyz.",
                "abc_def",
                "abc..def",  # adjacent not allowed
                # specific case disallowed
                "bucket-s3alias",
                "xn--bucket",
            ],
            # invalid region combinations
            [
                "abc",
                "-us-east-1",
                "1us-east-1",
                "us-east-123",
                # add valid region to check bucket invalid still triggers
                AWS_S3_REGION_NON_DEFAULT,
            ],
            [False],
        ),
        # valid combinations
        itertools.product(
            # valid bucket combinations
            [
                "bucket1",
                "1bucket",
                "bucket-test",
                "bucket--test",
                "bucket.test",
                "bucket.test.2",
            ],
            # valid region combinations
            AWS_S3_REGION_SUBSET,
            [True],
        )
    )
)
def test_validate_s3_parameters(combo):
    # type: (Tuple[str, str, bool]) -> None
    bucket, region, valid = combo
    try:
        validate_s3(region=region, bucket=bucket)
    except ValueError as exc:
        if valid:
            pytest.fail(f"Raised exception not expected for [{combo}]. {exc}")
    else:
        if not valid:
            pytest.fail(f"Not raised expected exception for [{combo}]. (ValueError)")


def test_get_path_kvp():
    res = get_path_kvp("http://localhost", test1="value1", test2=["sub1", "sub2"])
    assert res == "http://localhost?test1=value1&test2=sub1,sub2"


def test_get_any_value():
    assert get_any_value({}) is None
    assert get_any_value({}, default=null) is null
    assert get_any_value({}, default=1) == 1
    assert get_any_value({"data": 2}) == 2
    assert get_any_value({"data": 2}, default=1) == 2
    assert get_any_value({"data": 2}, data=False) is None
    assert get_any_value({"data": 2}, default=1, data=False) == 1
    assert get_any_value({"value": 2}) == 2
    assert get_any_value({"value": 2}, default=1) == 2
    assert get_any_value({"value": 2}, data=False) is None
    assert get_any_value({"value": 2}, default=1, data=False) == 1
    assert get_any_value({"href": "http://localhost/test.txt"}) == "http://localhost/test.txt"
    assert get_any_value({"href": "http://localhost/test.txt"}, default=1) == "http://localhost/test.txt"
    assert get_any_value({"href": "http://localhost/test.txt"}, file=False) is None
    assert get_any_value({"href": "http://localhost/test.txt"}, file=False, default=1) == 1
    assert get_any_value({"reference": "http://localhost/test.txt"}) == "http://localhost/test.txt"
    assert get_any_value({"reference": "http://localhost/test.txt"}, default=1) == "http://localhost/test.txt"
    assert get_any_value({"reference": "http://localhost/test.txt"}, file=False) is None
    assert get_any_value({"reference": "http://localhost/test.txt"}, file=False, default=1) == 1
    assert get_any_value({"file": "http://localhost/test.txt"}) is None
    assert get_any_value({"data": 1, "value": 2, "href": "http://localhost/test.txt"}, file=False, data=False) is None


def test_localize_datetime():
    dt_utc = datetime(2000, 10, 10, 6, 12, 50, tzinfo=pytz.timezone("UTC"))
    dt_utc_tz = localize_datetime(dt_utc)
    dt_gmt_tz = localize_datetime(dt_utc, "GMT")  # UTC-0
    dt_est_tz = localize_datetime(dt_utc, "EST")  # UTC-5
    assert dt_utc_tz.timetuple()[:6] == (2000, 10, 10, 6, 12, 50)
    assert dt_gmt_tz.timetuple()[:6] == (2000, 10, 10, 6, 12, 50)
    assert dt_est_tz.timetuple()[:6] == (2000, 10, 10, 1, 12, 50)


@pytest.mark.kvp
@pytest.mark.parametrize(
    ["query", "params", "expected"],
    [
        (
            "key1=val1;key2=val21,val22;key3=val3;key4", {},
            {"key1": ["val1"], "key2": ["val21", "val22"], "key3": ["val3"], "key4": []},
        ),
        (
            "key1='  value 1  '  ; key2 = val2 ", {},
            {"key1": ["  value 1  "], "key2": ["val2"]},
        ),
        (
            "key1='  value 1  '  ; key2 = val2 ", {"unescape_quotes": False},
            {"key1": ["'  value 1  '"], "key2": ["val2"]},
        ),
        (
            "key1='  value 1  '  ; key2 = val2 ", {"unescape_quotes": False, "strip_spaces": False},
            {"key1": ["'  value 1  '  "], " key2 ": [" val2 "]},
        ),
        (
            "key1=val1,val2;key1=val3", {},
            {"key1": ["val1", "val2", "val3"]},
        ),
        (
            "key1=val1,val2;KEY1=val3", {},
            {"key1": ["val1", "val2", "val3"]},
        ),
        (
            "key1=val1,val2;KEY1=val3", {"case_insensitive": False},
            {"key1": ["val1", "val2"], "KEY1": ["val3"]},
        ),
        (
            "format=json&inputs=key1=value1;key2=val2,val3", {"pair_sep": "&", "nested_pair_sep": ";"},
            {"format": ["json"], "inputs": {"key1": ["value1"], "key2": ["val2", "val3"]}},
        ),
        # quoted values containing the separator characters themselves must not be broken further apart
        (
            "key1=\"val1, still-val1\";key2=val2", {},
            {"key1": ["val1, still-val1"], "key2": ["val2"]},
        ),
        (
            "key1=\"val1; still-val1\";key2=val2", {},
            {"key1": ["val1; still-val1"], "key2": ["val2"]},
        ),
        (
            "key1=\"val1, still-val1\";key2=valA,valB,\"val, with comma\"", {},
            {"key1": ["val1, still-val1"], "key2": ["valA", "valB", "val, with comma"]},
        ),
        (
            "<https://example.com>;rel=\"definition\";title=\"Job inputs, outputs, and parameters\"",
            {"pair_sep": ";", "key_value_sep": "="},
            {"<https://example.com>": [], "rel": ["definition"], "title": ["Job inputs, outputs, and parameters"]},
        ),
    ]
)
def test_parse_kvp(query, params, expected):
    result = parse_kvp(query, **params)
    assert result == expected


@pytest.mark.parametrize(["number", "binary", "unit", "expect"], [
    (1.234, False, "B", "1.234 B"),
    (10_000_000, False, "B", "10.000 MB"),
    (10_000_000, True, "B", "9.537 MiB"),
    (10_000_000_000, False, "B", "10.000 GB"),
    (10_737_418_240, True, "B", "10.000 GiB"),
    (10_000_000_000, True, "B", "9.313 GiB"),
    (10**25, False, "", "10.000 Y"),
    (10**25, True, "B", "8.272 YiB"),
    (10**28, False, "", "10000.000 Y"),  # last unit goes over bound
    (10**-28, False, "s", "0.000 ys"),   # out of bound, cannot represent smaller
    (-10 * 10**3, False, "s", "-10.000 ks"),  # negative & positive power
    (-0.001234, False, "s", "-1.234 ms"),  # negative & reducing power
    (0, False, "", "0.000"),
    (0.000, True, "", "0.000 B"),
])
def test_apply_number_with_unit(number, binary, unit, expect):
    result = apply_number_with_unit(number, unit=unit, binary=binary)
    assert result == expect


@pytest.mark.parametrize(["number", "binary", "expect"], [
    ("1 B", None, 1),
    # note: 'k' lower
    ("1k", False, 1_000),            # normal
    ("1kB", False, 1_000),           # forced unmatched 'B'
    ("1kB", None, 1_024),            # auto from 'B'
    ("1kB", True, 1_024),            # forced but matches
    # note: 'K' upper
    ("1K", False, 1_000),            # normal
    ("1KB", False, 1_000),           # forced unmatched 'B'
    ("1KB", None, 1_024),            # auto from 'B'
    ("1KB", True, 1_024),            # forced but matches
    # normal
    ("1KiB", True, 1_024),           # forced but matches
    ("1KiB", None, 1_024),           # normal
    ("1KiB", False, 1_000),          # forced unmatched 'B'
    ("1G", False, 1_000_000_000),    # normal
    ("1GB", False, 1_000_000_000),   # forced unmatched 'B'
    ("1GB", None, 1_073_741_824),    # auto from 'B'
    ("1GB", True, 1_073_741_824),    # forced but matches
    ("1GiB", True, 1_073_741_824),   # forced but matches
    ("1GiB", None, 1_073_741_824),   # normal
    ("1GiB", False, 1_000_000_000),  # forced unmatched 'B'
    # rounding expected for binary (ie: 1 x 2^30 + 400 x 2^20 for accurate result)
    # if not rounded, converting causes floating remainder (1.4 x 2^30 = 1503238553.6)
    ("1.4GiB", True, 1_503_238_554),
])
def test_parse_number_with_unit(number, binary, expect):
    result = parse_number_with_unit(number, binary=binary)
    assert result == expect


def test_parse_number_with_unit_error():
    with pytest.raises(ValueError):
        parse_number_with_unit(123)  # noqa


def custom_handler_fail(*_):
    raise NotImplementedError("test not implemented error")


def custom_handler_valid(exception):
    return "sporadic error" in str(exception)


@pytest.mark.parametrize(["errors", "raises", "conditions", "retries"], [
    ([True, False, None], TypeError, ValueError, 2),    # first ValueError handled, second raises TypeError directly
    ([True, False, None], ValueError, ValueError, 0),   # first ValueError handled but re-raised since retries exhausted
    ([True, None], None, ValueError, 2),                # first ValueError handled, second succeeds
    ([None, False], None, ValueError, 10),              # immediate success, no retry required
    ([False, None], TypeError, ValueError, 0),          # no retry, first ValueError re-raised since retries exhausted
    ([False, None], TypeError, ValueError, -1),         # same as previous, non positive retries defaults to zero
    ([True, False, None], None, (ValueError, TypeError), 4),    # both errors allowed, succeeds on 3rd after 2 retries
    ([True, False, None], NotImplementedError, custom_handler_fail, 3),  # itself raises, bubbles up error with no-retry
    ([True, False, None], TypeError, custom_handler_valid, 3),  # first ValueError handled with text, TypeError re-raise
])
def test_retry_on_condition(errors, raises, conditions, retries):
    test_errors = []

    def function_no_args():
        err = test_errors.pop(0)
        if err is True:
            raise ValueError("test sporadic error")
        if err is False:
            raise TypeError("test unhandled error")
        return "OK"

    def function_with_args(value, keyword=None):  # noqa
        return function_no_args()

    def run_test(*args, **kwargs):
        test_errors.clear()
        test_errors.extend(errors)
        test_case = f" (operation {'with' if args and kwargs else 'without'} args)"
        result = None
        try:
            if args and kwargs:
                result = retry_on_condition(function_with_args, *args, **kwargs, condition=conditions, retries=retries)
            else:
                result = retry_on_condition(function_no_args, condition=conditions, retries=retries)
        except Exception as exc:
            assert raises is not None, f"Expected no unhandled error raised{test_case}"
            assert isinstance(exc, raises), f"Expected specific error to be raised{test_case}"
        if raises is None:
            assert result == "OK", f"Expected to succeed after retries{test_case}"
        else:
            assert result is None, f"Expected failure following raised error{test_case}"

    run_test()
    run_test(1, keyword="test")


def test_compute_file_digest_multibase():
    """
    Test computation of digestMultibase for W3C VC Data Integrity resource integrity verification.
    """

    with tempfile.TemporaryDirectory() as tmpdir:
        # Create a test file with known content
        test_file = os.path.join(tmpdir, "test_file.txt")
        test_content = b"Hello, World! This is a test file for digestMultibase."
        with open(test_file, "wb") as f:
            f.write(test_content)

        # Compute digest
        digest = compute_file_digest_multibase(test_file)

        # Verify digest format
        assert isinstance(digest, str), "Digest should be a string"
        assert digest.startswith("m"), "Digest should start with 'm' (base64 encoding)"
        assert len(digest) > 10, "Digest should be a reasonable length"

        # Verify digest is deterministic
        digest2 = compute_file_digest_multibase(test_file)
        assert digest == digest2, "Same file should produce the same digest"

        # Modify file and verify digest changes
        with open(test_file, "wb") as f:
            f.write(test_content + b" Modified!")
        digest3 = compute_file_digest_multibase(test_file)
        assert digest != digest3, "Modified file should produce different digest"

        # Test with different hash algorithm
        digest_sha512 = compute_file_digest_multibase(test_file, hash_algorithm="sha512")
        assert digest_sha512.startswith("m"), "SHA-512 digest should also use base64"
        assert digest_sha512 != digest3, "Different hash algorithms should produce different digests"

        # Test error cases
        with pytest.raises(ValueError, match="File not found"):
            compute_file_digest_multibase(os.path.join(tmpdir, "nonexistent.txt"))

        with pytest.raises(ValueError, match="Unsupported hash algorithm"):
            compute_file_digest_multibase(test_file, hash_algorithm="unsupported_algo")

        # e.g., blake2b is in hashlib but not in hash_codes mapping
        with pytest.raises(ValueError, match=r"not supported for multihash encoding"):
            compute_file_digest_multibase(test_file, hash_algorithm="blake2b")


def test_create_metalink():
    with contextlib.ExitStack() as stack:
        tmp_host = "https://mocked-file-server.com"
        tmp_dir = stack.enter_context(tempfile.TemporaryDirectory())
        tmp_out = stack.enter_context(tempfile.TemporaryDirectory())

        tmp_file1 = stack.enter_context(tempfile.NamedTemporaryFile(dir=tmp_dir, mode="a", suffix=".json"))
        tmp_file2 = stack.enter_context(tempfile.NamedTemporaryFile(dir=tmp_dir, mode="a+b", suffix=".tif"))
        tmp_file3 = stack.enter_context(tempfile.NamedTemporaryFile(dir=tmp_dir, mode="a", suffix=".txt"))
        tmp_href3 = f"file://{tmp_file3.name}"
        tmp_file4 = stack.enter_context(tempfile.NamedTemporaryFile(dir=tmp_dir, mode="a+b", suffix=".tar.gz"))
        tmp_href4 = f"{tmp_host}/{os.path.basename(tmp_file4.name)}"
        tmp_file5 = stack.enter_context(tempfile.NamedTemporaryFile(dir=tmp_dir, mode="a", suffix=".xml"))
        tmp_href5 = f"{tmp_host}/{os.path.basename(tmp_file5.name)}"
        tmp_file6 = stack.enter_context(tempfile.NamedTemporaryFile(dir=tmp_dir, mode="a", suffix=".txt"))
        tmp_href6 = f"{tmp_host}/{os.path.basename(tmp_file6.name)}"

        # purposely use different content sizes and formats to validate their resolution
        tmp_data1 = json.dumps({"test": "data", "info": [1, 2, 3]})
        tmp_file1.write(tmp_data1)
        tmp_file1.flush()
        tmp_file1.seek(0)
        tmp_data2 = base64.b64encode(b"255 128 64")
        tmp_file2.write(tmp_data2)
        tmp_file2.flush()
        tmp_file2.seek(0)
        tmp_data3 = "abcdef"
        tmp_file3.write(tmp_data3)
        tmp_file3.flush()
        tmp_file3.seek(0)
        tmp_data4 = base64.b64encode(b"TEST")
        tmp_file4.write(tmp_data4)
        tmp_file4.flush()
        tmp_file4.seek(0)
        tmp_data5 = "<xml>test</xml>"
        tmp_file5.write(tmp_data5)
        tmp_file5.flush()
        tmp_file5.seek(0)
        tmp_data6 = "locally available remote file"
        tmp_file6.write(tmp_data6)
        tmp_file6.flush()
        tmp_file6.seek(0)

        test_data = [
            tmp_data1,
            tmp_data2,
            tmp_data3,
            tmp_data4,
            tmp_data5,
            tmp_data6,
        ]
        # validate different resolution strategies according to which references are available
        meta_files = [
            {"href": tmp_file1.name, "type": ContentType.APP_JSON},
            {"href": tmp_file2.name, "type": ContentType.IMAGE_GEOTIFF, "encoding": ContentEncoding.BASE64},
            {"href": tmp_href3, "type": ContentType.TEXT_PLAIN},
            {"href": tmp_href4, "type": ContentType.APP_TAR_GZ, "encoding": ContentEncoding.BASE64},
            {"href": tmp_href5, "type": ContentType.APP_XML},
            {"href": tmp_href6, "type": ContentType.TEXT_PLAIN, "file": tmp_file6.name},
        ]

        req_mock = responses.RequestsMock(assert_all_requests_are_fired=False)
        stack.enter_context(mocked_file_server(
            tmp_dir, tmp_host,
            settings={},
            requests_mock=req_mock,
        ))

        # note:
        #   unfortunately, metalink specification does not define 'encoding'
        #   therefore, they will be missing from the generated references even if we provided them
        #   however, prefer V4 as it at least defines 'mediaType', which V3 does not include
        meta_link = create_metalink(meta_files, version=4, name="test", workdir=tmp_out)

        assert meta_link.identity == "test"

        meta_xml = meta_link.xml
        assert "version=\"3\"" not in meta_xml

        meta_lines = [line.strip() for line in meta_xml.splitlines()]
        for file, data in zip(meta_files, test_data):
            size = len(data)
            href = file["href"]
            href = f"file://{href}" if href.startswith("/") else href
            ctype = file["type"]
            size_line = f"<size>{size}</size>"
            href_line = f"<metaurl mediatype=\"{ctype}\">{href}</metaurl>"
            assert href_line in meta_lines
            line_index = meta_lines.index(href_line)
            assert meta_lines[line_index - 1] == size_line

        assert len(req_mock.calls) == 2, (
            "Only HTTP references should have been fetched for content-size resolution. "
            "Local files or HTTP with a resolvable local file should have been used directly."
        )
        assert req_mock.calls[0].request.url == tmp_href4
        assert req_mock.calls[1].request.url == tmp_href5


@pytest.mark.parametrize(
    ["test_headers", "expect_headers", "expect_get_all"],
    [
        (
            {},
            [],
            [],
        ),
        # NOTE: casing of letters, quotes and parameter ordering are all important! this is being evaluated explicitly
        (
            {
                "Link": "<https://example.com/test>; rel=\"test\", <https://example.com/test>; rel=\"other\"; title=OK"
            },
            [
                ("Link", "<https://example.com/test>; rel=\"test\""),
                ("Link", "<https://example.com/test>; rel=\"other\"; title=OK"),
            ],
            [
                "<https://example.com/test>; rel=\"test\"",
                "<https://example.com/test>; rel=\"other\"; title=OK",
            ],
        ),
        (
            {
                "Link": "<#test>; rel=\"test\"; type=\"text/plain\", <./test>; rel=\"other\"; title=Alt",
                "Content-Type": "application/json"
            },
            [
                ("Link", "<#test>; rel=\"test\"; type=\"text/plain\""),
                ("Link", "<./test>; rel=\"other\"; title=Alt"),
                ("Content-Type", "application/json"),
            ],
            [
                "<#test>; rel=\"test\"; type=\"text/plain\"",
                "<./test>; rel=\"other\"; title=Alt",
            ],
        ),
        (
            # quoted 'title' parameter containing a comma must not be split into further invalid parts
            {
                "Link": (
                    "<https://example.com/test1>; rel=\"test1\"; title=\"Values, comma separated, text\", "
                    "<https://example.com/test2>; rel=\"test2\""
                )
            },
            [
                (
                    "Link",
                    "<https://example.com/test1>; rel=\"test1\"; title=\"Values, comma separated, text\"",
                ),
                (
                    "Link",
                    "<https://example.com/test2>; rel=\"test2\"",
                ),
            ],
            [
                "<https://example.com/test1>; rel=\"test1\"; title=\"Values, comma separated, text\"",
                "<https://example.com/test2>; rel=\"test2\"",
            ],
        ),
    ]
)
def test_explode_headers(test_headers, expect_headers, expect_get_all):
    results = explode_headers(test_headers)
    assert list(results.items()) == expect_headers
    assert results.getall("Link") == expect_get_all


@pytest.mark.parametrize(
    ["accept_encoding", "expected"],
    [
        ("gzip", True),
        ("br, gzip", True),
        ("gzip;q=0", False),
        ("gzip;q=0.5, identity;q=1", False),
        ("gzip;q=0.5, identity;q=0.3", True),
        ("gzip;q=invalid", False),
    ],
)
def test_accepts_gzip_encoding(accept_encoding, expected):
    """
    Tests gzip response negotiation against supported and excluded encoding preferences.
    """
    assert accepts_gzip_encoding(accept_encoding) is expected


@pytest.mark.parametrize(
    ["test_request", "test_headers", "expect_profile"],
    [
        (MockRequest("?profile=param", headers={"Profile": "header"}), {}, "param"),
        (MockRequest("?profile=param", headers={"Accept-Profile": "header"}), {}, "param"),
        (MockRequest("?random=param", headers={"Accept-Profile": "header"}), {}, "header"),
        (MockRequest("/test", headers={"Link": "<https://example.com>; rel=profile"}), {}, "https://example.com"),
        (MockRequest("/test", headers={"Link": "<https://example.com>; rel=\"profile\""}), {}, "https://example.com"),
        (MockRequest("/test", headers={"Accept-Profile": "header"}), {"Accept-Profile": "x-header"}, "x-header"),
        (MockRequest("/test", headers={"Random": "other"}), {"Accept-Profile": "x-header"}, "x-header"),
        (MockRequest("/test", headers={}), {"Accept-Profile": "x-header"}, "x-header"),
        (MockRequest("/test", headers={}), {"Random-Profile": "default"}, None),
    ]
)
def test_get_response_profile(test_request, test_headers, expect_profile):
    profile = get_response_profile(test_request, test_headers)
    assert profile == expect_profile


def test_make_link_header():
    # Missing rel parameter
    with pytest.raises(ValueError):
        make_link_header("https://example.com/test", type="text/plain")
    # First argument as a dictionary missing href
    with pytest.raises(ValueError):
        make_link_header({"foobar": "https://example.com/test", "rel": "test"})
    # Argument form
    link = make_link_header("https://example.com/test", type="text/plain", rel="test")
    assert link == "<https://example.com/test>; rel=\"test\"; type=\"text/plain\""
    # Dictionary form
    link = make_link_header({"href": "https://example.com/test",
                             "type": "text/plain", "rel": "test"})
    assert link == "<https://example.com/test>; rel=\"test\"; type=\"text/plain\""
    # Extension attributes
    link = make_link_header({"href": "https://example.com/test",
                             "title*": "title"},
                            type="text/plain", rel="test")
    assert link == (
        "<https://example.com/test>; rel=\"test\"; "
        "type=\"text/plain\"; title*=UTF-8''title"
    )
    # Extension attributes use RFC 8187 encoding (not quoted)
    link = make_link_header("https://example.com/test", rel="test", **{"title*": "Résumé 100% ok"})
    assert link == "<https://example.com/test>; rel=\"test\"; title*=UTF-8''R%C3%A9sum%C3%A9%20100%25%20ok"
    # Both title and title* are reported (recipients prefer title*), from any combination of dict and kwargs
    expect = (
        "<https://example.com/test>; rel=\"test\"; type=\"text/plain\"; "
        "title=\"plain\"; title*=UTF-8''ext"
    )
    link = make_link_header({"href": "https://example.com/test", "title*": "ext"},
                            type="text/plain", rel="test", title="plain")
    assert link == expect
    link = make_link_header({"href": "https://example.com/test", "title*": "ext", "title": "plain"},
                            type="text/plain", rel="test")
    assert link == expect
    # Argument form with kwargs
    link = make_link_header("https://example.com/test", type="text/plain",
                            rel="test", foo="bar")
    assert link == (
        "<https://example.com/test>; rel=\"test\"; "
        "type=\"text/plain\"; foo=\"bar\""
    )
    # Verify explicit ordering
    link = make_link_header("https://example.com/test",
                            type="text/plain",
                            rel="test",
                            anchor="#foobar",
                            spam="viking")
    assert link == (
        "<https://example.com/test>; rel=\"test\"; "
        "anchor=\"#foobar\"; type=\"text/plain\"; spam=\"viking\""
    )


@pytest.mark.parametrize(
    ["link_header", "expect_link"],
    [
        (
            "<https://example.com/test>; rel=\"test\"; type=\"text/plain\"",
            {"href": "https://example.com/test", "rel": "test", "type": "text/plain"},
        ),
        (
            # comma within the quoted 'title' parameter must not be mistaken for another separator
            "<https://example.com/jobs/1/definition>; rel=\"definition\"; "
            "title=\"Submitted job inputs, selected outputs, and parametrization for process execution.\"",
            {
                "href": "https://example.com/jobs/1/definition",
                "rel": "definition",
                "title": "Submitted job inputs, selected outputs, and parametrization for process execution.",
            },
        ),
        (
            # semi-colon within the quoted 'title' parameter must not be mistaken for the 'rel'/href' separator
            "<https://example.com/test>; rel=\"test\"; title=\"a; b\"",
            {"href": "https://example.com/test", "rel": "test", "title": "a; b"},
        ),
    ]
)
def test_parse_link_header(link_header, expect_link):
    link = parse_link_header(link_header)
    assert link == expect_link


@pytest.mark.parametrize(
    ["content_id", "expect_resource", "expect_context"],
    [
        ("<resource123@context456>", "resource123", "context456"),
        ("<fe9c497e-811f-4bf8-b1a8-63005cea8e99@12345678-1234-5678-1234-567812345678>",
         "fe9c497e-811f-4bf8-b1a8-63005cea8e99", "12345678-1234-5678-1234-567812345678"),
    ]
)
def test_parse_content_id_valid(content_id, expect_resource, expect_context):
    """Test parsing of valid Content-ID header format according to RFC 2392."""
    resource_id, context_id = parse_content_id(content_id)
    assert resource_id == expect_resource
    assert context_id == expect_context


@pytest.mark.parametrize(
    "invalid_content_id",
    [
        "resource123@context456>",   # Missing '<' at start
        "<resource123@context456",   # Missing '>' at end
        "resource123@context456",    # Missing both '<' and '>'
        "<resource123-context456>",  # Missing '@' separator
        "",                          # Empty string
        "<>",                        # Only brackets
    ]
)
def test_parse_content_id_invalid(invalid_content_id):
    """Test that invalid Content-ID formats raise ValueError."""
    with pytest.raises(ValueError, match="Invalid Content-ID format"):
        parse_content_id(invalid_content_id)


@pytest.mark.parametrize(
    ["bbox", "sizes", "expected"],
    [
        ("1,2,3,4", (4, 6), [1.0, 2.0, 3.0, 4.0]),
        ("1, 2 ,3 ,4 ", (4, 6), [1.0, 2.0, 3.0, 4.0]),
        ([1, 2, 3, 4, 5, 6], (4, 6), [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]),
        ("1,2,3", (4, 6), ValueError),
        ("1,2,3,4,5,6", (4,), ValueError),
        ("1,a,3,4", (4, 6), ValueError),
        ([1, True, 3, 4], (4, 6), ValueError),
        (None, (4, 6), ValueError),
        (1234, (4, 6), ValueError),
    ],
)
def test_parse_bbox_values(bbox, sizes, expected):
    """
    Test parsing of bounding box coordinates from strings or sequences with the allowed number of values.
    """
    if expected is ValueError:
        with pytest.raises(ValueError):
            parse_bbox_values(bbox, sizes)
    else:
        assert parse_bbox_values(bbox, sizes) == expected


@pytest.mark.parametrize(
    ["bbox", "expected"],
    [
        ([1, 2, 3, 4], [1.0, 2.0, 3.0, 4.0]),
        ((1, 2, 0, 3, 4, 9), [1.0, 2.0, 3.0, 4.0]),
        ([-180, -90, 180, 90], [-180.0, -90.0, 180.0, 90.0]),
        ([1, 2, 3], None),
        ([1, 2, 3, "4"], None),
        ([True, 2, 3, 4], None),
        ([-181, 2, 3, 4], None),
        ([1, 4, 3, 2], None),
        ([1, 2, 3, 91], None),
        ([1, 2, 3, float("nan")], None),
        ([1, 2, 3, float("inf")], None),
        ("1,2,3,4", None),
    ],
)
def test_validate_bbox_wgs84(bbox, expected):
    """
    Test validation and reduction of bounding boxes in longitude/latitude.
    """
    assert validate_bbox_wgs84(bbox) == expected


def test_merge_bbox():
    """
    Test that the largest bounding box is obtained from many, ignoring the missing ones.
    """
    assert merge_bbox([[0, 0, 1, 1], None, [-1, 0.5, 0.5, 3]]) == [-1, 0, 1, 3]
    assert merge_bbox([None]) is None


@pytest.mark.parametrize(
    ["crs", "expected"],
    [
        *[(crs, True) for crs in ogc_def.OGC_DEF_CRS_ANY_EPSG4326],
        (None, True),
        ({"uri": ogc_def.OGC_DEF_CRS_CRS84_URI}, True),
        ({"properties": {"name": ogc_def.OGC_DEF_CRS_EPSG4326_URN}}, True),
        ("EPSG:3857", False),
        ("https://example.com/CRS84", False),
        ({"properties": {"name": "EPSG:3857"}}, False),
        ({"uri": 4326}, False),
        (4326, False),
    ],
)
def test_is_crs_wgs84(crs, expected):
    """
    Test that the shared OGC geographic CRS definitions are recognized.
    """
    assert is_crs_wgs84(crs) is expected


@pytest.mark.parametrize(
    ["value", "expected"],
    [
        ("2024-01-02", "2024-01-02T00:00:00.000000Z"),
        ("2024-01-02T03:04:05+02:00", "2024-01-02T01:04:05.000000Z"),
        ("2024-01-02 03:04:05", "2024-01-02T03:04:05.000000Z"),
        ("not a date", None),
        ("2024-13-45", None),
    ],
)
def test_parse_datetime(value, expected):
    """
    Test parsing of ISO dates assumed as UTC when not specified.
    """
    result = parse_datetime(value)
    assert (result and datetime_rfc3339(result)) == (expected or None)


def test_find_datetimes():
    """
    Test that nested date-times and interval bounds are found while open ends and other strings are ignored.
    """
    value = {"a": ["2024-01-02T00:00:00Z/..", "text"], "b": {"c": "2024-01-01/2024-01-03"}, "d": 1}
    found = [datetime_rfc3339(dt) for dt in find_datetimes(value)]
    assert found == [
        "2024-01-02T00:00:00.000000Z",
        "2024-01-01T00:00:00.000000Z",
        "2024-01-03T00:00:00.000000Z",
    ]


def test_find_datetimes_ignores_excessive_nesting():
    """
    Tests that nested date-time discovery stops at its supported recursion depth.
    """
    value = "2024-01-02T00:00:00Z"
    for _ in range(10):
        value = [value]
    assert find_datetimes(value) == []


@pytest.mark.parametrize(
    ["value", "expected"],
    [
        (None, None),
        ("2024-01-02T03:04:05Z", "2024-01-02T03:04:05Z"),
        (datetime(2024, 1, 2, 3, 4, 5), "2024-01-02T03:04:05.000000Z"),
    ],
)
def test_datetime_rfc3339_nullable_and_naive_datetime(value, expected):
    """
    Tests that datetime serialization preserves supplied strings and assumes UTC for naive datetimes.
    """
    assert datetime_rfc3339(value) == expected


def test_get_value_bbox_nested_geojson_and_invalid_coordinates():
    """
    Tests bbox extraction from nested GeoJSON and rejection of unsupported or invalid coordinates.
    """
    geojson = {
        "type": "FeatureCollection",
        "features": [
            {"type": "Feature", "geometry": {"type": "Point", "coordinates": [1, 2]}, "properties": {}},
            {"type": "Feature", "geometry": {"type": "LineString", "coordinates": [[-3, 4], [5, -6]]},
             "properties": {}},
        ],
    }
    assert get_value_bbox(geojson) == [-3.0, -6.0, 5.0, 4.0]
    assert get_value_bbox({"value": {"bbox": [0, 1, 2, 3]}}) == [0.0, 1.0, 2.0, 3.0]
    assert get_value_bbox({"bbox": [0, 1, 2, 3], "crs": "EPSG:3857"}) is None
    assert get_coordinates_bbox([[], ["invalid"], [[True, 1], [1, 2]]]) == [1.0, 2.0, 1.0, 2.0]


@pytest.mark.parametrize(
    ["value", "expected"],
    [
        ({"type": "GeometryCollection", "geometries": [
            {"type": "Point", "coordinates": [-1, 2]}, {"type": "Point", "coordinates": [3, 4]},
        ]}, [-1.0, 2.0, 3.0, 4.0]),
        ([{"bbox": [-1, 2, 3, 4]}, None], [-1.0, 2.0, 3.0, 4.0]),
        ({"type": "Point", "bbox": [1, 2, 3], "coordinates": [3, 4]}, [3.0, 4.0, 3.0, 4.0]),
        ({"type": "Feature", "geometry": None}, None),
        ({"type": "Point", "coordinates": [1]}, None),
        ({"type": "Point", "coordinates": [181, 0]}, None),
        ({"type": "FeatureCollection", "features": []}, None),
        ({"type": "GeometryCollection", "geometries": []}, None),
        ({"type": "unknown"}, None),
    ],
)
def test_get_value_bbox_geojson_variants(value, expected):
    """
    Tests extraction and validation of geometry collections, missing geometries and fallback coordinates.
    """
    assert get_value_bbox(value) == expected
