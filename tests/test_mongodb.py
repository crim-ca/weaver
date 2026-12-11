"""
Based on unittests in https://github.com/wndhydrnt/python-oauth2/tree/master/oauth2/test.
"""

import datetime
import unittest
from typing import Any, Dict

import mock
import pytest
from pygeofilter import ast
from pygeofilter.values import Interval
from pymongo.collection import Collection

from weaver.datatype import Service
from weaver.exceptions import ListingInvalidParameter
from weaver.store.mongodb import MongodbServiceStore, MongoFilterTranslator


@pytest.mark.parametrize(
    ["node", "expected"],
    [
        (
            ast.And(ast.Equal(ast.Attribute("id"), "a"), ast.NotEqual(ast.Attribute("id"), "b")),
            {"$and": [{"$eq": ["$identifier", "a"]}, {"$ne": ["$identifier", "b"]}]},
        ),
        (
            ast.Or(ast.Equal(ast.Attribute("id"), "a"), ast.Equal(ast.Attribute("id"), "b")),
            {"$or": [{"$eq": ["$identifier", "a"]}, {"$eq": ["$identifier", "b"]}]},
        ),
        (
            ast.Not(ast.Equal(ast.Attribute("id"), "a")),
            {"$not": [{"$eq": ["$identifier", "a"]}]},
        ),
        (ast.Include(not_=False), {"$literal": True}),
        (
            ast.Between(ast.Attribute("version"), "1", "2", not_=False),
            {"$and": [{"$gte": ["$version", "1"]}, {"$lte": ["$version", "2"]}]},
        ),
        (
            ast.Between(ast.Attribute("version"), "1", "2", not_=True),
            {"$not": [{"$and": [{"$gte": ["$version", "1"]}, {"$lte": ["$version", "2"]}]}]},
        ),
        (
            ast.Like(ast.Attribute("title"), "A%_", nocase=True, wildcard="%", singlechar="_", escapechar="\\",
                     not_=False),
            {"$regexMatch": {
                "input": {"$ifNull": [{"$ifNull": ["$title", "$identifier"]}, ""]},
                "regex": "^A.*.$",
                "options": "i",
            }},
        ),
        (
            ast.Like(ast.Attribute("title"), r"A\%_", nocase=False, wildcard="%", singlechar="_", escapechar="\\",
                     not_=False),
            {"$regexMatch": {
                "input": {"$ifNull": [{"$ifNull": ["$title", "$identifier"]}, ""]},
                "regex": r"^A%.$",
                "options": "",
            }},
        ),
        (
            ast.Like(ast.Attribute("title"), "A%", nocase=False, wildcard="%", singlechar="_", escapechar="\\",
                     not_=True),
            {"$not": [{"$regexMatch": {
                "input": {"$ifNull": [{"$ifNull": ["$title", "$identifier"]}, ""]},
                "regex": "^A.*$",
                "options": "",
            }}]},
        ),
        (
            ast.In(ast.Attribute("id"), ["a", "b"], not_=False),
            {"$in": ["$identifier", ["a", "b"]]},
        ),
        (
            ast.In(ast.Attribute("id"), ["a", "b"], not_=True),
            {"$not": [{"$in": ["$identifier", ["a", "b"]]}]},
        ),
        (
            ast.Equal(ast.Attribute("keywords"), "a"),
            {"$in": ["a", {"$ifNull": ["$keywords", []]}]},
        ),
        (
            ast.NotEqual(ast.Attribute("keywords"), "a"),
            {"$not": [{"$in": ["a", {"$ifNull": ["$keywords", []]}]}]},
        ),
        (
            ast.In(ast.Attribute("keywords"), ["a", "b"], not_=False),
            {"$gt": [{"$size": {"$setIntersection": [{"$ifNull": ["$keywords", []]}, ["a", "b"]]}}, 0]},
        ),
        (
            ast.IsNull(ast.Attribute("title"), not_=False),
            {"$eq": [{"$ifNull": [{"$ifNull": ["$title", "$identifier"]}, None]}, None]},
        ),
        (
            ast.IsNull(ast.Attribute("title"), not_=True),
            {"$not": [{"$eq": [{"$ifNull": [{"$ifNull": ["$title", "$identifier"]}, None]}, None]}]},
        ),
    ],
)
def test_mongo_filter_translator_operators(node, expected):
    # type: (Any, Dict[str, Any]) -> None
    """
    Tests translation of supported logical, scalar, array, and pattern filter operations.
    """
    assert MongoFilterTranslator.for_processes().translate(node) == expected


