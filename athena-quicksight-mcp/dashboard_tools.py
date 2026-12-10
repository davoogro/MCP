"""From SQL to published dashboard: query review, SQL dataset, visuals and deployment.

Everything that changes AWS defaults to dry_run=True. Reviewing a query runs
EXPLAIN and a LIMIT 0 version of it, so no table data is read.
"""

from __future__ import annotations

import copy
import json
import re
import time
from typing import Any

import sqlparse

import quicksight_tools as qs
from aws_data_tools import _call, _client, _plan

_AGGREGATIONS = {"SUM", "AVG", "AVERAGE", "MIN", "MAX", "COUNT", "DISTINCT_COUNT"}
_GRANULARITIES = {"YEAR", "QUARTER", "MONTH", "WEEK", "DAY", "HOUR", "MINUTE"}
_NUMERIC = {"INTEGER", "DECIMAL"}
# Dataset settings that UpdateDataSet would silently drop (row-level security among them).
_KEEP_ON_UPDATE = ("ColumnGroups", "FieldFolders", "RowLevelPermissionDataSet",
                   "RowLevelPermissionTagConfiguration", "ColumnLevelPermissionRules",
                   "DataSetUsageConfiguration", "DatasetParameters", "PerformanceConfiguration")


# ------------------------------------------------------------------ SQL
def _clean_sql(sql: str) -> str:
    text = sqlparse.format(sql, strip_comments=True).strip().rstrip(";").strip()
    if len([s for s in sqlparse.split(text) if s.strip(" ;\r\n\t")]) != 1:
        raise ValueError("Se requiere una sola sentencia SQL.")
    if not re.match(r"(?i)(select|with)\b", text):
        raise ValueError("El dataset requiere una consulta SELECT o WITH.")
    return text


def _run_athena(sql: str, database: str, timeout: int = 120) -> tuple[str, dict[str, Any]]:
    from athena_mcp_server import ATHENA_DATABASE, ATHENA_OUTPUT_S3, ATHENA_WORKGROUP
    client = _client("athena")
    request: dict[str, Any] = {"QueryString": sql, "WorkGroup": ATHENA_WORKGROUP}
    if database or ATHENA_DATABASE:
        request["QueryExecutionContext"] = {"Database": database or ATHENA_DATABASE}
    if ATHENA_OUTPUT_S3:
        request["ResultConfiguration"] = {"OutputLocation": ATHENA_OUTPUT_S3}
    query_id = client.start_query_execution(**request)["QueryExecutionId"]
    deadline = time.monotonic() + timeout
    while True:
        execution = client.get_query_execution(QueryExecutionId=query_id)["QueryExecution"]
        state = execution["Status"]["State"]
        if state == "SUCCEEDED":
            return query_id, execution
        if state in ("FAILED", "CANCELLED"):
            raise ValueError(f"Athena: {execution['Status'].get('StateChangeReason', state)}")
        if time.monotonic() >= deadline:
            client.stop_query_execution(QueryExecutionId=query_id)
            raise ValueError(f"La consulta superó {timeout} s y se canceló.")
        time.sleep(1)


def _infer_columns(sql: str, database: str) -> list[dict[str, str]]:
    """QuickSight columns of a query, from the metadata of a LIMIT 0 run."""
    query_id, _ = _run_athena(f"SELECT * FROM (\n{sql}\n) LIMIT 0", database)
    metadata = _client("athena").get_query_results(QueryExecutionId=query_id, MaxResults=1)
    columns, unsupported = [], []
    for info in metadata["ResultSet"]["ResultSetMetadata"]["ColumnInfo"]:
        try:
            columns.append({"Name": info["Name"], "Type": qs._glue_type_to_qs(info["Type"])})
        except ValueError:
            unsupported.append(f"{info['Name']} ({info['Type']})")
    if unsupported:
        raise ValueError("QuickSight no admite estas columnas; conviértelas con CAST: " + ", ".join(unsupported))
    unnamed = [c["Name"] for c in columns if re.fullmatch(r"_col\d+", c["Name"])]
    if unnamed:
        raise ValueError("Pon un alias (AS nombre) a estas columnas: " + ", ".join(unnamed))
    return qs._columns("", "", columns)


