import json
import os
import sys
import tempfile
from copy import deepcopy
from email.mime.text import MIMEText
from typing import cast

import mock
import pytest
import yaml
from pyramid.httpexceptions import HTTPBadRequest, HTTPNotImplemented, HTTPUnprocessableEntity

from tests import resources
from tests.utils import (
    mocked_remote_server_requests_wps1,
    setup_config_with_mongodb,
    setup_mongodb_processstore,
    setup_mongodb_servicestore
)
from weaver.exceptions import PackageRegistrationError
from weaver.formats import ContentType
from weaver.processes.constants import CWL_NAMESPACE_WEAVER_ID, CWL_REQUIREMENT_APP_WPS1, CWL_RequirementWeaverWPS1Type
from weaver.processes.utils import (  # noqa: W0212
    _bump_process_version,
    _check_package_file,
    _classify_multipart_part,
    _deploy_process_multi_cwl,
    _extract_multipart_profile,
    _extract_multipart_start_parameter,
    _get_multipart_content,
    _interpret_multipart_part,
    _link_process_descriptions,
    _merge_process_description,
    _organize_deploy_parts,
    _organize_job_execution_parts,
    _parse_multipart_message,
    create_multipart_deploy,
    flatten_cwl_inline_runs,
    get_process_description_id,
    parse_multipart_deploy,
    parse_multipart_job_execution,
    register_cwl_processes_from_config,
    register_wps_processes_from_config,
    resolve_cwl_graph,
    resolve_deployment_order,
    resolve_process_reference,
    select_cwl_graph_workflow
)
from weaver.utils import Version, VersionLevel
from weaver.wps_restapi import swagger_definitions as sd

WPS1_URL1 = resources.TEST_REMOTE_SERVER_URL
WPS1_URL2 = "http://yet-another-server.com"
WPS1_URL3 = "http://one-more-server.com"
WPS1_URL4 = "http://emu-server.com"


class MockResponseOk(object):
    status_code = 200


@pytest.mark.parametrize("version,level,expected", [
    ("1.2.3.dev1", VersionLevel.PATCH, [1, 2, 4]),
    ("1.2.3.dev1", VersionLevel.MINOR, [1, 3, 0]),
    ("1.2.3.dev1", VersionLevel.MAJOR, [2, 0, 0]),
    (Version("1.2.3.dev1"), VersionLevel.PATCH, [1, 2, 4]),
    (Version("1.2.3.dev1"), VersionLevel.MINOR, [1, 3, 0]),
    (Version("1.2.3.dev1"), VersionLevel.MAJOR, [2, 0, 0]),
    ([1, 2, 3], VersionLevel.PATCH, [1, 2, 4]),
    ([1, 2, 3], VersionLevel.MINOR, [1, 3, 0]),
    ([1, 2, 3], VersionLevel.MAJOR, [2, 0, 0]),
    ((1, 2, 3), VersionLevel.PATCH, [1, 2, 4]),
    ((1, 2, 3), VersionLevel.MINOR, [1, 3, 0]),
    ((1, 2, 3), VersionLevel.MAJOR, [2, 0, 0]),
])
def test_bump_process_version(version, level, expected):
    """
    Tests automatic revision increments from release parts without propagating prerelease suffixes.
    """
    assert _bump_process_version(version, level) == expected


def test_check_package_file_with_url():
    package_url = "https://example.com/package.cwl"
    with mock.patch("requests.Session.request", return_value=MockResponseOk()) as mock_request:
        res_path = _check_package_file(package_url)
        assert mock_request.call_count == 1
        assert mock_request.call_args[0][:2] == ("head", package_url)  # ignore extra args
    assert res_path == package_url


def test_check_package_file_with_file_scheme():
    with mock.patch("requests.Session.request", return_value=MockResponseOk()) as mock_request:
        with tempfile.NamedTemporaryFile(mode="r", suffix="test-package.cwl") as tmp_file:
            package_file = f"file://{tmp_file.name}"
            res_path = _check_package_file(package_file)
            mock_request.assert_not_called()
            assert res_path == tmp_file.name


def test_check_package_file_with_posix_path():
    with tempfile.NamedTemporaryFile(mode="r", suffix="test-package.cwl") as tmp_file:
        res_path = _check_package_file(tmp_file.name)
        assert res_path == tmp_file.name


@pytest.mark.skipif(not sys.platform.startswith("win"), reason="Test for Windows only")
def test_check_package_file_with_windows_path():
    test_file = "C:/Windows/Temp/package.cwl"   # fake existing, just test format handled correctly
    with mock.patch("os.path.isfile", return_value=True) as mock_isfile:
        res_path = _check_package_file(test_file)
        mock_isfile.assert_called_with(test_file)
    assert res_path == test_file


def test_register_wps_processes_from_config_empty():
    with tempfile.NamedTemporaryFile(mode="w", suffix=".yml") as f:
        f.write("\n")
        f.flush()
        f.seek(0)
        try:
            register_wps_processes_from_config({}, f.name)
        except Exception:  # noqa
            pytest.fail("Empty file should not raise any error")

    with tempfile.NamedTemporaryFile(mode="w", suffix=".yml") as f:
        f.write("processes:\n")
        f.flush()
        f.seek(0)
        try:
            register_wps_processes_from_config({}, f.name)
        except Exception:  # noqa
            pytest.fail("File with empty 'processes' section should not raise any error")

    with tempfile.NamedTemporaryFile(mode="w", suffix=".yml") as f:
        f.write("providers:\n")
        f.flush()
        f.seek(0)
        try:
            register_wps_processes_from_config({}, f.name)
        except Exception:  # noqa
            pytest.fail("File with empty 'providers' section should not raise any error")

    with tempfile.NamedTemporaryFile(mode="w", suffix=".yml") as f:
        f.write("providers:\nprocesses:\n")
        f.flush()
        f.seek(0)
        try:
            register_wps_processes_from_config({}, f.name)
        except Exception:  # noqa
            pytest.fail("File with empty 'providers' and 'processes' sections should not raise any error")


@pytest.mark.filterwarnings("ignore:.*configuration file for WPS-1 providers.*empty.*:RuntimeWarning")
def test_register_wps_processes_from_config_omitted():
    with mock.patch("weaver.processes.utils.register_wps_processes_static") as mocked_static:
        with mock.patch("weaver.processes.utils.register_wps_processes_dynamic") as mocked_dynamic:
            assert register_wps_processes_from_config({"weaver.wps_processes_file": ""}) is None
            assert not mocked_static.called
            assert not mocked_dynamic.called


def test_register_wps_processes_from_config_missing():
    try:
        register_wps_processes_from_config({}, "/this/path/des/not/exist")
    except Exception:  # noqa
        pytest.fail("Path pointing to missing file should not raise any error")


# a few servers are needed because matching URLs generating inferred names with conflict entries will be dropped
@pytest.mark.slow  # because of XML parsing, convert and registration of many Weaver providers/processes
@pytest.mark.functional
@mocked_remote_server_requests_wps1([
    # has 1 process listed
    (WPS1_URL1, resources.TEST_REMOTE_SERVER_WPS1_GETCAP_XML, [resources.TEST_REMOTE_SERVER_WPS1_DESCRIBE_PROCESS_XML]),
    # has 1 process listed
    (WPS1_URL2, resources.TEST_REMOTE_SERVER_WPS1_GETCAP_XML, [resources.TEST_REMOTE_SERVER_WPS1_DESCRIBE_PROCESS_XML]),
    # has 1 process listed
    (WPS1_URL3, resources.TEST_REMOTE_SERVER_WPS1_GETCAP_XML, [resources.TEST_REMOTE_SERVER_WPS1_DESCRIBE_PROCESS_XML]),
    # has 11 processes listed
    # although they don't match processes in GetCaps, simulate fetching only those directly so we can omit real ones
    (WPS1_URL4, resources.TEST_EMU_WPS1_GETCAP_XML, [
        resources.WPS_ENUM_ARRAY_IO_XML, resources.WPS_LITERAL_COMPLEX_IO_XML
    ]),
])
def test_register_wps_processes_from_config_valid():
    """
    Validate the different combinations of supported remote WPS-1 processes and providers specifications.
    """
    settings = {
        "weaver.url": "https://localhost",
        "weaver.wps_path": "/ows/wps",
        # define some options to avoid useless retry/timeout
        # everything is mocked and should return immediately
        "weaver.request_options": {
            "requests": [
                {"url": WPS1_URL1, "method": "get", "timeout": 1, "retry": 0}
            ]
        }
    }
    config = setup_config_with_mongodb(settings=settings)
    p_store = setup_mongodb_processstore(config)
    s_store = setup_mongodb_servicestore(config)
    p_store.clear_processes()
    s_store.clear_services()

    with tempfile.NamedTemporaryFile(mode="w", suffix=".yml") as f:
        yaml.safe_dump({
            # dynamic processes, only register provider explicitly, processes fetched on demand
            "providers": [
                WPS1_URL1,  # direct URL string
                {"url": WPS1_URL2},  # implicit name, but as dict
                {"name": "test-explicit-name", "url": WPS1_URL3},
            ],
            # static processes, all the ones under service are registered explicitly, unless filtered
            "processes": [
                WPS1_URL1,
                # direct URL string, has only 1 process that will be retrieved by DescribeProcess 'iteratively'
                # the 'GetCapabilities' provides which processes to iterate over
                resources.GET_CAPABILITIES_TEMPLATE_URL.format(WPS1_URL2),
                # following will call DescribeProcess
                resources.DESCRIBE_PROCESS_TEMPLATE_URL.format(WPS1_URL3, resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID),
                # same as GetCapabilities with iteration on available processes with DescribeProcess,
                # but will replace the default server name by the provided one (so can reuse same URL)
                {"name": "test-static-process", "url": WPS1_URL1},
                # directly call DescribeProcess bypassing the GetCapabilities
                {"name": "test-filter-process", "url": WPS1_URL4,
                 # should only fetch following two rather than the 11 (fake) ones reported by GetCapabilities
                 "id": [resources.WPS_ENUM_ARRAY_IO_ID, resources.WPS_LITERAL_COMPLEX_IO_ID]}
            ]
        }, f)

        try:
            # note:
            #   can take some time to process since OWSLib must parse all GetCapabilities/DescribeProcesses responses
            register_wps_processes_from_config(config, f.name)
        except Exception:  # noqa
            pytest.fail("Valid definitions in configuration file should not raise any error")

    # validate results
    processes = p_store.list_processes()
    providers = s_store.list_services()

    # generate equivalent of inferred named (simplified)
    infer_name1 = WPS1_URL1.rsplit("://", 1)[-1].replace(".com", "_com")
    infer_name2 = WPS1_URL2.rsplit("://", 1)[-1].replace(".com", "_com")
    infer_name3 = WPS1_URL3.rsplit("://", 1)[-1].replace(".com", "_com")

    # dynamic provider inferred names are sanitized/slug of URL
    assert len(providers) == 3, "Number of dynamic WPS-1 providers registered should match number from file."
    svc1 = s_store.fetch_by_name(infer_name1)
    assert svc1.url == WPS1_URL1
    svc2 = s_store.fetch_by_name(infer_name2)
    assert svc2.url == WPS1_URL2
    svc3 = s_store.fetch_by_name("test-explicit-name")
    assert svc3.url == WPS1_URL3

    # (1) first server has 1 process in GetCapabilities, the basic URL registers only that process
    # (1) second server also has 1 process, but GetCapabilities queries already in the URL are cleaned up
    # (1) third directly references the DescribeProcess request, so it is fetched directly
    # (1) fourth entry is the same as first, just using another name
    # (2) fifth entry provided 2 processes ID explicitly. Although 11 processes are available, only those 2 are created.
    assert len(processes) == 6, "Number of static remote WPS-1 processes registered should match number from file."

    # static processes inferred names are a concatenation of the URL sanitized/slug + process-ID
    proc1_id = f"{infer_name1}_{resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID}"
    proc1 = p_store.fetch_by_id(proc1_id)
    wps_req = cast(CWL_RequirementWeaverWPS1Type, f"{CWL_NAMESPACE_WEAVER_ID}:{CWL_REQUIREMENT_APP_WPS1}")
    assert proc1.package["hints"][wps_req]["provider"] == f"{WPS1_URL1}/"
    assert proc1.package["hints"][wps_req]["process"] == resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID
    proc2_id = f"{infer_name2}_{resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID}"
    proc2 = p_store.fetch_by_id(proc2_id)
    assert proc2.package["hints"][wps_req]["provider"] == f"{WPS1_URL2}/"
    assert proc2.package["hints"][wps_req]["process"] == resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID
    proc3_id = f"{infer_name3}_{resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID}"
    proc3 = p_store.fetch_by_id(proc3_id)
    assert proc3.package["hints"][wps_req]["provider"] == f"{WPS1_URL3}/"
    assert proc3.package["hints"][wps_req]["process"] == resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID
    # although an explicit name is provided, the URL point to generic GetCapabilities
    # therefore, multiple processes *could* be registered, which require same server-name+process-id concat as above
    proc4_id = f"test-static-process_{resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID}"
    proc4 = p_store.fetch_by_id(proc4_id)
    assert proc4.package["hints"][wps_req]["provider"] == f"{WPS1_URL1}/"
    assert proc4.package["hints"][wps_req]["process"] == resources.TEST_REMOTE_SERVER_WPS1_PROCESS_ID
    # last server is the same, but specific IDs are given
    # still, concat happens to avoid conflicts against multiple servers sharing process-IDs, although distinct
    proc5_id = f"test-filter-process_{resources.WPS_ENUM_ARRAY_IO_ID}"
    proc5 = p_store.fetch_by_id(proc5_id)
    assert proc5.package["hints"][wps_req]["provider"] == f"{WPS1_URL4}/"
    assert proc5.package["hints"][wps_req]["process"] == resources.WPS_ENUM_ARRAY_IO_ID
    proc6_id = f"test-filter-process_{resources.WPS_LITERAL_COMPLEX_IO_ID}"
    proc6 = p_store.fetch_by_id(proc6_id)
    assert proc6.package["hints"][wps_req]["provider"] == f"{WPS1_URL4}/"
    assert proc6.package["hints"][wps_req]["process"] == resources.WPS_LITERAL_COMPLEX_IO_ID


