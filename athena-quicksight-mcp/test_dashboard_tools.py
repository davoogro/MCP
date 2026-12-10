"""Offline tests for the query-to-dashboard workflow."""
import asyncio
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError
from mcp.server.fastmcp import FastMCP

import aws_data_tools
import dashboard_tools as dash
import quicksight_tools as qs

COLUMNS = [{"Name": "fecha", "Type": "DATETIME"}, {"Name": "zona", "Type": "STRING"},
           {"Name": "total", "Type": "INTEGER"}]
ARN = "arn:aws:quicksight:us-east-1:123456789012:dataset/demo"
SOURCE = "arn:aws:quicksight:us-east-1:123456789012:datasource/demo"
VISUALS = [{"type": "kpi", "value": "total"},
           {"type": "bar", "category": "zona", "value": "total", "limit": 10, "orientation": "HORIZONTAL"},
           {"type": "line", "category": "fecha", "value": "zona", "agg": "DISTINCT_COUNT", "color": "zona",
            "granularity": "MONTH", "limit": 5},
           {"type": "pie", "category": "zona", "value": "total", "limit": 4},
           {"type": "table", "columns": ["zona"], "values": [{"column": "total", "agg": "AVG"}]},
           {"type": "map", "latitude": "total", "longitude": "total", "value": "zona", "color": "zona"},
           {"type": "table", "columns": ["fecha", "zona"]}]
FILTERS = [{"column": "fecha", "last": 3}, {"column": "zona"}]


def call(tool, **arguments):
    server = FastMCP("test")
    dash.register_dashboard_tools(server)
    result = asyncio.run(server.call_tool(tool, arguments))
    content = result[0] if isinstance(result, tuple) else result
    return json.loads(content[0].text)


class SqlTests(unittest.TestCase):
    def test_comments_literals_and_functions_are_accepted(self):
        for sql in ("-- nota\nSELECT 1 AS a;", "/* x */ SELECT replace(a, 'b', 'c') FROM t",
                    "SELECT * FROM t WHERE x = 'drop; update'", "WITH a AS (SELECT 1 b) SELECT b FROM a"):
            with self.subTest(sql=sql):
                self.assertRegex(dash._clean_sql(sql), r"^(SELECT|WITH)")

    def test_only_one_select_is_accepted(self):
        for sql in ("", "SELECT 1; SELECT 2", "DROP TABLE t", "INSERT INTO t SELECT 1"):
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                dash._clean_sql(sql)


class DefinitionTests(unittest.TestCase):
    def test_every_visual_passes_the_api_model(self):
        definition = dash._build_definition(ARN, COLUMNS, VISUALS, FILTERS, "Resumen")
        qs._validate("CreateDashboard", {"AwsAccountId": "123456789012", "DashboardId": "d", "Name": "d",
                                         "Definition": definition})
        sheet = definition["Sheets"][0]
        placed = [e["ElementId"] for e in sheet["Layouts"][0]["Configuration"]["GridLayout"]["Elements"]]
        self.assertEqual(len(placed), len(set(placed)))
        self.assertEqual(len(placed), len(VISUALS) + len(FILTERS))

    def test_bad_columns_and_aggregations_explain_themselves(self):
        with self.assertRaisesRegex(ValueError, "Disponibles: fecha, zona, total"):
            dash._build_definition(ARN, COLUMNS, [{"type": "kpi", "value": "nope"}], None, "x")
        with self.assertRaisesRegex(ValueError, "agg"):
            dash._build_definition(ARN, COLUMNS, [{"type": "kpi", "value": "zona", "agg": "SUM"}], None, "x")


