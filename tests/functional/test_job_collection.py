import contextlib
import copy
import json
import os
import shutil
import tempfile
from typing import TYPE_CHECKING

import pytest

from tests.functional.utils import WpsConfigBase
from tests.resources import RESOURCES_PATH, TRANSFORM_PATH
from tests.utils import mocked_execute_celery, mocked_sub_requests, mocked_wps_output
from weaver.__meta__ import __version__
from weaver.collections.stac import STAC_EXT_APPLICATION, STAC_EXT_FILE, STAC_EXT_PROCESSING, STAC_EXT_VCS, STAC_VERSION
from weaver.execute import ExecuteMode, ExecuteResponse
from weaver.formats import ContentType, repr_json
from weaver.processes.constants import ProcessSchema
from weaver.provenance import ProvenanceFormat
from weaver.utils import parse_datetime, to_rfc3339
from weaver.wps_restapi import swagger_definitions as sd

if TYPE_CHECKING:
    from typing import Any

    from weaver.typedefs import CWL, JSON

JOB_ID = "{job-id}"
PROCESS_ID = "test-stac-collection"
WPS_URL = "http://localhost"
OUT_URL = f"{WPS_URL}/wpsoutputs"
CWL_PASSTHROUGH = {
    "cwlVersion": "v1.2",
    "class": "CommandLineTool",
    "baseCommand": "true",
    "requirements": {
        "InitialWorkDirRequirement": {"listing": ["$(inputs.raster)", "$(inputs.dataset)"]},
    },
    "inputs": {
        "raster": {"type": "File"},
        "dataset": {"type": "File"},
    },
    "outputs": {
        "raster": {
            "type": "File",
            "outputBinding": {"glob": "$(inputs.raster.basename)"},
        },
        "dataset": {
            "type": "File",
            "outputBinding": {"glob": "$(inputs.dataset.basename)"},
        },
    },
}  # type: CWL


