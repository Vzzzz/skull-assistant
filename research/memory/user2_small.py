#!/usr/bin/env python3
"""T-067: compare USER2-small MRL embeddings with the current EmbeddingGemma baseline.

Dialogue text and vectors stay out of the committed results. ONNX export and execution
require the isolated research environment; the unit tests import no model runtime.
"""
import argparse
import csv
import hashlib
import json
import os
import platform
import subprocess
import sys
import time
from importlib.metadata import version
from pathlib import Path

import numpy as np
import requests

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.memory import stems

MODEL_ID = "deepvk/USER2-small"
REVISION = "23f65b34cf7632032061f5cc66c14714e6d4cee4"
MRL_DIMS = (128, 256, 384)
RUN_FILES = (
    "ctx_probe_gemma4_e4b-it-qat_v5_mem-dropped-hybrid-k3_trim_2048.json",
    "ctx_probe_gemma4_e4b-it-qat_s7_v5_mem-dropped-hybrid-k3_trim_2048.json",
)
CSV_FIELDS = (
    "model", "dim", "seed", "mode", "hits", "probes", "recall", "p50_s", "p95_s",
    "hwm_mb", "cold_start_s", "model_file_bytes",
)


def with_prefix(texts, kind):
    prefixes = {"query": "search_query: ", "document": "search_document: "}
    if kind not in prefixes:
        raise ValueError(f"unknown prefix kind: {kind}")
    return [prefixes[kind] + text for text in texts]


def normalize(vectors):
    vectors = np.asarray(vectors, dtype=np.float32)
    if vectors.ndim == 1:
        vectors = vectors.reshape(1, -1)
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    return (vectors / np.maximum(norms, 1e-8)).astype(np.float32)


def mrl(vectors, dim):
    vectors = np.asarray(vectors, dtype=np.float32)
    if vectors.ndim != 2 or dim not in MRL_DIMS or vectors.shape[1] != 384:
        raise ValueError(f"MRL requires an (n, 384) array and dim in {MRL_DIMS}")
    return normalize(vectors[:, :dim])


