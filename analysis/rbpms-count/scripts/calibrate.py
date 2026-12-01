"""Trial-image matching and parameter calibration for the RBPMS pipeline.

Lets a user supply:
  1. Unreviewed/raw trial images (``trial_dir``), and
  2. Manually counted counterparts for those same images (``manual_dir``).

The module automatically matches each trial image to its manually counted counterpart,
extracts manual counts (and coordinates when available) through a pluggable extractor registry,
sweeps candidate ``COUNT_SETTINGS`` in a single headless Fiji session, and saves the best
calibrated settings to ``<output>/calibration/calibrated_settings.json`` for counting new
unreviewed images.
"""
from __future__ import annotations

import csv
import itertools
import json
import math
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Sequence

SCRIPTS = Path(__file__).resolve().parent
import rbpms  # noqa: E402
import tiling  # noqa: E402

# Suffixes commonly added when saving a manually annotated copy of an image
_MANUAL_SUFFIX_RE = re.compile(
    r"(?:[_\-\s]+(?:manual|counted|reviewed|annotated|gt|truth|ref|points|pts|rois|roi|count))+$",
    re.IGNORECASE,
)

# Extensions handled by the built-in Fiji annotation extractor
FIJI_MANUAL_EXTS = {".tif", ".tiff", ".roi", ".zip"}

DEFAULT_MIN_CONTRAST_GRID = (1.0, 1.05, 1.10, 1.15, 1.25, 1.35)


# ---------------------------------------------------------------- data models
@dataclass(frozen=True)
class ManualReference:
    """Manual ground truth for one trial image."""
    name: str
    source: str
    format: str
    manual_count: int
    points: tuple[tuple[float, float], ...] = ()
    sample: str = ""
    width_px: int = 0
    height_px: int = 0
    source_kind: str = ""
    problem: str = ""


@dataclass(frozen=True)
class TrialPair:
    """A matched (raw trial image, manual reference) pair."""
    trial: tiling.SourceImage
    manual: ManualReference
    match_rule: str


@dataclass(frozen=True)
class MatchReport:
    """Result of matching trial images against manual references."""
    pairs: tuple[TrialPair, ...] = ()
    unmatched_trials: tuple[tiling.SourceImage, ...] = ()
    unmatched_manual: tuple[ManualReference, ...] = ()
    ambiguous: tuple[dict, ...] = ()


# ---------------------------------------------------------------- matching helpers
def _strip_image_ext(filename: str) -> str:
    lower = filename.lower()
    for multi in (".ome.tif", ".ome.tiff"):
        if lower.endswith(multi):
            return filename[: -len(multi)]
    return Path(filename).stem


def normalize_match_stem(name: str) -> str:
    """Normalize an image filename or stem so raw and manually-counted names align."""
    stem = _strip_image_ext(Path(str(name)).name if ("/" in str(name) or "\\" in str(name) or "." in str(name)) else str(name))
    stem = _MANUAL_SUFFIX_RE.sub("", stem.strip())
    stem = re.sub(r"[\s\-]+", "_", stem).strip("_").lower()
    return stem


def _norm_sample(sample: str) -> str:
    return re.sub(r"[\s\-]+", "_", str(sample or "").strip()).strip("_").lower()


def _trial_keys(img: tiling.SourceImage) -> dict[str, str]:
    s = _norm_sample(img.sample)
    im = normalize_match_stem(img.image)
    fn = normalize_match_stem(Path(img.file).name) if img.file else im
    return {
        "sample_image": f"{s}/{im}" if s else im,
        "sample_underscore_image": f"{s}_{im}" if s and not im.startswith(f"{s}_") else im,
        "image": im,
        "file_stem": fn,
    }


def _manual_keys(ref: ManualReference) -> dict[str, str]:
    s = _norm_sample(ref.sample)
    nm = normalize_match_stem(ref.name)
    return {
        "sample_name": f"{s}/{nm}" if s else nm,
        "name": nm,
    }


