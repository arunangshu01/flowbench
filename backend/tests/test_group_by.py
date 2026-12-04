"""group_by op, CSV uploads, and the run quality score."""

import pytest

from app.core import PipelineConfig, PipelineInvalid, run_pipeline
from app.core.planner import plan_pipeline
from app.settings import API_COMMON_PREFIX as P
from tests.conftest import run_body, stage


def cfg(stages, dataset_id="iot-sensors"):
    return PipelineConfig(dataset_id=dataset_id, stages=stages)


def errors(plan, i):
    return [x["message"] for x in plan["stages"][i]["issues"] if x["level"] == "error"]


# ---- planner ---------------------------------------------------------------

def test_group_by_param_errors():
    too_many = plan_pipeline("iot-sensors", [
        stage("transform", "group_by", by=["site", "device_id", "reading_id"], op="count")])
    assert any("at most 2" in m for m in errors(too_many, 0))

    no_field = plan_pipeline("iot-sensors", [
        stage("transform", "group_by", by=["site"], op="sum")])
    assert any("needs a 'field'" in m for m in errors(no_field, 0))

    missing = plan_pipeline("iot-sensors", [
        stage("transform", "group_by", by=["site"], op="avg", field="nope")])
    assert any("does not exist" in m for m in errors(missing, 0))


def test_group_by_schema():
    plan = plan_pipeline("iot-sensors", [
        stage("transform", "group_by", by=["site"], op="avg", field="temperature_c")])
    assert plan["valid"]
    out = {f["name"]: f["type"] for f in plan["output_schema"]}
    assert out == {"site": "string", "avg_temperature_c": "float"}

    plan = plan_pipeline("iot-sensors", [
        stage("transform", "group_by", by=["site", "device_id"], op="count", **{"as": "n"})])
    out = {f["name"]: f["type"] for f in plan["output_schema"]}
    assert out == {"site": "string", "device_id": "string", "n": "integer"}

    # a group_by output feeds later stages like any other table
    plan = plan_pipeline("iot-sensors", [
        stage("transform", "group_by", by=["site"], op="count"),
        stage("transform", "filter", field="count", op="gt", value=100),
    ])
    assert plan["valid"]


def test_group_by_non_numeric_warns():
    plan = plan_pipeline("iot-sensors", [
        stage("transform", "group_by", by=["device_id"], op="sum", field="site")])
    assert plan["valid"]
    msgs = [i["message"] for i in plan["stages"][0]["issues"] if i["level"] == "warning"]
    assert any("non-numeric" in m for m in msgs)


# ---- engine ------------------------------------------------------------------

def test_group_by_count():
    report = run_pipeline(cfg([
        stage("transform", "group_by", by=["site"], op="count")]))
    s = report["stages"][1]
    assert s["rows_in"] == 2000 and s["rows_out"] == 4 and s["rejected"] == 0
    # collapsed rows are counted as filtered: in = out + rejected + filtered
    assert s["rows_in"] == s["rows_out"] + s["rejected"] + s["filtered"]
    out = {r["site"]: r["count"] for r in report["output"]["sample"]}
    assert set(out) == {"plant-north", "plant-south", "warehouse-east", "warehouse-west"}
    assert sum(out.values()) == 2000
    assert all("_rid" not in r for r in report["output"]["sample"])


def test_group_by_aggregates():
    report = run_pipeline(cfg([
        stage("transform", "group_by", by=["device_id"], op="avg",
              field="temperature_c", **{"as": "mean_temp"})]))
    rows = {r["device_id"]: r["mean_temp"] for r in report["output"]["sample"]}
    assert len(rows) == 8
    assert all(10 < v < 35 for v in rows.values())  # N(22, 4)

    report = run_pipeline(cfg([
        stage("transform", "group_by", by=["site"], op="min", field="battery_pct")]))
    assert all(r["min_battery_pct"] >= 0 for r in report["output"]["sample"])


def test_group_by_rejects_non_numeric():
    report = run_pipeline(cfg([
        stage("transform", "group_by", by=["site"], op="sum", field="temperature_c")],
        dataset_id="iot-sensors-faulty"))
    s = report["stages"][1]
    assert s["rejected"] > 0  # 'hot' strings in the faulty dataset
    assert s["rows_in"] == s["rows_out"] + s["rejected"] + s["filtered"]