def sha256(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def proc_status(pid=None):
    path = Path("/proc/self/status") if pid is None else Path(f"/proc/{pid}/status")
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith(("VmRSS:", "VmHWM:")):
            key, value, *_ = line.split()
            values[key[:-1]] = int(value) / 1024
    return values


def runtime_versions():
    result = {"python": platform.python_version()}
    for package in ("numpy", "onnxruntime", "onnx", "torch", "transformers", "huggingface_hub"):
        try:
            result[package] = version(package)
        except Exception:
            result[package] = None
    return result


def export_onnx(args):
    os.environ["CUDA_VISIBLE_DEVICES"] = ""
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    import onnxruntime as ort
    import torch
    from transformers import AutoModel, AutoTokenizer

    source = args.model_dir
    output = args.onnx or source / "model.onnx"
    if output.exists() and not args.force:
        raise SystemExit(f"refusing to overwrite {output}; use --force for this generated file")
    load_start = time.perf_counter()
    tokenizer = AutoTokenizer.from_pretrained(source, local_files_only=True)
    model = AutoModel.from_pretrained(source, local_files_only=True).eval()
    sample = [
        "search_query: Когда был спущен на воду первый миноносец «Спокойный»?",
        "search_document: Спокойный (эсминец)\nЗачислен в списки ВМФ СССР 19 августа 1952 года.",
    ]
    encoded = tokenizer(sample, padding=True, truncation=True, max_length=8192, return_tensors="pt")
    inputs = (encoded["input_ids"], encoded["attention_mask"])
    with torch.no_grad():
        reference = model(**encoded).last_hidden_state
    torch.onnx.export(
        model,
        inputs,
        str(output),
        input_names=["input_ids", "attention_mask"],
        output_names=["last_hidden_state"],
        dynamic_axes={
            "input_ids": {0: "batch", 1: "sequence"},
            "attention_mask": {0: "batch", 1: "sequence"},
            "last_hidden_state": {0: "batch", 1: "sequence"},
        },
        opset_version=17,
        do_constant_folding=True,
        dynamo=False,
    )
    options = ort.SessionOptions()
    options.intra_op_num_threads = args.threads
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(str(output), sess_options=options, providers=["CPUExecutionProvider"])
    encoded_np = tokenizer(sample, padding=True, truncation=True, max_length=8192, return_tensors="np")
    exported = session.run(None, {key: encoded_np[key].astype(np.int64) for key in ("input_ids", "attention_mask")})[0]
    mask = encoded["attention_mask"].unsqueeze(-1).float()
    expected_pooled = torch.sum(reference * mask, 1) / torch.clamp(mask.sum(1), min=1e-9)
    mask_np = encoded_np["attention_mask"][..., None].astype(np.float32)
    actual_pooled = (exported * mask_np).sum(axis=1) / np.maximum(mask_np.sum(axis=1), 1e-9)
    max_abs = float(np.max(np.abs(expected_pooled.numpy() - actual_pooled)))
    if max_abs > 1e-4:
        raise RuntimeError(f"ONNX validation failed: max_abs_diff={max_abs}")
    result = {
        "model_id": MODEL_ID,
        "revision": REVISION,
        "source": str(source),
        "source_sha256": sha256(source / "model.safetensors"),
        "source_bytes": (source / "model.safetensors").stat().st_size,
        "onnx": str(output),
        "onnx_sha256": sha256(output),
        "onnx_bytes": output.stat().st_size,
        "load_and_export_s": time.perf_counter() - load_start,
        "validation_max_abs_diff": max_abs,
        "validation_samples": 2,
        "runtime": runtime_versions(),
        "providers": session.get_providers(),
    }
    output.with_suffix(".validation.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


class OnnxEmbedder:
    def __init__(self, model_dir, onnx_path, threads):
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["TRANSFORMERS_OFFLINE"] = "1"
        import onnxruntime as ort
        from transformers import AutoTokenizer

        self.rss_without_model = proc_status().get("VmRSS")
        start = time.perf_counter()
        self.tokenizer = AutoTokenizer.from_pretrained(model_dir, local_files_only=True)
        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(onnx_path), sess_options=options, providers=["CPUExecutionProvider"])
        self.cold_start_s = time.perf_counter() - start
        self.rss_loaded = proc_status().get("VmRSS")
        self.times = []

    def embed(self, texts, kind):
        start = time.perf_counter()
        prepared = with_prefix(texts, kind)
        encoded = self.tokenizer(prepared, padding=True, truncation=True, max_length=8192, return_tensors="np")
        inputs = {key: encoded[key].astype(np.int64) for key in ("input_ids", "attention_mask")}
        hidden = self.session.run(None, inputs)[0]
        mask = encoded["attention_mask"][..., None].astype(np.float32)
        pooled = (hidden * mask).sum(axis=1) / np.maximum(mask.sum(axis=1), 1e-9)
        self.times.append(time.perf_counter() - start)
        return normalize(pooled)


class LlamaEmbedder:
    def __init__(self, binary, model, port, threads):
        self.log_path = Path("/tmp/user2-small-embeddinggemma.log")
        self.log = self.log_path.open("w", encoding="utf-8")
        start = time.perf_counter()
        self.process = subprocess.Popen([
            str(binary), "-m", str(model), "--embedding", "-ngl", "0", "-t", str(threads),
            "-c", "2048", "-b", "2048", "-ub", "2048", "--host", "127.0.0.1", "--port", str(port),
        ], stdout=self.log, stderr=subprocess.STDOUT)
        self.host = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(f"baseline server exited {self.process.returncode}: {self.log_path.read_text(errors='replace')[-4000:]}")
            try:
                response = requests.get(self.host + "/health", timeout=0.2)
                if response.status_code == 200:
                    break
            except requests.RequestException:
                pass
            time.sleep(0.05)
        else:
            raise RuntimeError("baseline server health timeout")
        self.cold_start_s = time.perf_counter() - start
        self.rss_loaded = proc_status(self.process.pid).get("VmRSS")
        self.times = []

    def embed(self, texts, kind=None):
        from core.memory import embed

        start = time.perf_counter()
        result = embed(self.host, texts, timeout=60)
        self.times.append(time.perf_counter() - start)
        return result

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.log.close()


def record_text(entry):
    text = f"Собеседник: {entry['text']}\nКостян: {entry['reply']}" if entry.get("reply") else f"Собеседник: {entry['text']}"
    return text[:4000]


def embed_run(embedder, run, prefixed):
    documents = [record_text(entry) for entry in run["log"]]
    queries = [entry["text"] for entry in run["log"]]
    doc_start = len(embedder.times)
    doc_vectors = []
    for text in documents:
        doc_vectors.append(embedder.embed([text], "document" if prefixed else None)[0])
    first_cold_s = embedder.times[doc_start]
    query_vectors = []
    for text in queries:
        query_vectors.append(embedder.embed([text], "query" if prefixed else None)[0])
    return np.asarray(doc_vectors, dtype=np.float32), np.asarray(query_vectors, dtype=np.float32), first_cold_s


def window_exclusions(entry):
    turn = entry["turn"]
    count = entry["window_turns"]
    return set(range(max(1, turn - count + 1), turn + 1))


def retrieval_recall(run, documents, queries, mode, k=3):
    planted = {"T1": 1, "T41": 41}
    for entry in run["log"]:
        for key in ("anchor_id", "longgen_id", "math_id"):
            if key in entry:
                planted[entry[key]] = entry["turn"]
    doc_stems = [stems(record_text(entry)) for entry in run["log"]]
    probes = hits = 0
    for i, entry in enumerate(run["log"]):
        target = planted.get(entry.get("probe_for"))
        if target is None:
            continue
        probes += 1
        excluded = window_exclusions(entry)
        query_stems = stems(entry["text"])
        kw = np.zeros(len(run["log"]), dtype=np.float32)
        for j, document_stems in enumerate(doc_stems):
            if query_stems and document_stems:
                kw[j] = len(query_stems & document_stems) / len(query_stems)
        cosine = np.zeros(len(run["log"]), dtype=np.float32) if mode == "kw" else documents @ queries[i]
        score = cosine if mode == "embed" else kw if mode == "kw" else cosine + 0.5 * kw
        selected = []
        for j in np.argsort(-score):
            turn = run["log"][j]["turn"]
            if turn >= entry["turn"] or turn in excluded or score[j] < 0:
                continue
            selected.append(turn)
            if len(selected) >= k:
                break
        hits += int(target in selected)
    return {"hits": hits, "probes": probes, "recall": hits / probes if probes else None}


def latency_stats(times):
    return {
        "count": len(times),
        "p50_s": float(np.percentile(times, 50)),
        "p95_s": float(np.percentile(times, 95)),
        "mean_s": float(np.mean(times)),
        "first_cold_s": None,
    }


def save_results(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    rows = []
    for model in data["measurements"]:
        for dim, variants in model["dims"].items():
            for run in variants["runs"]:
                for mode, result in run["modes"].items():
                    rows.append({
                        "model": model["name"], "dim": dim, "seed": run["seed"], "mode": mode,
                        **result, "p50_s": model["latency"]["p50_s"], "p95_s": model["latency"]["p95_s"],
                        "hwm_mb": model["memory"]["hwm_mb"], "cold_start_s": model["cold_start_s"],
                        "model_file_bytes": model["model_file_bytes"],
                    })
    with path.with_suffix(".csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def run(args):
    if args.output.exists():
        raise SystemExit(f"refusing to overwrite existing results: {args.output}")
    runs = [json.loads((ROOT / "research/eval/results" / name).read_text(encoding="utf-8")) for name in RUN_FILES]
    data = {
        "task": "T-067",
        "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "base": "f5a6cd98c6aff6d5d6f82869ac498e51527c7718",
        "model": {
            "id": MODEL_ID, "revision": REVISION, "license": "apache-2.0",
            "url": "https://huggingface.co/deepvk/USER2-small",
            "source_sha256": sha256(args.model_dir / "model.safetensors"),
            "source_bytes": (args.model_dir / "model.safetensors").stat().st_size,
            "context": 8192, "hidden_dim": 384, "mrl_dims": list(MRL_DIMS),
        },
        "runtime": runtime_versions(),
        "threads": args.threads,
        "method": {
            "runs": list(RUN_FILES), "top_k": 3, "hybrid_kw_weight": 0.5,
            "scope": "dropped, FIFO window_turns from the saved logs",
            "documents": "saved user/reply exchanges; no new LLM calls",
            "latency_shared_by_mrl_dims": True,
            "texts_and_vectors_saved": False,
        },
        "measurements": [],
    }
    validation_path = args.onnx.with_suffix(".validation.json")
    if validation_path.exists():
        data["export_validation"] = json.loads(validation_path.read_text(encoding="utf-8"))

    baseline = LlamaEmbedder(args.llama_bin, args.baseline_gguf, args.port, args.threads)
    try:
        baseline_pairs = [embed_run(baseline, run, False) for run in runs]
        baseline_status = proc_status(baseline.process.pid)
    finally:
        baseline.close()
    baseline_times = baseline.times
    baseline_model = {
        "name": "embeddinggemma", "runtime": "llama.cpp CPU llama-server",
        "cold_start_s": baseline.cold_start_s,
        "cold_start_scope": "process spawn to /health, including model load",
        "latency": latency_stats(baseline_times),
        "memory": {
            "rss_without_model_mb": None,
            "rss_loaded_mb": baseline.rss_loaded,
            "rss_after_dataset_mb": baseline_status.get("VmRSS"),
            "hwm_mb": baseline_status.get("VmHWM"),
            "note": "llama-server loads during process startup; no-model server RSS is not available",
        },
        "model_file_bytes": args.baseline_gguf.stat().st_size,
        "model_sha256": sha256(args.baseline_gguf),
        "dims": {},
    }
    baseline_model["latency"]["first_cold_s"] = baseline_pairs[0][2]
    baseline_pairs = [(docs, queries) for docs, queries, _ in baseline_pairs]
    baseline_model["dims"]["768"] = {"runs": []}
    for seed, run, (documents, queries) in zip((42, 7), runs, baseline_pairs):
        modes = {mode: retrieval_recall(run, documents, queries, mode) for mode in ("embed", "hybrid", "kw")}
        baseline_model["dims"]["768"]["runs"].append({"seed": seed, "modes": modes})
    data["measurements"].append(baseline_model)

    user = OnnxEmbedder(args.model_dir, args.onnx, args.threads)
    user_pairs = [embed_run(user, run, True) for run in runs]
    user_status = proc_status()
    first_cold = user_pairs[0][2]
    user_model = {
        "name": "USER2-small", "runtime": "ONNX Runtime CPU, mean pooling",
        "cold_start_s": user.cold_start_s,
        "cold_start_scope": "tokenizer plus ONNX session creation in an already started harness",
        "latency": latency_stats(user.times),
        "memory": {
            "rss_without_model_mb": user.rss_without_model,
            "rss_loaded_mb": user.rss_loaded,
            "rss_after_dataset_mb": user_status.get("VmRSS"),
            "hwm_mb": user_status.get("VmHWM"),
        },
        "model_file_bytes": args.onnx.stat().st_size,
        "model_sha256": sha256(args.onnx),
        "dims": {},
    }
    user_model["latency"]["first_cold_s"] = first_cold
    user_pairs = [(docs, queries) for docs, queries, _ in user_pairs]
    for dim in MRL_DIMS:
        dim_result = {"runs": []}
        for seed, run, (documents, queries) in zip((42, 7), runs, user_pairs):
            doc_mrl = mrl(documents, dim)
            query_mrl = mrl(queries, dim)
            modes = {mode: retrieval_recall(run, doc_mrl, query_mrl, mode) for mode in ("embed", "hybrid", "kw")}
            dim_result["runs"].append({"seed": seed, "modes": modes})
        user_model["dims"][str(dim)] = dim_result
    data["measurements"].append(user_model)
    data["gate"] = evaluate_gate(baseline_model, user_model)
    save_results(args.output, data)
    print(json.dumps({"gate": data["gate"], "measurements": [{
        "name": model["name"], "latency": model["latency"], "memory": model["memory"],
        "cold_start_s": model["cold_start_s"], "model_file_bytes": model["model_file_bytes"],
    } for model in data["measurements"]]}, ensure_ascii=False, indent=2))


def evaluate_gate(baseline, candidate):
    baseline_runs = baseline["dims"]["768"]["runs"]
    dims = {}
    for dim, variants in candidate["dims"].items():
        per_set = []
        for base_run, candidate_run in zip(baseline_runs, variants["runs"]):
            modes = {}
            for mode in ("embed", "hybrid"):
                base = base_run["modes"][mode]["recall"]
                value = candidate_run["modes"][mode]["recall"]
                modes[mode] = {"baseline": base, "candidate": value, "delta": value - base, "passed": value >= base - 0.02}
            per_set.append({"seed": base_run["seed"], "modes": modes})
        dims[dim] = {
            "per_set": per_set,
            "recall_passed": all(item["modes"][mode]["passed"] for item in per_set for mode in ("embed", "hybrid")),
        }
    hwm = candidate["memory"]["hwm_mb"]
    baseline_p95 = baseline["latency"]["p95_s"]
    candidate_p95 = candidate["latency"]["p95_s"]
    memory_advantage = hwm < baseline["memory"]["hwm_mb"]
    latency_advantage = candidate_p95 < baseline_p95
    context_advantage = candidate.get("context", 8192) > 2048 and all(
        item["modes"][mode]["delta"] >= 0 for dim in dims.values() for item in dim["per_set"] for mode in ("embed", "hybrid")
    )
    passed_dims = [dim for dim, result in dims.items() if result["recall_passed"]]
    return {
        "dims": dims,
        "recall_tolerance_abs": 0.02,
        "hwm_limit_mb": 421,
        "hwm_passed": hwm <= 421,
        "p95_limit_s": baseline_p95 * 1.10,
        "p95_passed": candidate_p95 <= baseline_p95 * 1.10,
        "advantages": {"memory": memory_advantage, "latency": latency_advantage, "context_at_not_lower_recall": context_advantage},
        "passed_dims": passed_dims,
        "passed": bool(passed_dims) and hwm <= 421 and candidate_p95 <= baseline_p95 * 1.10 and (memory_advantage or latency_advantage or context_advantage),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "research/memory/results/user2_small_2026-12-11.json")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("export", "run"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--model-dir", type=Path, default=ROOT / "models/hf/USER2-small")
        cmd.add_argument("--onnx", type=Path, default=ROOT / "models/hf/USER2-small/model.onnx")
        cmd.add_argument("--threads", type=int, default=4)
        if name == "export":
            cmd.add_argument("--force", action="store_true")
        else:
            cmd.add_argument("--baseline-gguf", type=Path, default=ROOT / "models/hf/embeddinggemma-300M-GGUF/embeddinggemma-300M-Q8_0.gguf")
            cmd.add_argument("--llama-bin", type=Path, default=Path.home() / "llama.cpp/build/bin/llama-server")
            cmd.add_argument("--port", type=int, default=11449)
    args = parser.parse_args()
    os.environ["CUDA_VISIBLE_DEVICES"] = ""
    {"export": export_onnx, "run": run}[args.command](args)


if __name__ == "__main__":
    main()
