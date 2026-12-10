import json
import os
import tempfile
import uuid
from copy import deepcopy
from typing import TYPE_CHECKING

import mock
import pystac
import pytest

from weaver.__meta__ import __version__
from weaver.collections.stac import (
    STAC_COLLECTION_FILE,
    STAC_EXT_APPLICATION,
    STAC_EXT_FILE,
    STAC_EXT_PROCESSING,
    STAC_EXT_VCS,
    STAC_MAX_PARSE_SIZE,
    AmbiguousCollectionItems,
    JobCollection,
    generate_job_collection,
    get_collection_api_path,
    get_file_bbox,
    get_item_path,
    get_package_entrypoint,
    get_package_source_urls,
    get_software_versions,
    load_json_file
)
from weaver.collections.utils import collection_api_url, collection_enabled
from weaver.datatype import Job, Process
from weaver.formats import ContentType
from weaver.processes.constants import CWL_REQUIREMENT_SECRETS
from weaver.provenance import ProvenanceFormat, ProvenancePathType
from weaver.status import Status
from weaver.utils import compute_file_checksum, compute_file_digest_multibase
from weaver.wps_restapi import swagger_definitions as sd
from weaver.wps_restapi.jobs.utils import save_job_collection

if TYPE_CHECKING:
    from typing import Dict, Optional, Tuple

    from weaver.typedefs import JSON, SettingsType


