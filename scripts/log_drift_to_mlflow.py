"""Publish the saved Phase 3 drift replay to the local MLflow Tracking UI."""

from __future__ import annotations

import argparse
import csv
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path

from mlflow import MlflowClient
from mlflow.entities import Metric

from src.versioning.mlflow_sync import tracking_uri

ROOT = Path(__file__).resolve().parents[1]
EXPERIMENT = "BusTravelTime-Phase3-Drift"
REPORT_FILES = ("summary.json", "alerts.json", "windows.csv", "feature_drift.csv", "cusum.csv")
DETECTORS = ("input_drift", "prediction_drift", "data_quality", "performance")


def read_rows(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def history(folder: Path) -> list[Metric]:
    metrics = []

    def add(row: dict, name: str, timestamp: str, step: int, prefix: str = "") -> None:
        value = row[name]
        if value and row[timestamp] and isfinite(float(value)):
            metrics.append(Metric(f"{prefix}{name}", float(value), round(float(row[timestamp]) * 1000), step))

    windows = read_rows(folder / "windows.csv")
    step_by_window = {row["window"]: step for step, row in enumerate(windows, start=1)}
    for row in windows:
        step = step_by_window[row["window"]]
        for name in ("prediction_psi", "prediction_alert_threshold", "data_quality_problem_rate"):
            add(row, name, "window_end", step)
        for name in ("mae_minutes", "normalized_error", "performance_alert_threshold"):
            add(row, name, "labels_complete_at", step)
    for row in read_rows(folder / "feature_drift.csv"):
        prefix = f"input_{row['feature']}."
        for name in ("psi", "alert_threshold"):
            add(row, name, "detected_at", step_by_window[row["window"]], prefix)
    for row in read_rows(folder / "cusum.csv"):
        step = int(row["label_order"]) + 1
        for name in ("cusum_all", "threshold_all"):
            add(row, name, "label_at", step)
        for name in ("cusum_segment", "threshold_segment"):
            add(row, name, "label_at", step, f"{row['segment_id']}.")
    return metrics


def log_drift(phase3_dir: Path) -> tuple[str, dict[str, str]]:
    monitoring = phase3_dir / "monitoring"
    registry = phase3_dir / "registry"
    db = registry / "mlflow.db"
    if not db.is_file():
        raise FileNotFoundError(f"Phase 3 MLflow database not found at {db}. Run scripts.run_phase3 first.")
    report_bytes = (monitoring / "report.json").read_bytes()
    report = json.loads(report_bytes)
    replay_hash = sha256(report_bytes).hexdigest()
    model = report["model"]
    client = MlflowClient(tracking_uri=tracking_uri(db))
    experiment = client.get_experiment_by_name(EXPERIMENT)
    experiment_id = experiment.experiment_id if experiment else client.create_experiment(
        EXPERIMENT, artifact_location=(registry / "mlflow-artifacts" / "drift").resolve().as_uri()
    )
    runs = {run.data.tags["drift.scenario"]: run.info.run_id for run in client.search_runs(
        [experiment_id], filter_string=f"tags.`drift.replay_sha256` = '{replay_hash}' AND attributes.status = 'FINISHED'"
    )}
    for scenario, summary in report["scenarios"].items():
        if scenario in runs:
            continue
        folder = monitoring / scenario
        series = history(folder)
        counts = {"requests": summary["requests"], "injected_requests": summary["injected_requests"],
                  "windows_with_alerts": summary["windows_with_alerts"], "cusum_alarms": len(summary["cusum_alarms"])}
        counts.update({f"alerts.{name}": summary["alerts_by_type"].get(name, {}).get("ALERT", 0) for name in DETECTORS})
        counts.update({f"delay_minutes.{name}": delay for name, delay in summary["detection_delay_minutes"].items()})
        run = client.create_run(experiment_id, run_name=summary["title"], tags={
            "drift.scenario": scenario, "drift.replay_sha256": replay_hash, "drift.kind": report["kind"],
            "drift.model_version": str(model["version"]), "drift.model_sha256": model["sha256"],
            "mlflow.note.content": f"{summary['description']}\n\n{report['note']}",
        })
        run_id = run.info.run_id
        try:
            for start in range(0, len(series), 1000):
                client.log_batch(run_id, metrics=series[start:start + 1000])
            recent = run.info.start_time
            client.log_batch(run_id, metrics=[Metric(key, value, recent, 0) for key, value in counts.items()])
            for name in REPORT_FILES:
                client.log_artifact(run_id, str(folder / name))
            client.log_dict(run_id, {k: report[k] for k in ("kind", "model", "inputs", "reference")}, "replay_metadata.json")
        except Exception:
            client.set_terminated(run_id, status="FAILED")
            raise
        client.set_terminated(run_id)
        runs[scenario] = run_id
    return experiment_id, runs


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase3-dir", type=Path, default=ROOT / "outputs" / "phase3")
    experiment, runs = log_drift(parser.parse_args().phase3_dir)
    print(f"{EXPERIMENT}: experiment {experiment}")
    for name, run in sorted(runs.items()):
        print(f"{name}: {run}")


if __name__ == "__main__":
    main()