@pytest.mark.parametrize(
    ["node", "expected"],
    [
        (
            ast.TimeAfter(ast.Attribute("created"), datetime.datetime(2020, 1, 1)),
            {"$gt": ["$created", datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)]},
        ),
        (
            ast.TimeAfter(ast.Attribute("created"), Interval(datetime.datetime(2020, 1, 1), None)),
            {"$gt": ["$created", datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)]},
        ),
        (
            ast.TimeBefore(ast.Attribute("created"), datetime.date(2020, 1, 1)),
            {"$lt": ["$created", datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)]},
        ),
        (
            ast.TimeBefore(ast.Attribute("created"), Interval(None, datetime.datetime(2020, 1, 1))),
            {"$lt": ["$created", datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)]},
        ),
        (
            ast.TimeEquals(ast.Attribute("created"), datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)),
            {"$eq": ["$created", datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)]},
        ),
        (
            ast.TimeDisjoint(
                ast.Attribute("created"),
                Interval(datetime.datetime(2020, 1, 1), datetime.datetime(2021, 1, 1)),
            ),
            {"$not": [{"$and": [
                {"$gte": ["$created", datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)]},
                {"$lte": ["$created", datetime.datetime(2021, 1, 1, tzinfo=datetime.timezone.utc)]},
            ]}]},
        ),
        (
            ast.TimeDuring(ast.Attribute("created"), Interval(None, datetime.datetime(2021, 1, 1))),
            {"$and": [{"$lte": ["$created", datetime.datetime(2021, 1, 1, tzinfo=datetime.timezone.utc)]}]},
        ),
        (
            ast.TimeOverlaps(ast.Attribute("created"), Interval(None, None)),
            {"$literal": True},
        ),
        (
            ast.TimeOverlappedBy(ast.Attribute("created"), datetime.datetime(2021, 1, 1)),
            {"$and": [{"$gte": ["$created", datetime.datetime(2021, 1, 1, tzinfo=datetime.timezone.utc)]},
                      {"$lte": ["$created", datetime.datetime(2021, 1, 1, tzinfo=datetime.timezone.utc)]}]},
        ),
        (
            ast.TimeDisjoint(ast.Attribute("created"), Interval(None, None)),
            {"$literal": False},
        ),
    ],
)
def test_mongo_filter_translator_temporal_operators(node, expected):
    # type: (Any, Dict[str, Any]) -> None
    """
    Tests temporal filter translation for bounded, unbounded, and date-valued intervals.
    """
    assert MongoFilterTranslator.for_processes().translate(node) == expected


@pytest.mark.parametrize(
    "node",
    [
        ast.Equal(ast.Attribute("missing"), "x"),
        ast.Equal(ast.Attribute("id"), ast.Attribute("title")),
        ast.GreaterThan(ast.Attribute("keywords"), "x"),
        ast.TimeBefore(ast.Attribute("title"), datetime.datetime(2020, 1, 1)),
        ast.TimeBeforeOrDuring(ast.Attribute("created"), datetime.datetime(2020, 1, 1)),
        ast.Function("unsupported", []),
    ],
)
def test_mongo_filter_translator_rejects_unsupported_nodes(node):
    # type: (Any) -> None
    """
    Tests unsupported properties, operations, and property comparisons fail explicitly.
    """
    with pytest.raises(ListingInvalidParameter):
        MongoFilterTranslator.for_processes().translate(node)


