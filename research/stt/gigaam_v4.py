#!/usr/bin/env python3
"""T-065: official full-context GigaAM-v4 RNN-T ONNX versus v3 CTC punct.

Owner hypotheses stay out of results. Public CV text may be saved for the 1-thread
runs. WER/CER reuse bench_stt.norm and bench_stt.edits without a second implementation.
"""
import argparse
import csv
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from importlib.metadata import version
from pathlib import Path

import numpy as np
import soundfile as sf

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "research/stt"))
import bench_stt as base

MODEL_ID = "ai-sage/GigaAM-v4"
REVISION = "9fe3ebf50c9e0cce5eed60d546938632238b6a96"
REPO_COMMIT = "323ca6982c2238f9a7dd728e769dce09e1bcb908"
CSV_FIELDS = (
    "set", "backend", "threads", "clips", "audio_s", "wer", "cer", "raw_wer", "raw_cer",
    "rtf", "p50_s", "p95_s", "load_s", "first_cold_s", "rss_before", "rss_loaded",
    "rss_after", "hwm", "wer_digits", "hyps_with_digits", "question_refs", "question_hits",
    "punctuation_chars", "model_bytes",
)


def sha256(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def configure(args):
    data_root = args.data_root
    base.DATA = data_root / "data"
    base.LISTS = {
        "cv": data_root / "cv_list.txt",
        "owner": base.DATA / "owner_list.txt",
        "owner_num": base.DATA / "owner_num_list.txt",
    }
    base.STT = args.models_root


def runtime_versions():
    result = {"python": platform_version()}
    for package in ("numpy", "soundfile", "sherpa_onnx", "onnxruntime", "transformers", "torch"):
        try:
            result[package] = version(package)
        except Exception:
            result[package] = None
    return result


def platform_version():
    return platform.python_version()


import platform


def model_files(directory):
    result = []
    for path in sorted(directory.rglob("*")):
        if path.is_file() and path.suffix in (".onnx", ".model", ".yaml", ".json"):
            result.append({"path": str(path.relative_to(directory)), "bytes": path.stat().st_size, "sha256": sha256(path)})
    return result


def export_model(args):
    os.environ["CUDA_VISIBLE_DEVICES"] = ""
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    from transformers import AutoModel

    configure(args)
    if args.onnx_dir.exists() and any(args.onnx_dir.iterdir()) and not args.force:
        raise SystemExit(f"refusing to overwrite {args.onnx_dir}; use --force for generated ONNX")
    args.onnx_dir.mkdir(parents=True, exist_ok=True)
    start = time.perf_counter()
    model = AutoModel.from_pretrained(
        args.model_dir,
        revision=REVISION,
        trust_remote_code=True,
        local_files_only=True,
        device="cpu",
        fp16_encoder=False,
    ).eval()
    prefix = model.model.cfg.model_name
    model.to_onnx(str(args.onnx_dir))
    sessions, cfg = model.load_onnx(str(args.onnx_dir), prefix)
    test_wav = str(base.load_list("cv")[0][0])
    native = model.transcribe(test_wav)
    exported = model.infer_onnx(test_wav, cfg, sessions)
    native_text = {name: native[name].text for name in ("raw", "e2e")}
    exported_text = {name: exported[name][0] for name in ("raw", "e2e")}
    if native_text != exported_text:
        raise RuntimeError(f"official ONNX/native mismatch: {native_text!r} != {exported_text!r}")
    files = model_files(args.onnx_dir)
    result = {
        "model_id": MODEL_ID,
        "revision": REVISION,
        "repository_commit": REPO_COMMIT,
        "license": "mit",
        "prefix": prefix,
        "validation_wav_public_cv": Path(test_wav).name,
        "native_onnx_exact_match": True,
        "validation": native_text,
        "export_wall_s": time.perf_counter() - start,
        "runtime": runtime_versions(),
        "files": files,
        "model_bytes": sum(item["bytes"] for item in files if item["path"].endswith((".onnx", ".onnx.data", ".model"))),
    }
    (args.onnx_dir / "export_result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))


def text_of(value):
    return value.text if hasattr(value, "text") else str(value)


def make_v4(args, threads):
    sys.path.insert(0, str(args.repo))
    from gigaam.onnx_utils import infer_onnx, load_onnx

    export_info = json.loads((args.onnx_dir / "export_result.json").read_text(encoding="utf-8"))
    sessions, cfg = load_onnx(args.onnx_dir, export_info["prefix"], provider="CPUExecutionProvider", num_threads=threads)

    def transcribe(audio):
        result = infer_onnx([audio], cfg, sessions, batch_size=1, progress=False)
        return result["e2e"][0], {"raw": result["raw"][0]}
    return transcribe


def score(details, raw=False, digits=False):
    word_edits = ref_words = char_edits = ref_chars = 0
    for item in details:
        ref = item["ref_digits"] if digits and item["ref_digits"] else item["ref"]
        hyp = item["raw"] if raw else item["hyp"]
        r, h = base.norm(ref), base.norm(hyp)
        word_edits += base.edits(r.split(), h.split())
        ref_words += len(r.split())
        char_edits += base.edits(r.replace(" ", ""), h.replace(" ", ""))
        ref_chars += len(r.replace(" ", ""))
    return {
        "wer": word_edits / ref_words if ref_words else None,
        "cer": char_edits / ref_chars if ref_chars else None,
        "word_edits": word_edits,
        "ref_words": ref_words,
    }


def category_metrics(details):
    categories = {
        "numbers": [x for x in details if x["ref_digits"]],
        "time": [x for x in details if x["ref_digits"] and (
            re.search(r"\b(?:[01]?\d|2[0-3]) [0-5]\d\b", x["ref_digits"]) or "половине" in x["ref"]
        )],
        "long_segments": [x for x in details if x["audio_s"] > 10.0],
    }
    return {name: {"clips": len(items), **score(items)} for name, items in categories.items()}


def one(args):
    os.environ["CUDA_VISIBLE_DEVICES"] = ""
    os.environ["OMP_NUM_THREADS"] = str(args.threads)
    configure(args)
    before = base.mem()
    start = time.perf_counter()
    if args.backend == "gigaam-v3-punct":
        transcriber = base.make(args.backend, args.threads)
        model_path = base.STT / "sherpa-onnx-nemo-ctc-punct-giga-am-v3-russian-2025-12-16/model.int8.onnx"
        files = [{"path": model_path.name, "bytes": model_path.stat().st_size, "sha256": sha256(model_path)}]
    else:
        transcriber = make_v4(args, args.threads)
        files = model_files(args.onnx_dir)
    load_s = time.perf_counter() - start
    loaded = base.mem()
    details = []
    proc_times = []
    public_hyps = []
    for wav, ref, ref_digits in base.load_list(args.set):
        audio, rate = sf.read(wav, dtype="float32")
        assert rate == base.RATE, wav
        t0 = time.perf_counter()
        hyp, extra = transcriber(audio)
        proc_s = time.perf_counter() - t0
        proc_times.append(proc_s)
        item = {
            "ref": ref, "hyp": hyp, "raw": extra.get("raw"), "ref_digits": ref_digits,
            "audio_s": len(audio) / base.RATE, "proc_s": proc_s,
        }
        details.append(item)
        if args.set == "cv" and args.threads == 1:
            public_hyps.append({"wav": wav.name, "ref": ref, "hyp": hyp, "raw": item["raw"]})
    after = base.mem()
    total_audio = sum(x["audio_s"] for x in details)
    questions = [x for x in details if "?" in x["ref"]]
    result = {
        "backend": args.backend, "threads": args.threads, "set": args.set, "clips": len(details),
        "audio_s": total_audio,
        **score(details),
        "raw_wer": score(details, raw=True)["wer"] if args.backend != "gigaam-v3-punct" else None,
        "raw_cer": score(details, raw=True)["cer"] if args.backend != "gigaam-v3-punct" else None,
        "rtf": sum(proc_times) / total_audio,
        "p50_s": float(np.percentile(proc_times, 50)),
        "p95_s": float(np.percentile(proc_times, 95)),
        "load_s": load_s,
        "first_cold_s": proc_times[0],
        "cold_load_plus_first_s": load_s + proc_times[0],
        "rss_before": before["VmRSS"], "rss_loaded": loaded["VmRSS"],
        "rss_after": after["VmRSS"], "hwm": after["VmHWM"],
        "wer_digits": score(details, digits=True)["wer"] if args.set == "owner_num" else None,
        "hyps_with_digits": sum(bool(re.search(r"\d", x["hyp"])) for x in details),
        "question_refs": len(questions),
        "question_hits": sum("?" in x["hyp"] for x in questions),
        "punctuation_chars": sum(sum(c in ",.!?;:—" for c in x["hyp"]) for x in details),
        "categories": category_metrics(details),
        "model_files": files,
        "model_bytes": sum(x["bytes"] for x in files if x["path"].endswith((".onnx", ".onnx.data", ".model"))),
        "runtime": runtime_versions(),
        "hyps": public_hyps,
        "owner_text_saved": False,
    }
    print(json.dumps(result, ensure_ascii=False), flush=True)


def choose(results, name, backend, threads):
    return next(x for x in results if x["set"] == name and x["backend"] == backend and x["threads"] == threads and not x.get("error"))


def offline_gate(results):
    try:
        base_cv = choose(results, "cv", "gigaam-v3-punct", 1)
        v4_cv = choose(results, "cv", "gigaam-v4-rnnt", 1)
        base_owner = choose(results, "owner", "gigaam-v3-punct", 1)
        v4_owner = choose(results, "owner", "gigaam-v4-rnnt", 1)
        base_num = choose(results, "owner_num", "gigaam-v3-punct", 1)
        v4_num = choose(results, "owner_num", "gigaam-v4-rnnt", 1)
    except StopIteration as exc:
        return {"passed": False, "error": f"missing successful run: {exc}"}
    advantages = {
        "cv_cer_lower": v4_cv["cer"] < base_cv["cer"],
        "owner_wer_lower": v4_owner["wer"] < base_owner["wer"],
        "digits_wer_lower": v4_num["wer_digits"] < base_num["wer_digits"],
        "more_digit_outputs": v4_num["hyps_with_digits"] > base_num["hyps_with_digits"],
        "question_rate_higher": v4_cv["question_hits"] > base_cv["question_hits"],
        "rtf_lower": v4_cv["rtf"] < base_cv["rtf"],
        "hwm_lower": v4_cv["hwm"] < base_cv["hwm"],
    }
    checks = {
        "license_confirmed": True,
        "cv_wer_le_2_2_percent": v4_cv["wer"] <= 0.022,
        "owner_wer_not_worse": v4_owner["wer"] <= base_owner["wer"],
        "digits_at_least_9_of_10": v4_num["hyps_with_digits"] >= 9,
        "rtf_1_le_0_10": v4_cv["rtf"] <= 0.10,
        "standalone_hwm_le_400_mb": v4_cv["hwm"] <= 400,
        "overall_wer_not_worse": v4_cv["wer"] <= base_cv["wer"],
        "has_measured_advantage": any(advantages.values()),
    }
    return {
        "passed": all(checks.values()),
        "checks": checks,
        "advantages": advantages,
        "absolute_wer_delta_cv": v4_cv["wer"] - base_cv["wer"],
        "relative_wer_delta_cv": (v4_cv["wer"] - base_cv["wer"]) / base_cv["wer"] if base_cv["wer"] else None,
        "baseline_cv_wer": base_cv["wer"],
        "candidate_cv_wer": v4_cv["wer"],
        "baseline_owner_wer": base_owner["wer"],
        "candidate_owner_wer": v4_owner["wer"],
        "baseline_digits": base_num["hyps_with_digits"],
        "candidate_digits": v4_num["hyps_with_digits"],
        "baseline_rtf_1": base_cv["rtf"],
        "candidate_rtf_1": v4_cv["rtf"],
        "baseline_hwm_mb": base_cv["hwm"],
        "candidate_hwm_mb": v4_cv["hwm"],
    }


def save_results(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with path.with_suffix(".csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for result in data["runs"]:
            if not result.get("error"):
                writer.writerow({key: result.get(key) for key in CSV_FIELDS})


def run(args):
    if args.output.exists():
        raise SystemExit(f"refusing to overwrite existing results: {args.output}")
    results = []
    for name in args.sets:
        for backend in ("gigaam-v3-punct", "gigaam-v4-rnnt"):
            for threads in (1, 4):
                python = str(args.python_v3 if backend == "gigaam-v3-punct" else sys.executable)
                command = [
                    python, str(Path(__file__).resolve()), "one", "--backend", backend,
                    "--threads", str(threads), "--set", name, "--data-root", str(args.data_root),
                    "--models-root", str(args.models_root), "--repo", str(args.repo), "--onnx-dir", str(args.onnx_dir),
                ]
                started = time.perf_counter()
                process = subprocess.run(command, capture_output=True, text=True, env={**os.environ, "CUDA_VISIBLE_DEVICES": ""})
                lines = [line for line in process.stdout.splitlines() if line.startswith("{")]
                if process.returncode or not lines:
                    result = {
                        "set": name, "backend": backend, "threads": threads,
                        "error": f"returncode={process.returncode}; stderr={process.stderr[-4000:]}",
                    }
                else:
                    result = json.loads(lines[-1])
                result["command"] = command
                result["wall_s"] = time.perf_counter() - started
                results.append(result)
                print(f"{name} {backend} t{threads}: " + (result.get("error") or f"WER={result['wer']:.4f} RTF={result['rtf']:.4f} HWM={result['hwm']}"), flush=True)
    data = {
        "task": "T-065",
        "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "base": "f5a6cd98c6aff6d5d6f82869ac498e51527c7718",
        "model": {
            "id": MODEL_ID, "revision": REVISION, "license": "mit",
            "repository": "https://github.com/salute-developers/GigaAM",
            "repository_commit": REPO_COMMIT,
            "mode": "full-context RNN-T, e2e primary, raw diagnostic",
        },
        "runs": results,
        "gate": offline_gate(results),
        "edge_coverage": {
            "names": "not measured: no dedicated saved set",
            "numbers": "owner_num, 10 clips",
            "dates_time": "owner_num time subset",
            "short_yes_no": "not measured: absent from saved sets",
            "long_segments": "not measured: no saved CV clips longer than 10 s",
            "speech_over_broadcast": "not measured: no new owner recordings allowed",
        },
        "owner_text_saved": False,
    }
    save_results(args.output, data)
    print(json.dumps(data["gate"], ensure_ascii=False, indent=2))
    if any(x.get("error") for x in results):
        raise SystemExit(2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "research/stt/results/gigaam_v4_2026-12-11.json")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("export", "run", "one"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--data-root", type=Path, default=ROOT / "research/stt")
        cmd.add_argument("--models-root", type=Path, default=ROOT / "models/stt")
        cmd.add_argument("--model-dir", type=Path, default=ROOT / "models/stt/GigaAM-v4-rnnt")
        cmd.add_argument("--onnx-dir", type=Path, default=ROOT / "models/stt/GigaAM-v4-rnnt/onnx-fc")
        cmd.add_argument("--repo", type=Path, default=ROOT / "models/stt/GigaAM-src")
        if name == "export":
            cmd.add_argument("--force", action="store_true")
        elif name == "one":
            cmd.add_argument("--backend", choices=("gigaam-v3-punct", "gigaam-v4-rnnt"), required=True)
            cmd.add_argument("--threads", type=int, choices=(1, 4), required=True)
            cmd.add_argument("--set", choices=("cv", "owner", "owner_num"), required=True)
        else:
            cmd.add_argument("--sets", nargs="+", choices=("cv", "owner", "owner_num"), default=["cv", "owner", "owner_num"])
            cmd.add_argument("--python-v3", type=Path, default=ROOT / ".venv/bin/python")
    args = parser.parse_args()
    os.environ["CUDA_VISIBLE_DEVICES"] = ""
    {"export": export_model, "run": run, "one": one}[args.command](args)


if __name__ == "__main__":
    main()
