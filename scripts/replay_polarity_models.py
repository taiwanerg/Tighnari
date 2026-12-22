"""Offline shadow inference on 100 Hz P windows exported by export_focal_windows.py.

Requires seispolarity 0.1.4 and local ROSS_GLOBAL and DITING_GLOBAL weights.
Model agreement is for human review only. Never update picks or vote in selection.
"""

import argparse
from collections import Counter
import json
from pathlib import Path

import numpy as np


def prepare(row):
    # Preserve native bandwidth and onset timing. The export starts 3 s before P.
    if row["rate"] != 100:
        return None
    trace = np.asarray(row["z"], dtype=np.float32)
    if trace.shape != (500,) or not np.isfinite(trace).all():
        return None
    arrays = []
    for width in (400, 128):
        z = trace[300 - width // 2 : 300 + width // 2]
        z = z - z.mean()
        peak = abs(z).max()
        if peak == 0:
            return None
        z /= peak
        arrays.append(z[None] if width == 400 else np.stack([z, np.sign(np.diff(z, prepend=z[0]))]))
    return arrays


def consensus(scores, threshold):
    # Three-class output, including unresolved. Require reversal when the trace is negated.
    labels = scores.argmax(axis=-1)
    label = labels[0, 0]
    if label == 2 or not np.isfinite(scores).all() or scores.max(axis=-1).min() < threshold:
        return None
    if (labels[:, 0] == label).all() and (labels[:, 1] == 1 - label).all():
        return 1 if label == 0 else -1
    return None


def infer(samples, directory):
    import torch
    from seispolarity.models import DitingMotion, SCSN

    outputs = []
    with torch.inference_mode():
        for i, (model, filename) in enumerate(
            ((SCSN(), "ROSS_GLOBAL.pth"), (DitingMotion(), "DITING_GLOBAL.pth"))
        ):
            weights = torch.load(directory / filename, map_location="cpu", weights_only=True)
            model.load_state_dict(weights, strict=True)
            model.eval()
            x = torch.from_numpy(np.stack([s[i] for s in samples]))
            batches = []
            for batch in x.split(64):
                logits = model(torch.cat([batch, -batch]))
                if i == 1:
                    logits = logits[3]
                batches.append(torch.stack(logits.softmax(-1).chunk(2), dim=1).numpy())
            outputs.append(np.concatenate(batches))
    return np.stack(outputs, axis=1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("windows", type=Path)
    parser.add_argument("weights", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--threshold", type=float, default=0.90)
    args = parser.parse_args()
    if not 0.5 < args.threshold <= 1:
        parser.error("threshold must exceed 0.5 and be at most 1")
    samples, records = [], []
    summary = Counter()
    for line in args.windows.read_text().splitlines():
        event = json.loads(line)
        for row in event["windows"]:
            summary["windows"] += 1
            data = prepare(row)
            if data is None:
                continue
            samples.append(data)
            records.append(dict(event=event["id"], station=row["id"], existing=row["polarity"]))
    summary["eligible"] = len(records)
    if records:
        for row, scores in zip(records, infer(samples, args.weights)):
            label = consensus(scores, args.threshold)
            row.update(proposed=label, scores=scores.tolist())
            if row["existing"]:
                summary["existing"] += 1
            if label:
                if not row["existing"]:
                    summary["review_only"] += 1
                else:
                    summary["agrees" if row["existing"] == label else "disagrees"] += 1
    with args.output.open("x") as stream:
        json.dump(
            dict(threshold=args.threshold, summary=summary, records=records),
            stream,
            allow_nan=False,
        )
    print(dict(summary))


if __name__ == "__main__":
    main()