def test_group_by_two_keys_and_downstream():
    report = run_pipeline(cfg([
        stage("transform", "group_by", by=["site", "device_id"], op="max", field="humidity_pct"),
        stage("transform", "filter", field="max_humidity_pct", op="gte", value=50),
    ]))
    assert report["rows_out"] > 0
    assert [f["name"] for f in report["output_schema"]] == [
        "site", "device_id", "max_humidity_pct"]


# ---- quality score ------------------------------------------------------------

def test_quality_score_perfect_run():
    report = run_pipeline(cfg([], dataset_id="iot-sensors"))
    q = report["quality"]
    assert q["score"] == 100.0 and q["pass_rate"] == 1.0 and q["completeness"] == 1.0
    assert q["formula"]


def test_quality_score_faulty_run():
    report = run_pipeline(cfg([
        stage("validator", "not_null", fields=["temperature_c"]),
    ], dataset_id="iot-sensors-faulty"))
    q = report["quality"]
    rejected = [e for s in report["stages"] for e in s["errors"]]
    assert rejected and q["rejected_pct"] > 0
    # rejections lower pass_rate -> lower score; no invented inputs
    assert q["pass_rate"] == 1 - report["rejected_total"] / report["rows_in"]
    assert q["score"] == round(100 * q["pass_rate"] * q["completeness"], 1)


def test_quality_group_by_not_penalized():
    # collapsed groups count as filtered, which is intent, not bad data
    report = run_pipeline(cfg([
        stage("transform", "group_by", by=["site"], op="count")]))
    assert report["quality"]["score"] == 100.0


# ---- uploads ------------------------------------------------------------------

CSV = "id,city,temp\n1,BOM,30.5\n2,DEL,27.1\n3,DEL,\n"


def test_upload_run_and_unlisted(client):
    r = client.post(f"{P}/datasets/upload?name=mini.csv", content=CSV,
                    headers={"Content-Type": "text/csv"})
    assert r.status_code == 201
    ds = r.json()["dataset"]
    assert ds["id"].startswith("upload-") and ds["row_count"] == 3
    assert {f["name"]: f["type"] for f in ds["schema"]} == {
        "id": "integer", "city": "string", "temp": "float"}
    # unlisted
    assert ds["id"] not in {d["id"] for d in client.get(f"{P}/datasets").json()}
    # same validation + execution path as seeded datasets
    run = client.post(f"{P}/runs", json=run_body(ds["id"], [
        stage("transform", "group_by", by=["city"], op="count"),
    ]))
    assert run.status_code == 201
    out = {row["city"]: row["count"] for row in run.json()["output"]["sample"]}
    assert out == {"BOM": 1, "DEL": 2}
    # sample/preview resolves through get_dataset too
    assert client.get(f"{P}/datasets/{ds['id']}/sample?n=2").json()["rows"][0]["city"] == "BOM"


def test_upload_bounds(client):
    big = "a\n" + "x\n" * 2100
    r = client.post(f"{P}/datasets/upload", content=big,
                    headers={"Content-Type": "text/csv"})
    assert r.status_code == 422 and "too many rows" in r.json()["detail"]

    wide = ",".join(f"c{i}" for i in range(60)) + "\n" + ",".join("1" for _ in range(60))
    r = client.post(f"{P}/datasets/upload", content=wide,
                    headers={"Content-Type": "text/csv"})
    assert r.status_code == 422 and "too many columns" in r.json()["detail"]

    r = client.post(f"{P}/datasets/upload", content="x" * (200 * 1024 + 1),
                    headers={"Content-Type": "text/csv"})
    assert r.status_code == 413

    r = client.post(f"{P}/datasets/upload", content=b"\xff\xfe\x00bad",
                    headers={"Content-Type": "text/csv"})
    assert r.status_code == 422

    r = client.post(f"{P}/datasets/upload", content="a,b\n1\n",  # short row padded
                    headers={"Content-Type": "text/csv"})
    assert r.status_code == 201


def test_upload_expires():
    import app.datasets as ds_mod
    ds = ds_mod.store_upload("a\n1\n", "t.csv")
    assert ds_mod.get_dataset(ds.id) is ds
    ds_mod._uploads[ds.id][0] = 0  # force expiry
    assert ds_mod.get_dataset(ds.id) is None