@pytest.mark.collection
@pytest.mark.stac
@pytest.mark.oap_part1
class TestJobCollectionStac(WpsConfigBase):
    """
    Tests the generation of a :term:`STAC` :term:`Collection` from the results of an executed :term:`Job`.
    """

    @classmethod
    def setUpClass(cls):
        cls.out_dir = tempfile.mkdtemp(prefix="weaver-test-collection-")
        cls.settings = copy.deepcopy(cls.settings or {})
        cls.settings.update({
            "weaver.url": WPS_URL,
            "weaver.wps": True,
            "weaver.wps_path": "/ows/wps",
            "weaver.wps_restapi_path": "/",
            "weaver.wps_output_path": "/wpsoutputs",
            "weaver.wps_output_url": OUT_URL,
            "weaver.wps_output_dir": cls.out_dir,
            "weaver.cwl_prov": True,
            "weaver.job_collection": True,
        })
        super(TestJobCollectionStac, cls).setUpClass()

    @classmethod
    def tearDownClass(cls):
        cls.process_store.clear_processes()
        cls.job_store.clear_jobs()
        super(TestJobCollectionStac, cls).tearDownClass()
        shutil.rmtree(cls.out_dir, ignore_errors=True)

    def execute_job(self):
        # type: () -> str
        """
        Deploys and executes the process with the local resources, requesting the :term:`Collection` response.
        """
        body = {
            "processDescription": {"id": PROCESS_ID, "version": "1.2.3"},
            "executionUnit": [{"unit": CWL_PASSTHROUGH}],
        }
        self.deploy_process(body, describe_schema=ProcessSchema.OGC)
        data = {
            "mode": ExecuteMode.ASYNC,
            "response": ExecuteResponse.COLLECTION,
            "inputs": {
                "raster": {
                    "href": f"file://{os.path.join(TRANSFORM_PATH, 'wildfires.tif')}",
                    "type": ContentType.IMAGE_GEOTIFF,
                },
                "dataset": {
                    "href": f"file://{os.path.join(RESOURCES_PATH, 'test.nc')}",
                    "type": ContentType.APP_NETCDF,
                },
            },
        }
        with contextlib.ExitStack() as stack:
            for mock_exec in mocked_execute_celery():
                stack.enter_context(mock_exec)
            stack.enter_context(mocked_wps_output(self.settings))
            path = f"/processes/{PROCESS_ID}/execution"
            resp = mocked_sub_requests(self.app, "post_json", path, data=data, timeout=10,
                                       headers={"Prefer": "respond-async", **self.json_headers}, only_local=True)
            assert resp.status_code == 201, f"Error:\n{repr_json(resp.text, indent=2)}"
            status_url = resp.json["location"]
            self.monitor_job(status_url, return_status=True)
        return status_url

    def test_execute_collection_stac(self):
        """
        Tests that a job executed with the collection response generates the complete :term:`STAC` definitions.
        """
        status_url = self.execute_job()
        job_id = status_url.rsplit("/", 1)[-1]
        job_url = f"{WPS_URL}/processes/{PROCESS_ID}/jobs/{job_id}"
        coll_url = f"{OUT_URL}/{job_id}-collection"
        coll_dir = os.path.join(self.out_dir, f"{job_id}-collection")
        item_id = f"{job_id}-0"

        resp = self.app.get(status_url, headers=self.json_headers)
        status = resp.json
        coll_link = [link["href"] for link in status["links"] if link["rel"] == "collection" and "profile" in link]
        assert coll_link == [f"{job_url}/results?response=collection"]
        resp = self.app.get(f"{status_url}/results", headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 303
        assert resp.headers["Location"] == f"{coll_url}/collection.json"
        for rel_path in ["collection.json", f"items/{item_id}.json", "items/index.json", "assets/results.json"]:
            assert os.path.isfile(os.path.join(coll_dir, rel_path)), f"Expected collection file [{rel_path}]."

        with open(os.path.join(coll_dir, "collection.json"), encoding="utf-8") as stream:
            collection = json.load(stream)
        with open(os.path.join(coll_dir, "items", f"{item_id}.json"), encoding="utf-8") as stream:
            item = json.load(stream)

        dt = collection["extent"]["temporal"]["interval"][0][0]
        assert to_rfc3339(parse_datetime(dt)) == dt, "Job time must be a valid RFC-3339 datetime."
        raster_href = f"file://{os.path.join(TRANSFORM_PATH, 'wildfires.tif')}"
        dataset_href = f"file://{os.path.join(RESOURCES_PATH, 'test.nc')}"
        bbox = [-121.54833984375, 39.85839843749999, -120.9287109375, 40.31103515624999]
        lineage = f"Job [{job_id}] of Process [{PROCESS_ID}] executed on [{WPS_URL}]."
        processing = {
            "processing:facility": WPS_URL,
            "processing:datetime": dt,
            "processing:level": "L4",
            "processing:software": {"alpine": "latest", PROCESS_ID: "1.2.3"},
            "processing:version": "1.2.3",
        }
        application = {"application:languages": ["CWL"], "application:entrypoint": "true"}
        package_url = f"{WPS_URL}/processes/{PROCESS_ID}/package"
        ref_links = [
            {"href": job_url, "rel": "processing-execution", "type": ContentType.APP_JSON, "title": "Job status."},
            {"href": f"{job_url}/results", "rel": sd.OGC_API_PROC_REL_JOB_RESULTS_URI, "type": ContentType.APP_JSON,
             "title": "Job results.", "profile": sd.OGC_API_PROC_PROFILE_RESULTS_URI},
            {"href": f"{job_url}/outputs", "rel": "outputs", "type": ContentType.APP_JSON,
             "title": "Job outputs with extended metadata."},
            {"href": f"{job_url}/definition", "rel": "definition", "type": ContentType.APP_JSON,
             "title": "Job definition with the submitted inputs and outputs."},
            {"href": f"{job_url}/logs", "rel": sd.OGC_API_PROC_REL_JOB_LOG_URI, "type": ContentType.APP_JSON,
             "title": "Job execution logs."},
            {"href": f"{WPS_URL}/processes/{PROCESS_ID}", "rel": "processing-expression",
             "type": ContentType.APP_JSON, "title": "Process description that produced the results.",
             "profile": sd.OGC_API_PROC_PROFILE_PROC_DESC_URI},
            {"href": f"{job_url}/inputs", "rel": "application-input", "type": ContentType.APP_JSON,
             "title": "Job inputs submitted to the process."},
            {"href": WPS_URL, "rel": "application-platform", "type": ContentType.APP_JSON,
             "title": "Server that executed the process.", "vcs:tag": __version__},
            {"href": f"{package_url}?f=json", "rel": "application", "type": ContentType.APP_JSON,
             "title": "Application Package (CWL) of the process in JSON representation.", **application},
            {"href": f"{package_url}?f=yaml", "rel": "application", "type": ContentType.APP_YAML,
             "title": "Application Package (CWL) of the process in YAML representation.", **application},
            {"href": package_url, "rel": "processing-software", "type": ContentType.APP_JSON,
             "title": "CWL application that produced the results.", **application},
            *[
                {"href": f"{job_url}/prov?f={fmt}", "rel": "https://www.w3.org/ns/prov",
                 "type": ProvenanceFormat.as_media_type(fmt), "title": "Job provenance."}
                for fmt in ProvenanceFormat.formats()
            ],
            {"href": raster_href, "rel": "derived_from", "title": "Job input [raster].", "id": "raster",
             "type": ContentType.IMAGE_GEOTIFF},
            {"href": dataset_href, "rel": "derived_from", "title": "Job input [dataset].", "id": "dataset",
             "type": ContentType.APP_NETCDF},
        ]
        collection_links = [
            {"href": f"{coll_url}/collection.json", "rel": "self", "type": ContentType.APP_JSON,
             "title": "Job results collection."},
            {"href": f"{coll_url}/collection.json", "rel": "root", "type": ContentType.APP_JSON,
             "title": "Job results collection."},
            {"href": f"{coll_url}/items/index.json", "rel": "items", "type": ContentType.APP_GEOJSON,
             "title": "Job results items."},
            {"href": f"{coll_url}/items/{item_id}.json", "rel": "item", "type": ContentType.APP_GEOJSON,
             "title": f"Result Item [{item_id}].", "id": item_id},
        ]
        item_links = [
            {"href": f"{coll_url}/items/{item_id}.json", "rel": "self", "type": ContentType.APP_GEOJSON,
             "title": f"Result Item [{item_id}]."},
            *[
                {"href": f"{coll_url}/collection.json", "rel": rel, "type": ContentType.APP_JSON,
                 "title": "Job results collection."}
                for rel in ["root", "parent", "collection"]
            ],
            *[
                {"href": f"{job_url}/results/{out_id}", "rel": "alternate", "type": ContentType.APP_JSON,
                 "title": f"Job result of output [{out_id}]."}
                for out_id in ["raster", "dataset"]
            ],
        ]
        expected_collection = {
            "type": "Collection",
            "stac_version": STAC_VERSION,
            "stac_extensions": [STAC_EXT_PROCESSING, STAC_EXT_APPLICATION, STAC_EXT_VCS],
            "id": job_id,
            "title": f"Results of Job {job_id}",
            "description": f"Results of Job [{job_id}] from Process [{PROCESS_ID}].",
            "keywords": ["weaver", "job", "results", PROCESS_ID, "application"],
            "license": "other",
            "providers": [{
                "name": "Weaver",
                "description": "Server that executed the process and generated the job results.",
                "roles": ["processor", "host"],
                "url": WPS_URL,
                "processing:lineage": f"Result generated by {lineage}",
                **processing,
                "processing:expression": {
                    "format": sd.OGC_API_PROC_PROFILE_PROC_DESC_URI,
                    "expression": self.describe_process(PROCESS_ID),
                    "parameters": {"inputs": {"raster": {"href": raster_href}, "dataset": {"href": dataset_href}}},
                },
                **application,
            }],
            "extent": {"spatial": {"bbox": [bbox]}, "temporal": {"interval": [[dt, dt]]}},
            "summaries": {"weaver:outputs": ["raster", "dataset"]},
            "assets": {
                "results": {
                    "href": f"{coll_url}/assets/results.json",
                    "type": ContentType.APP_JSON,
                    "profile": sd.OGC_API_PROC_PROFILE_RESULTS_URI,
                    "title": "Complete job results document",
                    "roles": ["data"],
                },
                "provenance": {
                    "href": f"{OUT_URL}/{job_id}-prov/metadata/provenance/primary.cwlprov.json",
                    "type": ContentType.APP_PROV_JSON,
                    "title": "Job provenance record.",
                    "roles": ["metadata"],
                },
            },
            "links": [*collection_links, *ref_links],
            **application,
        }
        expected_item = {
            "type": "Feature",
            "stac_version": STAC_VERSION,
            "stac_extensions": [STAC_EXT_PROCESSING, STAC_EXT_APPLICATION, STAC_EXT_VCS, STAC_EXT_FILE],
            "id": item_id,
            "collection": job_id,
            "geometry": {
                "type": "Polygon",
                "coordinates": [[
                    [bbox[0], bbox[1]], [bbox[2], bbox[1]], [bbox[2], bbox[3]], [bbox[0], bbox[3]], [bbox[0], bbox[1]],
                ]],
            },
            "bbox": bbox,
            "properties": {
                "datetime": dt,
                "created": dt,
                "title": f"Result 1 of Job {job_id}",
                "weaver:job": job_id,
                "weaver:process": PROCESS_ID,
                "weaver:outputs": ["raster", "dataset"],
                "processing:lineage": f"Outputs [raster, dataset]. Result generated by {lineage}",
                **processing,
                **application,
            },
            "assets": {
                "raster": {
                    "href": f"{OUT_URL}/{job_id}/raster/wildfires.tif",
                    "type": ContentType.IMAGE_TIFF,
                    "title": "raster",
                    "roles": ["data"],
                    "processing:lineage": f"Outputs [raster]. Result generated by {lineage}",
                    **processing,
                    "file:size": 44035,
                    "file:checksum": "12200b7d2b94ecce89879052be61929af906f0f07ad092139b65055fb05378a07dae",
                    "file:byte_order": "little-endian",
                    "file:local_path": "raster/wildfires.tif",
                    "digestMultibase": "mEiALfSuU7M6Jh5BSvmGSmvkG8PB60JITm2UFX7BTeKB9rg",
                },
                "dataset": {
                    "href": f"{OUT_URL}/{job_id}/dataset/test.nc",
                    "type": ContentType.APP_NETCDF,
                    "title": "dataset",
                    "roles": ["data"],
                    "processing:lineage": f"Outputs [dataset]. Result generated by {lineage}",
                    **processing,
                    "file:size": 40080,
                    "file:checksum": "1220384827b642cbe7582be9a47e7ca1df8592da90ee1881381d75f28edabf82cdd3",
                    "file:local_path": "dataset/test.nc",
                    "digestMultibase": "mEiA4SCe2QsvnWCvppH58od+FktqQ7hiBOB118o7av4LN0w",
                },
            },
            "links": [*item_links, *ref_links],
        }
        assert collection == expected_collection
        assert item == expected_item