def test_register_cwl_processes_from_config_undefined():
    assert register_cwl_processes_from_config({}) == 0


def test_register_cwl_processes_from_config_empty_var():
    settings = {"weaver.cwl_processes_dir": ""}
    assert register_cwl_processes_from_config(settings) == 0


def test_register_cwl_processes_from_config_not_a_dir():
    with tempfile.NamedTemporaryFile(mode="w") as tmp_file:
        tmp_file.write("data")

        settings = {"weaver.cwl_processes_dir": tmp_file.name}
        assert register_cwl_processes_from_config(settings) == 0

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_dir = os.path.join(tmp_dir, "does-not-exist")
        settings = {"weaver.cwl_processes_dir": tmp_dir}
        assert register_cwl_processes_from_config(settings) == 0


def test_register_cwl_processes_from_config_dir_no_cwl():
    with tempfile.TemporaryDirectory() as tmp_dir:
        settings = {"weaver.cwl_processes_dir": tmp_dir}
        assert register_cwl_processes_from_config(settings) == 0

        with tempfile.NamedTemporaryFile(dir=tmp_dir, suffix=".json", mode="w", delete=False) as tmp_file:
            tmp_file.write(json.dumps({"data": "test"}))

        assert register_cwl_processes_from_config(settings) == 0


@pytest.mark.filterwarnings("ignore:.*Skipping definition.*:RuntimeWarning")
def test_register_cwl_processes_from_config_load_recursive():
    from weaver.processes.utils import load_package_file as real_load_pkg_file

    with tempfile.TemporaryDirectory() as tmp_dir:
        first_dir = os.path.join(tmp_dir, "first")
        nested_dir = os.path.join(tmp_dir, "nested")
        deeper_dir = os.path.join(nested_dir, "deeper")
        os.makedirs(first_dir)
        os.makedirs(deeper_dir)

        # Write files in **un**ordered fashion to validate ordered loading occurs:
        # /tmp
        #   /dir
        #     file3.cwl
        #     random.yml
        #     file5.cwl
        #     /first
        #       b_file9.cwl         # note: must appear before file2 and a_file8, 'nested' loaded after 'first'
        #       file2.cwl
        #       invalid.cwl
        #     /nested
        #       a_file8.cwl         # note: must appear after file2 and b_file9, 'nested' loaded after 'first'
        #       random.json
        #       file1.cwl
        #       file4.cwl
        #       /deeper
        #         c_file7.cwl
        #         file0.cwl
        #         file6.cwl
        #         invalid.cwl
        #
        # Loaded order:
        #   /tmp/dir/file3.cwl
        #   /tmp/dir/file5.cwl
        #   /tmp/dir/first/b_file9.cwl
        #   /tmp/dir/first/file2.cwl
        #   /tmp/dir/nested/a_file8.cwl
        #   /tmp/dir/nested/file1.cwl               # note:
        #   /tmp/dir/nested/file4.cwl               dir 'deeper' purposely named to appear before
        #   /tmp/dir/nested/deeper/file0.cwl        'file#' one level above if they were sorted *only*
        #   /tmp/dir/nested/deeper/file6.cwl        alphabetically not considering directory structure
        valid_order = [3, 5, 9, 2, 8, 1, 4, 7, 0, 6]
        # doest not need to be valid CWL, mocked loading
        cwl_ordered = [{"cwlVersion": "v1.0", "id": str(i)} for i in range(len(valid_order))]
        with open(os.path.join(tmp_dir, "file3.cwl"), mode="w", encoding="utf-8") as tmp_file:
            tmp_file.write(json.dumps(cwl_ordered[3]))
        with open(os.path.join(tmp_dir, "file5.cwl"), mode="w", encoding="utf-8") as tmp_file:
            tmp_file.write(json.dumps(cwl_ordered[5]))
        with open(os.path.join(tmp_dir, "random.yml"), mode="w", encoding="utf-8") as tmp_file:
            tmp_file.write("random: data")
        with open(os.path.join(first_dir, "file2.cwl"), mode="w", encoding="utf-8") as tmp_file:
            tmp_file.write(json.dumps(cwl_ordered[2]))
        with open(os.path.join(first_dir, "invalid.cwl"), mode="w", encoding="utf-8") as tmp_file:
            tmp_file.write(json.dumps({"invalid": True}))
        with open(os.path.join(first_dir, "b_file9.cwl"), mode="w", encoding="utf-8") as tmp_file:
            tmp_file.write(json.dumps(cwl_ordered[9]))
        with open(os.path.join(nested_dir, "file1.cwl"), mode="w", encoding="utf-8") as tmp_file:
            tmp_file.write(json.dumps(cwl_ordered[1]))
        with open(os.path.join(nested_dir, "file4.cwl"), mode="w", encoding="utf-8") as tmp_file:
            tmp_file.write(json.dumps(cwl_ordered[4]))
        with open(os.path.join(nested_dir, "random.json"), mode="w", encoding="utf-8") as tmp_file:
            tmp_file.write(json.dumps({"random": "data"}))
        with open(os.path.join(nested_dir, "a_file8.cwl"), mode="w", encoding="utf-8") as tmp_file:
            tmp_file.write(json.dumps(cwl_ordered[8]))
        with open(os.path.join(deeper_dir, "c_file7.cwl"), mode="w", encoding="utf-8") as tmp_file:
            tmp_file.write(json.dumps(cwl_ordered[7]))
        with open(os.path.join(deeper_dir, "file0.cwl"), mode="w", encoding="utf-8") as tmp_file:
            tmp_file.write(json.dumps(cwl_ordered[0]))
        with open(os.path.join(deeper_dir, "file6.cwl"), mode="w", encoding="utf-8") as tmp_file:
            tmp_file.write(json.dumps(cwl_ordered[6]))
        with open(os.path.join(deeper_dir, "invalid.cwl"), mode="w", encoding="utf-8") as tmp_file:
            tmp_file.write(json.dumps({"invalid": True}))

        def no_op_valid(_cwl, *_, **__):  # type: ignore
            if isinstance(_cwl, dict) and "invalid" in _cwl:
                raise PackageRegistrationError("CWL INVALID")

        with mock.patch("weaver.processes.utils.deploy_process_from_payload", side_effect=no_op_valid) as mocked_deploy:
            with mock.patch("weaver.processes.utils.load_package_file", side_effect=real_load_pkg_file) as mocked_load:
                settings = {"weaver.cwl_processes_dir": tmp_dir}
                assert register_cwl_processes_from_config(settings) == len(cwl_ordered)

        call_count = len(cwl_ordered)  # mock not called if invalid definition invalidated beforehand
        assert mocked_deploy.call_count == call_count
        assert mocked_load.call_count == call_count + 2  # 2 "invalid.cwl"
        valid_calls = list(call for call in mocked_load.call_args_list if "invalid" not in call.args[0])
        deploy_calls = mocked_deploy.call_args_list
        assert len(valid_calls) == len(cwl_ordered)
        assert len(valid_calls) == len(deploy_calls)
        for i, (order, call) in enumerate(zip(valid_order, deploy_calls)):
            assert call.args[0] == cwl_ordered[order], f"Expected CWL does not match load order at position: {i}"


@pytest.mark.filterwarnings("ignore:.*Skipping definition.*:RuntimeWarning")
def test_register_cwl_processes_from_config_error_handling():
    from weaver.processes.utils import load_package_file as real_load_pkg_file

    with tempfile.TemporaryDirectory() as tmp_dir:
        with open(os.path.join(tmp_dir, "ignore.cwl"), mode="w", encoding="utf-8") as tmp_file:
            tmp_file.write("not important")

        def raise_deploy(*_, **__):
            raise PackageRegistrationError("test")

        with mock.patch("weaver.processes.utils.deploy_process_from_payload", side_effect=raise_deploy) as mock_deploy:
            with mock.patch("weaver.processes.utils.load_package_file", side_effect=real_load_pkg_file) as mock_load:
                settings = {"weaver.cwl_processes_dir": tmp_dir}
                assert register_cwl_processes_from_config(settings) == 0
                assert mock_deploy.call_count == 0, "Deploy should not be reached due to failed CWL pre-validation."
                assert mock_load.call_count == 1
        with mock.patch("weaver.processes.utils.deploy_process_from_payload", side_effect=raise_deploy) as mock_deploy:
            with mock.patch("weaver.processes.utils.load_package_file", side_effect=real_load_pkg_file) as mock_load:
                result = None  # noqa
                with pytest.raises(PackageRegistrationError):
                    settings["weaver.cwl_processes_register_error"] = "true"
                    result = register_cwl_processes_from_config(settings)
                assert mock_deploy.call_count == 0, "Deploy should not be reached due to failed CWL pre-validation."
                assert mock_load.call_count == 1
                assert result is None  # not returned


@pytest.mark.parametrize(
    ["reference", "expected"],
    [
        ("my-process", "my-process"),
        ("#my-process", "my-process"),
        ("my-process.cwl", "my-process"),
        ("#my-process.yml", "my-process"),
        ("my.process", "my.process"),
        ("https://example.com/processes/my-process", "https://example.com/processes/my-process"),
        ("https://example.com/package.cwl", "https://example.com/package.cwl"),
        ("", None),
        ("#", None),
        (None, None),
        (123, None),
    ]
)
def test_resolve_process_reference(reference, expected):
    assert resolve_process_reference(reference) == expected


@pytest.mark.parametrize(
    ["description", "expected"],
    [
        ({"processDescription": {"id": "test"}}, "test"),
        ({"processDescription": {"identifier": "test"}}, "test"),
        ({"processDescription": {"process": {"id": "test"}}}, "test"),
        ({"id": "test"}, "test"),
        ({"processDescription": {"title": "no-id"}}, None),
        ({"processDescription": {"id": 123}}, None),
    ]
)
def test_get_process_description_id(description, expected):
    assert get_process_description_id(description) == expected