class TestSTACCollection:
    """
    Tests STAC job result collections, metadata and publication.
    """

    def make_settings(self, out_dir, **kwargs):
        # type: (str, ...) -> SettingsType
        settings = {
            "weaver.url": "https://localhost",
            "weaver.wps_output_dir": out_dir,
            "weaver.wps_output_url": "https://localhost/wpsoutputs",
            "weaver.wps_output_context": "",
        }
        settings.update(kwargs)
        return settings

    def make_job(self, process="test-process", context=None):
        # type: (str, Optional[str]) -> Job
        job = Job(task_id=str(uuid.uuid4()), process=process, context=context, status=Status.SUCCEEDED)
        job.inputs = [{"id": "data", "href": "https://example.com/input.txt"}]
        job.mark_finished()
        return job

    def make_results(self, settings, job, content=b"hello"):
        # type: (SettingsType, Job, bytes) -> JSON
        out_dir = os.path.join(settings["weaver.wps_output_dir"], str(job.context or ""), str(job.id), "out")
        os.makedirs(out_dir)
        path = os.path.join(out_dir, "result.txt")
        with open(path, "wb") as f:
            f.write(content)
        href = f"https://localhost/wpsoutputs/{job.id}/out/result.txt"
        if job.context:
            href = f"https://localhost/wpsoutputs/{job.context}/{job.id}/out/result.txt"
        return {
            "out": {
                "href": href, "type": ContentType.TEXT_PLAIN, "digestMultibase": compute_file_digest_multibase(path),
            },
            "value": {"value": 3, "dataType": "integer"},
        }

    @pytest.mark.parametrize(
        ["context", "expect"],
        [
            (None, ""),
            ("ctx/sub", "ctx/sub/"),
        ],
    )
    @pytest.mark.collection
    def test_job_collection_url_path(self, context, expect):
        """
        Tests that the collection location is stored next to the job results and provenance directories.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job = self.make_job(context=context)
            name = job.collection_dir_name()
            assert name == f"{job.id}-collection"
            assert job.collection_url(settings) == f"https://localhost/wpsoutputs/{expect}{name}/{STAC_COLLECTION_FILE}"
            assert job.collection_path(settings) == os.path.join(tmp, *filter(None, expect.split("/")), name)
            assert job.collection_url(settings, get_item_path("out")).endswith(f"{name}/items/out.json")

    @pytest.mark.collection
    def test_job_collection_links_absent_until_generated(self):
        """
        Tests that job links only advertise the collection once the documents exist.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job = self.make_job()
            assert not job.collection_exists(settings)
            assert not [lnk for lnk in job.links(settings) if "collection.json" in lnk["href"]]
            status_link = [
                lnk for lnk in job.links(settings)
                if lnk["rel"] == "collection" and "profile" in lnk
            ]
            assert len(status_link) == 1
            assert status_link[0]["href"] == f"{job.results_url(settings)}?response=collection"
            assert status_link[0]["profile"] == sd.OGC_API_PROC_PROFILE_COLLECTION_URI
            result_link = job.collection_links(settings, "results")[0]
            assert result_link["rel"] == "alternate"
            assert result_link["href"] == status_link[0]["href"]
            assert result_link["profile"] == status_link[0]["profile"]
            results = self.make_results(settings, job)
            job.results = [{"id": "out", "href": results["out"]["href"]}, {"id": "value", "data": 3}]
            assert generate_job_collection(job, settings, results) is not None
            status_link = [
                lnk for lnk in job.links(settings)
                if lnk["rel"] == "collection" and "profile" in lnk
            ]
            assert len(status_link) == 1
            assert status_link[0]["href"] == f"{job.results_url(settings)}?response=collection"
            result_link = job.collection_links(settings, "results")[0]
            assert result_link["rel"] == "alternate"
            assert result_link["href"] == job.collection_url(settings)
            assert result_link["profile"] == status_link[0]["profile"]
            disabled = self.make_settings(tmp, **{"weaver.job_collection": "false"})
            assert job.collection_links(disabled, "results") == []

    @pytest.mark.collection
    @pytest.mark.parametrize(
        ["path", "expected"],
        [
            (None, ""),
            (STAC_COLLECTION_FILE, ""),
            ("items/index.json", "/items"),
            ("items/item%20id.json", "/items/item%20id"),
            ("assets/results.json", "/assets/results.json"),
        ],
    )
    def test_collection_api_path(self, path, expected):
        """
        Tests conversion of static collection document paths into equivalent STAC API paths.
        """
        assert get_collection_api_path(path) == expected

    @pytest.mark.collection
    def test_package_metadata_fallbacks(self):
        """
        Tests package metadata extraction for untagged container images and varied repository declarations.
        """
        assert get_software_versions("registry.example:5000/image") == {
            "registry.example:5000/image": "latest",
        }
        assert get_package_entrypoint(None) is None
        assert get_package_entrypoint({"baseCommand": ["python", "-m", "app"]}) == "python -m app"
        assert get_package_source_urls({
            "schema:codeRepository": [{"@id": "https://example.com/src"}, {"id": "https://example.com/src"}],
            "s:codeRepository": "https://example.com/other",
            "notRepository": "https://example.com/ignored",
        }) == ["https://example.com/src", "https://example.com/other"]

    @pytest.mark.collection
    def test_file_metadata_invalid_json_and_tiff(self, tmp_path):
        """
        Tests that unsupported, oversized, malformed JSON and unreadable TIFF files yield no metadata.
        """
        invalid_json = tmp_path / "invalid.json"
        invalid_json.write_text("{", encoding="utf-8")
        oversized_json = tmp_path / "large.json"
        oversized_json.write_bytes(b" " * (STAC_MAX_PARSE_SIZE + 1))
        invalid_tiff = tmp_path / "invalid.tif"
        invalid_tiff.write_bytes(b"not a tiff")
        assert load_json_file(str(invalid_json), ContentType.APP_JSON) is None
        assert load_json_file(str(oversized_json), ContentType.APP_JSON) is None
        assert load_json_file(str(invalid_json), ContentType.TEXT_PLAIN) is None
        with mock.patch("weaver.collections.stac.Tiff", side_effect=OSError("bad TIFF")):
            assert get_file_bbox(str(invalid_tiff), ContentType.IMAGE_TIFF) is None

    @pytest.mark.collection
    def test_result_local_path_and_missing_result_extent(self):
        """
        Tests mapping of local result URLs and skipping results that are not locally available.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job = self.make_job()
            results = self.make_results(settings, job)
            collection = JobCollection(job, settings, results)
            local_path = os.path.join(tmp, str(job.id), "out", "result.txt")
            assert collection.result_local_path(results["out"]["href"]) == local_path
            assert collection.result_local_path(f"file://{local_path}") == local_path
            assert collection.result_local_path(None) is None
            assert collection.result_local_path("https://example.com/remote.json") is None
            assert collection.get_result_extent({"href": "https://example.com/remote.json"}) == (None, [])

    @pytest.mark.collection
    def test_local_geojson_result_extent_and_asset_metadata(self):
        """
        Tests geometry and datetime discovery from a local GeoJSON result and its default output format metadata.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job = self.make_job()
            out_dir = os.path.join(tmp, str(job.id), "out")
            os.makedirs(out_dir)
            geojson = {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [12, 34]},
                "properties": {"datetime": "2024-01-02T03:04:05Z"},
            }
            with open(os.path.join(out_dir, "feature.json"), mode="w", encoding="utf-8") as file:
                json.dump(geojson, file)
            results = {
                "geo": {
                    "href": f"https://localhost/wpsoutputs/{job.id}/out/feature.json",
                    "type": ContentType.APP_GEOJSON,
                },
            }
            process = Process(
                id=job.process,
                package={},
                outputs=[{
                    "id": "geo",
                    "title": "Spatial output",
                    "description": "A point feature.",
                    "formats": [{
                        "mediaType": ContentType.APP_GEOJSON,
                        "profile": "https://example.com/profile",
                        "default": True,
                    }],
                }],
            )
            collection = JobCollection(job, settings, results, process)
            bbox, times = collection.result_extents["geo"][0]
            assert bbox == [12.0, 34.0, 12.0, 34.0]
            assert len(times) == 1 and times[0].year == 2024
            assets, values = collection.item_assets[0]
            assert values == {}
            assert assets["geo"]["type"] == ContentType.APP_GEOJSON
            assert assets["geo"]["profile"] == "https://example.com/profile"
            assert assets["geo"]["title"] == "Spatial output"

    @pytest.mark.collection
    def test_collection_write_failure_cleans_temporary_document(self, tmp_path):
        """
        Tests that a failed atomic JSON write removes its temporary file and preserves the error.
        """
        path = tmp_path / "nested" / "collection.json"
        with mock.patch("weaver.collections.stac.json.dump", side_effect=OSError("disk full")):
            with pytest.raises(OSError, match="disk full"):
                JobCollection.write_json(str(path), {})
        assert list(path.parent.iterdir()) == []

    @pytest.mark.collection
    def test_stac_api_request_error_and_delete_failure(self):
        """
        Tests that failed STAC API writes are surfaced while cleanup failures remain best-effort.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(
                tmp, **{"weaver.job_collection_stac_api_public_url": "https://stac.example.com"},
            )
            collection = JobCollection(self.make_job(), settings, {})
            with mock.patch("weaver.collections.stac.request_extra", side_effect=RuntimeError("unavailable")):
                collection.delete()
            response = mock.Mock(status_code=500)
            with mock.patch("weaver.collections.stac.request_extra", return_value=response):
                with pytest.raises(IOError, match="status \\[500\\]"):
                    collection.post()

    @pytest.mark.collection
    def test_collection_cached_metadata_and_asset_access_order(self):
        """
        Tests that repeated document access reuses metadata and preserves sidecars when items are accessed first.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job = self.make_job()
            results = {
                "geo": [
                    {"type": "Point", "coordinates": [1, 2]},
                    {"type": "Point", "coordinates": [3, 4]},
                ],
                "value": {"value": 3},
                "unaligned": [1, 2, 3],
            }
            process = Process(id=job.process, package={}, outputs=[])
            collection = JobCollection(job, settings, results, process)
            with mock.patch.object(
                collection, "is_geospatial_result", wraps=collection.is_geospatial_result,
            ) as classify:
                assert collection.item_count == 2
                assert collection.item_count == 2
                assert classify.call_count == 2
            with mock.patch.object(collection, "get_result_extent", wraps=collection.get_result_extent) as extent:
                with mock.patch.object(Process, "offering", return_value={"id": job.process}) as offering:
                    first_items = deepcopy(collection.items)
                    item_documents = deepcopy(collection.asset_documents)
                    assert len(item_documents) == 2
                    first_collection = deepcopy(collection.collection)
                    assert item_documents.items() <= collection.asset_documents.items()
                    resolved_extents = extent.call_count
                    assert resolved_extents == 6
                    assert collection.collection == first_collection
                    assert collection.items == first_items
                    assert collection.item_collection["features"] == list(first_items.values())
                    assert collection.input_output_datetimes == []
                    assert collection.item_count == 2
                    assert extent.call_count == resolved_extents
                    offering.assert_called_once()
                    path = collection.write()
                    assert extent.call_count == resolved_extents
                    offering.assert_called_once()
            with open(path, encoding="utf-8") as file:
                assert json.load(file) == first_collection
            for relative_path, document in collection.asset_documents.items():
                with open(os.path.join(collection.collection_dir, relative_path), encoding="utf-8") as file:
                    assert json.load(file) == document

    @pytest.mark.collection
    @pytest.mark.parametrize(
        ["enabled", "public", "staging"],
        [
            (False, "https://public/stac", "http://staging/stac"),
            (True, None, None),
            (True, None, "http://staging/stac"),
        ],
    )
    def test_collection_post_requires_enabled_public_api(self, enabled, public, staging):
        """
        Tests that disabled or incomplete API configurations do not publish documents or issue requests.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp, **{
                "weaver.job_collection": enabled,
                "weaver.job_collection_stac_api_public_url": public,
                "weaver.job_collection_stac_api_staging_url": staging,
            })
            collection = JobCollection(self.make_job(), settings, {})
            with mock.patch("weaver.collections.stac.request_extra") as request:
                assert collection.post() is None
                request.assert_not_called()
            assert not os.path.exists(collection.collection_dir)

    @pytest.mark.collection
    @pytest.mark.parametrize(["enabled"], [[False], [True]])
    def test_collection_delete_static_or_disabled(self, enabled):
        """
        Tests that static cleanup is local and that disabled collection operations have no side effects.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp, **{
                "weaver.job_collection": enabled,
                "weaver.job_collection_stac_api_staging_url": "http://staging-only/stac",
            })
            collection = JobCollection(self.make_job(), settings, {})
            os.makedirs(collection.collection_dir)
            with mock.patch("weaver.collections.stac.request_extra") as request:
                collection.delete()
                request.assert_not_called()
            assert os.path.exists(collection.collection_dir) is not enabled

    @pytest.mark.collection
    @pytest.mark.parametrize(["staging"], [[None], ["http://staging/stac"]])
    @pytest.mark.parametrize(["status"], [[204], [404], [500]])
    def test_collection_delete_configured_api(self, staging, status):
        """
        Tests settings-based remote cleanup, missing collections and explicit logging of API deletion failures.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp, **{
                "weaver.job_collection_stac_api_public_url": "https://public/stac",
                "weaver.job_collection_stac_api_staging_url": staging,
            })
            job = self.make_job()
            collection = JobCollection(job, settings, {})
            os.makedirs(collection.collection_dir)
            with mock.patch("weaver.collections.stac.request_extra", return_value=mock.Mock(status_code=status)) as req:
                with mock.patch("weaver.collections.stac.LOGGER.warning") as warning:
                    collection.delete()
            req.assert_called_once_with(
                "DELETE", f"{staging or 'https://public/stac'}/collections/{job.id}",
                settings=settings, cache_enabled=False,
            )
            assert warning.call_count == (1 if status == 500 else 0)
            assert not os.path.exists(collection.collection_dir)

    @pytest.mark.collection
    @pytest.mark.parametrize(["failure_index"], [[0], [1]])
    @pytest.mark.parametrize(["published"], [[False], [True]])
    def test_collection_post_failure_does_not_mark_published(self, failure_index, published):
        """
        Tests that failed publication does not advertise success or remove a previous publication.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp, **{"weaver.job_collection_stac_api_public_url": "https://public/stac"})
            collection = JobCollection(self.make_job(), settings, {"out": {"value": 3}})
            marker = os.path.join(collection.collection_dir, ".stac-api")
            if published:
                collection.write_json(marker, {"href": collection.collection_url})
            responses = [mock.Mock(status_code=201), mock.Mock(status_code=201)]
            responses[failure_index] = mock.Mock(status_code=500)
            with mock.patch("weaver.collections.stac.request_extra", side_effect=responses) as request:
                with pytest.raises(IOError, match="status \\[500\\]"):
                    collection.post()
            assert all(call.args[0] == "POST" for call in request.call_args_list)
            assert collection.job.collection_exists(settings) is published
            if published:
                with open(marker, encoding="utf-8") as file:
                    assert json.load(file) == {"href": collection.collection_url}

    @pytest.mark.collection
    @pytest.mark.parametrize(
        ["statuses", "methods", "failure"],
        [
            ([201, 201], ["POST", "POST"], None),
            ([409, 200, 201], ["POST", "PUT", "POST"], None),
            ([201, 409, 204], ["POST", "POST", "PUT"], None),
            ([409, 200, 409, 204], ["POST", "PUT", "POST", "PUT"], None),
            ([409, 500], ["POST", "PUT"], 500),
            ([201, 409, 405], ["POST", "POST", "PUT"], 405),
        ],
    )
    def test_collection_post_updates_conflicting_definitions(self, statuses, methods, failure):
        """
        Tests that conflicting collections and items are updated without deleting existing definitions.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp, **{
                "weaver.job_collection_stac_api_public_url": "https://public/stac",
                "weaver.job_collection_stac_api_staging_url": "http://staging/stac",
            })
            collection = JobCollection(self.make_job(), settings, {"out": {"value": 3}})
            responses = [mock.Mock(status_code=status) for status in statuses]
            with mock.patch("weaver.collections.stac.request_extra", side_effect=responses) as request:
                if failure:
                    with pytest.raises(IOError, match=f"PUT .*status \\[{failure}\\]"):
                        collection.post()
                else:
                    assert collection.post() is not None
            assert [call.args[0] for call in request.call_args_list] == methods
            for index, call in enumerate(request.call_args_list):
                assert call.args[1].startswith("http://staging/stac/collections")
                if call.args[0] == "PUT":
                    previous = request.call_args_list[index - 1]
                    document_id = previous.kwargs["json"]["id"]
                    assert call.args[1] == f"{previous.args[1]}/{document_id}"
                    assert call.kwargs["json"] == previous.kwargs["json"]
            assert collection.job.collection_exists(settings) is (failure is None)

    @pytest.mark.collection
    def test_collection_generation_failure_is_ignored(self):
        """
        Tests that collection generation failures do not affect a completed job.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job = self.make_job()
            results = self.make_results(settings, job)
            with mock.patch.object(JobCollection, "write", side_effect=OSError("disk full")):
                assert generate_job_collection(job, settings, results) is None

    @pytest.mark.collection
    def test_collection_generation_without_process_metadata(self):
        """
        Tests that missing process metadata does not prevent generation of a job collection.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job = self.make_job()
            with mock.patch("weaver.wps_restapi.jobs.utils.get_results", return_value=({}, None)):
                with mock.patch(
                    "weaver.wps_restapi.jobs.utils.get_db",
                    side_effect=RuntimeError("database unavailable"),
                ):
                    with mock.patch(
                        "weaver.wps_restapi.jobs.utils.generate_job_collection",
                        return_value="generated",
                    ) as generate:
                        assert save_job_collection(job, settings) == "generated"
            generate.assert_called_once()

    @pytest.mark.collection
    @pytest.mark.parametrize(
        ["output", "result", "expected"],
        [
            ({}, {"format": {"mediaType": ContentType.TEXT_PLAIN}}, ContentType.TEXT_PLAIN),
            ({"format": {"mediaType": ContentType.TEXT_PLAIN}}, {}, ContentType.TEXT_PLAIN),
            ({"formats": [{"mediaType": ContentType.APP_JSON}]}, {}, ContentType.APP_JSON),
            ({}, {"format": {"mediaType": ContentType.APP_GEOJSON}}, ContentType.APP_GEOJSON),
            ({"mediaType": ContentType.IMAGE_TIFF}, {}, ContentType.IMAGE_TIFF),
        ],
    )
    def test_output_format_fallbacks(self, output, result, expected):
        """
        Tests resolution of asset media types from result formats and process output declarations.
        """
        with tempfile.TemporaryDirectory() as tmp:
            job = self.make_job()
            process = Process(id=job.process, package={}, outputs=[{"id": "out", **output}])
            collection = JobCollection(job, self.make_settings(tmp), {}, process)
            assert collection.output_media_type("out", result) == expected
            assert collection.output_format("out", result).get("mediaType") == (
                expected if "mediaType" not in output else None
            )

    @pytest.mark.collection
    def test_geospatial_detection_scalar_and_nonspatial_json(self):
        """
        Tests that literal scalars and generic JSON files do not establish spatial itemization.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job, results = self.make_job_with_files(settings, {"data": ("metadata.json", '{"sample": 3}')})
            results["data"]["type"] = ContentType.APP_JSON
            collection = JobCollection(job, settings, results)
            assert not collection.is_geospatial_result("data", 3)
            assert not collection.is_geospatial_result("data", [results["data"]])

    @pytest.mark.collection
    def test_file_bbox_geotiff(self):
        """
        Tests discovery of georeferenced TIFF result bounds without JSON metadata.
        """
        path = os.path.join(os.path.dirname(__file__), "..", "resources", "transform", "wildfires.tif")
        assert get_file_bbox(path, ContentType.IMAGE_TIFF) == pytest.approx(
            [-121.54833984375, 39.85839843749999, -120.9287109375, 40.31103515624999]
        )

    @pytest.mark.collection
    def test_processing_parameters_omit_missing_values(self):
        """
        Tests that unnamed and null execution inputs do not produce expression parameters.
        """
        with tempfile.TemporaryDirectory() as tmp:
            collection = JobCollection(self.make_job(), self.make_settings(tmp), {})
            collection.inputs = {"": {"value": 1}, "empty": {}, "null": None, "data": {"value": 3}}
            assert collection.processing_parameters == {"data": 3}

    @pytest.mark.collection
    def test_provenance_asset_unmapped_location(self):
        """
        Tests that provenance files without a public output mapping are not advertised as assets.
        """
        with tempfile.TemporaryDirectory() as tmp:
            collection = JobCollection(self.make_job(), self.make_settings(tmp), {})
            with mock.patch("weaver.collections.stac.os.path.isfile", return_value=True):
                with mock.patch("weaver.collections.stac.map_wps_output_location", return_value=None):
                    assert collection.provenance_asset is None

    @pytest.mark.collection
    @pytest.mark.parametrize(
        ["filename", "local_path"],
        [["raster.tif", "raster.tif"], ["raster:invalid.tif", None]],
    )
    def test_reference_asset_tiff_header_and_local_path(self, filename, local_path):
        """
        Tests TIFF byte-order metadata and omission of local filenames incompatible with the File extension.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job = self.make_job()
            directory = os.path.join(tmp, str(job.id))
            os.makedirs(directory)
            path = os.path.join(directory, filename)
            with open(path, mode="wb") as file:
                file.write(b"II*\x00")
            collection = JobCollection(job, settings, {})
            asset = collection.make_reference_asset({"href": f"file://{path}"}, "Raster")
            assert asset["file:byte_order"] == "little-endian"
            assert asset.get("file:local_path") == local_path
            assert asset["file:size"] == 4

    @pytest.mark.collection
    def test_empty_results_collection(self):
        """
        Tests generation of a collection without output assets when a job has no results.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job = self.make_job()
            path = generate_job_collection(job, settings, {})
            with open(path, encoding="utf-8") as file:
                collection = json.load(file)
            assert collection["assets"] == {}
            assert collection["summaries"] == {"weaver:outputs": []}

    @pytest.mark.collection
    @pytest.mark.parametrize(["media_type"], [[None], [ContentType.APP_GEOJSON]])
    def test_unaligned_geojson_and_generic_json_assets(self, media_type):
        """
        Tests default GeoJSON and JSON media types for collection-level outputs not aligned with item arrays.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job = self.make_job()
            results = {
                "aligned": [{"type": "Point", "coordinates": [1, 2]}],
                "matching": [1],
                "other_matching": ["sample"],
                "unaligned": [
                    {"type": "Point", "coordinates": [3, 4]},
                    {"type": "Point", "coordinates": [5, 6]},
                ],
                "metadata": [{"custom": 1}, {"custom": 2}],
            }
            process = Process(id=job.process, package={}, outputs=[{
                "id": "unaligned", "formats": [{"mediaType": media_type}] if media_type else [],
            }])
            collection = JobCollection(job, settings, results, process)
            assets = collection.collection_assets
            assert collection.item_count == 1
            assert assets["output-unaligned-0"]["type"] == ContentType.APP_GEOJSON
            assert assets["output-metadata-0"]["type"] == ContentType.APP_JSON
            assert collection.asset_documents["assets/outputs/metadata-0.json"] == {"custom": 1}

    @pytest.mark.collection
    def test_json_file_geospatial_detection(self):
        """
        Tests itemization of JSON file arrays using their geometry rather than their generic media type.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job, results = self.make_job_with_files(settings, {
                "geo": ("point.json", json.dumps({"type": "Point", "coordinates": [1, 2]})),
            })
            results["geo"]["type"] = ContentType.APP_JSON
            collection = JobCollection(job, settings, {"geo": [results["geo"], results["geo"]]})
            assert collection.item_count == 2
            assert collection.result_extents["geo"] == [([1.0, 2.0, 1.0, 2.0], [])] * 2

    @pytest.mark.collection
    def test_single_datetime_and_output_description(self):
        """
        Tests a single result datetime and descriptive output metadata in the generated item.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job = self.make_job()
            process = Process(id=job.process, package={}, outputs=[{
                "id": "out", "description": "Output description.", "keywords": ["sample"],
            }])
            collection = JobCollection(job, settings, {"out": {"value": "2024-01-02"}}, process)
            item = collection.items[f"{job.id}-0"]
            assert item["properties"]["datetime"] == "2024-01-02T00:00:00.000000Z"
            assert item["properties"]["description"] == "Output description."
            assert item["properties"]["keywords"] == ["sample"]

    @pytest.mark.collection
    def test_unaligned_reference_assets_and_literal_objects(self):
        """
        Tests collection-level reference assets for unaligned outputs and preservation of literal objects.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job = self.make_job()
            results = self.make_results(settings, job)
            outputs = {
                "geo": [{"type": "Point", "coordinates": [1, 2]}],
                "files": [results["out"], {"href": "https://example.com/remote.txt"}],
                "object": {"custom": "metadata"},
            }
            collection = JobCollection(job, settings, outputs)
            assets = collection.collection_assets
            assert assets["output-files-0"]["file:size"] == 5
            assert assets["output-files-1"]["type"] == ContentType.TEXT_PLAIN
            _, values = collection.item_assets[0]
            assert values == {"object": {"custom": "metadata"}}
            document = collection.collection
            assert STAC_EXT_FILE in document["stac_extensions"]

    @pytest.mark.collection
    def test_process_description_failure(self):
        """
        Tests that unavailable process descriptions omit the expression without preventing collection generation.
        """
        with tempfile.TemporaryDirectory() as tmp:
            job = self.make_job()
            process = Process(id=job.process, package={})
            collection = JobCollection(job, self.make_settings(tmp), {}, process)
            with mock.patch.object(Process, "offering", side_effect=RuntimeError("unavailable")):
                assert collection.processing_expression is None

    @pytest.mark.collection
    @pytest.mark.stac
    def test_job_collection_generation(self):
        """
        Tests that STAC Collection and Items are valid, use the extensions and describe the files of the job results.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job = self.make_job()
            results = self.make_results(settings, job, b"hello")
            path = generate_job_collection(job, settings, results)
            assert path and os.path.isfile(path)
            coll_dir = job.collection_path(settings)

            with open(path, mode="r", encoding="utf-8") as f:
                coll_data = json.load(f)
            assert coll_data["id"] == str(job.id)
            assert coll_data["type"] == "Collection"
            assert coll_data["stac_version"] == "1.1.0"
            assert coll_data["license"] == "other"
            assert coll_data["providers"][0]["processing:level"] == "L4"
            link_rels = {lnk["rel"] for lnk in coll_data["links"]}
            assert {"processing-execution", "processing-expression", "derived_from", "items"} <= link_rels
            with open(os.path.join(coll_dir, "items", "index.json"), mode="r", encoding="utf-8") as f:
                index = json.load(f)
            assert index["type"] == "FeatureCollection"
            assert index["numberMatched"] == index["numberReturned"] == 1
            assert set(coll_data["stac_extensions"]) == {
                STAC_EXT_PROCESSING, STAC_EXT_APPLICATION, STAC_EXT_VCS,
            }
            coll = pystac.Collection.from_dict(coll_data)
            assert coll.id == str(job.id)

            with open(os.path.join(coll_dir, "items", f"{job.id}-0.json"), mode="r", encoding="utf-8") as f:
                item_data = json.load(f)
            pystac.Item.from_dict(item_data)
            assert set(item_data["stac_extensions"]) == {
                STAC_EXT_PROCESSING, STAC_EXT_APPLICATION, STAC_EXT_VCS, STAC_EXT_FILE,
            }
            assert item_data["collection"] == str(job.id)
            assert item_data["properties"]["weaver:outputs"] == ["out", "value"]
            assert coll_data["summaries"] == {"weaver:outputs": ["out", "value"]}
            asset = item_data["assets"]["out"]
            assert asset["roles"] == ["data"]
            assert asset["file:size"] == 5
            assert asset["file:checksum"] == compute_file_checksum(
                os.path.join(tmp, str(job.id), "out", "result.txt"), "sha256"
            )
            assert asset["type"] == ContentType.TEXT_PLAIN
            rels = {lnk["rel"] for lnk in item_data["links"]}
            assert {"self", "root", "parent", "collection"} <= rels

            job_url = f"{settings['weaver.url']}/processes/{job.process}/jobs/{job.id}"
            expected_links = {
                "processing-execution": (job_url, ContentType.APP_JSON),
                sd.OGC_API_PROC_REL_JOB_RESULTS_URI: (f"{job_url}/results", ContentType.APP_JSON),
                "outputs": (f"{job_url}/outputs", ContentType.APP_JSON),
                "definition": (f"{job_url}/definition", ContentType.APP_JSON),
                sd.OGC_API_PROC_REL_JOB_LOG_URI: (f"{job_url}/logs", ContentType.APP_JSON),
                "processing-expression": (
                    f"{settings['weaver.url']}/processes/{job.process}", ContentType.APP_JSON,
                ),
                "application-input": (f"{job_url}/inputs", ContentType.APP_JSON),
                "application-platform": (settings["weaver.url"], ContentType.APP_JSON),
            }
            for document in [coll_data, item_data]:
                links = {link["rel"]: link for link in document["links"]}
                for rel, (href, media_type) in expected_links.items():
                    assert links[rel]["href"] == href
                    assert links[rel]["type"] == media_type
                assert links[sd.OGC_API_PROC_REL_JOB_RESULTS_URI]["profile"] == sd.OGC_API_PROC_PROFILE_RESULTS_URI
                assert links["processing-expression"]["profile"] == sd.OGC_API_PROC_PROFILE_PROC_DESC_URI
                assert links["application-platform"]["vcs:tag"] == __version__
                assert "processing-software" not in links
                assert links["derived_from"]["href"] == "https://example.com/input.txt"
                assert "application" not in links
                assert "vcs" not in links
            assert "processing:software" not in coll_data["providers"][0]
            assert "processing:software" not in item_data["properties"]

            assert "weaver:value" not in item_data["properties"]
            assert item_data["properties"]["processing:expression"] == {
                "format": "results", "expression": {"value": 3},
            }
            assert coll_data["assets"]["results"]["roles"] == ["data"]
            assert coll_data["assets"]["results"]["profile"] == sd.OGC_API_PROC_PROFILE_RESULTS_URI
            with open(os.path.join(coll_dir, "assets", "results.json"), encoding="utf-8") as f:
                result_document = json.load(f)
            assert result_document == results
            assert result_document["value"] == {"value": 3, "dataType": "integer"}
            assert not any(
                role.startswith("processing-")
                for asset in [*coll_data["assets"].values(), *item_data["assets"].values()]
                for role in asset["roles"]
            )

    @pytest.mark.collection
    def test_job_collection_disabled(self):
        """
        Tests that no collection is generated nor advertised when explicitly disabled by configuration.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp, **{"weaver.job_collection": "false"})
            job = self.make_job()
            results = self.make_results(settings, job)
            assert not collection_enabled(settings)
            assert generate_job_collection(job, settings, results) is None
            assert not os.path.exists(job.collection_path(settings))
            assert not job.collection_exists(settings)

    @pytest.mark.stac
    def test_compute_file_checksum(self):
        """
        Tests that the STAC file checksum is the hex multihash consistent with the multibase digest.
        """
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp.write(b"hello")
        try:
            checksum = compute_file_checksum(tmp.name, "sha256")
            assert checksum.startswith("1220") and len(checksum) == 68
            assert checksum == checksum.lower()
        finally:
            os.remove(tmp.name)

    @pytest.mark.collection
    @pytest.mark.stac
    @pytest.mark.parametrize(
        ["repository"],
        [
            [None],
            ["https://example.com/package-source"],
            [{"@id": "https://example.com/package-source"}],
        ],
    )
    @pytest.mark.parametrize(["docker_image"], [[None], ["debian:latest"], ["ghcr.io/example/app:2.4.0"]])
    def test_job_collection_process_application_extension(self, repository, docker_image):
        """
        Tests that process and CWL package references are mapped to the STAC Application extension.
        """
        package = {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "baseCommand": ["echo"],
            "requirements": {"DockerRequirement": {"dockerPull": docker_image}} if docker_image else {},
            "inputs": {},
            "outputs": {},
        }
        if repository is not None:
            package["s:codeRepository"] = repository
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job = self.make_job()
            results = self.make_results(settings, job)
            process = Process(
                id="test-process",
                package=package,
                inputs=[{"id": "data"}],
                outputs=[{"id": "out"}],
                title="Test",
                version="1.2.3",
                keywords=["a"],
            )
            path = generate_job_collection(job, settings, results, process)
            with open(path, mode="r", encoding="utf-8") as f:
                coll = json.load(f)
            assert STAC_EXT_APPLICATION in coll["stac_extensions"]
            assert coll["application:languages"] == ["CWL"]
            assert coll["application:entrypoint"] == "echo"
            expression = coll["providers"][0]["processing:expression"]
            assert expression["format"] == sd.OGC_API_PROC_PROFILE_PROC_DESC_URI
            assert expression["expression"]["id"] == "test-process"
            assert expression["parameters"] == {"inputs": {"data": {"href": "https://example.com/input.txt"}}}
            links = {link["rel"]: link for link in coll["links"]}
            process_url = links["processing-expression"]["href"]
            package_url = f"{process_url}/package"
            app_props = {"application:languages": ["CWL"], "application:entrypoint": "echo"}
            app_links = [link for link in coll["links"] if link["rel"] == "application"]
            assert app_links == [
                {"rel": "application", "href": f"{package_url}?f=json", "type": ContentType.APP_CWL_JSON,
                 "title": "Application Package (CWL) of the process in JSON representation.", **app_props},
                {"rel": "application", "href": f"{package_url}?f=yaml", "type": ContentType.APP_CWL_YAML,
                 "title": "Application Package (CWL) of the process in YAML representation.", **app_props},
            ]
            assert links["processing-expression"]["href"].endswith("/processes/test-process")
            assert links["processing-expression"]["profile"] == sd.OGC_API_PROC_PROFILE_PROC_DESC_URI
            assert links["application-input"]["href"].endswith(f"/jobs/{job.id}/inputs")
            assert links[sd.OGC_API_PROC_REL_JOB_RESULTS_URI]["profile"] == sd.OGC_API_PROC_PROFILE_RESULTS_URI
            assert links[sd.OGC_API_PROC_REL_JOB_LOG_URI]["href"].endswith(f"/jobs/{job.id}/logs")
            assert links["application-platform"]["href"] == settings["weaver.url"]
            assert links["application-platform"]["vcs:tag"] == __version__
            assert links["processing-software"]["href"] == package_url
            assert links["processing-software"]["application:languages"] == ["CWL"]
            assert "vcs:tag" not in links["processing-software"]
            expected_software = {"test-process": "1.2.3"}
            if docker_image:
                image, _, version = docker_image.rpartition(":")
                expected_software[image] = version
            assert coll["providers"][0]["processing:software"] == expected_software
            assert coll["providers"][0]["processing:version"] == "1.2.3"
            assert coll["providers"][0]["url"] == settings["weaver.url"]
            assert STAC_EXT_VCS in coll["stac_extensions"]
            vcs_links = [link for link in coll["links"] if link["rel"] == "vcs"]
            assert [link["href"] for link in vcs_links] == (
                ["https://example.com/package-source"] if repository is not None else []
            )
            with open(os.path.join(job.collection_path(settings), "items", f"{job.id}-0.json"),
                      mode="r", encoding="utf-8") as f:
                item = json.load(f)
            assert STAC_EXT_VCS in item["stac_extensions"]
            assert STAC_EXT_APPLICATION in item["stac_extensions"]
            assert item["properties"]["application:languages"] == ["CWL"]
            assert item["properties"]["application:entrypoint"] == "echo"
            assert item["properties"]["processing:software"] == expected_software
            assert item["properties"]["processing:version"] == "1.2.3"
            assert coll["providers"][0]["application:languages"] == ["CWL"]
            assert coll["providers"][0]["application:entrypoint"] == "echo"
            item_links = {link["rel"]: link for link in item["links"]}
            for rel in [
                "application", "application-input", "application-platform",
                "processing-expression", "processing-software",
                sd.OGC_API_PROC_REL_JOB_RESULTS_URI, sd.OGC_API_PROC_REL_JOB_LOG_URI,
            ]:
                assert item_links[rel] == links[rel]
            assert [link for link in item["links"] if link["rel"] == "vcs"] == vcs_links
            assert [link["href"] for link in coll["links"] if link["rel"] == "processing-expression"] == [
                links["processing-expression"]["href"]
            ]
            assert "Test" in coll["description"]

    @pytest.mark.collection
    @pytest.mark.stac
    @pytest.mark.parametrize(
        "inputs",
        [
            {"numbers": [1, 2, 3], "text": {"value": "sample"}},
            [
                {"id": "numbers", "value": 1},
                {"id": "numbers", "value": 2},
                {"id": "numbers", "value": 3},
                {"id": "text", "value": "sample"},
            ],
            [{"id": "numbers", "value": [1, 2, 3]}, {"id": "text", "value": "sample"}],
            [
                {"id": "numbers", "value": [1, 2]},
                {"id": "numbers", "value": 3},
                {"id": "text", "value": "sample"},
            ],
        ],
    )
    def test_job_collection_processing_parameters_preserve_arrays(self, inputs):
        """
        Tests that array-valued inputs remain arrays in Processing Extension metadata without modifying job inputs.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job = self.make_job()
            job.inputs = deepcopy(inputs)
            process = Process(
                id="test-process",
                package={"cwlVersion": "v1.2", "class": "CommandLineTool"},
                inputs=[{"id": "numbers"}, {"id": "text"}],
                outputs=[{"id": "value"}],
            )
            path = generate_job_collection(job, settings, {"value": {"value": 1}}, process)
            assert path
            with open(path, encoding="utf-8") as f:
                params = json.load(f)["providers"][0]["processing:expression"]["parameters"]
            assert params == {"inputs": {"numbers": [1, 2, 3], "text": "sample"}}
            assert job.inputs == inputs

    @pytest.mark.collection
    @pytest.mark.stac
    @pytest.mark.parametrize("schema", [dict, list])
    def test_job_collection_input_format_metadata(self, schema):
        """
        Tests that input normalization preserves file references and format metadata without modifying the job inputs.
        """
        file_input = {"href": "https://example.com/input.geojson", "format": {"mimeType": ContentType.APP_GEOJSON}}
        inputs = {"data": file_input} if schema is dict else [{"id": "data", **file_input}]
        with tempfile.TemporaryDirectory() as tmp:
            job = self.make_job()
            job.inputs = deepcopy(inputs)
            collection = JobCollection(job, self.make_settings(tmp), {})
            assert collection.processing_parameters == {"data": {"href": file_input["href"]}}
            input_links = [link for link in collection.links if link["rel"] == "derived_from"]
            assert input_links[0]["href"] == file_input["href"]
            assert input_links[0]["type"] == ContentType.APP_GEOJSON
            assert job.inputs == inputs

    @pytest.mark.collection
    @pytest.mark.stac
    @pytest.mark.parametrize(
        "value",
        [
            {"mimeType": ContentType.APP_GEOJSON},
            {"mediaType": ContentType.APP_GEOJSON},
            {"contentMediaType": ContentType.APP_GEOJSON},
            {"format": {"mimeType": ContentType.APP_GEOJSON}},
            {"format": {"mediaType": ContentType.APP_GEOJSON}},
            {"format": ContentType.APP_GEOJSON},
            {"type": ContentType.APP_GEOJSON},
        ],
    )
    def test_job_collection_media_type_fields(self, value):
        """
        Tests that STAC metadata accepts supported media-type field aliases from result and format definitions.
        """
        assert JobCollection.get_media_type(value) == ContentType.APP_GEOJSON

    @pytest.mark.collection
    @pytest.mark.stac
    def test_job_collection_masks_secret_processing_parameters(self):
        """
        Tests that CWL inputs declared as secrets are masked in generated Collection metadata and sidecar assets.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job = self.make_job()
            job.inputs = [{"id": "token", "value": "do-not-publish-this"}]
            results = {"value": {"value": "done"}}
            process = Process(
                id=job.process,
                package={"hints": {CWL_REQUIREMENT_SECRETS: {"secrets": ["token"]}}},
            )
            generate_job_collection(job, settings, results, process)
            collection_dir = job.collection_path(settings)
            content = []
            for root, _, files in os.walk(collection_dir):
                for file_name in files:
                    with open(os.path.join(root, file_name), mode="r", encoding="utf-8") as file:
                        content.append(file.read())
            assert all("do-not-publish-this" not in item for item in content)

    def make_job_with_files(self, settings, files):
        # type: (SettingsType, Dict[str, Tuple[str, str]]) -> Tuple[Job, JSON]
        """
        Creates a job with results files from ``{output_id: (file_name, content)}``.
        """
        job = self.make_job()
        out_dir = os.path.join(settings["weaver.wps_output_dir"], str(job.id))
        os.makedirs(out_dir)
        results = {}
        for out_id, (name, content) in files.items():
            with open(os.path.join(out_dir, name), mode="w", encoding="utf-8") as f:
                f.write(content)
            results[out_id] = {"href": f"https://localhost/wpsoutputs/{job.id}/{name}", "type": "application/geo+json"}
        return job, results

    def load_item(self, job, settings, item_id=None):
        # type: (Job, SettingsType, Optional[str]) -> JSON
        item_id = item_id or f"{job.id}-0"
        with open(os.path.join(job.collection_path(settings), "items", f"{item_id}.json"), encoding="utf-8") as f:
            return json.load(f)

    @pytest.mark.collection
    @pytest.mark.stac
    @pytest.mark.parametrize(
        ["media_type", "expected"],
        [
            *[(media_type, True) for media_type in sorted(
                ContentType.ANY_GEOJSON | ContentType.ANY_NETCDF | ContentType.ANY_TIFF
            )],
            (f"{ContentType.APP_GEOJSON}; charset=UTF-8", True),
            (ContentType.APP_GEOJSON.upper(), True),
            ("iana:application/geo+json", True),
            (ContentType.APP_JSON, False),
            (ContentType.TEXT_PLAIN, False),
            ("application/not-geotiff", False),
        ],
    )
    def test_job_collection_geospatial_media_types(self, media_type, expected):
        """
        Tests that geospatial result detection resolves supported media types and their format parameters.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            process = Process(id="test-process", package={}, outputs=[
                {"id": "out", "formats": [{"mediaType": media_type}]},
            ])
            collection = JobCollection(self.make_job(), settings, {}, process)
            assert collection.is_geospatial_result("out", []) is expected
            assert collection.is_geospatial_result("other", [{"type": media_type}]) is expected

    @pytest.mark.collection
    @pytest.mark.stac
    @pytest.mark.parametrize(
        ["href", "expected"],
        [
            ("https://example.com/result.geojson?download=true", True),
            ("https://example.com/result.tiff#data", True),
            ("https://example.com/result.nc", True),
            ("https://example.com/result.txt", False),
        ],
    )
    def test_job_collection_geospatial_file_formats(self, href, expected):
        """
        Tests that referenced result formats are detected from URL path extensions.
        """
        with tempfile.TemporaryDirectory() as tmp:
            collection = JobCollection(self.make_job(), self.make_settings(tmp), {})
            assert collection.is_geospatial_result("out", [{"href": href}]) is expected

    @pytest.mark.stac
    @pytest.mark.parametrize(
        "media_type",
        [ContentType.APP_JSON, ContentType.APP_GEOJSON, f"{ContentType.APP_GEOJSON}; charset=UTF-8"],
    )
    def test_load_json_file_media_type(self, media_type):
        """
        Tests that JSON result metadata is read for JSON media types with or without format parameters.
        """
        with tempfile.NamedTemporaryFile(mode="w", suffix=".data", encoding="utf-8") as file:
            json.dump({"value": 3}, file)
            file.flush()
            assert load_json_file(file.name, media_type) == {"value": 3}

    @pytest.mark.collection
    @pytest.mark.stac
    def test_job_collection_geometry_from_geojson(self):
        """
        Tests that item geometry and collection extent are derived from the largest extent of GeoJSON results.
        """
        geojson = {"type": "Feature", "geometry": {"type": "Point", "coordinates": [10.0, 20.0]}, "properties": {}}
        bbox_json = {"type": "FeatureCollection", "bbox": [-5, -6, 7, 8], "features": []}
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job, results = self.make_job_with_files(settings, {
                "point": ("point.geojson", json.dumps(geojson)),
                "area": ("area.geojson", json.dumps(bbox_json)),
            })
            path = generate_job_collection(job, settings, results)
            with open(path, encoding="utf-8") as f:
                coll = json.load(f)
            item = self.load_item(job, settings)
            assert item["bbox"] == [-5, -6, 10.0, 20.0]
            assert item["geometry"]["type"] == "Polygon"
            assert coll["extent"]["spatial"]["bbox"] == [[-5, -6, 10.0, 20.0]]

    @pytest.mark.collection
    @pytest.mark.stac
    def test_job_collection_aligns_output_arrays_by_cardinality(self):
        """
        Tests that a shared geo-like array cardinality aligns Items and retains unmatched arrays at Collection level.
        """
        def feature(x):
            # type: (int) -> JSON
            return {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [x, 20]},
                "properties": {},
            }

        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job = self.make_job()
            results = {
                "geo_a": [feature(1), feature(2)],
                "geo_b": [feature(3), feature(4)],
                "geo_unmatched": [feature(5), feature(6), feature(7)],
                "literal": {"value": "shared"},
            }
            path = generate_job_collection(job, settings, results)
            assert path and os.path.isfile(path)
            with open(path, encoding="utf-8") as f:
                collection = json.load(f)
            with open(os.path.join(job.collection_path(settings), "items", "index.json"), encoding="utf-8") as f:
                index = json.load(f)
            assert index["numberReturned"] == 2
            first = self.load_item(job, settings)
            second = self.load_item(job, settings, f"{job.id}-1")
            assert first["properties"]["weaver:outputs"] == ["geo_a", "geo_b", "literal"]
            for item in [first, second]:
                assert "weaver:value" not in item["properties"]
                assert item["properties"]["processing:expression"] == {
                    "format": "results", "expression": {"literal": "shared"},
                }
            assert first["bbox"] == [1, 20, 3, 20]
            assert second["bbox"] == [2, 20, 4, 20]
            assert set(first["assets"]) == {"geo_a", "geo_b"}
            assert first["assets"]["geo_a"]["href"].endswith(f"/assets/items/{job.id}-0/geo_a.json")
            assert len([key for key in collection["assets"] if key.startswith("output-geo_unmatched-")]) == 3
            assert all(
                asset["roles"] == ["data"]
                for key, asset in collection["assets"].items()
                if key.startswith("output-geo_unmatched-")
            )

    @pytest.mark.collection
    @pytest.mark.stac
    @pytest.mark.parametrize(
        "lengths",
        [
            (2, 3),
            (2, 3, 4),
            (0,),
        ],
    )
    def test_job_collection_rejects_ambiguous_output_arrays(self, lengths):
        """
        Tests that geo-like arrays without a unique usable cardinality are rejected rather than producing invalid Items.
        """
        feature = {"type": "Feature", "geometry": {"type": "Point", "coordinates": [1, 2]}, "properties": {}}
        results = {f"geo_{index}": [feature] * length for index, length in enumerate(lengths)}
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job = self.make_job()
            process = Process(
                id=job.process,
                package={},
                inputs=[{"id": "data"}],
                outputs=[{"id": out_id, "formats": [{"mediaType": "application/geo+json"}]} for out_id in results]
            )
            with pytest.raises(AmbiguousCollectionItems, match="cardinalit|no items"):
                generate_job_collection(job, settings, results, process)
            assert not os.path.exists(job.collection_path(settings))

    @pytest.mark.collection
    @pytest.mark.stac
    def test_job_collection_cardinality_uses_matching_non_geo_arrays(self):
        """
        Tests that non-geo output arrays contribute to resolving the most common geo-like result cardinality.
        """
        feature = {"type": "Feature", "geometry": {"type": "Point", "coordinates": [1, 2]}, "properties": {}}
        results = {
            "geo_two": [feature, feature],
            "geo_three": [feature, feature, feature],
            "text": ["a", "b", "c"],
        }
        process = Process(
            id="test-process",
            package={},
            outputs=[
                {"id": "geo_two", "formats": [{"mediaType": "application/geo+json"}]},
                {"id": "geo_three", "formats": [{"mediaType": "application/geo+json"}]},
                {"id": "text", "formats": [{"mediaType": ContentType.TEXT_PLAIN}]},
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job = self.make_job()
            path = generate_job_collection(job, settings, results, process)
            assert path and os.path.isfile(path)
            with open(os.path.join(job.collection_path(settings), "items", "index.json"), encoding="utf-8") as f:
                index = json.load(f)
            assert index["numberReturned"] == 3
            assert self.load_item(job, settings)["properties"]["weaver:outputs"] == ["geo_three", "text"]
            with open(path, encoding="utf-8") as f:
                collection = json.load(f)
            assert "output-geo_two-0" in collection["assets"]

    @pytest.mark.collection
    @pytest.mark.stac
    def test_job_collection_datetime_from_inputs_and_fallback(self):
        """
        Tests that datetime values from results are used as reference, otherwise the job time is employed.
        """
        feature = {
            "type": "Feature", "geometry": None,
            "properties": {"start_datetime": "2020-01-01T00:00:00Z", "end_datetime": "2020-02-01T00:00:00Z"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job, results = self.make_job_with_files(settings, {"feat": ("feat.geojson", json.dumps(feature))})
            job.results = []
            generate_job_collection(job, settings, results)
            props = self.load_item(job, settings)["properties"]
            assert props["start_datetime"].startswith("2020-01-01")
            assert props["end_datetime"].startswith("2020-02-01")
            assert props["datetime"] is None

        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job, results = self.make_job_with_files(settings, {"txt": ("a.txt", "no datetime")})
            generate_job_collection(job, settings, results)
            props = self.load_item(job, settings)["properties"]
            assert props["datetime"] is not None, "job time fallback expected"
            assert self.load_item(job, settings)["geometry"] is None

    @pytest.mark.collection
    def test_job_collection_reuse_and_force(self):
        """
        Tests that an existing collection is reused unless regeneration is forced.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job, results = self.make_job_with_files(settings, {"txt": ("a.txt", "data")})
            path = generate_job_collection(job, settings, results)
            marker = os.path.join(os.path.dirname(path), "marker")
            with open(marker, mode="w", encoding="utf-8") as f:
                f.write("x")
            assert generate_job_collection(job, settings, results) == path
            assert os.path.exists(marker), "existing collection must be reused"
            assert generate_job_collection(job, settings, results, force=True) == path
            assert not os.path.exists(marker), "forced collection must be regenerated"
            assert os.path.isfile(path)

    @pytest.mark.collection
    @pytest.mark.stac
    def test_job_collection_stac_api_urls(self):
        """
        Tests that public and staging STAC API URLs are resolved, and contents are posted to the staging one.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp, **{"weaver.job_collection_stac_api_public_url": "https://public/stac/"})
            job, results = self.make_job_with_files(settings, {"txt": ("a.txt", "data")})
            assert collection_api_url(settings) == "https://public/stac"
            assert collection_api_url(settings, staging=True) == "https://public/stac"
            assert job.collection_url(settings) == f"https://public/stac/collections/{job.id}"
            assert job.collection_url(settings, "items/txt.json") == (
                f"https://public/stac/collections/{job.id}/items/txt"
            )
            settings["weaver.job_collection_stac_api_staging_url"] = "http://staging:8080"
            assert collection_api_url(settings) == "https://public/stac"
            assert collection_api_url(settings, staging=True) == "http://staging:8080"
            resp = mock.Mock(status_code=201)
            with mock.patch("weaver.collections.stac.request_extra", return_value=resp) as mocked:
                assert generate_job_collection(job, settings, results) is not None
            calls = [(c.args[0], c.args[1]) for c in mocked.call_args_list]
            assert calls == [
                ("POST", "http://staging:8080/collections"),
                ("POST", f"http://staging:8080/collections/{job.id}/items"),
            ]
            assert all(url.startswith("http://staging:8080") for _, url in calls)
            posted = [c.kwargs["json"] for c in mocked.call_args_list if c.args[0] == "POST"]
            assert posted[0]["links"][0]["href"].startswith("https://public/stac/collections/")
            assert posted[0]["assets"]["results"]["href"] == (
                f"https://localhost/wpsoutputs/{job.id}-collection/assets/results.json"
            )
            item_asset_hrefs = [asset["href"] for asset in posted[1]["assets"].values()]
            assert f"https://localhost/wpsoutputs/{job.id}/a.txt" in item_asset_hrefs
            collection_dir = job.collection_path(settings)
            assert os.path.isfile(os.path.join(collection_dir, ".stac-api"))
            assert os.path.isfile(os.path.join(collection_dir, "assets", "results.json"))
            assert not os.path.exists(os.path.join(collection_dir, "collection.json"))
            assert not os.path.exists(os.path.join(collection_dir, "items"))
            assert job.collection_exists(settings)

    @pytest.mark.collection
    @pytest.mark.stac
    @pytest.mark.parametrize(["provider"], [[None], ["remote-provider"]])
    def test_job_collection_literal_expression(self, provider):
        """
        Tests that literal results are also provided as processing expression of format results.
        """
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp)
            job = self.make_job()
            if provider:
                job.service = provider
            results = {"value": {"value": 3, "dataType": "integer"}}
            generate_job_collection(job, settings, results)
            props = self.load_item(job, settings)["properties"]
            assert props["processing:expression"] == {
                "format": "results",
                "expression": {"value": 3},
            }
            assert "weaver:value" not in props
            assert props["weaver:job"] == str(job.id)
            assert props["weaver:process"] == job.process
            assert props["weaver:outputs"] == ["value"]
            if provider:
                assert props["weaver:provider"] == provider
            else:
                assert "weaver:provider" not in props
            assert not any(key.startswith("weaver:") and key.endswith("_id") for key in props)

    @pytest.mark.collection
    @pytest.mark.stac
    @pytest.mark.parametrize(
        ["context", "enabled", "available"],
        [
            [None, True, True],
            ["nested/context", True, True],
            [None, False, True],
            [None, True, False],
        ],
    )
    def test_job_collection_provenance_asset(self, context, enabled, available):
        """
        Tests that the provenance asset references the existing job record without duplicating it.
        """
        prov = json.dumps({"prefix": {}, "entity": {"urn:uuid:test": {}}})
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.make_settings(tmp, **{"weaver.cwl_prov": enabled})
            job = self.make_job(context=context)
            results = self.make_results(settings, job)
            prov_path = job.prov_path(settings, ProvenancePathType.PROV, ProvenanceFormat.PROV_JSON)
            if available:
                os.makedirs(os.path.dirname(prov_path))
                with open(prov_path, mode="w", encoding="utf-8") as f:
                    f.write(prov)
            path = generate_job_collection(job, settings, results)
            with open(path, encoding="utf-8") as f:
                assets = json.load(f)["assets"]
            if enabled and available:
                asset = assets["provenance"]
                prefix = f"{context}/" if context else ""
                assert asset["href"] == (
                    f"{settings['weaver.wps_output_url']}/{prefix}{job.id}-prov/"
                    "metadata/provenance/primary.cwlprov.json"
                )
                assert asset["roles"] == ["metadata"]
                assert asset["type"] == ContentType.APP_PROV_JSON
            else:
                assert "provenance" not in assets
            if available:
                with open(prov_path, encoding="utf-8") as f:
                    assert f.read() == prov
            assert not os.path.exists(os.path.join(job.collection_path(settings), "assets", "provenance.json"))