def _skips_partitions(database: str, table: str, keys: list[str], ranges: dict[str, Any]) -> bool | None:
    """Whether the planned ranges leave partitions out; without a filter, Athena reports the full range."""
    pages = _client("glue").get_paginator("get_partitions").paginate(
        DatabaseName=database, TableName=table, ExcludeColumnSchema=True, PaginationConfig={"MaxItems": 5000})
    values = [p["Values"] for page in pages for p in page["Partitions"]]
    if not values:  # e.g. partition projection: nothing to compare with
        return None
    for position, key in enumerate(keys):
        low, high = ranges.get(key, (None, None))
        column = [v[position] for v in values]
        if (low and min(column) < low) or (high and max(column) > high):
            return True
    return False


def _explain_tables(sql: str, database: str) -> list[dict[str, Any]]:
    """Tables read by the query and whether its partitions are filtered."""
    query_id, _ = _run_athena(f"EXPLAIN (TYPE IO, FORMAT JSON)\n{sql}", database)
    rows = _client("athena").get_query_results(QueryExecutionId=query_id)["ResultSet"]["Rows"]
    text = "\n".join(row["Data"][0].get("VarCharValue", "") for row in rows)
    plan = json.loads(text[text.index("{"):])
    tables = []
    for item in plan.get("inputTableColumnInfos", []):
        name = item["table"]["schemaTable"]
        ranges = {}
        for c in item.get("constraint", {}).get("columnConstraints", []):
            spans = c.get("domain", {}).get("ranges", [])
            if spans:
                ranges[c["columnName"]] = (spans[0].get("low", {}).get("value"), spans[-1].get("high", {}).get("value"))
        keys: list[str] | None = None
        filtered: bool | None = None
        try:
            keys = [k["Name"] for k in _client("glue").get_table(
                DatabaseName=name["schema"], Name=name["table"])["Table"].get("PartitionKeys", [])]
            if keys:
                filtered = _skips_partitions(name["schema"], name["table"], keys, ranges)
        except Exception:  # not in Glue or no permission: the review goes on without it
            pass
        tables.append({"database": name["schema"], "table": name["table"], "partition_keys": keys,
                       "partitions_read": {k: list(v) for k, v in ranges.items() if k in (keys or [])},
                       "filters_partitions": filtered})
    return tables


def _review(sql: str, database: str) -> dict[str, Any]:
    text = _clean_sql(sql)
    warnings: list[str] = []
    tables = _explain_tables(text, database)
    for table in tables:
        if table["filters_partitions"] is False:
            warnings.append(f"{table['database']}.{table['table']}: lee todas las particiones "
                            f"({', '.join(table['partition_keys'])}); filtra por ellas si puedes.")
    if re.search(r"(?i)\bselect\s+(?:\w+\.)?\*", text):
        warnings.append("Usa SELECT *: lista solo las columnas necesarias si no es una CTE intermedia.")
    if re.search(r"(?i)\blimit\s+\d+\s*$", text):
        warnings.append("Termina en LIMIT: el dashboard solo verá esas filas.")
    return {"sql": text, "columns": _infer_columns(text, database), "tables": tables, "warnings": warnings}