@pytest.mark.multipart
class TestMultipartDeployment:
    """
    Test multipart deployment parsing functions.

    These tests directly test the internal multipart parsing functions to cover
    branches that are difficult to reach through integration tests.
    """

    @pytest.mark.parametrize(["content", "request_obj", "expected", "should_raise"], [
        # Test with bytes input
        (b"test content", None, b"test content", False),
        # Test with string input
        ("test content", None, b"test content", False),
        # Test with request body (request will be mocked in test)
        (None, "mock_request", b"request body content", False),
        # Test with invalid type
        (12345, None, None, True),
    ], ids=["bytes", "string", "request_body", "invalid_type"])
    def test_get_multipart_content(self, content, request_obj, expected, should_raise):
        """
        Test _get_multipart_content with various input types.
        """
        # Handle mock request case
        if request_obj == "mock_request":
            class MockRequest:
                body = b"request body content"
            request_obj = MockRequest()

        if should_raise:
            with pytest.raises(HTTPBadRequest) as exc_info:
                _get_multipart_content(content, request=request_obj)
            assert "Invalid multipart content format" in str(exc_info.value)
        else:
            result = _get_multipart_content(content, request=request_obj)
            assert result == expected
            assert isinstance(result, bytes)

    def test_classify_multipart_part_with_cwl_class(self):
        """
        Test classification of part with explicit CWL class.
        """
        part_data = {
            "class": "CommandLineTool",
            "id": "test-tool",
            "inputs": {},
            "outputs": {}
        }
        cwl_packages = []
        parts_by_cid = {}

        result = _classify_multipart_part(
            part_data, cwl_packages, parts_by_cid,
            content_id="tool-1", process_description=None
        )

        assert len(cwl_packages) == 1
        assert cwl_packages[0] == part_data
        assert result is None  # No process description returned

    def test_classify_multipart_part_with_graph(self):
        """
        Test classification of part with ``cwlVersion`` and ``$graph``.

        This ensures that $graph CWL packages are properly stored in parts_by_cid
        when a content_id is provided.
        """
        part_data = {
            "cwlVersion": "v1.2",
            "$graph": [
                {"class": "CommandLineTool", "id": "tool-1"}
            ]
        }
        cwl_packages = []
        parts_by_cid = {}

        result = _classify_multipart_part(
            part_data, cwl_packages, parts_by_cid,
            content_id="graph-1", process_description=None
        )

        assert len(cwl_packages) == 1
        assert cwl_packages[0] == part_data
        assert result is None
        # Verify content_id was stored in parts_by_cid
        assert "graph-1" in parts_by_cid
        assert parts_by_cid["graph-1"] == part_data

    def test_classify_multipart_part_with_process_description(self):
        """
        Test classification of part with processDescription.
        """
        part_data = {
            "processDescription": {
                "id": "test-process",
                "title": "Test Process"
            }
        }
        cwl_packages = []
        parts_by_cid = {}

        result = _classify_multipart_part(
            part_data, cwl_packages, parts_by_cid,
            content_id=None, process_description=None
        )

        assert len(cwl_packages) == 0  # Not added to CWL packages
        assert result == part_data  # Returned as process description

    def test_classify_multipart_part_multiple_process_descriptions(self, caplog):
        """
        Test warning when multiple process descriptions are found.
        """
        first_desc = {"processDescription": {"id": "first"}}
        second_desc = {"processDescription": {"id": "second"}}

        cwl_packages = []
        parts_by_cid = {}

        # First one is accepted
        result1 = _classify_multipart_part(
            first_desc, cwl_packages, parts_by_cid,
            content_id=None, process_description=None
        )
        assert result1 == first_desc

        # Second one should trigger warning and be ignored
        result2 = _classify_multipart_part(
            second_desc, cwl_packages, parts_by_cid,
            content_id=None, process_description=first_desc
        )
        assert result2 == first_desc  # Still returns the first one
        assert "Multiple process descriptions found" in caplog.text

    def test_classify_multipart_part_with_implicit_cwl(self):
        """
        Test classification of part with implicit CWL characteristics (inputs/outputs/baseCommand).
        """
        part_data = {
            "id": "implicit-tool",
            "inputs": {},
            "outputs": {"output": {"type": "File"}},
            "baseCommand": ["echo", "hello"]
        }
        cwl_packages = []
        parts_by_cid = {}

        result = _classify_multipart_part(
            part_data, cwl_packages, parts_by_cid,
            content_id="implicit-1", process_description=None
        )

        assert len(cwl_packages) == 1
        assert cwl_packages[0] == part_data
        assert result is None

    def test_classify_multipart_part_with_steps(self):
        """
        Test classification with 'steps' field (workflow-like).
        """
        part_data = {
            "id": "workflow",
            "steps": {
                "step1": {"run": "tool1"}
            }
        }
        cwl_packages = []
        parts_by_cid = {}

        _classify_multipart_part(
            part_data, cwl_packages, parts_by_cid,
            content_id=None, process_description=None
        )

        assert len(cwl_packages) == 1
        assert cwl_packages[0] == part_data

    def test_classify_multipart_part_generic_fallback(self):
        """
        Test fallback classification for generic JSON.
        """
        part_data = {
            "id": "test-id",
            "title": "Some title",
            "custom_field": "value"
        }
        cwl_packages = []
        parts_by_cid = {}

        # No process description yet, so this becomes the process description
        result = _classify_multipart_part(
            part_data, cwl_packages, parts_by_cid,
            content_id=None, process_description=None
        )

        assert len(cwl_packages) == 0
        assert result == part_data  # Returned as process description

    def test_classify_multipart_part_non_dict(self):
        """
        Test classification of non-dict data (should be ignored).
        """
        part_data = "just a string"
        cwl_packages = []
        parts_by_cid = {}

        result = _classify_multipart_part(
            part_data, cwl_packages, parts_by_cid,
            content_id=None, process_description=None
        )

        assert len(cwl_packages) == 0
        assert result is None

    def test_parse_multipart_deploy_simple(self):
        """
        Test parsing a simple multipart deployment.
        """
        tool_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "test-tool",
            "inputs": {},
            "outputs": {"output": {"type": "File"}}
        })

        boundary = "----Boundary123"
        multipart_body = (
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_CWL_JSON}\r\n"
            f"\r\n"
            f"{tool_cwl}\r\n"
            f"------Boundary123--\r\n"
        ).encode('utf-8')

        content_type = f"multipart/mixed; boundary={boundary}"

        cwl_packages, process_desc = parse_multipart_deploy(
            multipart_body, content_type, request=None
        )

        assert len(cwl_packages) == 1
        assert cwl_packages[0]["id"] == "test-tool"
        assert not process_desc

    def test_parse_multipart_deploy_missing_boundary(self):
        """
        Test that missing boundary in Content-Type raises error.
        """
        content = b"some content"
        content_type = "multipart/mixed"  # No boundary parameter

        with pytest.raises(Exception):  # Can be HTTPBadRequest or email parsing error
            parse_multipart_deploy(content, content_type, request=None)

    def test_parse_multipart_deploy_no_cwl_parts(self):
        """
        Test that multipart with no CWL parts raises error.
        """
        generic_json = json.dumps({"some": "data"})

        boundary = "----Boundary123"
        multipart_body = (
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_JSON}\r\n"
            f"\r\n"
            f"{generic_json}\r\n"
            f"------Boundary123--\r\n"
        ).encode('utf-8')

        content_type = f"multipart/mixed; boundary={boundary}"

        with pytest.raises(HTTPBadRequest) as exc_info:
            parse_multipart_deploy(multipart_body, content_type, request=None)
        assert exc_info.value.json is not None
        assert "No CWL packages found" in exc_info.value.json.get("title", "")

    def test_parse_multipart_deploy_content_location_static_file(self, monkeypatch):
        """
        Test Content-Location header successfully fetches remote static CWL file.
        """
        # CWL to be "fetched" from Content-Location
        remote_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "remote-tool",
            "inputs": {},
            "outputs": {"output": {"type": "File"}}
        })

        # Mock load_file to return the CWL content
        def mock_load_file(path, text=False):
            assert path == "https://example.com/tool.cwl"
            return remote_cwl

        monkeypatch.setattr("weaver.processes.utils.load_file", mock_load_file)

        boundary = "----Boundary123"
        multipart_body = (
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_CWL_JSON}\r\n"
            f"Content-Location: https://example.com/tool.cwl\r\n"
            f"\r\n"
            f"------Boundary123--\r\n"
        ).encode('utf-8')

        content_type = f"multipart/mixed; boundary={boundary}"

        cwl_packages, process_desc = parse_multipart_deploy(
            multipart_body, content_type, request=None
        )

        assert len(cwl_packages) == 1
        assert cwl_packages[0]["id"] == "remote-tool"
        assert not process_desc

    def test_parse_multipart_deploy_content_location_weaver_package(self, monkeypatch):
        """
        Test Content-Location header successfully fetches from Weaver package endpoint.
        """
        # Mock CWL package
        cwl_package = {
            "cwlVersion": "v1.2",
            "class": "Workflow",
            "id": "weaver-workflow",
            "inputs": {"input": {"type": "string"}},
            "outputs": {"output": {"type": "File"}},
            "steps": {}
        }

        # Mock _generate_process_with_cwl_from_reference
        def mock_generate_process(reference, process_hint=None):
            assert "/processes/test-process/package" in reference
            return (cwl_package, {"identifier": "test-process"})

        monkeypatch.setattr("weaver.processes.wps_package._generate_process_with_cwl_from_reference",
                            mock_generate_process)

        boundary = "----Boundary123"
        multipart_body = (
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_CWL_JSON}\r\n"
            f"Content-Location: https://weaver.example.com/processes/test-process/package\r\n"
            f"\r\n"
            f"------Boundary123--\r\n"
        ).encode('utf-8')

        content_type = f"multipart/mixed; boundary={boundary}"

        cwl_packages, process_desc = parse_multipart_deploy(
            multipart_body, content_type, request=None
        )

        assert len(cwl_packages) == 1
        assert cwl_packages[0]["id"] == "weaver-workflow"
        assert not process_desc

    def test_parse_multipart_deploy_content_location_wps_endpoint(self, monkeypatch):
        """
        Test Content-Location header successfully fetches from WPS endpoint.
        """
        # Mock CWL package generated from WPS DescribeProcess
        wps_cwl_package = {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "wps-process",
            "inputs": {"input": {"type": "string"}},
            "outputs": {"output": {"type": "File"}}
        }

        # Mock _generate_process_with_cwl_from_reference
        def mock_generate_process(reference, process_hint=None):
            assert "wps" in reference.lower() or "describeprocess" in reference.lower()
            return (wps_cwl_package, {"identifier": "wps-process"})

        monkeypatch.setattr("weaver.processes.wps_package._generate_process_with_cwl_from_reference",
                            mock_generate_process)

        boundary = "----Boundary123"
        multipart_body = (
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_CWL_JSON}\r\n"
            f"Content-Location: https://wps.example.com/wps?service=WPS&request=DescribeProcess&identifier=test\r\n"
            f"\r\n"
            f"------Boundary123--\r\n"
        ).encode('utf-8')

        content_type = f"multipart/mixed; boundary={boundary}"

        cwl_packages, process_desc = parse_multipart_deploy(
            multipart_body, content_type, request=None
        )

        assert len(cwl_packages) == 1
        assert cwl_packages[0]["id"] == "wps-process"
        assert not process_desc

    def test_parse_multipart_deploy_content_location_relative_url(self, monkeypatch):
        """
        Test Content-Location with relative URL is resolved using base API URL.

        This tests that relative URLs like 'processes/test-process/package' are properly
        resolved against the base API URL using urljoin and get_wps_restapi_base_url.
        """
        # Mock CWL package to be "fetched" from relative URL
        relative_cwl = {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "relative-tool",
            "inputs": {},
            "outputs": {"output": {"type": "File"}}
        }

        def mock_get_base_url(request):
            return "https://weaver.example.com/api"

        def mock_generate_process(reference, process_hint=None):
            # Should receive the resolved absolute URL
            assert reference == "https://weaver.example.com/api/processes/test-process/package"
            return (relative_cwl, {"identifier": "test-process"})

        monkeypatch.setattr("weaver.processes.utils.get_wps_restapi_base_url", mock_get_base_url)
        monkeypatch.setattr("weaver.processes.wps_package._generate_process_with_cwl_from_reference",
                            mock_generate_process)

        # Create a mock request object
        class MockRequest:
            def __init__(self):
                self.headers = {}

        boundary = "----Boundary123"
        multipart_body = (
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_CWL_JSON}\r\n"
            f"Content-Location: processes/test-process/package\r\n"  # Relative URL
            f"\r\n"
            f"------Boundary123--\r\n"
        ).encode('utf-8')

        content_type = f"multipart/mixed; boundary={boundary}"

        # Should parse successfully with relative URL resolved
        cwl_packages, process_desc = parse_multipart_deploy(
            multipart_body, content_type, request=MockRequest()
        )

        assert len(cwl_packages) == 1
        assert cwl_packages[0]["id"] == "relative-tool"
        assert not process_desc

    def test_parse_multipart_deploy_content_location_relative_url_no_request(self):
        """
        Test Content-Location with relative URL but no request context raises error.

        This tests that when a relative URL is provided but no request context is available
        to resolve it, an HTTPBadRequest error is raised.
        """
        boundary = "----Boundary123"
        multipart_body = (
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_CWL_JSON}\r\n"
            f"Content-Location: processes/test-process/package\r\n"  # Relative URL
            f"\r\n"
            f"------Boundary123--\r\n"
        ).encode('utf-8')

        content_type = f"multipart/mixed; boundary={boundary}"

        # Should raise HTTPBadRequest because relative URL cannot be resolved without request
        with pytest.raises(HTTPBadRequest) as exc_info:
            parse_multipart_deploy(multipart_body, content_type, request=None)

        assert exc_info.value.json is not None
        assert "Invalid Content-Location" in exc_info.value.json.get("title", "")
        assert "relative" in exc_info.value.json.get("description", "").lower()
        assert "processes/test-process/package" in exc_info.value.json.get("cause", {}).get("location", "")

    def test_parse_multipart_deploy_content_location_relative_url_static_file(self, monkeypatch):
        """
        Test Content-Location with relative URL resolving to a static CWL file.

        This tests that relative URLs with file extensions (e.g., 'files/tool.cwl') are properly
        resolved and fetched as static files using load_file.
        """
        # Mock CWL content to be "fetched" from relative URL
        static_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "static-tool",
            "inputs": {},
            "outputs": {"output": {"type": "File"}}
        })

        def mock_get_base_url(request):
            return "https://weaver.example.com/api"

        def mock_load_file(path, text=False):
            # Should receive the resolved absolute URL
            assert path == "https://weaver.example.com/api/files/tool.cwl"
            assert text is True
            return static_cwl

        monkeypatch.setattr("weaver.processes.utils.get_wps_restapi_base_url", mock_get_base_url)
        monkeypatch.setattr("weaver.processes.utils.load_file", mock_load_file)

        class MockRequest:
            def __init__(self):
                self.headers = {}

        boundary = "----Boundary123"
        multipart_body = (
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_CWL_JSON}\r\n"
            f"Content-Location: files/tool.cwl\r\n"  # Relative URL with file extension
            f"\r\n"
            f"------Boundary123--\r\n"
        ).encode('utf-8')

        content_type = f"multipart/mixed; boundary={boundary}"

        # Should parse successfully with relative URL resolved to static file
        cwl_packages, process_desc = parse_multipart_deploy(
            multipart_body, content_type, request=MockRequest()
        )

        assert len(cwl_packages) == 1
        assert cwl_packages[0]["id"] == "static-tool"
        assert not process_desc

    def test_parse_multipart_deploy_content_location_failure(self, monkeypatch):
        """
        Test Content-Location header raises error when fetch fails.
        """
        # Mock load_file to raise an exception
        def mock_load_file(path, text=False):
            raise RuntimeError("Failed to fetch file")

        monkeypatch.setattr("weaver.processes.utils.load_file", mock_load_file)

        boundary = "----Boundary123"
        multipart_body = (
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_CWL_JSON}\r\n"
            f"Content-Location: https://example.com/nonexistent.cwl\r\n"
            f"\r\n"
            f"------Boundary123--\r\n"
        ).encode('utf-8')

        content_type = f"multipart/mixed; boundary={boundary}"

        with pytest.raises(HTTPBadRequest) as exc_info:
            parse_multipart_deploy(multipart_body, content_type, request=None)
        assert exc_info.value.json is not None
        assert "Failed to fetch Content-Location" in exc_info.value.json.get("title", "")
        assert "https://example.com/nonexistent.cwl" in exc_info.value.json.get("cause", {}).get("location", "")

    def test_parse_multipart_deploy_malformed_multipart_content(self):
        """
        Test that malformed multipart content that can't be parsed raises HTTPBadRequest.
        """
        # Create malformed multipart data with invalid structure
        # Missing proper MIME boundary markers and structure
        content_type = "multipart/mixed; boundary=----Boundary123"
        malformed_content = b"This is not valid multipart content\r\nIt lacks proper structure"

        with pytest.raises(HTTPBadRequest) as exc_info:
            parse_multipart_deploy(malformed_content, content_type, request=None)
        error_str = str(exc_info.value)
        assert "multipart" in error_str.lower() or "parse" in error_str.lower()

    def test_parse_multipart_deploy_non_multipart_format(self):
        """
        Test that content parsed successfully but not in multipart format raises error.
        """
        # Create content that parses but isn't actually multipart
        # Using a simple email message without multipart structure
        content_type = "multipart/mixed; boundary=----Boundary123"
        # This creates a message that parses but has no multipart payload
        non_multipart_content = (
            b"Content-Type: text/plain\r\n"
            b"\r\n"
            b"This is just plain text, not multipart\r\n"
        )

        with pytest.raises(HTTPBadRequest) as exc_info:
            parse_multipart_deploy(non_multipart_content, content_type, request=None)
        # Should raise "Content is not multipart format"
        assert "multipart" in str(exc_info.value).lower()

    def test_parse_multipart_deploy_malformed_json_in_part(self):
        """
        Test that malformed JSON/YAML in a part is gracefully skipped (logged as warning).

        This tests the exception handling around _parse_multipart_part that catches
        malformed JSON/YAML and skips the part with a warning.
        """
        # Create multipart with one valid CWL and one malformed JSON part
        tool_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "test-tool",
            "inputs": {},
            "outputs": {"output": {"type": "File"}}
        })

        malformed_json = "{ this is not valid json at all"

        boundary = "----Boundary123"
        multipart_body = (
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_CWL_JSON}\r\n"
            f"\r\n"
            f"{tool_cwl}\r\n"
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_JSON}\r\n"
            f"\r\n"
            f"{malformed_json}\r\n"
            f"------Boundary123--\r\n"
        ).encode('utf-8')

        content_type = f"multipart/mixed; boundary={boundary}"

        # Should still succeed because malformed part is skipped
        cwl_packages, _ = parse_multipart_deploy(multipart_body, content_type, request=None)

        # Should have parsed the valid CWL, skipped the malformed JSON
        assert len(cwl_packages) == 1
        assert cwl_packages[0]["id"] == "test-tool"

    def test_parse_multipart_deploy_bytes_decoding(self):
        """
        Test that multipart parts with bytes content are properly decoded to strings.

        This tests the code path in _interpret_multipart_part where part_content is bytes
        and needs to be decoded using the part's charset.
        """
        tool_cwl = {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "test-tool",
            "inputs": {},
            "outputs": {"output": {"type": "File"}}
        }
        tool_json = json.dumps(tool_cwl)

        boundary = "----Boundary123"
        multipart_body = (
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_CWL_JSON}; charset=utf-8\r\n"
            f"Content-ID: <test-tool@example.com>\r\n"
            f"\r\n"
            f"{tool_json}\r\n"
            f"------Boundary123--\r\n"
        ).encode('utf-8')

        content_type = f"multipart/mixed; boundary={boundary}"

        cwl_packages, process_desc = parse_multipart_deploy(
            multipart_body, content_type, request=None
        )

        assert len(cwl_packages) == 1
        assert cwl_packages[0]["id"] == "test-tool"
        assert cwl_packages[0]["class"] == "CommandLineTool"
        assert not process_desc

    def test_parse_multipart_deploy_unicode_decode_error(self):
        """
        Test that parts with invalid charset are handled with fallback decoding.

        Tests the UnicodeDecodeError handling that falls back to utf-8 with error replacement.
        This test verifies that the error recovery path is exercised even if the part
        is ultimately skipped due to malformed content.
        """
        # Create a tool CWL for reference
        tool_cwl = {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "test-tool",
            "inputs": {},
            "outputs": {"output": {"type": "File"}}
        }

        boundary = "----Boundary123"
        # Create multipart with a valid CWL part and one with encoding issues
        valid_cwl = json.dumps(tool_cwl)

        # Create a part with invalid UTF-8 that will trigger decode error handling
        # Use latin-1 encoding with high bytes that aren't valid UTF-8
        invalid_content = "test \xe9\xe0".encode('latin-1')  # Contains bytes invalid in UTF-8

        multipart_body = (
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_CWL_JSON}\r\n"
            f"\r\n"
            f"{valid_cwl}\r\n"
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_CWL_JSON}\r\n"
            f"\r\n"
        ).encode('utf-8') + invalid_content + b"\r\n------Boundary123--\r\n"

        content_type = f"multipart/mixed; boundary={boundary}"

        # Should handle decode error gracefully - valid CWL should be parsed, invalid part skipped
        cwl_packages, _ = parse_multipart_deploy(multipart_body, content_type, request=None)

        # Should have successfully parsed the valid CWL package
        assert len(cwl_packages) == 1
        assert cwl_packages[0]["id"] == "test-tool"

    def test_create_multipart_deploy_single_tool(self):
        """
        Test creating multipart content from a single CommandLineTool.
        """
        tool_cwl = {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "test-tool",
            "baseCommand": ["echo"],
            "inputs": {
                "message": {"type": "string"}
            },
            "outputs": {
                "output": {"type": "stdout"}
            }
        }

        content, content_type = create_multipart_deploy([tool_cwl], "localhost")

        # Verify content type
        assert "multipart/related" in content_type
        assert "boundary=" in content_type
        assert isinstance(content, bytes)

        # Parse the generated multipart content
        cwl_packages, _ = parse_multipart_deploy(content, content_type, request=None)

        assert len(cwl_packages) == 1
        assert cwl_packages[0]["class"] == "CommandLineTool"
        assert cwl_packages[0]["id"] == "test-tool"

    def test_create_multipart_deploy_workflow_and_tools(self):
        """
        Test creating multipart content from a workflow and multiple tools.
        """
        tool1_cwl = {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "tool-1",
            "baseCommand": ["echo"],
            "inputs": {"input": {"type": "string"}},
            "outputs": {"output": {"type": "stdout"}}
        }

        tool2_cwl = {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "tool-2",
            "baseCommand": ["cat"],
            "inputs": {"file": {"type": "File"}},
            "outputs": {"output": {"type": "stdout"}}
        }

        workflow_cwl = {
            "cwlVersion": "v1.2",
            "class": "Workflow",
            "id": "main-workflow",
            "inputs": {"input": {"type": "string"}},
            "outputs": {"result": {"type": "File", "outputSource": "step2/output"}},
            "steps": {
                "step1": {"run": "#tool-1", "in": {"input": "input"}, "out": ["output"]},
                "step2": {"run": "#tool-2", "in": {"file": "step1/output"}, "out": ["output"]}
            }
        }

        content, content_type = create_multipart_deploy([tool1_cwl, tool2_cwl, workflow_cwl], "localhost")

        # Verify content type includes start parameter for main workflow
        assert "multipart/related" in content_type
        assert "boundary=" in content_type
        assert "start=main-workflow" in content_type  # Should reference the workflow
        assert isinstance(content, bytes)

        # Parse the generated multipart content
        cwl_packages, _ = parse_multipart_deploy(content, content_type, request=None)

        assert len(cwl_packages) == 3
        # Verify all packages are present
        ids = [pkg.get("id") for pkg in cwl_packages]
        assert "tool-1" in ids
        assert "tool-2" in ids
        assert "main-workflow" in ids

    def test_create_multipart_deploy_with_process_description(self):
        """
        Test creating multipart content with an optional process description.
        """
        tool_cwl = {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "test-tool",
            "baseCommand": ["echo"],
            "inputs": {},
            "outputs": {}
        }

        process_desc = {
            "processDescription": {
                "id": "test-tool",
                "title": "Test Tool",
                "description": "A test tool for multipart deployment"
            }
        }

        content, content_type = create_multipart_deploy([tool_cwl], "localhost", process_description=process_desc)

        # Verify content type
        assert "multipart/related" in content_type
        assert "boundary=" in content_type
        assert isinstance(content, bytes)
        # Extract boundary and verify it's in the raw content
        boundary = content_type.split("boundary=")[1].split(";")[0].strip()
        assert boundary.encode() in content

        # Parse the generated multipart content
        cwl_packages, parsed_desc = parse_multipart_deploy(content, content_type, request=None)

        assert len(cwl_packages) == 1
        assert len(parsed_desc) == 1
        assert parsed_desc[0].get("processDescription", {}).get("id") == "test-tool"

    def test_create_multipart_deploy_empty_list(self):
        """
        Test that creating multipart from empty list raises error.
        """
        with pytest.raises(ValueError, match="At least one CWL file must be provided"):
            create_multipart_deploy([], "localhost")

    def test_create_multipart_deploy_missing_id_field(self):
        """
        Test that creating multipart with CWL missing 'id' field raises ValueError.

        This tests the uncovered ValueError raise in create_multipart_deploy
        when a CWL package is missing the required 'id' field.
        """
        tool_without_id = {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            # Missing 'id' field
            "baseCommand": ["echo"],
            "inputs": {},
            "outputs": {}
        }

        with pytest.raises(ValueError, match="missing required 'id' field"):
            create_multipart_deploy([tool_without_id], "localhost")

    def test_create_multipart_deploy_custom_boundary(self):
        """
        Test creating multipart with a custom boundary.
        """
        tool_cwl = {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "test-tool",
            "baseCommand": ["echo"],
            "inputs": {},
            "outputs": {}
        }

        custom_boundary = "CustomBoundary123"
        content, content_type = create_multipart_deploy([tool_cwl], "localhost", boundary=custom_boundary)

        # Verify custom boundary is used
        assert f"boundary={custom_boundary}" in content_type
        assert custom_boundary.encode() in content

    def test_create_multipart_deploy_with_file_paths(self, tmp_path):
        """
        Test creating multipart from CWL file paths.
        """
        # Create a temporary CWL file
        tool_cwl = {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "file-tool",
            "baseCommand": ["echo"],
            "inputs": {},
            "outputs": {}
        }

        cwl_file = tmp_path / "tool.cwl"
        with open(cwl_file, "w", encoding="utf-8") as f:
            json.dump(tool_cwl, f)

        # Create multipart from file path
        content, content_type = create_multipart_deploy([str(cwl_file)], "localhost")

        # Verify content
        assert isinstance(content, bytes)
        assert "multipart/related" in content_type
        assert "boundary=" in content_type
        # Extract boundary and verify it's in the raw content
        boundary = content_type.split("boundary=")[1].split(";")[0].strip()
        assert boundary.encode() in content

        # Parse and verify
        cwl_packages, _ = parse_multipart_deploy(content, content_type, request=None)

        assert len(cwl_packages) == 1
        assert cwl_packages[0]["id"] == "file-tool"

    @pytest.mark.parametrize("package", [
        {"cwlVersion": "v1.2", "class": "CommandLineTool", "id": "simple-tool"},
        {"cwlVersion": "v1.2", "$graph": "not-a-list", "id": "test-package"},
    ], ids=["no_graph", "non_list_graph"])
    def test_resolve_cwl_graph_returns_as_is(self, package):
        """
        Test ``resolve_cwl_graph`` returns package as-is for invalid or missing $graph.
        """
        result = resolve_cwl_graph(package)
        assert result == package

    def test_resolve_cwl_graph_single_item(self):
        """
        Test ``resolve_cwl_graph`` unpacks single-item ``$graph``.
        """
        package = {
            "cwlVersion": "v1.2",
            "$graph": [
                {
                    "class": "CommandLineTool",
                    "id": "single-tool"
                }
            ]
        }
        result = resolve_cwl_graph(package)
        assert isinstance(result, dict)
        assert result["class"] == "CommandLineTool"
        assert result["id"] == "single-tool"
        assert result["cwlVersion"] == "v1.2"
        assert "$graph" not in result

    def test_resolve_cwl_graph_multiple_items(self):
        """
        Test ``resolve_cwl_graph`` returns tuple of (list, original) for multiple items in ``$graph``.
        """
        package = {
            "cwlVersion": "v1.2",
            "$graph": [
                {"class": "CommandLineTool", "id": "tool-1"},
                {"class": "Workflow", "id": "workflow-1"}
            ]
        }
        result = resolve_cwl_graph(package)
        assert isinstance(result, tuple)
        assert len(result) == 2
        resolved_items = result[0]
        original_package = result[1]
        assert isinstance(resolved_items, list)
        assert len(resolved_items) == 2
        assert resolved_items[0]["id"] == "tool-1"
        assert resolved_items[0]["cwlVersion"] == "v1.2"
        assert resolved_items[1]["id"] == "workflow-1"
        assert resolved_items[1]["cwlVersion"] == "v1.2"
        # Original package should be preserved
        assert original_package == package
        assert "$graph" in original_package

    def test_select_cwl_graph_workflow_with_substeps(self):
        """
        Test :func:`select_cwl_graph_workflow` keeps only the selected workflow and its referenced sub-steps.

        Steps referencing processes outside the ``$graph`` (pre-deployed) must remain as references.
        """
        package = {
            "cwlVersion": "v1.2",
            "$namespaces": {"test": "http://example.com/"},
            "$graph": [
                {"class": "CommandLineTool", "id": "#tool-1"},
                {"class": "CommandLineTool", "id": "#tool-2"},
                {"class": "CommandLineTool", "id": "#unused"},
                {
                    "class": "Workflow",
                    "id": "#other",
                    "steps": {"s": {"run": "#unused", "in": {}, "out": []}},
                },
                {
                    "class": "Workflow",
                    "id": "#main",
                    "steps": [
                        {"id": "a", "run": "#tool-1", "in": {}, "out": []},
                        {"id": "b", "run": {"class": "Workflow", "steps": {"c": {"run": "tool-2"}}}},
                        {"id": "c", "run": "already-deployed", "in": {}, "out": []},
                    ],
                },
            ],
        }
        original = deepcopy(package)
        result = select_cwl_graph_workflow(package, "main")
        assert package == original, "input package must not be modified"
        assert result["cwlVersion"] == "v1.2"
        assert result["$namespaces"] == package["$namespaces"]
        assert [item["id"] for item in result["$graph"]] == ["#tool-1", "#tool-2", "#main"]
        assert result["$graph"][-1]["steps"][2]["run"] == "already-deployed"

    def test_select_cwl_graph_workflow_tool(self):
        """
        Test :func:`select_cwl_graph_workflow` with a selected item without any sub-step.
        """
        package = {
            "cwlVersion": "v1.2",
            "$graph": [
                {"class": "CommandLineTool", "id": "#tool-1"},
                {"class": "CommandLineTool", "id": "#tool-2"},
            ],
        }
        result = select_cwl_graph_workflow(package, "#tool-2")
        assert result["$graph"] == [{"class": "CommandLineTool", "id": "#tool-2"}]

    def test_select_cwl_graph_workflow_repeated_substep(self):
        """
        Test :func:`select_cwl_graph_workflow` keeps a single definition for a sub-step referenced multiple times.
        """
        package = {
            "cwlVersion": "v1.2",
            "$graph": [
                {"class": "CommandLineTool", "id": "#tool"},
                {
                    "class": "Workflow",
                    "id": "#main",
                    "steps": {
                        "a": {"run": "#tool", "in": {}, "out": []},
                        "b": {"run": "#tool", "in": {}, "out": []},
                    },
                },
            ],
        }
        result = select_cwl_graph_workflow(package, "main")
        assert [item["id"] for item in result["$graph"]] == ["#tool", "#main"]

    def test_flatten_cwl_inline_runs(self):
        """
        Test :func:`flatten_cwl_inline_runs` extracts nested definitions with ``id`` into the equivalent ``$graph``.
        """
        tool = {"class": "CommandLineTool", "id": "tool"}
        inner = {"class": "Workflow", "id": "inner", "steps": {"t": {"run": tool}}}
        package = {
            "cwlVersion": "v1.2",
            "class": "Workflow",
            "id": "outer",
            "steps": {"i": {"run": inner}, "anonymous": {"run": {"class": "CommandLineTool"}}},
        }
        original = deepcopy(package)
        result = flatten_cwl_inline_runs(package)
        assert package == original, "input package must not be modified"
        assert result["cwlVersion"] == "v1.2"
        assert [item["id"] for item in result["$graph"]] == ["outer", "tool", "inner"]
        assert result["$graph"][0]["steps"]["i"]["run"] == "inner"
        assert result["$graph"][2]["steps"]["t"]["run"] == "tool"
        assert result["$graph"][0]["steps"]["anonymous"]["run"] == {"class": "CommandLineTool"}

    def test_flatten_cwl_inline_runs_nothing_nested(self):
        """
        Test :func:`flatten_cwl_inline_runs` returns the package as is when no nested definition provides an ``id``.
        """
        package = {
            "cwlVersion": "v1.2",
            "class": "Workflow",
            "id": "main",
            "steps": {"a": {"run": "deployed"}, "b": {"run": {"class": "CommandLineTool"}}},
        }
        assert flatten_cwl_inline_runs(package) is package

    @pytest.mark.parametrize(["package", "workflow_id", "error_type"], [
        (
            {"cwlVersion": "v1.2", "$graph": [{"class": "Workflow", "id": "#main"}]},
            "unknown",
            sd.OGC_API_PROC_PART2_EXC_WORKFLOW_NOT_FOUND_URI,
        ),
        (
            {"cwlVersion": "v1.2", "class": "CommandLineTool", "id": "tool"},
            "tool",
            sd.OGC_API_PROC_PART2_EXC_WORKFLOW_NOT_FOUND_URI,
        ),
        (
            {"cwlVersion": "v1.2", "class": "Workflow", "id": "main", "steps": {"a": {"run": "deployed"}}},
            "main",
            sd.OGC_API_PROC_PART2_EXC_WORKFLOW_NOT_FOUND_URI,
        ),
        (
            {"cwlVersion": "v1.2", "$graph": [{"class": "Workflow", "id": "#main"}]},
            "",
            sd.OGC_API_PROC_PART1_EXC_INVALID_PARAMETER_URI,
        ),
    ], ids=["unknown_id", "no_graph", "workflow_nothing_nested", "empty_id"])
    def test_select_cwl_graph_workflow_errors(self, package, workflow_id, error_type):
        """
        Test :func:`select_cwl_graph_workflow` reports the relevant error when selection cannot be resolved.
        """
        with pytest.raises(HTTPBadRequest) as exc_info:
            select_cwl_graph_workflow(package, workflow_id)
        assert exc_info.value.json["type"] == error_type
        assert exc_info.value.json["status"] == 400

    @pytest.mark.parametrize(["packages", "expected_tool_count", "expected_workflow"], [
        ([{"class": "Workflow", "id": "test-workflow"}], 0, "workflow"),
        ([{"class": "CommandLineTool", "id": "test-tool"}], 1, None),
        ([{"class": "ExpressionTool", "id": "test-expr"}], 1, None),
    ], ids=["single_workflow", "command_line_tool", "expression_tool"])
    def test_resolve_deployment_order_simple(self, packages, expected_tool_count, expected_workflow):
        """
        Test :func:`weaver.processes.utils.resolve_deployment_order` with single package types.
        """
        tools, main_workflow = resolve_deployment_order(packages)

        assert len(tools) == expected_tool_count
        if expected_tool_count > 0:
            assert tools[0] == packages[0]
        if expected_workflow == "workflow":
            assert main_workflow == packages[0]
        else:
            assert main_workflow is None

    def test_resolve_deployment_order_workflow_and_tools(self):
        """
        Test :func:`weaver.processes.utils.resolve_deployment_order` with workflow and multiple tools.
        """
        tool1 = {"class": "CommandLineTool", "id": "tool-1"}
        tool2 = {"class": "ExpressionTool", "id": "tool-2"}
        workflow = {"class": "Workflow", "id": "main-workflow"}

        tools, main_workflow = resolve_deployment_order([tool1, tool2, workflow])

        assert len(tools) == 2
        assert tool1 in tools
        assert tool2 in tools
        assert main_workflow == workflow

    def test_resolve_deployment_order_multiple_workflows_error(self):
        """
        Test :func:`weaver.processes.utils.resolve_deployment_order` raises error for multiple workflows.
        """
        workflow1 = {"class": "Workflow", "id": "workflow-1"}
        workflow2 = {"class": "Workflow", "id": "workflow-2"}

        with pytest.raises(HTTPNotImplemented) as exc_info:
            resolve_deployment_order([workflow1, workflow2])

        assert exc_info.value.json is not None
        assert "Multiple Workflow definitions" in exc_info.value.json.get("title", "")

    def test_resolve_deployment_order_tools_only_error(self):
        """
        Test :func:`weaver.processes.utils.resolve_deployment_order` raises error
        when only tools are provided (no workflow).

        According to CWL packed document specification, multiple tools without a workflow
        are not supported, even with ``#main`` designation.
        """
        tool1 = {"class": "CommandLineTool", "id": "tool-1"}
        tool2 = {"class": "CommandLineTool", "id": "tool-2"}

        with pytest.raises(HTTPBadRequest) as exc_info:
            resolve_deployment_order([tool1, tool2])

        assert exc_info.value.json is not None
        assert "No entry point in $graph" in exc_info.value.json.get("title", "")
        assert exc_info.value.json.get("cause", {}).get("workflow_count") == 0
        assert exc_info.value.json.get("cause", {}).get("tool_count") == 2
        assert exc_info.value.json.get("cause", {}).get("main_found") is False

    def test_resolve_deployment_order_tools_with_main_error(self):
        """
        Test :func:`weaver.processes.utils.resolve_deployment_order` raises error
        when multiple tools with ``#main`` but no workflow.

        Multiple CommandLineTools or ExpressionTools are not supported without a Workflow,
        even if one has id ``#main``.
        """
        tool1 = {"class": "CommandLineTool", "id": "#main"}
        tool2 = {"class": "CommandLineTool", "id": "tool-2"}

        with pytest.raises(HTTPBadRequest) as exc_info:
            resolve_deployment_order([tool1, tool2])

        assert exc_info.value.json is not None
        assert "No entry point in $graph" in exc_info.value.json.get("title", "")
        assert exc_info.value.json.get("cause", {}).get("workflow_count") == 0
        assert exc_info.value.json.get("cause", {}).get("tool_count") == 2
        assert exc_info.value.json.get("cause", {}).get("main_found") is True

    def test_resolve_deployment_order_no_packages(self):
        """
        Test :func:`weaver.processes.utils.resolve_deployment_order` with empty list returns empty results.
        """
        tools, main_workflow = resolve_deployment_order([])
        assert not tools
        assert main_workflow is None

    def test_resolve_deployment_order_single_tool_among_multiple_packages(self):
        """
        Test :func:`weaver.processes.utils.resolve_deployment_order` with single tool among multiple packages.

        This tests the case where only one valid tool is provided,
        which should be implicitly treated as the main entry point.
        """
        # Provide two packages: one tool and one without a valid class
        tool = {"class": "CommandLineTool", "id": "only-tool"}
        invalid_pkg = {"someField": "value"}  # No class field

        tools, main_workflow = resolve_deployment_order([tool, invalid_pkg])

        # Single tool is returned in tools list AND as the main_workflow
        assert len(tools) == 1
        assert tools[0] == tool
        assert main_workflow == tool  # Single tool becomes the implicit main entry point

    def test_classify_multipart_part_without_content_id(self):
        """
        Test _classify_multipart_part with no content_id (empty string).
        """
        part_data = {
            "class": "CommandLineTool",
            "id": "test-tool",
            "inputs": {},
            "outputs": {}
        }
        cwl_packages = []
        parts_by_cid = {}

        result = _classify_multipart_part(
            part_data, cwl_packages, parts_by_cid,
            content_id="", process_description=None  # Empty content_id
        )

        assert len(cwl_packages) == 1
        assert cwl_packages[0] == part_data
        assert len(parts_by_cid) == 0  # Should not be added when content_id is empty
        assert result is None

    def test_parse_multipart_deploy_with_bytes_content(self):
        """
        Test parse_multipart_deploy properly decodes bytes content.
        """
        tool_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "test-tool",
            "inputs": {},
            "outputs": {"output": {"type": "File"}}
        })

        boundary = "----Boundary123"
        multipart_body = (
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_CWL_JSON}\r\n"
            f"\r\n"
            f"{tool_cwl}\r\n"
            f"------Boundary123--\r\n"
        ).encode('utf-8')  # Already bytes

        content_type = f"multipart/mixed; boundary={boundary}"

        cwl_packages, process_desc = parse_multipart_deploy(
            multipart_body, content_type, request=None
        )

        assert len(cwl_packages) == 1
        assert cwl_packages[0]["id"] == "test-tool"
        assert not process_desc

    def test_parse_multipart_message_valid(self):
        """
        Test _parse_multipart_message with valid multipart content.
        """
        tool_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "test-tool"
        })

        boundary = "----Boundary123"
        multipart_body = (
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_CWL_JSON}\r\n"
            f"\r\n"
            f"{tool_cwl}\r\n"
            f"------Boundary123--\r\n"
        ).encode('utf-8')

        content_type = f"multipart/mixed; boundary={boundary}"

        msg = _parse_multipart_message(multipart_body, content_type, request=None)

        assert msg.is_multipart()
        assert len(msg.get_payload()) == 1

    def test_parse_multipart_message_invalid_format(self):
        """
        Test _parse_multipart_message raises error for non-multipart format.
        """
        content_type = "multipart/mixed; boundary=----Boundary123"
        non_multipart_content = b"Content-Type: text/plain\r\n\r\nPlain text"

        with pytest.raises(HTTPBadRequest) as exc_info:
            _parse_multipart_message(non_multipart_content, content_type, request=None)

        assert "multipart" in str(exc_info.value).lower()

    def test_parse_multipart_message_parse_failure(self):
        """
        Test _parse_multipart_message handles email parsing exceptions.
        """
        # Mock message_from_bytes to raise an exception
        with mock.patch("weaver.processes.utils.message_from_bytes") as mock_parse:
            mock_parse.side_effect = ValueError("Invalid email format")

            content_type = "multipart/mixed; boundary=----Boundary"
            content = b"some content"

            # Should raise HTTPBadRequest with parsing error
            with pytest.raises(HTTPBadRequest) as exc_info:
                _parse_multipart_message(content, content_type, request=None)

            assert exc_info.value.json is not None
            assert "Failed to parse multipart content" in exc_info.value.json.get("title", "")

    @pytest.mark.parametrize(["content_type", "expected"], [
        ("multipart/related; boundary=----Boundary; start=workflow-main", "workflow-main"),
        ('multipart/related; boundary=----Boundary; start="workflow-main"', "workflow-main"),
        ("multipart/related; boundary=----Boundary; start=<workflow-main>", "workflow-main"),
        ("multipart/mixed; boundary=----Boundary", None),
        ("multipart/mixed; boundary=----Boundary; start=something", None),
    ], ids=["with_start", "with_quotes", "with_angle_brackets", "no_start", "not_related"])
    def test_extract_multipart_start_parameter(self, content_type, expected):
        """
        Test _extract_multipart_start_parameter handles various Content-Type header formats.
        """
        result = _extract_multipart_start_parameter(content_type)
        assert result == expected

    @pytest.mark.parametrize(
        ["headers", "expected"],
        [
            # Content-Profile header (RFC 8521) - preferred method
            ({"Content-Profile": "http://example.com/profile"}, "http://example.com/profile"),
            ({"Content-Profile": "<http://example.com/profile>"}, "http://example.com/profile"),
            ({"Content-Profile": "  http://example.com/profile  "}, "http://example.com/profile"),
            # profile parameter in Content-Type header - fallback method
            ({"Content-Type": "application/json; profile=http://example.com/profile"}, "http://example.com/profile"),
            ({"Content-Type": 'application/json; profile="http://example.com/profile"'}, "http://example.com/profile"),
            ({"Content-Type": "application/json; profile=<http://example.com/profile>"}, "http://example.com/profile"),
            ({"Content-Type": "application/json; profile=http://example.com/profile; charset=utf-8"},
             "http://example.com/profile"),
            # Content-Profile takes precedence over Content-Type profile parameter
            ({"Content-Profile": "http://primary.com/profile",
              "Content-Type": "application/json; profile=http://fallback.com/profile"}, "http://primary.com/profile"),
            # No profile specified
            ({"Content-Type": "application/json"}, None),
            ({}, None),
        ],
        ids=[
            "content_profile_header",
            "content_profile_angle_brackets",
            "content_profile_whitespace",
            "content_type_profile_param",
            "content_type_profile_quoted",
            "content_type_profile_angle_brackets",
            "content_type_profile_with_charset",
            "content_profile_precedence",
            "no_profile",
            "no_headers"
        ],
    )
    def test_extract_multipart_profile(self, headers, expected):
        """
        Test :func:`_extract_multipart_profile` handles various profile specification methods.

        Tests both :rfc:`8521` ``Content-Profile`` header and ``profile`` parameter in ``Content-Type`` header.
        """
        # Create a minimal multipart part with the specified headers
        part = MIMEText("test content", _subtype="json", _charset="utf-8")

        # Set the headers on the part
        for header_name, header_value in headers.items():
            if header_name in part:
                part.replace_header(header_name, header_value)
            else:
                part.add_header(header_name, header_value)

        result = _extract_multipart_profile(part)
        assert result == expected

    @pytest.mark.parametrize(["content", "content_type", "should_parse"], [
        (json.dumps({"cwlVersion": "v1.2", "class": "CommandLineTool", "id": "test-tool"}),
         ContentType.APP_CWL_JSON, True),
        ("{ not valid json", ContentType.APP_JSON, False),
        ("plain text", "text/plain", False),
    ], ids=["cwl_json", "invalid_json", "unsupported_content_type"])
    def test_interpret_multipart_part(self, content, content_type, should_parse):
        """
        Test :func:`_interpret_multipart_part` with various content types and validity.
        """
        part = MIMEText(content, _subtype="json" if "json" in content_type else "plain", _charset="utf-8")
        part.replace_header("Content-Type", content_type)
        if should_parse:
            part.add_header("Content-ID", "<tool-1>")
            part.add_header("Content-Location", "test-tool.cwl")

        result = _interpret_multipart_part(part)

        if should_parse:
            assert result is not None
            assert len(result) == 5
            result_content_type, content_id, content_location, _, part_data = result
            assert result_content_type == content_type
            assert content_id == "tool-1"
            assert content_location == "test-tool.cwl"
            assert part_data["id"] == "test-tool"
        else:
            assert result is None

    def test_organize_deploy_parts_valid(self):
        """
        Test _organize_deploy_parts successfully organizes CWL packages.
        """
        interpreted_parts = [
            (ContentType.APP_CWL_JSON, "tool-1", "", "", {
                "cwlVersion": "v1.2",
                "class": "CommandLineTool",
                "id": "tool-1"
            }),
            (ContentType.APP_CWL_JSON, "workflow-1", "", "", {
                "cwlVersion": "v1.2",
                "class": "Workflow",
                "id": "workflow-1"
            })
        ]

        cwl_packages, process_desc = _organize_deploy_parts(interpreted_parts, root_workflow_cid="workflow-1")

        assert len(cwl_packages) == 2
        assert not process_desc
        # Workflow should be last due to root_workflow_cid
        assert cwl_packages[-1]["class"] == "Workflow"

    def test_organize_deploy_parts_no_cwl_error(self):
        """
        Test _organize_deploy_parts raises error when no CWL packages found.
        """
        interpreted_parts = [
            (ContentType.APP_JSON, "", "", "", {"some": "data"})
        ]

        with pytest.raises(HTTPBadRequest) as exc_info:
            _organize_deploy_parts(interpreted_parts, root_workflow_cid=None)

        assert "No CWL packages found" in exc_info.value.json.get("title", "")

    def test_organize_deploy_parts_with_process_description(self):
        """
        Test _organize_deploy_parts correctly identifies process description.
        """
        interpreted_parts = [
            (ContentType.APP_CWL_JSON, "tool-1", "", "", {
                "cwlVersion": "v1.2",
                "class": "CommandLineTool",
                "id": "tool-1"
            }),
            (ContentType.APP_JSON, "", "", "", {
                "processDescription": {
                    "id": "tool-1",
                    "title": "Test Tool"
                }
            })
        ]

        cwl_packages, process_desc = _organize_deploy_parts(interpreted_parts, root_workflow_cid=None)

        assert len(cwl_packages) == 1
        assert len(process_desc) == 1
        assert process_desc[0]["processDescription"]["title"] == "Test Tool"

    def test_organize_deploy_parts_many_process_descriptions(self):
        """
        Test that each CWL can have its own description, and that a ``Content-ID`` can resolve a missing CWL ``id``.
        """
        tool_no_id = {"cwlVersion": "v1.2", "class": "CommandLineTool"}
        interpreted_parts = [
            (ContentType.APP_CWL_JSON, "tool-1@localhost", "", "", tool_no_id),
            (ContentType.APP_CWL_JSON, "workflow-1@localhost", "", "", {
                "cwlVersion": "v1.2",
                "class": "Workflow",
                "id": "workflow-1",
            }),
            (ContentType.APP_JSON, "", "", "", {"processDescription": {"title": "Main"}}),
            (ContentType.APP_JSON, "", "", "", {"processDescription": {"id": "tool-1", "title": "Tool"}}),
        ]

        cwl_packages, descriptions = _organize_deploy_parts(interpreted_parts, root_workflow_cid=None)

        assert len(cwl_packages) == 2
        assert len(descriptions) == 2
        assert tool_no_id["id"] == "tool-1"
        linked = _link_process_descriptions(cwl_packages, descriptions)
        assert linked["workflow-1"]["processDescription"]["title"] == "Main"
        assert linked["tool-1"]["processDescription"]["title"] == "Tool"

    def test_organize_deploy_parts_deploy_profile(self):
        """
        Test that a single part with deploy profile is equivalent to distinct CWL and description parts.
        """
        cwl_tool = {"cwlVersion": "v1.2", "class": "CommandLineTool"}
        interpreted_parts = [
            (ContentType.APP_JSON, "", "", sd.OGC_API_PROC_PROFILE_DEPLOY_URI, {
                "processDescription": {"id": "tool-1", "title": "Tool"},
                "executionUnit": [{"unit": cwl_tool}],
            }),
        ]

        cwl_packages, descriptions = _organize_deploy_parts(interpreted_parts, root_workflow_cid=None)

        assert cwl_packages == [{"cwlVersion": "v1.2", "class": "CommandLineTool", "id": "tool-1"}]
        assert descriptions == [{"processDescription": {"id": "tool-1", "title": "Tool"}}]

    def test_organize_deploy_parts_deploy_profile_ignores_top_level_id(self):
        """
        Test that only the ``id`` within ``processDescription`` links a description, not an unrelated top-level one.
        """
        cwl_tool = {"cwlVersion": "v1.2", "class": "CommandLineTool"}
        interpreted_parts = [
            (ContentType.APP_JSON, "", "", sd.OGC_API_PROC_PROFILE_DEPLOY_URI, {
                "id": "some-process",
                "processDescription": {"title": "Tool"},
                "executionUnit": [{"unit": cwl_tool}],
            }),
        ]

        cwl_packages, _ = _organize_deploy_parts(interpreted_parts, root_workflow_cid=None)

        assert "id" not in cwl_packages[0]

    def test_organize_deploy_parts_deploy_profile_invalid(self):
        interpreted_parts = [(ContentType.APP_JSON, "", "", sd.OGC_API_PROC_PROFILE_DEPLOY_URI, {"title": "x"})]
        with pytest.raises(HTTPBadRequest):
            _organize_deploy_parts(interpreted_parts, root_workflow_cid=None)

    def test_organize_deploy_parts_deploy_profile_equivalent_to_separate_parts(self):
        """
        Test that a single deploy profile part gives the same deployment as distinct CWL and description parts.
        """
        def make_cwl():
            return {"cwlVersion": "v1.2", "class": "CommandLineTool", "id": "tool-1"}

        def make_description():
            return {"processDescription": {"id": "tool-1", "title": "Tool"}}

        single_part = [
            (ContentType.APP_JSON, "", "", sd.OGC_API_PROC_PROFILE_DEPLOY_URI, {
                **make_description(),
                "executionUnit": [{"unit": make_cwl()}],
            }),
        ]
        distinct_parts = [
            (ContentType.APP_CWL_JSON, "tool-1@localhost", "", "", make_cwl()),
            (ContentType.APP_JSON, "", "", sd.OGC_API_PROC_PROFILE_PROC_DESC_URI, make_description()),
        ]

        deployments = []
        for parts in [single_part, distinct_parts]:
            packages, descriptions = _organize_deploy_parts(parts, root_workflow_cid=None)
            linked = _link_process_descriptions(packages, descriptions)
            deployments.append([_merge_process_description(pkg, linked.get(pkg["id"])) for pkg in packages])

        assert deployments[0] == deployments[1]
        assert deployments[0][0]["processDescription"]["title"] == "Tool"
        assert deployments[0][0]["executionUnit"] == [{"unit": make_cwl()}]

    def test_organize_deploy_parts_process_description_profile(self):
        """
        Test that a description with I/O is not mistaken for a CWL when it provides the description profile.
        """
        interpreted_parts = [
            (ContentType.APP_CWL_JSON, "tool-1", "", "", {"cwlVersion": "v1.2", "class": "CommandLineTool"}),
            (ContentType.APP_JSON, "", "", sd.OGC_API_PROC_PROFILE_PROC_DESC_URI, {
                "id": "tool-1",
                "title": "Tool",
                "inputs": {"message": {"schema": {"type": "string"}}},
                "outputs": {"output": {"schema": {"type": "string"}}},
            }),
        ]

        cwl_packages, descriptions = _organize_deploy_parts(interpreted_parts, root_workflow_cid=None)

        assert len(cwl_packages) == 1
        assert cwl_packages[0]["id"] == "tool-1"
        assert len(descriptions) == 1
        assert descriptions[0]["processDescription"]["title"] == "Tool"
        assert "message" in descriptions[0]["processDescription"]["inputs"]

    def test_organize_deploy_parts_process_description_profile_invalid(self):
        """
        Test that a part with the description profile is validated against the deployment schema.
        """
        interpreted_parts = [
            (ContentType.APP_CWL_JSON, "tool-1", "", "", {"cwlVersion": "v1.2", "class": "CommandLineTool"}),
            (ContentType.APP_JSON, "", "", sd.OGC_API_PROC_PROFILE_PROC_DESC_URI, {"id": "not a valid id!"}),
        ]
        with pytest.raises(HTTPUnprocessableEntity) as exc_info:
            _organize_deploy_parts(interpreted_parts, root_workflow_cid=None)

        assert "Invalid process description" in exc_info.value.json["title"]

    @pytest.mark.parametrize(
        ["cwl_yaml", "description_yaml"],
        [(False, False), (False, True), (True, False), (True, True)],
    )
    def test_create_multipart_deploy_retains_part_formats(self, tmp_path, cwl_yaml, description_yaml):
        """
        Test that CWL and description parts retain their original JSON/YAML format, in any combination.
        """
        tool_cwl = {"cwlVersion": "v1.2", "class": "CommandLineTool", "id": "tool-1", "inputs": {}, "outputs": {}}
        description = {"processDescription": {"id": "tool-1", "title": "Tool"}}
        paths = []
        for name, data, is_yaml in [("tool.cwl", tool_cwl, cwl_yaml), ("desc.json", description, description_yaml)]:
            path = tmp_path / name
            path.write_text(yaml.safe_dump(data) if is_yaml else json.dumps(data), encoding="utf-8")
            paths.append(str(path))

        content, content_type = create_multipart_deploy([paths[0]], "localhost", process_description=paths[1])
        cwl_packages, descriptions = parse_multipart_deploy(content, content_type)

        assert (ContentType.APP_CWL_YAML in content.decode()) == cwl_yaml
        assert (ContentType.APP_CWL_JSON in content.decode()) == (not cwl_yaml)
        assert (ContentType.APP_YAML in content.decode()) == description_yaml
        assert (ContentType.APP_JSON in content.decode()) == (not description_yaml)
        assert cwl_packages == [tool_cwl]
        assert descriptions == [description]

    def test_create_multipart_deploy_description_content_id(self):
        """
        Test that description parts are identified by their process ID, or the main CWL ID if omitted.
        """
        tool_cwl = {"cwlVersion": "v1.2", "class": "CommandLineTool", "id": "tool-1", "inputs": {}, "outputs": {}}
        workflow_cwl = {"cwlVersion": "v1.2", "class": "Workflow", "id": "workflow-1", "inputs": {}, "outputs": {}}
        descriptions = [
            {"processDescription": {"id": "tool-1", "title": "Tool"}},
            {"processDescription": {"title": "Main"}},
        ]

        content, content_type = create_multipart_deploy(
            [tool_cwl, workflow_cwl], "localhost", process_description=descriptions,
        )
        msg = _parse_multipart_message(content, content_type)
        content_ids = [part.get("Content-ID") for part in msg.get_payload()]

        assert content_ids == [
            "<tool-1@localhost>",
            "<workflow-1@localhost>",
            "<process-description-tool-1@localhost>",
            "<process-description-workflow-1@localhost>",
        ]

        # a single description follows the same representation
        content, content_type = create_multipart_deploy([tool_cwl], "localhost", process_description=descriptions[0])
        msg = _parse_multipart_message(content, content_type)
        assert msg.get_payload()[-1].get("Content-ID") == "<process-description-tool-1@localhost>"

    def test_link_process_descriptions(self):
        tool = {"class": "CommandLineTool", "id": "#tool-1"}
        workflow = {"class": "Workflow", "id": "workflow-1"}
        no_id = {"processDescription": {"title": "Main"}}
        with_id = {"processDescription": {"process": {"id": "tool-1"}}}

        linked = _link_process_descriptions([tool, workflow], [no_id, with_id])
        assert linked == {"workflow-1": no_id, "tool-1": with_id}

        merged = _merge_process_description(tool, with_id)
        assert merged["processDescription"] == with_id["processDescription"]
        assert merged["executionUnit"] == [{"unit": tool}]
        assert _merge_process_description(tool, None) is tool

    @pytest.mark.parametrize(
        ["descriptions", "expected_title"],
        [
            # unknown ID, whichever location it is defined at
            ([{"processDescription": {"id": "unknown"}}], "Unknown process description identifier"),
            ([{"processDescription": {"identifier": "unknown"}}], "Unknown process description identifier"),
            ([{"processDescription": {"process": {"id": "unknown"}}}], "Unknown process description identifier"),
            ([{"processDescription": {"id": "https://example.com/processes/tool-1"}}],
             "Unknown process description identifier"),
            # many descriptions without ID refer to the same main CWL
            ([{"processDescription": {"title": "A"}}, {"processDescription": {"title": "B"}}],
             "Duplicate process description"),
            # a description without ID refers to the main CWL, same as another with its explicit ID
            ([{"processDescription": {"title": "A"}}, {"processDescription": {"id": "workflow-1"}}],
             "Duplicate process description"),
            # same ID defined at different locations of the description structures
            ([{"processDescription": {"id": "tool-1"}}, {"processDescription": {"identifier": "tool-1"}}],
             "Duplicate process description"),
            ([{"processDescription": {"id": "tool-1"}}, {"processDescription": {"process": {"id": "tool-1"}}}],
             "Duplicate process description"),
            # same ID with or without the CWL '$graph' reference prefix
            ([{"processDescription": {"id": "tool-1"}}, {"processDescription": {"id": "#tool-1"}}],
             "Duplicate process description"),
        ],
        ids=[
            "unknown_id",
            "unknown_identifier",
            "unknown_process_id",
            "unknown_remote_uri",
            "duplicate_main_no_id",
            "duplicate_main_explicit_id",
            "duplicate_id_and_identifier",
            "duplicate_id_and_process_id",
            "duplicate_id_graph_prefix",
        ],
    )
    def test_link_process_descriptions_errors(self, descriptions, expected_title):
        tool = {"class": "CommandLineTool", "id": "tool-1"}
        workflow = {"class": "Workflow", "id": "workflow-1"}

        with pytest.raises(HTTPUnprocessableEntity) as exc_info:
            _link_process_descriptions([tool, workflow], descriptions)

        assert exc_info.value.json["title"] == expected_title

    def test_deploy_multi_cwl_with_process_descriptions(self):
        tool = {"cwlVersion": "v1.2", "class": "CommandLineTool", "id": "tool-1"}
        workflow = {"cwlVersion": "v1.2", "class": "Workflow", "id": "workflow-1", "steps": {}}
        descriptions = {
            "tool-1": {"processDescription": {"id": "tool-1", "title": "Tool"}},
            "workflow-1": {"processDescription": {"title": "Main"}},
        }

        with mock.patch("weaver.processes.utils.deploy_process_from_payload") as mocked_deploy:
            _deploy_process_multi_cwl([tool, workflow], mock.MagicMock(), False, descriptions)

        tool_call, workflow_call = mocked_deploy.call_args_list
        assert tool_call.args[0]["processDescription"]["title"] == "Tool"
        assert tool_call.args[0]["executionUnit"][0]["unit"]["id"] == "tool-1"
        assert workflow_call.args[0]["processDescription"]["title"] == "Main"
        assert workflow_call.args[0]["executionUnit"][0]["unit"]["id"] == "workflow-1"

    def test_parse_multipart_deploy_no_start_parameter_non_workflow(self, caplog):
        """
        Test parse_multipart_deploy warning when no start parameter and first element is not a Workflow.
        """
        tool_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "test-tool",
            "inputs": {},
            "outputs": {"output": {"type": "File"}}
        })

        boundary = "----Boundary123"
        multipart_body = (
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_CWL_JSON}\r\n"
            f"\r\n"
            f"{tool_cwl}\r\n"
            f"------Boundary123--\r\n"
        ).encode('utf-8')

        content_type = f"multipart/related; boundary={boundary}"  # multipart/related without start parameter

        cwl_packages, _ = parse_multipart_deploy(
            multipart_body, content_type, request=None
        )

        assert len(cwl_packages) == 1
        assert cwl_packages[0]["id"] == "test-tool"
        # Check that a warning was logged
        assert any("No 'start' parameter provided" in record.message for record in caplog.records)

    def test_create_multipart_deploy_single_workflow(self):
        """
        Test create_multipart_deploy with a single workflow (workflow_count == 1).
        """
        workflow_cwl = {
            "cwlVersion": "v1.2",
            "class": "Workflow",
            "id": "test-workflow",
            "inputs": {"input": {"type": "string"}},
            "outputs": {"output": {"type": "File"}},
            "steps": {}
        }

        content, content_type = create_multipart_deploy([workflow_cwl], "localhost")

        # Verify content was created
        assert isinstance(content, bytes)
        assert "multipart/related" in content_type
        assert "boundary=" in content_type
        # Extract boundary and verify it's in the raw content
        boundary = content_type.split("boundary=")[1].split(";")[0].strip()
        assert boundary.encode() in content

        # Verify that the start parameter was added (workflow_count == 1 branch)
        assert "start=test-workflow" in content_type

        # Parse and verify
        cwl_packages, _ = parse_multipart_deploy(content, content_type, request=None)
        assert len(cwl_packages) == 1
        assert cwl_packages[0]["id"] == "test-workflow"

    def test_create_multipart_deploy_multiple_workflows(self):
        """
        Test create_multipart_deploy with multiple workflows.
        """
        workflow1 = {
            "cwlVersion": "v1.2",
            "class": "Workflow",
            "id": "workflow-1",
            "inputs": {},
            "outputs": {},
            "steps": {}
        }
        workflow2 = {
            "cwlVersion": "v1.2",
            "class": "Workflow",
            "id": "workflow-2",
            "inputs": {},
            "outputs": {},
            "steps": {}
        }

        content, content_type = create_multipart_deploy([workflow1, workflow2], "localhost")

        # Verify content was created
        assert isinstance(content, bytes)
        assert "multipart/related" in content_type
        assert "boundary=" in content_type
        # Extract boundary and verify it's in the raw content
        boundary = content_type.split("boundary=")[1].split(";")[0].strip()
        assert boundary.encode() in content

        # First workflow should be the main one
        assert "start=workflow-1" in content_type


