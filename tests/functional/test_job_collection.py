import contextlib
import copy
import json
import os
import shutil
import tempfile
from typing import TYPE_CHECKING

import pytest

from tests.functional.utils import WpsConfigBase
from tests.resources import TRANSFORM_PATH
from tests.utils import mocked_execute_celery, mocked_sub_requests, mocked_wps_output
from weaver.__meta__ import __version__
from weaver.collections.stac import STAC_EXT_APPLICATION, STAC_EXT_FILE, STAC_EXT_PROCESSING, STAC_EXT_VCS, STAC_VERSION
from weaver.execute import ExecuteMode, ExecuteResponse
from weaver.formats import ContentType, repr_json
from weaver.processes.constants import ProcessSchema
from weaver.provenance import ProvenanceFormat
from weaver.utils import datetime_rfc3339, load_file, parse_datetime
from weaver.wps_restapi import swagger_definitions as sd

if TYPE_CHECKING:
    from typing import Any

    from weaver.typedefs import CWL, JSON


@pytest.mark.collection
@pytest.mark.stac
@pytest.mark.oap_part1
@pytest.mark.functional
class TestJobCollectionStac(WpsConfigBase):
    """
    Tests the generation of a :term:`STAC` :term:`Collection` from the results of an executed :term:`Job`.
    """

    PROCESS_ID = "DockerCopyImages"
    WPS_URL = "http://localhost"
    OUT_URL = "https://example.com/wpsoutputs"
    INPUT_FILES = ("wildfires.tif", "dubai.tif")
    FILE_DIGESTS = {
        "dubai.tif": {
            "checksum": "122037c7047efc85ad3793b7f154c3db3332406848657dc55f4b9282c964328cb800",
            "multibase": "mEiA3xwR+/IWtN5O38VTD2zMyQGhIZX3FX0uSgslkMoy4AA",
        },
        "wildfires.tif": {
            "checksum": "12200b7d2b94ecce89879052be61929af906f0f07ad092139b65055fb05378a07dae",
            "multibase": "mEiALfSuU7M6Jh5BSvmGSmvkG8PB60JITm2UFX7BTeKB9rg",
        },
    }
    PACKAGE_PATH = os.path.join(os.path.dirname(__file__), "application-packages", "DockerCopyImages", "deploy.json")

    @classmethod
    def setUpClass(cls):
        cls.out_dir = tempfile.mkdtemp(prefix="weaver-test-collection-")
        input_dir = os.path.join(cls.out_dir, "inputs")
        os.makedirs(input_dir)
        for name in cls.INPUT_FILES:
            shutil.copyfile(os.path.join(TRANSFORM_PATH, name), os.path.join(input_dir, name))
        cls.settings = copy.deepcopy(cls.settings or {})
        cls.settings.update({
            "weaver.url": cls.WPS_URL,
            "weaver.wps": True,
            "weaver.wps_path": "/ows/wps",
            "weaver.wps_restapi_path": "/",
            "weaver.wps_output_path": "/wpsoutputs",
            "weaver.wps_output_url": cls.OUT_URL,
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
        body = load_file(self.PACKAGE_PATH)
        self.deploy_process(body, describe_schema=ProcessSchema.OGC)
        data = {
            "mode": ExecuteMode.ASYNC,
            "response": ExecuteResponse.COLLECTION,
            "inputs": {
                "input_files": [
                    {"href": f"{self.OUT_URL}/inputs/{name}", "type": ContentType.IMAGE_TIFF}
                    for name in self.INPUT_FILES
                ],
            },
        }
        with contextlib.ExitStack() as stack:
            for mock_exec in mocked_execute_celery():
                stack.enter_context(mock_exec)
            stack.enter_context(mocked_wps_output(self.settings))
            path = f"/processes/{self.PROCESS_ID}/execution"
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
        job_url = f"{self.WPS_URL}/processes/{self.PROCESS_ID}/jobs/{job_id}"
        coll_url = f"{self.OUT_URL}/{job_id}-collection"
        coll_dir = os.path.join(self.out_dir, f"{job_id}-collection")
        item_ids = [f"{job_id}-0", f"{job_id}-1"]

        resp = self.app.get(status_url, headers=self.json_headers)
        coll_link = [link["href"] for link in resp.json["links"] if link["rel"] == "collection" and "profile" in link]
        assert coll_link == [f"{job_url}/results?response=collection"]
        resp = self.app.get(f"{status_url}/results", headers=self.json_headers, expect_errors=True)
        assert resp.status_code == 303
        assert resp.headers["Location"] == f"{coll_url}/collection.json"
        rel_paths = ["collection.json", "items/index.json", "assets/results.json"]
        rel_paths += [f"items/{item_id}.json" for item_id in item_ids]
        for rel_path in rel_paths:
            assert os.path.isfile(os.path.join(coll_dir, rel_path)), f"Expected collection file [{rel_path}]."

        with open(os.path.join(coll_dir, "collection.json"), encoding="utf-8") as stream:
            collection = json.load(stream)
        items = []
        for item_id in item_ids:
            with open(os.path.join(coll_dir, "items", f"{item_id}.json"), encoding="utf-8") as stream:
                items.append(json.load(stream))

        dt = collection["extent"]["temporal"]["interval"][0][0]
        assert datetime_rfc3339(parse_datetime(dt)) == dt, "Job time must be a valid RFC-3339 datetime."

        wildfires = os.path.join(TRANSFORM_PATH, "wildfires.tif")
        dubai = os.path.join(TRANSFORM_PATH, "dubai.tif")
        input_refs = [
            {"href": f"{self.OUT_URL}/inputs/{name}", "type": ContentType.IMAGE_TIFF}
            for name in self.INPUT_FILES
        ]
        bbox = [-121.54833984375, 39.85839843749999, -120.9287109375, 40.31103515624999]
        lineage = f"Job [{job_id}] of Process [{self.PROCESS_ID}] executed on [{self.WPS_URL}]."
        out_lineage = f"Outputs [output_files]. Result generated by {lineage}"
        processing = {
            "processing:facility": self.WPS_URL,
            "processing:datetime": dt,
            "processing:level": "L4",
            "processing:software": {"debian": "stretch-slim", self.PROCESS_ID: "0.0.1"},
            "processing:version": "0.0.1",
        }
        application = {"application:languages": ["CWL"], "application:entrypoint": "cp"}
        package_url = f"{self.WPS_URL}/processes/{self.PROCESS_ID}/package"
        coll_ref = {"href": f"{coll_url}/collection.json", "type": ContentType.APP_JSON,
                    "title": "Job results collection."}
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
            {"href": f"{self.WPS_URL}/processes/{self.PROCESS_ID}", "rel": "processing-expression",
             "type": ContentType.APP_JSON, "title": "Process description that produced the results.",
             "profile": sd.OGC_API_PROC_PROFILE_PROC_DESC_URI},
            {"href": f"{job_url}/inputs", "rel": "application-input", "type": ContentType.APP_JSON,
             "title": "Job inputs submitted to the process."},
            {"href": self.WPS_URL, "rel": "application-platform", "type": ContentType.APP_JSON,
             "title": "Server that executed the process.", "vcs:tag": __version__},
            {"href": f"{package_url}?f=json", "rel": "application", "type": ContentType.APP_CWL_JSON,
             "title": "Application Package (CWL) of the process in JSON representation.", **application},
            {"href": f"{package_url}?f=yaml", "rel": "application", "type": ContentType.APP_CWL_YAML,
             "title": "Application Package (CWL) of the process in YAML representation.", **application},
            {"href": package_url, "rel": "processing-software", "type": ContentType.APP_CWL_JSON,
             "title": "CWL application that produced the results.", **application},
            *[
                {"href": f"{job_url}/prov?f={fmt}", "rel": "has_provenance",
                 "type": ProvenanceFormat.as_media_type(fmt), "title": "Job provenance.",
                 "profile": "http://www.w3.org/ns/prov#"}
                for fmt in ProvenanceFormat.formats()
            ],
            *[
                {"href": ref["href"], "rel": "derived_from", "title": "Job input [input_files].",
                 "id": "input_files", "type": ref["type"]}
                for ref in input_refs
            ],
        ]
        expected_collection = {
            "type": "Collection",
            "stac_version": STAC_VERSION,
            "stac_extensions": [STAC_EXT_PROCESSING, STAC_EXT_APPLICATION, STAC_EXT_VCS],
            "id": job_id,
            "title": f"Results of Job {job_id}",
            "description": (
                f"Results of Job [{job_id}] from Process [Mock docker with pass-through images via shell copy.]."
            ),
            "keywords": ["weaver", "job", "results", self.PROCESS_ID, "application"],
            "license": "other",
            "providers": [{
                "name": "Weaver",
                "description": "Server that executed the process and generated the job results.",
                "roles": ["processor", "host"],
                "url": self.WPS_URL,
                "processing:lineage": f"Result generated by {lineage}",
                **processing,
                "processing:expression": {
                    "format": sd.OGC_API_PROC_PROFILE_PROC_DESC_URI,
                    "expression": self.describe_process(self.PROCESS_ID),
                    "parameters": {"inputs": {"input_files": input_refs}},
                },
                **application,
            }],
            "extent": {"spatial": {"bbox": [bbox]}, "temporal": {"interval": [[dt, dt]]}},
            "summaries": {"weaver:outputs": ["output_files"]},
            "assets": {
                "results": {
                    "href": f"{coll_url}/assets/results.json",
                    "type": ContentType.APP_JSON,
                    "profile": sd.OGC_API_PROC_PROFILE_RESULTS_URI,
                    "title": "Complete job results document",
                    "roles": ["data"],
                },
                "provenance": {
                    "href": f"{self.OUT_URL}/{job_id}-prov/metadata/provenance/primary.cwlprov.json",
                    "type": ContentType.APP_PROV_JSON,
                    "title": "Job provenance record.",
                    "roles": ["metadata"],
                },
            },
            "links": [
                {**coll_ref, "rel": "self"},
                {**coll_ref, "rel": "root"},
                {"href": f"{coll_url}/items/index.json", "rel": "items", "type": ContentType.APP_GEOJSON,
                 "title": "Job results items."},
                *[
                    {"href": f"{coll_url}/items/{item_id}.json", "rel": "item", "type": ContentType.APP_GEOJSON,
                     "title": f"Result Item [{item_id}].", "id": item_id}
                    for item_id in item_ids
                ],
                *ref_links,
            ],
            **application,
        }

        def expected_item(index, file_path, geometry):
            name = os.path.basename(file_path)
            item_id = item_ids[index]
            item_processing = {"processing:lineage": out_lineage, **processing}
            item = {
                "type": "Feature",
                "stac_version": STAC_VERSION,
                "stac_extensions": [STAC_EXT_PROCESSING, STAC_EXT_APPLICATION, STAC_EXT_VCS, STAC_EXT_FILE],
                "id": item_id,
                "collection": job_id,
                "geometry": geometry,
                "properties": {
                    "datetime": dt,
                    "created": dt,
                    "title": f"Result {index + 1} of Job {job_id}",
                    "weaver:job": job_id,
                    "weaver:process": self.PROCESS_ID,
                    "weaver:outputs": ["output_files"],
                    **item_processing,
                    **application,
                },
                "assets": {
                    "output_files": {
                        "href": f"{self.OUT_URL}/{job_id}/output_files/{name}",
                        "type": ContentType.IMAGE_TIFF,
                        "title": "Images copied",
                        "roles": ["data"],
                        **item_processing,
                        "file:size": os.path.getsize(file_path),
                        "file:checksum": self.FILE_DIGESTS[name]["checksum"],
                        "file:byte_order": "little-endian",
                        "file:local_path": f"output_files/{name}",
                        "digestMultibase": self.FILE_DIGESTS[name]["multibase"],
                    },
                },
                "links": [
                    {"href": f"{coll_url}/items/{item_id}.json", "rel": "self", "type": ContentType.APP_GEOJSON,
                     "title": f"Result Item [{item_id}]."},
                    *[{**coll_ref, "rel": rel} for rel in ["root", "parent", "collection"]],
                    {"href": f"{job_url}/results/output_files", "rel": "alternate", "type": ContentType.APP_JSON,
                     "title": "Job result of output [output_files]."},
                    *ref_links,
                ],
            }
            if geometry:
                item["bbox"] = bbox
            return item

        footprint = {
            "type": "Polygon",
            "coordinates": [[
                [bbox[0], bbox[1]], [bbox[2], bbox[1]], [bbox[2], bbox[3]], [bbox[0], bbox[3]], [bbox[0], bbox[1]],
            ]],
        }
        assert collection == expected_collection
        assert items == [expected_item(0, dubai, None), expected_item(1, wildfires, footprint)]