# -------------------------------------------------------------- definition
def _build_definition(data_set_arn: str, columns: list[dict[str, str]], visuals: list[dict[str, Any]],
                      filters: list[dict[str, Any]] | None, sheet_name: str) -> dict[str, Any]:
    types = {c["Name"]: c["Type"] for c in columns}
    if not visuals or len(visuals) > 30:
        raise ValueError("visuals debe contener entre 1 y 30 visuales.")

    def ref(name: Any) -> dict[str, str]:
        if name not in types:
            raise ValueError(f"La columna '{name}' no está en el dataset. Disponibles: {', '.join(types)}")
        return {"DataSetIdentifier": "main", "ColumnName": name}

    def dimension(fid: str, name: Any, granularity: str = "") -> dict[str, Any]:
        field: dict[str, Any] = {"FieldId": fid, "Column": ref(name)}
        if types[name] == "DATETIME":
            grain = (granularity or "DAY").upper()
            if grain not in _GRANULARITIES:
                raise ValueError(f"granularity debe ser una de {sorted(_GRANULARITIES)}.")
            return {"DateDimensionField": {**field, "DateGranularity": grain}}
        return {"NumericalDimensionField" if types[name] in _NUMERIC else "CategoricalDimensionField": field}

    def measure(fid: str, name: Any, agg: str = "") -> dict[str, Any]:
        field: dict[str, Any] = {"FieldId": fid, "Column": ref(name)}
        numeric = types[name] in _NUMERIC
        agg = (agg or ("SUM" if numeric else "COUNT")).upper()
        if agg not in _AGGREGATIONS:
            raise ValueError(f"agg debe ser una de {sorted(_AGGREGATIONS)}.")
        if numeric:
            agg = "AVERAGE" if agg == "AVG" else agg
            return {"NumericalMeasureField": {**field, "AggregationFunction": {"SimpleNumericalAggregation": agg}}}
        allowed = {"COUNT", "DISTINCT_COUNT"} | ({"MIN", "MAX"} if types[name] == "DATETIME" else set())
        if agg not in allowed:
            raise ValueError(f"'{name}' es {types[name]}: agg debe ser una de {sorted(allowed)}.")
        kind = "DateMeasureField" if types[name] == "DATETIME" else "CategoricalMeasureField"
        return {kind: {**field, "AggregationFunction": agg}}

    built: list[Any] = []
    controls: list[Any] = []
    groups: list[Any] = []
    elements: list[Any] = []
    for index, spec in enumerate(visuals, 1):
        kind, vid = str(spec.get("type", "")).lower(), f"visual_{index}"
        config: dict[str, Any]
        if kind == "kpi":
            config = {"FieldWells": {"Values": [measure(f"{vid}_value", spec.get("value"), spec.get("agg", ""))]}}
        elif kind in ("bar", "line", "pie"):
            category = dimension(f"{vid}_category", spec.get("category"), spec.get("granularity", ""))
            value = measure(f"{vid}_value", spec.get("value"), spec.get("agg", ""))
            wells: dict[str, Any] = {"Category": [category], "Values": [value]}
            if spec.get("color"):
                if kind == "pie":
                    raise ValueError("pie no admite color.")
                wells["Colors"] = [dimension(f"{vid}_color", spec["color"])]
            config = {"FieldWells": {f"{kind.capitalize()}ChartAggregatedFieldWells": wells}}
            sort: dict[str, Any] = {}
            if kind != "line" and types[spec["category"]] != "DATETIME":
                sort["CategorySort"] = [{"FieldSort": {"FieldId": f"{vid}_value", "Direction": "DESC"}}]
            if spec.get("limit"):
                key = "CategoryItemsLimitConfiguration" if kind == "line" else "CategoryItemsLimit"
                sort[key] = {"ItemsLimit": int(spec["limit"]), "OtherCategories": "EXCLUDE"}
            if sort:
                config["SortConfiguration"] = sort
            if kind == "bar":
                config["Orientation"] = str(spec.get("orientation", "VERTICAL")).upper()
                config["BarsArrangement"] = "STACKED" if spec.get("color") else "CLUSTERED"
        elif kind == "map":
            latitude, longitude = spec.get("latitude"), spec.get("longitude")
            for column in (latitude, longitude):
                ref(column)
                if types[column] not in _NUMERIC:
                    raise ValueError(f"'{column}' debe ser numérica para usarla en un mapa.")
            style = str(spec.get("style", "POINT")).upper()
            if style not in ("POINT", "CLUSTER", "HEATMAP"):
                raise ValueError("style debe ser POINT, CLUSTER o HEATMAP.")
            wells = {"Geospatial": [dimension(f"{vid}_lat", latitude), dimension(f"{vid}_lon", longitude)],
                     "Values": [measure(f"{vid}_value", spec.get("value"), spec.get("agg", ""))]}
            if spec.get("color"):
                wells["Colors"] = [dimension(f"{vid}_color", spec["color"])]
            config = {"FieldWells": {"GeospatialMapAggregatedFieldWells": wells},
                      "MapStyleOptions": {"BaseMapStyle": "STREET"}, "WindowOptions": {"MapZoomMode": "AUTO"},
                      "PointStyleOptions": {"SelectedPointStyle": style}}
        elif kind == "table":
            names, values = spec.get("columns") or [], spec.get("values") or []
            if not names:
                raise ValueError("table requiere columns.")
            if values:
                config = {"FieldWells": {"TableAggregatedFieldWells": {
                    "GroupBy": [dimension(f"{vid}_c{i}", n, spec.get("granularity", "")) for i, n in enumerate(names)],
                    "Values": [measure(f"{vid}_v{i}", v.get("column"), v.get("agg", "")) for i, v in enumerate(values)]}}}
            else:
                config = {"FieldWells": {"TableUnaggregatedFieldWells": {
                    "Values": [{"FieldId": f"{vid}_c{i}", "Column": ref(n)} for i, n in enumerate(names)]}}}
        else:
            raise ValueError("type debe ser kpi, bar, line, pie, map o table.")
        wrapper = {"kpi": "KPIVisual", "table": "TableVisual",
                   "map": "GeospatialMapVisual"}.get(kind, f"{kind.capitalize()}ChartVisual")
        built.append({wrapper: {"VisualId": vid, "Title": {"Visibility": "VISIBLE", "FormatText": {
            "PlainText": spec.get("title") or vid}}, "ChartConfiguration": config}})
        if kind == "map":  # clicking a point filters the other visuals
            built[-1][wrapper]["Actions"] = [{
                "CustomActionId": f"{vid}_click", "Name": "Filtrar al hacer clic", "Status": "ENABLED",
                "Trigger": "DATA_POINT_CLICK", "ActionOperations": [{"FilterOperation": {
                    "SelectedFieldsConfiguration": {"SelectedFieldOptions": "ALL_FIELDS"},
                    "TargetVisualsConfiguration": {"SameSheetTargetVisualConfiguration": {
                        "TargetVisualOptions": "ALL_VISUALS"}}}}]}]

    for index, spec in enumerate(filters or [], 1):
        name, fid = spec.get("column"), f"filter_{index}"
        column = ref(name)
        body: dict[str, Any]
        control: dict[str, Any]
        if types[name] == "DATETIME":
            body = {"RelativeDatesFilter": {
                "FilterId": fid, "Column": column, "AnchorDateConfiguration": {"AnchorOption": "NOW"},
                "TimeGranularity": str(spec.get("unit", "MONTH")).upper(), "RelativeDateType": "LAST",
                "RelativeDateValue": int(spec.get("last", 6)), "NullOption": "NON_NULLS_ONLY"}}
            control = {"RelativeDateTime": {}}
        elif types[name] == "STRING":
            body = {"CategoryFilter": {"FilterId": fid, "Column": column, "Configuration": {
                "FilterListConfiguration": {"MatchOperator": "CONTAINS", "SelectAllOptions": "FILTER_ALL_VALUES"}}}}
            control = {"Dropdown": {"Type": "MULTI_SELECT"}}
        else:
            raise ValueError(f"filters admite columnas de fecha o texto; '{name}' es {types[name]}.")
        next(iter(control.values())).update(FilterControlId=f"control_{index}", SourceFilterId=fid,
                                            Title=spec.get("title") or name)
        controls.append(control)
        groups.append({"FilterGroupId": f"group_{index}", "Status": "ENABLED", "CrossDataset": "SINGLE_DATASET",
                       "Filters": [body], "ScopeConfiguration": {"SelectedSheets": {
                           "SheetVisualScopingConfigurations": [{"SheetId": "main", "Scope": "ALL_VISUALS"}]}}})

    # 36-column grid: filters, then KPIs, full-width maps, charts two per row, then full-width tables.
    row = 0

    def place(ids: list[str], element: str, per_row: int, height: int) -> None:
        nonlocal row
        for start in range(0, len(ids), per_row):
            chunk = ids[start:start + per_row]
            span = 36 // len(chunk)
            for position, element_id in enumerate(chunk):
                elements.append({"ElementId": element_id, "ElementType": element, "ColumnIndex": position * span,
                                 "ColumnSpan": span, "RowIndex": row, "RowSpan": height})
            row += height

    by_kind: dict[str, list[str]] = {"kpi": [], "map": [], "chart": [], "table": []}
    for index, spec in enumerate(visuals, 1):
        kind = str(spec["type"]).lower()
        by_kind[kind if kind in by_kind else "chart"].append(f"visual_{index}")
    place([f"control_{i}" for i in range(1, len(controls) + 1)], "FILTER_CONTROL", 4, 3)
    place(by_kind["kpi"], "VISUAL", 4, 6)
    place(by_kind["map"], "VISUAL", 1, 20)
    place(by_kind["chart"], "VISUAL", 2, 14)
    place(by_kind["table"], "VISUAL", 1, 16)

    sheet: dict[str, Any] = {"SheetId": "main", "Name": sheet_name, "ContentType": "INTERACTIVE", "Visuals": built,
                             "Layouts": [{"Configuration": {"GridLayout": {"Elements": elements}}}]}
    definition: dict[str, Any] = {
        "DataSetIdentifierDeclarations": [{"Identifier": "main", "DataSetArn": data_set_arn}], "Sheets": [sheet]}
    if controls:
        sheet["FilterControls"] = controls
        definition["FilterGroups"] = groups
    return definition


