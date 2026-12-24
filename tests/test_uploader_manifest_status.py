"""The sigmondb.station_status pipeline in pipelines.d/sigmond.toml."""
import sys
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "lib"))
sys.path.insert(0, str(HERE))

from sigmond import uploader_manifest
import render_forms_driver as drv

FEATS = {"sigmondb-tar", "sigmondb-station-status"}


def _coord():
    return drv.coordination("upload")


def test_pipeline_needs_feature():
    assert uploader_manifest.status_pipeline(_coord(), {"sigmondb-tar"}) is None
    assert uploader_manifest.status_pipeline(_coord(), {"sigmondb-station-status"}) is None
    assert uploader_manifest.status_pipeline(_coord(), None) is None


def test_pipeline_shape():
    p = uploader_manifest.status_pipeline(_coord(), FEATS)
    assert p["name"] == "sigmond-sigmondb-status"
    assert p["source"]["table"] == "station_status"
    assert p["source"]["accepted_schema_versions"] == [1]
    assert p["source"]["producer"] == "sigmond"
    assert p["transport"]["tar_tag"] == "chirp-status"
    assert p["transport"]["primary_table_name"] == "sigmondb.station_status"
    assert p["governed"] is False


def test_file_carries_status_pipeline():
    text = uploader_manifest.sigmond_pipeline_file(_coord(), frozenset(FEATS))
    by = {p["name"]: p for p in tomllib.loads(text)["pipeline"]}
    assert by["sigmond-sigmondb-status"]["governed"] is False
    assert "sigmond-sigmondb-drift" not in by  # drift feature word absent


def test_file_without_feature_has_no_status():
    text = uploader_manifest.sigmond_pipeline_file(_coord(), frozenset({"sigmondb-tar"}))
    assert "sigmond-sigmondb-status" not in text