class DatasetTests(unittest.TestCase):
    def request(self, existing=None, sql="SELECT 1 AS total"):
        return dash._sql_dataset_request("123456789012", "demo", "Demo", SOURCE, sql, COLUMNS, "SPICE", existing)

    def test_update_keeps_row_level_security(self):
        rls = {"Arn": ARN, "PermissionPolicy": "GRANT_ACCESS", "Status": "ENABLED"}
        existing = {**self.request(), "RowLevelPermissionDataSet": rls}
        updated = self.request(existing, "SELECT 2 AS total")
        self.assertEqual(updated["RowLevelPermissionDataSet"], rls)
        self.assertTrue(dash._same_dataset(existing, self.request(existing)))
        self.assertFalse(dash._same_dataset(existing, updated))

    def test_map_columns_are_tagged_once(self):
        geo = dash._geo_columns([{"type": "map", "latitude": "lat", "longitude": "lon"}])
        build = lambda old: dash._sql_dataset_request("123456789012", "demo", "Demo", SOURCE, "SELECT 1",
                                                      COLUMNS, "SPICE", old, geo)
        first = build(None)
        self.assertEqual(len(first["LogicalTableMap"]["main"]["DataTransforms"]), 2)
        self.assertEqual(build(first), first)

    def test_complex_dataset_is_never_replaced(self):
        with self.assertRaises(ValueError):
            self.request({"PhysicalTableMap": {"a": {"RelationalTable": {}}}})


class WorkflowTests(unittest.TestCase):
    ARGS = dict(dashboard_id="demo", name="Demo", sql="SELECT 1", data_source_arn=SOURCE, visuals=VISUALS)

    def run_flow(self, dataset=None, dashboard=None, **extra):
        client = MagicMock()
        client.meta.region_name = "us-east-1"
        client.create_data_set.return_value = client.update_data_set.return_value = {"IngestionId": "ing-1"}
        client.create_dashboard.return_value = client.update_dashboard.return_value = {"VersionArn": "x/version/7"}
        client.describe_dashboard.return_value = {"Dashboard": {"Version": {"Status": "CREATION_SUCCESSFUL"}}}
        found = {"DataSet": dataset, "Dashboard": dashboard}
        with patch.object(qs, "_client", return_value=client), patch.object(qs, "_account", return_value="123456789012"), \
                patch.object(qs, "_owner_permissions", return_value=[]), \
                patch.object(qs, "_wait_data_set", return_value={"status": "COMPLETED"}) as wait, \
                patch.object(dash, "_find", side_effect=lambda describe, key, **_: found[key]), \
                patch.object(dash, "_review", return_value={"sql": "SELECT 1", "columns": COLUMNS,
                                                             "tables": [], "warnings": []}):
            return call("quicksight_dashboard_from_sql", **self.ARGS, **extra), client, wait

    def test_dry_run_changes_nothing(self):
        result, client, _ = self.run_flow()
        self.assertEqual(result["status"], "planned")
        for name in ("create_data_set", "update_data_set", "create_dashboard", "update_dashboard"):
            getattr(client, name).assert_not_called()

    def test_new_dashboard_is_created(self):
        result, client, wait = self.run_flow(dry_run=False)
        self.assertEqual((result["status"], result["version_number"], result["published"]), ("ok", 7, True))
        client.create_dashboard.assert_called_once()
        self.assertEqual(wait.call_args.args[3], "ing-1")

    def test_existing_dashboard_needs_permission_and_is_not_published(self):
        result, client, _ = self.run_flow(dashboard={"DashboardId": "demo"}, dry_run=False)
        self.assertEqual(result["error"], "ValueError")
        client.create_data_set.assert_not_called()
        result, client, _ = self.run_flow(dashboard={"DashboardId": "demo"}, dry_run=False, allow_replace=True)
        self.assertFalse(result["published"])
        client.update_dashboard_published_version.assert_not_called()


class CredentialTests(unittest.TestCase):
    def test_env_file_is_read_on_every_call(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "aws.env")
            with patch.dict(os.environ, {"AWS_ENV_FILE": path}):
                with self.assertRaises(ValueError):
                    aws_data_tools._aws_env()
                for value in ("first", "second"):
                    with open(path, "w", encoding="utf-8") as handle:
                        handle.write(f"aws_access_key_id={value}\naws_secret_access_key=x\n")
                    self.assertEqual(aws_data_tools._aws_env()["AWS_ACCESS_KEY_ID"], value)

    def test_validation_errors_explain_but_access_errors_do_not(self):
        def error(code):
            return aws_data_tools._safe_error(ClientError({"Error": {"Code": code, "Message": "detalle"}}, "Op"))
        self.assertEqual(error("InvalidRequestException")["message"], "detalle")
        self.assertNotIn("message", error("AccessDeniedException"))


if __name__ == "__main__":
    unittest.main()