# ----------------------------------------------------------------- dataset
def _find(describe: str, key: str, **params: Any) -> dict[str, Any] | None:
    client = qs._client("quicksight")
    try:
        return getattr(client, describe)(**params)[key]
    except client.exceptions.ResourceNotFoundException:
        return None


def _sql_dataset_request(account: str, data_set_id: str, name: str, data_source_arn: str, sql: str,
                         columns: list[dict[str, str]], import_mode: str,
                         existing: dict[str, Any] | None,
                         geo: dict[str, str] | None = None) -> dict[str, Any]:
    mode = import_mode.upper()
    if mode not in ("DIRECT_QUERY", "SPICE"):
        raise ValueError("import_mode debe ser DIRECT_QUERY o SPICE.")
    if not data_source_arn.startswith("arn:aws") or ":datasource/" not in data_source_arn:
        raise ValueError("data_source_arn debe ser un ARN de QuickSight datasource.")
    table_id, table_name, logical = "main", re.sub(r"[^A-Za-z0-9_]", "_", data_set_id)[:64], None
    request: dict[str, Any] = {"AwsAccountId": account, "DataSetId": qs._id(data_set_id, "data_set_id"),
                               "Name": name, "ImportMode": mode}
    if existing:
        physical = existing.get("PhysicalTableMap", {})
        if len(physical) != 1 or "CustomSql" not in next(iter(physical.values())):
            raise ValueError("El dataset existente no es una única consulta SQL; edítalo en QuickSight "
                             "o usa otro data_set_id.")
        table_id = next(iter(physical))
        table_name = physical[table_id]["CustomSql"]["Name"]
        logical = copy.deepcopy(existing.get("LogicalTableMap"))
        request.update({k: existing[k] for k in _KEEP_ON_UPDATE if existing.get(k)})
    request["PhysicalTableMap"] = {table_id: {"CustomSql": {
        "DataSourceArn": data_source_arn, "Name": table_name, "SqlQuery": sql, "Columns": columns}}}
    request["LogicalTableMap"] = logical or {"main": {"Alias": table_name, "Source": {"PhysicalTableId": table_id}}}
    for column, role in (geo or {}).items():  # maps need the coordinates tagged as such
        transforms = list(request["LogicalTableMap"].values())[-1].setdefault("DataTransforms", [])
        tag = {"TagColumnOperation": {"ColumnName": column, "Tags": [{"ColumnGeographicRole": role}]}}
        if tag not in transforms:
            transforms.append(tag)
    qs._validate("UpdateDataSet" if existing else "CreateDataSet", request)
    return request