def match_trial_pairs(trials: Sequence[tiling.SourceImage],
                      manuals: Sequence[ManualReference]) -> MatchReport:
    """Automatically pair each readable trial image with its manual counterpart.

    Tries (in order):
      1. Exact ``(sample, normalized_stem)`` match when both reside in sample subfolders.
      2. Exact ``normalized_stem`` match across folders.
      3. ``<sample>_<stem>`` match (for example ``1001L/a1.czi`` vs ``1001L_a1_manual.tif``).
    Ambiguous 1-to-many matches are reported in ``MatchReport.ambiguous`` instead of guessing.
    """
    usable_trials = [t for t in trials if not t.problem and t.width_px > 0 and t.height_px > 0]
    usable_manuals = [m for m in manuals if not m.problem]

    by_sample_name: dict[str, list[int]] = {}
    by_name: dict[str, list[int]] = {}
    for idx, m in enumerate(usable_manuals):
        mk = _manual_keys(m)
        if m.sample:
            by_sample_name.setdefault(mk["sample_name"], []).append(idx)
        by_name.setdefault(mk["name"], []).append(idx)

    used_manual: set[int] = set()
    pairs: list[TrialPair] = []
    unmatched_trials: list[tiling.SourceImage] = []
    ambiguous: list[dict] = []

    # Track how many trials map to the same manual candidate before committing
    tentative: list[tuple[tiling.SourceImage, list[int], str]] = []
    for t in usable_trials:
        tk = _trial_keys(t)
        hits: list[int] = []
        rule = ""
        if t.sample and tk["sample_image"] in by_sample_name:
            hits = by_sample_name[tk["sample_image"]]
            rule = "sample+stem"
        elif tk["image"] in by_name:
            hits = by_name[tk["image"]]
            rule = "stem"
        elif tk["file_stem"] in by_name:
            hits = by_name[tk["file_stem"]]
            rule = "file_stem"
        elif tk["sample_underscore_image"] in by_name:
            hits = by_name[tk["sample_underscore_image"]]
            rule = "sample_stem"
        tentative.append((t, hits, rule))

    # Count how many trials claim each manual index so collisions are caught cleanly
    claims: dict[int, int] = {}
    for _, hits, _ in tentative:
        if len(hits) == 1:
            claims[hits[0]] = claims.get(hits[0], 0) + 1

    for t, hits, rule in tentative:
        if not hits:
            unmatched_trials.append(t)
        elif len(hits) > 1:
            ambiguous.append(dict(
                trial=f"{t.sample}/{t.image}" if t.sample else t.image,
                candidates=[usable_manuals[i].source for i in hits],
                reason="multiple manual references match this image",
            ))
        elif claims[hits[0]] > 1:
            ambiguous.append(dict(
                trial=f"{t.sample}/{t.image}" if t.sample else t.image,
                candidates=[usable_manuals[hits[0]].source],
                reason="multiple trial images matched the same manual reference",
            ))
        else:
            m_idx = hits[0]
            used_manual.add(m_idx)
            pairs.append(TrialPair(trial=t, manual=usable_manuals[m_idx], match_rule=rule))

    unmatched_manual = [m for i, m in enumerate(usable_manuals) if i not in used_manual]
    return MatchReport(
        pairs=tuple(pairs),
        unmatched_trials=tuple(unmatched_trials),
        unmatched_manual=tuple(unmatched_manual),
        ambiguous=tuple(ambiguous),
    )


# ---------------------------------------------------------------- pluggable manual extractors
MANUAL_EXTRACTORS: dict[str, Callable] = {}


def register_manual_extractor(name: str, fn: Callable) -> None:
    """Register a custom manual-count extractor under ``name``.

    ``fn(paths, root_dir=..., **kwargs)`` must return a sequence of ``ManualReference`` objects.
    """
    MANUAL_EXTRACTORS[str(name).strip().lower()] = fn


