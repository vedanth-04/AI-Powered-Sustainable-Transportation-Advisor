"""Publish the saved Phase 3 drift replay to the local MLflow Tracking UI."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Iterable
import csv
from datetime import datetime
from hashlib import sha256
from html import escape
from io import StringIO
import json
from math import ceil, floor, log10
from pathlib import Path

from matplotlib import rc_context
from matplotlib.figure import Figure
from mlflow import MlflowClient
from mlflow.entities import Metric, Run

from src.features.label_generation import IST_OFFSET
from src.versioning.mlflow_sync import tracking_uri

ROOT = Path(__file__).resolve().parents[1]
EXPERIMENT = "BusTravelTime-Phase3-Drift"
REPORT_FILES = ("summary.json", "alerts.json", "windows.csv", "feature_drift.csv", "cusum.csv")
CHART_LAYOUT = "5"
CHART_ARTIFACT = "charts/drift.html"
DATA_DRIFT_METRIC = "Data drift - Features above alert limit"
MODEL_DRIFT_METRIC = "Model drift - CUSUM statistic"
THRESHOLD_TAG = "drift.reference_threshold"
STATUS_COLORS = {"OK": "#23784c", "WARN": "#995a09", "ALERT": "#b82f3a"}
CHART_GUIDE = (
    "**Charts** compares the number of input features at ALERT and the raw all-segments CUSUM score. "
    "The red reference trace shows the calibrated alarm threshold.\n\n"
    "The detailed chart in **Artifacts > charts > drift.html** marks the first crossing and lets you switch detectors."
)


def read_rows(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def log_comparison_metrics(client: MlflowClient, run_id: str, folder: Path) -> None:
    feature_alerts = Counter()
    for row in read_rows(folder / "feature_drift.csv"):
        feature_alerts[row["window"]] += row["status"] == "ALERT"

    metrics = []
    for step, row in enumerate(read_rows(folder / "windows.csv"), start=1):
        if row["window"] in feature_alerts:
            timestamp = round(float(row["window_end"]) * 1000)
            metrics.append(Metric(DATA_DRIFT_METRIC, float(feature_alerts[row["window"]]), timestamp, step))
    for row in read_rows(folder / "cusum.csv"):
        timestamp = round(float(row["label_at"]) * 1000)
        step = int(row["label_order"]) + 1
        metrics.append(Metric(MODEL_DRIFT_METRIC, float(row["cusum_all"]), timestamp, step))
    for start in range(0, len(metrics), 1000):
        client.log_batch(run_id, metrics=metrics[start:start + 1000])


def log_threshold_references(client: MlflowClient, experiment_id: str, replay_hash: str,
                             monitoring: Path, scenarios: Iterable[str], previous_runs: list[Run]) -> dict[str, str]:
    # MLflow overlays runs that log the same metric. A calibration-only run supplies the reference line.
    references = {
        run.data.tags[THRESHOLD_TAG]: run.info.run_id for run in previous_runs
        if run.info.status == "FINISHED" and run.data.tags.get("drift.chart_layout") == CHART_LAYOUT
        and THRESHOLD_TAG in run.data.tags
    }
    spans = {}
    for scenario in scenarios:
        rows = read_rows(monitoring / scenario / "cusum.csv")
        if not rows:
            continue
        threshold = float(rows[0]["threshold_all"])
        first = round(float(rows[0]["label_at"]) * 1000)
        last = round(float(rows[-1]["label_at"]) * 1000)
        end_step = max(2, int(rows[-1]["label_order"]) + 1)
        old_first, old_last, old_end_step = spans.get(threshold, (first, last, end_step))
        spans[threshold] = (min(first, old_first), max(last, old_last), max(end_step, old_end_step))

    for threshold, (first, last, end_step) in spans.items():
        if str(threshold) in references:
            continue
        run = client.create_run(experiment_id, run_name=f"Alarm threshold ({threshold:.2f})", tags={
            THRESHOLD_TAG: str(threshold), "drift.replay_sha256": replay_hash, "drift.chart_layout": CHART_LAYOUT,
            "mlflow.runColor": "#c42838", "mlflow.note.content": "Calibrated all-segments CUSUM alarm threshold.",
        })
        run_id = run.info.run_id
        try:
            client.log_batch(run_id, metrics=[Metric(MODEL_DRIFT_METRIC, threshold, first, 1),
                                              Metric(MODEL_DRIFT_METRIC, threshold, last, end_step)])
        except Exception:
            client.set_terminated(run_id, status="FAILED")
            raise
        client.set_terminated(run_id)
        references[str(threshold)] = run_id
    return references


def cusum_chart(rows: list[dict], segment: str | None, alarm: dict | None) -> str:
    left, right, top, bottom = 63, 743, 26, 258
    suffix = "segment" if segment else "all"
    scores = [float(row[f"cusum_{suffix}"]) for row in rows]
    threshold = float(rows[0][f"threshold_{suffix}"])
    peak = max(threshold * 1.25, max(scores), 1)
    magnitude = 10 ** floor(log10(peak / 4))
    interval = next(magnitude * n for n in (1, 2, 5, 10) if magnitude * n >= peak / 4)
    intervals = ceil(peak / interval)
    dx = (right - left) / max(len(rows) - 1, 1)

    def y(value: float) -> float:
        return bottom - value * (bottom - top) / (intervals * interval)

    points = [(left + i * dx, y(score)) for i, score in enumerate(scores)]
    coordinates = ' '.join(f'{x:.2f},{py:.2f}' for x, py in points)
    markup = ['<svg class="cusum" viewBox="0 0 760 312" role="group" aria-label="CUSUM statistic and alarm threshold">']
    for index in range(intervals + 1):
        value = index * interval
        py = y(value)
        markup.append(f'<line class="grid" x1="{left}" x2="{right}" y1="{py}" y2="{py}"/>'
                      f'<text text-anchor="end" x="{left - 9}" y="{py + 5}">{value:g}</text>')
    label_interval = ceil(len(rows) / 25) * 5 if len(rows) >= 10 else 1
    for label in range(label_interval, len(rows) + 1, label_interval):
        markup.append(f'<text text-anchor="middle" x="{points[label - 1][0]:.2f}" y="280">{label}</text>')
    markup.extend((
        '<text text-anchor="middle" x="403" y="304">Labels received by this detector</text>',
        '<text text-anchor="middle" transform="translate(18 145) rotate(-90)">CUSUM statistic</text>',
        f'<polygon class="area" points="{points[0][0]},{bottom} {coordinates} {points[-1][0]},{bottom}"/>',
        f'<polyline class="score" points="{coordinates}"/>',
        f'<line class="threshold" x1="{left}" x2="{right}" y1="{y(threshold):.2f}" y2="{y(threshold):.2f}"/>',
        f'<text class="alarm" x="{left + 7}" y="{y(threshold) - 7:.2f}">Alarm threshold {threshold:.1f}</text>',
    ))

    caption = "No alarm."
    if alarm:
        index = next(i for i, row in enumerate(rows) if int(row["label_order"]) == alarm["label_order"])
        ax, ay = points[index]
        align_right = ax > (left + right) / 2
        label_x, anchor = (ax - 12, 'end') if align_right else (ax + 12, 'start')
        alarm_time = datetime.fromisoformat(alarm["detected_at_ist"]).strftime("%d %b %H:%M")
        markup.append(f'<circle class="alarm" cx="{ax:.2f}" cy="{ay:.2f}" r="6"/>'
                      f'<text class="alarm" text-anchor="{anchor}" x="{label_x:.2f}" y="{ay - 11:.2f}">'
                      f'ALARM · {alarm_time}</text>')
        caption = f"First alarm on {alarm_time} IST after {index + 1} labels."

    for index, (row, (px, py)) in enumerate(zip(rows, points), start=1):
        start, end = max(left, px - dx / 2), min(right, px + dx / 2)
        observed = datetime.fromtimestamp(float(row["label_at"]), IST_OFFSET).strftime("%d %b %H:%M")
        detail = f"Label {index} · {observed} IST · CUSUM {scores[index - 1]:.2f} · Alarm threshold {threshold:.2f}"
        markup.append(f'<g class="sample"><rect x="{start:.2f}" y="{top}" width="{end - start:.2f}" '
                      f'height="{bottom - top}"><title>{detail}</title></rect>'
                      f'<circle cx="{px:.2f}" cy="{py:.2f}" r="4"/></g>')
    markup.append(f'</svg><p class="chart-caption">{caption}</p>')
    return ''.join(markup)


def input_drift_figure(rows: list[dict]) -> Figure:
    figure = Figure(figsize=(7.2, 4.4), layout="constrained")
    axis = figure.subplots()
    ordered = sorted(rows, key=lambda row: float(row["psi"]), reverse=True)
    scores = [float(row["psi"]) for row in ordered]
    thresholds = [float(row["alert_threshold"]) for row in ordered]
    statuses = [row["status"] for row in ordered]
    positions = list(range(len(ordered)))
    axis.barh(positions, scores, height=0.5, color=[STATUS_COLORS[status] for status in statuses])
    axis.vlines(thresholds, [position - 0.33 for position in positions],
                [position + 0.33 for position in positions], color="#b82f3a", linewidth=2, label="Alert threshold")
    for position, score, threshold, status in zip(positions, scores, thresholds, statuses):
        axis.annotate(status, (max(score, threshold), position), xytext=(8, 0), textcoords="offset points",
                      va="center", color=STATUS_COLORS[status], fontweight="bold")
    axis.set(yticks=positions, yticklabels=[row["feature"].replace("_", " ") for row in ordered],
             xlabel="Population Stability Index (PSI)", xlim=(0, 1.22 * max(*scores, *thresholds, 0.1)))
    axis.invert_yaxis()
    axis.grid(axis="x", alpha=0.2)
    axis.set_axisbelow(True)
    axis.legend(loc="lower right")
    return figure


def figure_markup(figure: Figure) -> str:
    with StringIO() as buffer, rc_context({"svg.fonttype": "none"}):
        figure.savefig(buffer, format="svg")
        return '<svg' + buffer.getvalue().split('<svg', 1)[1]


def chart_panel(title: str, selection: str, charts: list[tuple[str, str]]) -> str:
    if not charts:
        return f"<section><h2>{title}</h2><p>No data was evaluated.</p></section>"

    options, plots = [], []
    for index, (label, plot) in enumerate(charts):
        options.append(f'<option value="{index}">{escape(label)}</option>')
        hidden = " hidden" if index else ""
        plots.append(f'<div data-chart{hidden} aria-label="{escape(title + " for " + label)}">{plot}</div>')

    return (f'<section><h2>{title}</h2><label>{selection} <select>{"".join(options)}</select></label>'
            f'{"".join(plots)}</section>')


def log_drift_charts(client: MlflowClient, run_id: str, folder: Path, alarms: list[dict]) -> None:
    cusum_rows = read_rows(folder / "cusum.csv")
    by_segment, by_window = defaultdict(list), defaultdict(list)
    for row in cusum_rows:
        by_segment[row["segment_id"]].append(row)
    for row in read_rows(folder / "feature_drift.csv"):
        by_window[row["window"]].append(row)

    alarms_by_detector = {alarm["detector"]: alarm for alarm in alarms}
    model_charts = []
    if cusum_rows:
        all_segments = cusum_chart(cusum_rows, None, alarms_by_detector.get("all_segments"))
        model_charts.append(("All segments", all_segments))
    for segment, rows in sorted(by_segment.items()):
        model_charts.append((segment, cusum_chart(rows, segment, alarms_by_detector.get(segment))))
    data_charts = [
        (window.replace("_", " "), figure_markup(input_drift_figure(rows)))
        for window, rows in reversed(by_window.items())
    ]

    model_panel = chart_panel("Sequential performance detector (CUSUM)", "Detector", model_charts)
    data_panel = chart_panel("Input drift by feature", "Time window", data_charts)
    document = f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Data and model drift</title>
<style>
  body {{ margin: 16px; color: #162133; background: #f4f6f9; font: 15px system-ui, sans-serif; }}
  main {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 460px), 1fr)); gap: 16px; }}
  section {{ background: white; border: 1px solid #dfe4ec; border-radius: 8px; padding: 16px; }}
  h2 {{ margin: 0 0 12px; font-size: 17px; }}
  select {{ font: inherit; max-width: 100%; margin-bottom: 12px; }}
  svg {{ display: block; width: 100%; height: auto; }}
  .cusum {{ background: #131a29; color: #a5b0c5; border-radius: 6px; }}
  .cusum text {{ fill: currentColor; font: 14px system-ui, sans-serif; }}
  .cusum .grid {{ stroke: #303a4d; }}
  .cusum .area {{ fill: #428ee9; opacity: 0.12; }}
  .cusum .score {{ stroke: #428ee9; stroke-width: 2.5; fill: none; }}
  .cusum .threshold {{ stroke: #ff565b; stroke-dasharray: 8 5; stroke-width: 1.7; }}
  .cusum .alarm {{ fill: #ff565b; font-weight: 700; }}
  .cusum .sample rect {{ fill: transparent; }}
  .cusum .sample circle {{ fill: #9bcbff; visibility: hidden; pointer-events: none; }}
  .cusum .sample:hover circle {{ visibility: visible; }}
  .chart-caption {{ margin: 8px 0 0; color: #4c5a70; }}
</style>
<main>{model_panel}{data_panel}</main>
<script>
  for (const select of document.querySelectorAll('select')) {{
    const plots = select.closest('section').querySelectorAll('[data-chart]');
    select.addEventListener('change', () => {{
      plots.forEach((plot, index) => {{ plot.hidden = index !== select.selectedIndex; }});
    }});
  }}
</script>
</html>"""
    client.log_text(run_id, document, CHART_ARTIFACT)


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
    previous_runs = client.search_runs(
        [experiment_id], filter_string=f"tags.`drift.replay_sha256` = '{replay_hash}'"
    )
    runs = {
        run.data.tags["drift.scenario"]: run.info.run_id for run in previous_runs
        if run.info.status == "FINISHED" and run.data.tags.get("drift.chart_layout") == CHART_LAYOUT
        and "drift.scenario" in run.data.tags
    }
    for scenario, summary in report["scenarios"].items():
        if scenario in runs:
            continue
        folder = monitoring / scenario
        run = client.create_run(experiment_id, run_name=summary["title"], tags={
            "drift.scenario": scenario, "drift.replay_sha256": replay_hash, "drift.kind": report["kind"],
            "drift.chart_layout": CHART_LAYOUT,
            "drift.model_version": str(model["version"]), "drift.model_sha256": model["sha256"],
            "mlflow.note.content": f"{summary['description']}\n\n{report['note']}\n\n{CHART_GUIDE}",
        })
        run_id = run.info.run_id
        try:
            log_comparison_metrics(client, run_id, folder)
            log_drift_charts(client, run_id, folder, summary["cusum_alarms"])
            for name in REPORT_FILES:
                client.log_artifact(run_id, str(folder / name))
            client.log_dict(run_id, {k: report[k] for k in ("kind", "model", "inputs", "reference")}, "replay_metadata.json")
        except Exception:
            client.set_terminated(run_id, status="FAILED")
            raise
        client.set_terminated(run_id)
        runs[scenario] = run_id

    references = log_threshold_references(client, experiment_id, replay_hash, monitoring,
                                           report["scenarios"], previous_runs)

    # Hide superseded runs only after their replacement charts have been published.
    for run in previous_runs:
        replacement = runs.get(run.data.tags.get("drift.scenario")) or references.get(run.data.tags.get(THRESHOLD_TAG))
        if replacement and run.info.status in {"FAILED", "FINISHED"} and run.info.run_id != replacement:
            client.delete_run(run.info.run_id)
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