@pytest.mark.multipart
@pytest.mark.oap_part3
@pytest.mark.job
class TestMultipartJobExecution:
    """
    Test multipart job execution parsing functions.

    These tests cover the ad-hoc workflow submission feature where users can submit
    both CWL packages and execution request in a single multipart request.
    """

    def test_parse_multipart_job_execution_missing_execution(self):
        """
        Test error when multipart contains only CWL but no execution request.
        """
        boundary = "----Boundary123"
        tool_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "test-tool",
            "inputs": {},
            "outputs": {}
        })
        multipart_body = (
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_CWL_JSON}\r\n"
            f"\r\n"
            f"{tool_cwl}\r\n"
            f"------Boundary123--\r\n"
        ).encode('utf-8')

        content_type = f"multipart/mixed; boundary={boundary}"

        with pytest.raises(HTTPBadRequest) as exc_info:
            parse_multipart_job_execution(multipart_body, content_type, request=None)

        error_message = exc_info.value.json.get("title", "")
        assert "Missing execution request" in error_message

    def test_parse_multipart_job_execution_missing_cwl(self):
        """
        Test error when multipart contains only execution request but no CWL packages.
        """
        boundary = "----Boundary123"
        execution_request = json.dumps({
            "inputs": {"param": "value"},
            "outputs": {}
        })
        multipart_body = (
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_JSON}\r\n"
            f"Content-Profile: {sd.OGC_API_PROC_PROFILE_EXECUTE_URI}\r\n"
            f"\r\n"
            f"{execution_request}\r\n"
            f"------Boundary123--\r\n"
        ).encode('utf-8')

        content_type = f"multipart/mixed; boundary={boundary}"

        with pytest.raises(HTTPBadRequest) as exc_info:
            parse_multipart_job_execution(multipart_body, content_type, request=None)

        error_message = exc_info.value.json.get("title", "")
        assert "Missing CWL packages" in error_message

    def test_parse_multipart_job_execution_multiple_execution(self):
        """
        Test error when multipart contains multiple execution requests.
        """
        boundary = "----Boundary123"
        execution_request = json.dumps({
            "inputs": {"param": "value"},
            "outputs": {}
        })
        multipart_body = (
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_JSON}\r\n"
            f"Content-Profile: {sd.OGC_API_PROC_PROFILE_EXECUTE_URI}\r\n"
            f"\r\n"
            f"{execution_request}\r\n"
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_JSON}\r\n"
            f"Content-Profile: {sd.OGC_API_PROC_PROFILE_EXECUTE_URI}\r\n"
            f"\r\n"
            f"{execution_request}\r\n"
            f"------Boundary123--\r\n"
        ).encode('utf-8')

        content_type = f"multipart/mixed; boundary={boundary}"

        with pytest.raises(HTTPBadRequest) as exc_info:
            parse_multipart_job_execution(multipart_body, content_type, request=None)

        error_message = exc_info.value.json.get("title", "")
        assert "Multiple execution requests" in error_message

    def test_parse_multipart_job_execution_no_valid_parts(self):
        """
        Test error when multipart has valid structure but no interpretable parts.

        All parts have unsupported content types that get skipped during interpretation,
        resulting in empty interpreted_parts list.
        """
        boundary = "----Boundary123"
        multipart_body = (
            "------Boundary123\r\n"
            "Content-Type: text/plain\r\n"
            "\r\n"
            "This is plain text and will be skipped\r\n"
            "------Boundary123\r\n"
            "Content-Type: text/html\r\n"
            "\r\n"
            "<html><body>This will also be skipped</body></html>\r\n"
            "------Boundary123--\r\n"
        ).encode('utf-8')

        content_type = f"multipart/mixed; boundary={boundary}"

        with pytest.raises(HTTPBadRequest) as exc_info:
            parse_multipart_job_execution(multipart_body, content_type, request=None)

        error_message = exc_info.value.json.get("title", "")
        assert "Empty multipart content" in error_message

    def test_parse_multipart_job_execution_empty_content(self):
        """
        Test error when content is not multipart format (empty multipart body).
        """
        boundary = "----Boundary123"
        multipart_body = (
            "------Boundary123--\r\n"
        ).encode('utf-8')

        content_type = f"multipart/mixed; boundary={boundary}"

        with pytest.raises(HTTPBadRequest) as exc_info:
            parse_multipart_job_execution(multipart_body, content_type, request=None)

        try:
            error_message = exc_info.value.json.get("title", "")
            assert "Content is not multipart format" in error_message
        except (AttributeError, ValueError):
            assert "Content is not multipart format" in str(exc_info.value)

    @pytest.mark.parametrize("use_profiles", [True, False], ids=["with_profiles", "fallback_detection"])
    def test_parse_multipart_job_execution_basic(self, use_profiles):
        """
        Test parsing multipart job execution with/without explicit ``Content-Profile`` headers.

        When ``use_profiles=True``, parts include ``Content-Profile`` headers that explicitly identify
        CWL packages and execution requests per OGC API - Processes specification.

        When ``use_profiles=False``, the parser must use fallback detection based on ``Content-Type``
        and JSON structure to distinguish between CWL packages (contain "class", "cwlVersion") and
        execution requests (contain "inputs", "outputs").
        """
        # CWL CommandLineTool definition
        tool_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "test-tool",
            "inputs": {},
            "outputs": {}
        })

        # Job execution request with input parameters
        execution_request = json.dumps({
            "inputs": {"param": "value"},
            "outputs": {}
        })

        boundary = "----Boundary123"
        # Add Content-Profile headers only when use_profiles=True
        profile_header_exec = f"Content-Profile: {sd.OGC_API_PROC_PROFILE_EXECUTE_URI}\r\n" if use_profiles else ""

        multipart_body = (
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_CWL_JSON}\r\n"
            "\r\n"
            f"{tool_cwl}\r\n"
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_JSON}\r\n"
            f"{profile_header_exec}"
            "\r\n"
            f"{execution_request}\r\n"
            f"------Boundary123--\r\n"
        ).encode('utf-8')

        content_type = f"multipart/mixed; boundary={boundary}"

        exec_req, cwl_packages = parse_multipart_job_execution(
            multipart_body, content_type, request=None
        )

        # Verify execution request was correctly identified
        assert exec_req is not None
        assert "inputs" in exec_req

        # Verify CWL package was correctly identified
        assert len(cwl_packages) == 1
        assert cwl_packages[0]["id"] == "test-tool"
        assert cwl_packages[0]["class"] == "CommandLineTool"

    def test_parse_multipart_job_execution_workflow_with_multiple_tools(self):
        """
        Test parsing a workflow with multiple dependent tools.
        """
        # Tool 1
        tool1_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "tool-1",
            "inputs": {"input": "string"},
            "outputs": {"output": {"type": "File"}}
        })

        # Tool 2
        tool2_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "tool-2",
            "inputs": {"file": "File"},
            "outputs": {"result": {"type": "File"}}
        })

        # Workflow
        workflow_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "class": "Workflow",
            "id": "main-workflow",
            "inputs": {"input": "string"},
            "outputs": {"result": {"type": "File", "outputSource": "step2/result"}},
            "steps": {
                "step1": {"run": "#tool-1", "in": {"input": "input"}, "out": ["output"]},
                "step2": {"run": "#tool-2", "in": {"file": "step1/output"}, "out": ["result"]}
            }
        })

        # Execution request
        execution_request = json.dumps({
            "inputs": {"input": "test"},
            "outputs": {"result": {"transmissionMode": "reference"}}
        })

        boundary = "----Boundary123"
        multipart_body = (
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_CWL_JSON}\r\n"
            f"\r\n"
            f"{tool1_cwl}\r\n"
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_CWL_JSON}\r\n"
            f"\r\n"
            f"{tool2_cwl}\r\n"
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_CWL_JSON}\r\n"
            f"\r\n"
            f"{workflow_cwl}\r\n"
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_JSON}\r\n"
            f"Content-Profile: {sd.OGC_API_PROC_PROFILE_EXECUTE_URI}\r\n"
            f"\r\n"
            f"{execution_request}\r\n"
            f"------Boundary123--\r\n"
        ).encode('utf-8')

        content_type = f"multipart/mixed; boundary={boundary}"

        exec_req, cwl_packages = parse_multipart_job_execution(
            multipart_body, content_type, request=None
        )

        # Verify execution request
        assert exec_req is not None
        assert exec_req["inputs"]["input"] == "test"

        # Verify all CWL packages were extracted
        assert len(cwl_packages) == 3
        cwl_ids = [pkg["id"] for pkg in cwl_packages]
        assert "tool-1" in cwl_ids
        assert "tool-2" in cwl_ids
        assert "main-workflow" in cwl_ids

    def test_parse_multipart_job_execution_graph_expansion(self):
        """
        Test that $graph in CWL is properly expanded into separate packages.
        """
        # CWL with $graph
        graph_cwl = json.dumps({
            "cwlVersion": "v1.2",
            "$graph": [
                {
                    "class": "CommandLineTool",
                    "id": "tool-1",
                    "inputs": {},
                    "outputs": {}
                },
                {
                    "class": "Workflow",
                    "id": "workflow-1",
                    "inputs": {},
                    "outputs": {},
                    "steps": {}
                }
            ]
        })

        # Execution request
        execution_request = json.dumps({
            "inputs": {},
            "outputs": {}
        })

        boundary = "----Boundary123"
        multipart_body = (
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_CWL_JSON}\r\n"
            f"\r\n"
            f"{graph_cwl}\r\n"
            f"------Boundary123\r\n"
            f"Content-Type: {ContentType.APP_JSON}\r\n"
            f"Content-Profile: {sd.OGC_API_PROC_PROFILE_EXECUTE_URI}\r\n"
            f"\r\n"
            f"{execution_request}\r\n"
            f"------Boundary123--\r\n"
        ).encode('utf-8')

        content_type = f"multipart/mixed; boundary={boundary}"

        _, cwl_packages = parse_multipart_job_execution(
            multipart_body, content_type, request=None
        )

        # Verify $graph was expanded
        assert len(cwl_packages) == 2
        cwl_ids = [pkg["id"] for pkg in cwl_packages]
        assert "tool-1" in cwl_ids
        assert "workflow-1" in cwl_ids

    def test_organize_job_execution_parts_with_profiles(self):
        """
        Test _organize_job_execution_parts with explicit profiles.
        """
        tool_data = {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "test-tool",
            "inputs": {},
            "outputs": {}
        }

        exec_data = {
            "inputs": {"param": "value"},
            "outputs": {}
        }

        interpreted_parts = [
            (ContentType.APP_CWL_JSON, "tool-1", "", None, tool_data),
            (ContentType.APP_JSON, "", "", sd.OGC_API_PROC_PROFILE_EXECUTE_URI, exec_data),
        ]

        exec_req, cwl_packages = _organize_job_execution_parts(interpreted_parts, None)

        assert exec_req == exec_data
        assert len(cwl_packages) == 1
        assert cwl_packages[0] == tool_data

    def test_organize_job_execution_parts_fallback_detection(self):
        """
        Test _organize_job_execution_parts with fallback detection (no profiles).
        """
        tool_data = {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "test-tool",
            "inputs": {},
            "outputs": {}
        }

        exec_data = {
            "inputs": {"param": "value"},
            "outputs": {}
        }

        # No profiles - should use fallback detection
        interpreted_parts = [
            (ContentType.APP_CWL_JSON, "tool-1", "", None, tool_data),
            (ContentType.APP_JSON, "", "", None, exec_data),
        ]

        exec_req, cwl_packages = _organize_job_execution_parts(interpreted_parts, None)

        assert exec_req == exec_data
        assert len(cwl_packages) == 1
        assert cwl_packages[0] == tool_data

    def test_organize_job_execution_parts_graph_expansion(self):
        """
        Test _organize_job_execution_parts expands $graph correctly.
        """
        graph_data = {
            "cwlVersion": "v1.2",
            "$graph": [
                {"class": "CommandLineTool", "id": "tool-1", "inputs": {}, "outputs": {}},
                {"class": "Workflow", "id": "workflow-1", "inputs": {}, "outputs": {}, "steps": {}}
            ]
        }

        exec_data = {"inputs": {}, "outputs": {}}

        interpreted_parts = [
            (ContentType.APP_CWL_JSON, "graph-1", "", None, graph_data),
            (ContentType.APP_JSON, "", "", sd.OGC_API_PROC_PROFILE_EXECUTE_URI, exec_data),
        ]

        exec_req, cwl_packages = _organize_job_execution_parts(interpreted_parts, None)

        assert exec_req == exec_data
        # $graph should be expanded into 2 packages
        assert len(cwl_packages) == 2
        cwl_ids = [pkg["id"] for pkg in cwl_packages]
        assert "tool-1" in cwl_ids
        assert "workflow-1" in cwl_ids

    @pytest.mark.parametrize(
        ["interpreted_parts", "expected_title"],
        [
            # Only CWL, no execution request
            (
                [
                    (ContentType.APP_CWL_JSON, "tool-1", "", None, {
                        "cwlVersion": "v1.2",
                        "class": "CommandLineTool",
                        "id": "test-tool",
                        "inputs": {},
                        "outputs": {}
                    }),
                ],
                "Missing execution request"
            ),
            # Only execution request, no CWL
            (
                [
                    (ContentType.APP_JSON, "", "", sd.OGC_API_PROC_PROFILE_EXECUTE_URI, {
                        "inputs": {"param": "value"},
                        "outputs": {}
                    }),
                ],
                "Missing CWL packages"
            ),
            # Multiple execution requests
            (
                [
                    (ContentType.APP_JSON, "", "", sd.OGC_API_PROC_PROFILE_EXECUTE_URI, {
                        "inputs": {"param": "value"},
                        "outputs": {}
                    }),
                    (ContentType.APP_JSON, "", "", sd.OGC_API_PROC_PROFILE_EXECUTE_URI, {
                        "inputs": {"param": "value"},
                        "outputs": {}
                    }),
                ],
                "Multiple execution requests"
            ),
            # Multiple JSON parts without profiles (ambiguous)
            (
                [
                    (ContentType.APP_CWL_JSON, "tool-1", "", None, {
                        "cwlVersion": "v1.2",
                        "class": "CommandLineTool",
                        "id": "test-tool",
                        "inputs": {},
                        "outputs": {}
                    }),
                    (ContentType.APP_JSON, "", "", None, {"inputs": {"param": "value"}, "outputs": {}}),
                    (ContentType.APP_JSON, "", "", None, {"inputs": {"other": "value"}, "outputs": {}}),
                ],
                "Ambiguous multipart content"
            ),
            # Process-description profile with non-CWL structure (missing required CWL fields)
            (
                [
                    (ContentType.APP_JSON, "", "", sd.OGC_API_PROC_PROFILE_EXECUTE_URI, {
                        "inputs": {"param": "value"},
                        "outputs": {}
                    }),
                    # profile claims this is a process description, but data has no 'class' or '$graph'
                    (ContentType.APP_JSON, "desc-1", "", sd.OGC_API_PROC_PROFILE_PROC_DESC_URI, {
                        "title": "My Process",
                        "description": "A process without required CWL fields",
                    }),
                ],
                "Missing CWL packages"
            ),
        ],
        ids=[
            "no_exec",
            "no_cwl",
            "multiple_exec",
            "ambiguous",
            "mismatching_profile",
        ],
    )
    def test_organize_job_execution_parts_errors(self, interpreted_parts, expected_title):
        """
        Test _organize_job_execution_parts error handling.
        """
        with pytest.raises(HTTPBadRequest) as exc_info:
            _organize_job_execution_parts(interpreted_parts, None)

        assert expected_title in exc_info.value.json.get("title", "")

    def test_organize_job_execution_parts_with_root_workflow_cid(self):
        """
        Test :func:`_organize_job_execution_parts` reorders based on root workflow CID.
        """
        tool_data = {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "id": "tool-1",
            "inputs": {},
            "outputs": {}
        }

        workflow_data = {
            "cwlVersion": "v1.2",
            "class": "Workflow",
            "id": "main-workflow",
            "inputs": {},
            "outputs": {},
            "steps": {}
        }

        exec_data = {"inputs": {}, "outputs": {}}

        interpreted_parts = [
            (ContentType.APP_CWL_JSON, "workflow-1", "", None, workflow_data),
            (ContentType.APP_CWL_JSON, "tool-1", "", None, tool_data),
            (ContentType.APP_JSON, "", "", sd.OGC_API_PROC_PROFILE_EXECUTE_URI, exec_data),
        ]

        # Specify workflow-1 as root - it should be moved to the end
        exec_req, cwl_packages = _organize_job_execution_parts(interpreted_parts, "workflow-1")

        assert exec_req == exec_data
        assert len(cwl_packages) == 2
        # Workflow should be last
        assert cwl_packages[-1]["id"] == "main-workflow"
        assert cwl_packages[0]["id"] == "tool-1"