def extract_csv_references(paths: Sequence[Path], *, root_dir: Path | None = None,
                           **_kwargs) -> list[ManualReference]:
    """Load manual counts from CSV files (columns: image/file/name + manual_count/final_count/count)."""
    refs: list[ManualReference] = []
    for p in paths:
        with open(p, newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                name = (row.get("image") or row.get("file") or row.get("name") or "").strip()
                if not name:
                    continue
                raw_count = None
                for col in ("manual_count", "final_count", "count", "cells"):
                    val = str(row.get(col, "")).strip()
                    if val:
                        raw_count = val
                        break
                if raw_count is None:
                    continue
                sample = (row.get("sample") or "").strip()
                refs.append(ManualReference(
                    name=name,
                    source=str(p),
                    format="csv",
                    manual_count=int(float(raw_count)),
                    points=(),
                    sample=sample,
                    source_kind="csv",
                ))
    return refs


def extract_fiji_references(paths: Sequence[Path], *, root_dir: Path | None = None,
                            fiji_dir=None, memory: str | None = None,
                            **_kwargs) -> list[ManualReference]:
    """Extract manual cell counts & point coordinates from Fiji/ImageJ images, .roi, or .zip files."""
    if not paths:
        return []
    manifest = [{"id": i, "path": str(p.resolve())} for i, p in enumerate(paths)]
    with tempfile.TemporaryDirectory(prefix="rbpms-manual-") as tmp:
        tmp_path = Path(tmp)
        man_json = tmp_path / "manifest.json"
        out_json = tmp_path / "manual_refs.json"
        man_json.write_text(json.dumps(manifest), encoding="utf-8")
        code = rbpms.run_fiji_script(
            SCRIPTS / "extract_manual.groovy",
            {"manifestJson": man_json.as_posix(), "outJson": out_json.as_posix()},
            fiji_dir=fiji_dir,
            memory=memory or "2g",
        )
        if code != 0 or not out_json.exists():
            raise RuntimeError(f"Fiji manual extraction failed (exit code {code}).")
        raw = json.loads(out_json.read_text(encoding="utf-8"))

    refs: list[ManualReference] = []
    for item in raw:
        p = paths[int(item["id"])]
        sample = ""
        if root_dir is not None and p.parent.resolve() != root_dir.resolve():
            sample = p.parent.name
        pts = tuple((float(pt[0]), float(pt[1])) for pt in item.get("points", []))
        refs.append(ManualReference(
            name=p.name,
            source=str(p),
            format="fiji",
            manual_count=int(item.get("manual_count", len(pts))),
            points=pts,
            sample=sample,
            width_px=int(item.get("width_px", 0)),
            height_px=int(item.get("height_px", 0)),
            source_kind=str(item.get("source_kind", "")),
            problem=str(item.get("problem", "")),
        ))
    return refs


register_manual_extractor("csv", extract_csv_references)
register_manual_extractor("fiji", extract_fiji_references)


def _collect_files(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    if not path.is_dir():
        raise FileNotFoundError(f"Manual reference path does not exist: {path}")
    return sorted(
        p for p in path.rglob("*")
        if p.is_file() and not p.name.startswith(".") and p.parent.name != "output"
    )


def load_manual_references(manual_path, *, manual_format: str = "auto",
                           fiji_dir=None, memory: str | None = None) -> list[ManualReference]:
    """Read manual reference counts from ``manual_path`` using ``manual_format`` (or ``'auto'``)."""
    root = Path(manual_path).expanduser().resolve()
    files = _collect_files(root)
    if not files:
        return []
    root_dir = root.parent if root.is_file() else root

    fmt = str(manual_format).strip().lower()
    if fmt != "auto":
        if fmt not in MANUAL_EXTRACTORS:
            raise ValueError(
                f"Unknown manual_format {manual_format!r}. Registered extractors: {', '.join(MANUAL_EXTRACTORS)}"
            )
        return list(MANUAL_EXTRACTORS[fmt](files, root_dir=root_dir, fiji_dir=fiji_dir, memory=memory))

    csv_files = [p for p in files if p.suffix.lower() == ".csv"]
    fiji_files = [p for p in files if p.suffix.lower() in FIJI_MANUAL_EXTS or p.suffix.lower() in rbpms.IMAGE_EXTS]
    refs: list[ManualReference] = []
    if fiji_files:
        refs.extend(extract_fiji_references(fiji_files, root_dir=root_dir, fiji_dir=fiji_dir, memory=memory))
    if csv_files:
        refs.extend(extract_csv_references(csv_files, root_dir=root_dir))
    return refs


# ---------------------------------------------------------------- parameter grid & scoring
def build_param_grid(base_settings: dict, param_grid: dict | None = None) -> list[dict]:
    """Expand candidate COUNT_SETTINGS dictionaries around ``base_settings``."""
    base = dict(base_settings)
    grid = dict(param_grid or {})

    def _around_int(val: int, factors=(0.75, 1.0, 1.33), lo=5) -> list[int]:
        return sorted({max(lo, int(round(val * f))) for f in factors} | {int(val)})

    def _around_float(val: float, factors=(0.8, 1.0, 1.2), lo=1.0, digits=1) -> list[float]:
        return sorted({max(lo, round(val * f, digits)) for f in factors} | {round(float(val), digits)})

    radii = [int(x) for x in grid.get("radius", _around_int(int(base["radius"])))]
    sigmas = [float(x) for x in grid.get("sigma", _around_float(float(base["sigma"]), factors=(0.75, 1.0, 1.25)))]
    min_ds = [float(x) for x in grid.get("min_diameter", _around_float(float(base["min_diameter"])))]
    max_ds = [float(x) for x in grid.get("max_diameter", _around_float(float(base["max_diameter"]), factors=(0.85, 1.0, 1.15)))]
    contrasts = sorted({float(x) for x in grid.get("min_contrast", (*DEFAULT_MIN_CONTRAST_GRID, float(base["min_contrast"])))})
    channels = [int(x) for x in grid.get("channel", [int(base["channel"])])]
    bg_radii = [int(x) for x in grid.get("bg_radius", [int(base.get("bg_radius", rbpms.BG_RADIUS_PX))])]

    candidates: list[dict] = []
    for ch, r, s, min_d, max_d, c, bg_r in itertools.product(
        channels, radii, sigmas, min_ds, max_ds, contrasts, bg_radii
    ):
        if min_d <= 0 or max_d <= min_d:
            continue
        candidates.append(dict(
            index=len(candidates),
            channel=ch,
            radius=r,
            sigma=s,
            min_diameter=min_d,
            max_diameter=max_d,
            min_contrast=c,
            bg_radius=bg_r,
        ))
    if not candidates:
        raise ValueError("Parameter grid produced no valid combinations (check min_diameter < max_diameter).")
    return candidates


def match_points_1to1(detected: Sequence[tuple[float, float]],
                      manual: Sequence[tuple[float, float]],
                      max_dist_px: float) -> tuple[int, int, int]:
    """Greedy closest-pair 1-to-1 matching within ``max_dist_px``. Returns ``(tp, fp, fn)``."""
    if not detected or not manual:
        return 0, len(detected), len(manual)
    r2 = float(max_dist_px) ** 2
    pairs: list[tuple[float, int, int]] = []
    for i, (dx, dy) in enumerate(detected):
        for j, (mx, my) in enumerate(manual):
            d2 = (dx - mx) ** 2 + (dy - my) ** 2
            if d2 <= r2:
                pairs.append((d2, i, j))
    pairs.sort(key=lambda item: item[0])
    used_d: set[int] = set()
    used_m: set[int] = set()
    tp = 0
    for _, i, j in pairs:
        if i not in used_d and j not in used_m:
            used_d.add(i)
            used_m.add(j)
            tp += 1
    return tp, len(detected) - tp, len(manual) - tp


def score_candidate(cand: dict, pair_results: Sequence[tuple[TrialPair, Sequence[tuple[float, float]]]],
                    match_radius_px: float) -> tuple[dict, list[dict]]:
    """Evaluate one candidate parameter dict across all matched trial pairs."""
    total_tp = total_fp = total_fn = 0
    abs_errs: list[float] = []
    sq_errs: list[float] = []
    biases: list[float] = []
    has_points = any(bool(pair.manual.points) for pair, _ in pair_results)
    per_image: list[dict] = []

    for pair, det_pts in pair_results:
        auto_n = len(det_pts)
        man_n = pair.manual.manual_count
        err = auto_n - man_n
        abs_errs.append(abs(err))
        sq_errs.append(err * err)
        biases.append(err)
        row = dict(
            sample=pair.trial.sample,
            image=pair.trial.image,
            manual_source=Path(pair.manual.source).name,
            manual_count=man_n,
            auto_count=auto_n,
            error=err,
            abs_error=abs(err),
        )
        if pair.manual.points:
            tp, fp, fn = match_points_1to1(det_pts, pair.manual.points, match_radius_px)
            total_tp += tp
            total_fp += fp
            total_fn += fn
            row.update(tp=tp, fp=fp, fn=fn)
        per_image.append(row)

    n = max(1, len(pair_results))
    mae = sum(abs_errs) / n
    rmse = math.sqrt(sum(sq_errs) / n)
    mean_bias = sum(biases) / n

    if has_points:
        precision = total_tp / (total_tp + total_fp) if (total_tp + total_fp) else 0.0
        recall = total_tp / (total_tp + total_fn) if (total_tp + total_fn) else 0.0
        f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    else:
        precision = recall = f1 = None

    summary = {
        **{k: cand[k] for k in ("index", "channel", "radius", "sigma", "min_diameter",
                                 "max_diameter", "min_contrast", "bg_radius")},
        "f1": round(f1, 4) if f1 is not None else "",
        "precision": round(precision, 4) if precision is not None else "",
        "recall": round(recall, 4) if recall is not None else "",
        "tp": total_tp if has_points else "",
        "fp": total_fp if has_points else "",
        "fn": total_fn if has_points else "",
        "mae": round(mae, 3),
        "rmse": round(rmse, 3),
        "mean_bias": round(mean_bias, 3),
    }
    return summary, per_image


def rank_key(summary: dict) -> tuple:
    f1 = summary["f1"]
    if f1 != "":
        return (float(f1), -float(summary["mae"]), -float(summary["rmse"]))
    return (0.0, -float(summary["mae"]), -float(summary["rmse"]))


# ---------------------------------------------------------------- saving / loading calibrated settings
CALIBRATION_COLUMNS = ["index", "f1", "precision", "recall", "tp", "fp", "fn",
                       "mae", "rmse", "mean_bias",
                       "radius", "sigma", "min_diameter", "max_diameter", "min_contrast",
                       "channel", "bg_radius"]


def save_calibrated_settings(output, settings: dict, *, subject: str | None = None,
                             metrics: dict | None = None) -> Path:
    """Persist calibrated settings JSON under ``<output>/calibration/calibrated_settings.json``."""
    cal_dir = Path(output).expanduser().resolve() / "calibration"
    cal_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "subject": subject or "",
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "settings": {
            "radius": int(settings["radius"]),
            "sigma": float(settings["sigma"]),
            "min_diameter": float(settings["min_diameter"]),
            "max_diameter": float(settings["max_diameter"]),
            "min_contrast": float(settings["min_contrast"]),
            "channel": int(settings["channel"]),
        },
        "metrics": metrics or {},
    }
    if "bg_radius" in settings and settings["bg_radius"] is not None:
        payload["settings"]["bg_radius"] = int(settings["bg_radius"])
    target = cal_dir / "calibrated_settings.json"
    target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return target


def load_calibrated_settings(output) -> dict:
    """Load previously saved calibrated settings from ``<output>/calibration/calibrated_settings.json``."""
    p = Path(output).expanduser().resolve() / "calibration" / "calibrated_settings.json"
    if not p.exists():
        raise FileNotFoundError(f"No calibrated settings found at {p}. Run calibration first.")
    data = json.loads(p.read_text(encoding="utf-8"))
    return dict(data["settings"])


# ---------------------------------------------------------------- end-to-end calibration
def preview_trial_matches(trial_dir, manual_dir, output=rbpms.REPO / "output",
                          *, fiji_dir=None, manual_format: str = "auto",
                          animals=None, memory: str | None = None,
                          subject: str = rbpms.DEFAULT_SUBJECT) -> MatchReport:
    """Inspect ``trial_dir`` and ``manual_dir`` and return how files match up without tuning yet."""
    s = rbpms.resolve_settings(subject)
    trial_path, out_path = rbpms._dirs(trial_dir, output)
    survey_out = out_path / "calibration" / "_survey"
    (survey_out / "counts").mkdir(parents=True, exist_ok=True)
    trials = rbpms._survey(trial_path, survey_out, s, fiji_dir, animals, memory)
    manuals = load_manual_references(manual_dir, manual_format=manual_format,
                                     fiji_dir=fiji_dir, memory=memory)
    return match_trial_pairs(trials, manuals)


def calibrate(trial_dir, manual_dir, output=rbpms.REPO / "output", fiji_dir=None,
              *, subject: str = rbpms.DEFAULT_SUBJECT, tile_px: int = rbpms.DEFAULT_TILE_PX,
              param_grid: dict | None = None, manual_format: str = "auto",
              match_radius_px: float | None = None, animals=None,
              memory: str | None = None, **base_overrides) -> dict:
    """Tune ``COUNT_SETTINGS`` on paired trial images and manually-counted references.

    Returns a dict with ``best_settings``, ``best_metrics``, ``trials_df``, ``per_image_df``,
    ``match_report``, and ``settings_path``.
    """
    import pandas as pd

    subject_key = rbpms.normalize_subject(subject)
    base = rbpms.resolve_settings(subject_key, **base_overrides)
    trial_path, out_path = rbpms._dirs(trial_dir, output)
    cal_dir = out_path / "calibration"
    survey_out = cal_dir / "_survey"
    (survey_out / "counts").mkdir(parents=True, exist_ok=True)

    trials = rbpms._survey(trial_path, survey_out, base, fiji_dir, animals, memory)
    manuals = load_manual_references(manual_dir, manual_format=manual_format,
                                     fiji_dir=fiji_dir, memory=memory)
    report = match_trial_pairs(trials, manuals)

    match_rows = [
        dict(
            sample=p.trial.sample,
            image=p.trial.image,
            trial_file=p.trial.file,
            manual_source=p.manual.source,
            manual_format=p.manual.format,
            source_kind=p.manual.source_kind,
            manual_count=p.manual.manual_count,
            has_points=bool(p.manual.points),
            match_rule=p.match_rule,
        )
        for p in report.pairs
    ]
    tiling.write_csv_rows(
        cal_dir / "calibration_matches.csv",
        ["sample", "image", "trial_file", "manual_source", "manual_format",
         "source_kind", "manual_count", "has_points", "match_rule"],
        match_rows,
    )

    if report.unmatched_trials:
        print("Unmatched trial images:", ", ".join(f"{t.sample}/{t.image}" for t in report.unmatched_trials))
    if report.unmatched_manual:
        print("Unmatched manual files:", ", ".join(Path(m.source).name for m in report.unmatched_manual))
    if report.ambiguous:
        print("Ambiguous matches skipped:", report.ambiguous)
    if not report.pairs:
        raise ValueError(
            f"No trial images in {trial_path} could be matched to manual counts in {manual_dir}. "
            "Ensure filenames share a base name (for example 1001L_a1.czi and 1001L_a1_manual.tif)."
        )

    candidates = build_param_grid(base, param_grid)
    max_margin = max(
        tiling.derive_margin_px(c["max_diameter"], c["radius"], c["sigma"], c["bg_radius"])
        for c in candidates
    )

    manifest_images = []
    for idx, pair in enumerate(report.pairs):
        img = pair.trial
        tiles = tiling.plan_tiles(img, tile_px, max_margin)
        manifest_images.append({
            "id": str(idx),
            "sample": img.sample,
            "image": img.image,
            "file": img.file,
            "series": img.series,
            "tiles": [
                {
                    "tile": t.tile, "x0": t.x0, "y0": t.y0, "w": t.w, "h": t.h,
                    "core_x0": t.core_x0, "core_y0": t.core_y0, "core_x1": t.core_x1, "core_y1": t.core_y1,
                    "is_right": t.is_right, "is_bottom": t.is_bottom,
                }
                for t in tiles
            ],
        })

    print(f"Calibrating {len(candidates)} parameter sets over {len(report.pairs)} matched trial image(s) "
          f"(starting from {rbpms.subject_label(subject_key)})...")

    with tempfile.TemporaryDirectory(prefix="rbpms-cal-") as tmp:
        tmp_path = Path(tmp)
        man_json = tmp_path / "cal_manifest.json"
        out_json = tmp_path / "cal_out.json"
        man_json.write_text(json.dumps({"images": manifest_images, "candidates": candidates}), encoding="utf-8")
        code = rbpms.run_fiji_script(
            SCRIPTS / "calibrate_rgc.groovy",
            {"manifestJson": man_json.as_posix(), "outJson": out_json.as_posix()},
            fiji_dir=fiji_dir,
            memory=memory or "4g",
        )
        if code != 0 or not out_json.exists():
            raise RuntimeError(f"Fiji calibration sweep failed (exit code {code}).")
        raw_out = json.loads(out_json.read_text(encoding="utf-8"))

    tol_px = float(match_radius_px if match_radius_px is not None else max(15.0, 0.5 * float(base["max_diameter"])))
    scored: list[tuple[dict, list[dict]]] = []
    for cand in candidates:
        per_img_out = raw_out[str(cand["index"])]
        pair_pts = [
            (pair, [tuple(pt) for pt in per_img_out[str(i)]["points"]])
            for i, pair in enumerate(report.pairs)
        ]
        scored.append(score_candidate(cand, pair_pts, tol_px))

    scored.sort(key=lambda item: rank_key(item[0]), reverse=True)
    ranked_summaries = [item[0] for item in scored]
    best_summary, best_per_image = scored[0]

    tiling.write_csv_rows(cal_dir / "calibration_trials.csv", CALIBRATION_COLUMNS, ranked_summaries)
    per_img_cols = ["sample", "image", "manual_source", "manual_count", "auto_count", "error", "abs_error", "tp", "fp", "fn"]
    tiling.write_csv_rows(cal_dir / "calibration_per_image.csv", per_img_cols, best_per_image)

    best_settings = {
        "radius": int(best_summary["radius"]),
        "sigma": float(best_summary["sigma"]),
        "min_diameter": float(best_summary["min_diameter"]),
        "max_diameter": float(best_summary["max_diameter"]),
        "min_contrast": float(best_summary["min_contrast"]),
        "channel": int(best_summary["channel"]),
        "bg_radius": int(best_summary["bg_radius"]),
    }
    settings_path = save_calibrated_settings(out_path, best_settings, subject=subject_key, metrics=best_summary)

    print(f"Best settings saved to {settings_path}: {best_settings}")
    if best_summary["f1"] != "":
        print(f"Trial performance: F1={best_summary['f1']} (precision={best_summary['precision']}, "
              f"recall={best_summary['recall']}), MAE={best_summary['mae']} cells")
    else:
        print(f"Trial performance: MAE={best_summary['mae']} cells, RMSE={best_summary['rmse']}")

    return {
        "best_settings": best_settings,
        "best_metrics": best_summary,
        "trials_df": pd.DataFrame(ranked_summaries),
        "per_image_df": pd.DataFrame(best_per_image),
        "match_report": report,
        "settings_path": settings_path,
    }