def _geo_columns(visuals: list[dict[str, Any]]) -> dict[str, str]:
    geo: dict[str, str] = {}
    for spec in visuals:
        if str(spec.get("type", "")).lower() == "map":
            geo.update({spec.get("latitude", ""): "LATITUDE", spec.get("longitude", ""): "LONGITUDE"})
    return geo


def _same_dataset(existing: dict[str, Any] | None, request: dict[str, Any]) -> bool:
    if not existing or existing.get("ImportMode") != request["ImportMode"]:
        return False

    def key(data: dict[str, Any]) -> Any:
        table = next(iter(data["PhysicalTableMap"].values()))["CustomSql"]
        return (table["DataSourceArn"], table["SqlQuery"].strip(),
                [(c["Name"], c["Type"]) for c in table["Columns"]])
    return key(existing) == key(request) and existing.get("LogicalTableMap") == request["LogicalTableMap"]


def _save_dataset(request: dict[str, Any], existing: dict[str, Any] | None) -> dict[str, Any]:
    client = qs._client("quicksight")
    if existing:
        return qs._asset_response(client.update_data_set(**request))
    return qs._asset_response(client.create_data_set(**request, Permissions=qs._owner_permissions("data_set")))


def register_dashboard_tools(mcp: Any) -> None:
    """Register the query-to-dashboard workflow."""

    @mcp.tool()
    def athena_review_query(sql: str, database: str = "", sample_rows: int = 0) -> str:
        """Paso 1. Revisa una consulta antes de usarla en un dashboard, sin leer datos de las tablas.

        Valida sintaxis, tablas y permisos con EXPLAIN, avisa de particiones sin filtrar y deduce
        las columnas y tipos QuickSight. Con sample_rows > 0 además la ejecuta y mide lo escaneado.
        """
        def run() -> Any:
            result = _review(sql, database)
            if sample_rows > 0:
                limit = min(sample_rows, 100)
                query_id, execution = _run_athena(f"SELECT * FROM (\n{result['sql']}\n) LIMIT {limit}", database)
                rows = _client("athena").get_query_results(QueryExecutionId=query_id, MaxResults=limit + 1)
                scanned = execution.get("Statistics", {}).get("DataScannedInBytes", 0)
                result["sample"] = [[v.get("VarCharValue") for v in r["Data"]] for r in rows["ResultSet"]["Rows"][1:]]
                result["sample_scanned_mb"] = round(scanned / 1024 ** 2, 2)
                result["sample_cost_usd"] = round(scanned / 1024 ** 4 * 5, 6)
            return {"status": "ok", **result}
        return _call(run)

    @mcp.tool()
    def quicksight_search(resource_type: str, name_contains: str, limit: int = 50) -> str:
        """Busca por nombre data_source, data_set, analysis o dashboard, sin el tope de los listados."""
        def run() -> Any:
            kinds = {"data_source": ("list_data_sources", "DataSources", "DataSourceId"),
                     "data_set": ("list_data_sets", "DataSetSummaries", "DataSetId"),
                     "analysis": ("list_analyses", "AnalysisSummaryList", "AnalysisId"),
                     "dashboard": ("list_dashboards", "DashboardSummaryList", "DashboardId")}
            if resource_type not in kinds:
                raise ValueError(f"resource_type debe ser uno de {sorted(kinds)}.")
            operation, key, id_key = kinds[resource_type]
            found: list[Any] = []
            wanted, account = name_contains.lower(), qs._account()
            for page in qs._client("quicksight").get_paginator(operation).paginate(AwsAccountId=account):
                found += [{"id": i[id_key], "arn": i["Arn"], "name": i.get("Name"), "type": i.get("Type")}
                          for i in page.get(key, []) if wanted in (i.get("Name") or "").lower()]
                if len(found) >= limit:
                    break
            return found[:limit]
        return _call(run)

    @mcp.tool()
    def quicksight_save_sql_data_set(data_set_id: str, name: str, data_source_arn: str, sql: str,
                                     database: str = "", import_mode: str = "SPICE", dry_run: bool = True,
                                     allow_replace: bool = False) -> str:
        """Paso 2. Planifica, crea o actualiza un dataset a partir de una consulta SQL.

        Las columnas se deducen de la consulta. SPICE se carga solo al guardar. Actualizar uno
        existente requiere allow_replace=true y conserva su seguridad por filas y carpetas.
        """
        def run() -> Any:
            review, account = _review(sql, database), qs._account()
            existing = _find("describe_data_set", "DataSet", AwsAccountId=account,
                             DataSetId=qs._id(data_set_id, "data_set_id"))
            request = _sql_dataset_request(account, data_set_id, name, data_source_arn, review["sql"],
                                           review["columns"], import_mode, existing)
            plan = _plan("QuickSight", "UpdateDataSet" if existing else "CreateDataSet",
                         {"data_set_id": data_set_id, "name": name, "import_mode": request["ImportMode"],
                          "columns": review["columns"], "warnings": review["warnings"],
                          "replaces_existing": bool(existing)}, dry_run)
            if plan:
                return plan
            if existing and not allow_replace:
                raise ValueError("El dataset ya existe; usa allow_replace=true para reemplazar su consulta.")
            return _save_dataset(request, existing)
        return _call(run)

    @mcp.tool()
    def quicksight_schedule_refresh(data_set_id: str, time_of_day: str = "06:00", timezone: str = "America/Panama",
                                    interval: str = "DAILY", dry_run: bool = True) -> str:
        """Paso 3. Planifica o programa el refresco SPICE completo (DAILY, WEEKLY los lunes o MONTHLY el día 1)."""
        def run() -> Any:
            every = interval.upper()
            if every not in ("DAILY", "WEEKLY", "MONTHLY"):
                raise ValueError("interval debe ser DAILY, WEEKLY o MONTHLY.")
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", time_of_day):
                raise ValueError("time_of_day debe tener formato HH:MM.")
            schedule: dict[str, Any] = {"ScheduleId": f"mcp-{every.lower()}", "RefreshType": "FULL_REFRESH",
                "ScheduleFrequency": {"Interval": every, "Timezone": timezone, "TimeOfTheDay": time_of_day}}
            if every == "WEEKLY":
                schedule["ScheduleFrequency"]["RefreshOnDay"] = {"DayOfWeek": "MONDAY"}
            elif every == "MONTHLY":
                schedule["ScheduleFrequency"]["RefreshOnDay"] = {"DayOfMonth": "1"}
            request = {"AwsAccountId": qs._account(), "DataSetId": qs._id(data_set_id, "data_set_id")}
            qs._validate("CreateRefreshSchedule", {**request, "Schedule": schedule})
            existing = [] if _find("describe_data_set", "DataSet", **request) is None else qs._client(
                "quicksight").list_refresh_schedules(**request).get("RefreshSchedules", [])
            plan = _plan("QuickSight", "CreateRefreshSchedule", {"data_set_id": data_set_id, "schedule": schedule,
                         "existing_schedules": [c.get("ScheduleFrequency") for c in existing]}, dry_run)
            if plan:
                return plan
            return qs._asset_response(qs._client("quicksight").create_refresh_schedule(**request, Schedule=schedule))
        return _call(run)

    @mcp.tool()
    def quicksight_build_dashboard_definition(data_set_id: str, visuals: list[dict[str, Any]],
                                              filters: list[dict[str, Any]] | None = None,
                                              sheet_name: str = "Resumen") -> str:
        """Genera la Definition de una hoja con KPIs, gráficos, tablas y filtros ya colocados.

        visuals: {"type": "kpi", "value": col, "agg": "SUM"}
                 {"type": "bar|line|pie", "category": col, "value": col, "agg": ..., "color": col,
                  "granularity": "MONTH", "limit": 10, "orientation": "HORIZONTAL"}
                 {"type": "table", "columns": [col], "values": [{"column": col, "agg": "SUM"}]}
                 {"type": "map", "latitude": col, "longitude": col, "value": col, "color": col,
                  "style": "POINT|CLUSTER|HEATMAP"}
                 todos admiten "title". agg: SUM, AVG, MIN, MAX, COUNT, DISTINCT_COUNT.
        filters: {"column": col_fecha, "last": 6, "unit": "MONTH"} o {"column": col_texto}.
        """
        def run() -> Any:
            account = qs._account()
            data = qs._client("quicksight").describe_data_set(
                AwsAccountId=account, DataSetId=qs._id(data_set_id, "data_set_id"))["DataSet"]
            definition = _build_definition(data["Arn"], data.get("OutputColumns", []), visuals, filters, sheet_name)
            qs._validate("CreateDashboard", {"AwsAccountId": account, "DashboardId": "validation",
                                             "Name": "validation", "Definition": definition})
            return {"definition": definition}
        return _call(run)

    @mcp.tool()
    def quicksight_dashboard_from_sql(dashboard_id: str, name: str, sql: str, data_source_arn: str,
                                      visuals: list[dict[str, Any]], filters: list[dict[str, Any]] | None = None,
                                      database: str = "", data_set_id: str = "", import_mode: str = "SPICE",
                                      sheet_name: str = "Resumen", dry_run: bool = True,
                                      allow_replace: bool = False, timeout_seconds: int = 50) -> str:
        """Todo el flujo: revisa la consulta, guarda el dataset, carga SPICE y crea el dashboard.

        Primero con dry_run=true para ver el plan. Si responde status=loading, repite la misma llamada:
        continúa donde quedó. Un dashboard nuevo queda visible solo para ti; si ya existía se crea una
        versión sin publicar, que se publica con quicksight_publish_dashboard_version. visuals y
        filters: ver quicksight_build_dashboard_definition. Reemplazar requiere allow_replace=true.
        """
        def run() -> Any:
            client, account = qs._client("quicksight"), qs._account()
            dataset_id = qs._id(data_set_id or dashboard_id, "data_set_id")
            qs._id(dashboard_id, "dashboard_id")
            review = _review(sql, database)
            dataset = _find("describe_data_set", "DataSet", AwsAccountId=account, DataSetId=dataset_id)
            dashboard = _find("describe_dashboard", "Dashboard", AwsAccountId=account, DashboardId=dashboard_id)
            request = _sql_dataset_request(account, dataset_id, dataset["Name"] if dataset else name,
                                           data_source_arn, review["sql"], review["columns"], import_mode, dataset,
                                           _geo_columns(visuals))
            unchanged = _same_dataset(dataset, request)
            region = client.meta.region_name
            arn = dataset["Arn"] if dataset else f"arn:aws:quicksight:{region}:{account}:dataset/{dataset_id}"
            # An unchanged dataset may carry calculated fields, so its own columns are the reference.
            columns = dataset["OutputColumns"] if dataset and unchanged else review["columns"]
            definition = _build_definition(arn, columns, visuals, filters, sheet_name)
            target = {"AwsAccountId": account, "DashboardId": dashboard_id, "Name": name, "Definition": definition}
            qs._validate("UpdateDashboard" if dashboard else "CreateDashboard", target)
            plan = _plan("QuickSight", "DashboardFromSql", {
                "data_set": {"id": dataset_id, "action": "sin cambios" if unchanged else
                             "reemplazar consulta" if dataset else "crear", "columns": review["columns"]},
                "dashboard": {"id": dashboard_id, "visuals": len(visuals), "action":
                              "nueva versión sin publicar" if dashboard else "crear, visible solo para ti"},
                "tables": review["tables"], "warnings": review["warnings"]}, dry_run)
            if plan:
                return plan
            if ((dataset and not unchanged) or dashboard) and not allow_replace:
                raise ValueError("El dataset o el dashboard ya existe; revisa el plan y usa allow_replace=true.")
            deadline = time.monotonic() + min(max(timeout_seconds, 5), 600)
            saved = {} if unchanged else _save_dataset(request, dataset)
            loaded = qs._wait_data_set(client, {"AwsAccountId": account, "DataSetId": dataset_id}, deadline,
                                       saved.get("IngestionId", ""))
            if loaded["status"] in ("FAILED", "CANCELLED"):
                return {**loaded, "status": "error", "step": "carga SPICE"}
            if loaded["status"] not in ("COMPLETED", "AVAILABLE"):
                return {"status": "loading", "data_set_id": dataset_id,
                        "next_step": "SPICE sigue cargando; repite la misma llamada."}
            if dashboard:
                response = client.update_dashboard(**target)
            else:
                response = client.create_dashboard(**target, Permissions=qs._owner_permissions("dashboard"))
            version = int(response["VersionArn"].rsplit("/", 1)[1])
            limit = time.monotonic() + 60
            while True:
                state = client.describe_dashboard(AwsAccountId=account, DashboardId=dashboard_id,
                                                  VersionNumber=version)["Dashboard"]["Version"]
                if not state["Status"].endswith("IN_PROGRESS") or time.monotonic() >= limit:
                    break
                time.sleep(2)
            ok = state["Status"].endswith("SUCCESSFUL")
            return {"status": "ok" if ok else "error", "dashboard_status": state["Status"],
                    "errors": state.get("Errors", []), "version_number": version, "rows": loaded.get("rows"),
                    "published": ok and not dashboard,
                    "url": f"https://{region}.quicksight.aws.amazon.com/sn/dashboards/{dashboard_id}",
                    "next_step": "Corrige los errores y repite con allow_replace=true." if not ok else
                                 f"Revisa y publica la versión {version}." if dashboard else
                                 "Compártelo con quicksight_grant_dashboard_read cuando esté revisado."}
        return _call(run)