@pytest.mark.parametrize(
    ["node", "expected"],
    [
        (
            ast.Equal(ast.Attribute("type"), "application"),
            {"$in": ["$type", ["application", "application-alias"]]},
        ),
        (
            ast.NotEqual(ast.Attribute("type"), "application"),
            {"$not": [{"$in": ["$type", ["application", "application-alias"]]}]},
        ),
    ],
)
def test_mongo_filter_translator_expands_resolved_values(node, expected):
    # type: (Any, Dict[str, Any]) -> None
    """
    Tests that equality filters can match all values returned by a queryable resolver.
    """
    translator = MongoFilterTranslator({"type": ("$type", MongoFilterTranslator._FIELD_SCALAR)},
                                       {"type": lambda _: ["application", "application-alias"]})
    assert translator.translate(node) == expected


def test_mongo_filter_translator_job_fields():
    """
    Tests job queryable fields map to their stored MongoDB properties.
    """
    translator = MongoFilterTranslator.for_jobs()
    assert translator.translate(ast.Equal(ast.Attribute("processID"), "proc")) == {"$eq": ["$process", "proc"]}
    assert translator.translate(ast.Equal(ast.Attribute("provider"), "provider")) == {"$eq": ["$service", "provider"]}


@pytest.mark.parametrize("value", ["not-a-date", 123])
def test_mongo_filter_translator_rejects_invalid_datetime(value):
    # type: (Any) -> None
    """
    Tests that invalid temporal filter values are rejected instead of passed into the MongoDB query.
    """
    with pytest.raises(ListingInvalidParameter):
        MongoFilterTranslator._filter_datetime(value)


class MongodbServiceStoreTestCase(unittest.TestCase):
    def setUp(self):
        self.service = {
            "name": "loving_flamingo",
            "url": "http://somewhere.over.the/ocean",
            "type": "wps",
            "public": False,
            "auth": "token",
        }
        self.service_public = {
            "name": "open_pingu",
            "url": "http://somewhere.in.the/deep_ocean",
            "type": "wps",
            "public": True,
            "auth": "token",
        }
        self.service_special = {
            "url": "http://wonderload",
            "name": "A special Name",
            "type": "wps",
            "auth": "token",
        }
        self.sane_name_config = {"assert_invalid": False}

    def test_fetch_by_name(self):
        collection_mock = mock.Mock(spec=Collection)
        collection_mock.find_one.return_value = self.service
        store = MongodbServiceStore(collection=collection_mock, sane_name_config=self.sane_name_config)
        service = store.fetch_by_name(name=self.service["name"])

        collection_mock.find_one.assert_called_with({"name": self.service["name"]})
        assert isinstance(service, dict)

    def test_save_service_default(self):
        collection_mock = mock.Mock(spec=Collection)
        collection_mock.count_documents.return_value = 0
        collection_mock.find_one.return_value = self.service
        store = MongodbServiceStore(collection=collection_mock, sane_name_config=self.sane_name_config)
        store.save_service(Service(self.service))

        collection_mock.insert_one.assert_called_with(self.service)

    def test_save_service_with_special_name(self):
        collection_mock = mock.Mock(spec=Collection)
        collection_mock.count_documents.return_value = 0
        collection_mock.find_one.return_value = self.service_special
        store = MongodbServiceStore(collection=collection_mock, sane_name_config=self.sane_name_config)
        store.save_service(Service(self.service_special))

        collection_mock.insert_one.assert_called_with({
            "url": "http://wonderload", "type": "wps", "name": "A_special_Name", "public": False, "auth": "token"})

    def test_save_service_public(self):
        collection_mock = mock.Mock(spec=Collection)
        collection_mock.count_documents.return_value = 0
        collection_mock.find_one.return_value = self.service_public
        store = MongodbServiceStore(collection=collection_mock, sane_name_config=self.sane_name_config)
        store.save_service(Service(self.service_public))

        collection_mock.insert_one.assert_called_with(self.service_public)
