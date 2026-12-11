import numpy as np
import pytest

from research.memory.user2_small import mrl, normalize, retrieval_recall, window_exclusions, with_prefix


def test_retrieval_prefixes_are_exact():
    assert with_prefix(["кот"], "query") == ["search_query: кот"]
    assert with_prefix(["кот"], "document") == ["search_document: кот"]
    with pytest.raises(ValueError):
        with_prefix(["кот"], "classification")


@pytest.mark.parametrize("dim", [128, 256, 384])
def test_mrl_shape_dtype_and_l2_norm(dim):
    source = np.arange(2 * 384, dtype=np.float64).reshape(2, 384) - 200

    result = mrl(source, dim)

    assert result.shape == (2, dim)
    assert result.dtype == np.float32
    assert np.linalg.norm(result, axis=1) == pytest.approx([1.0, 1.0])


def test_mrl_rejects_mixing_with_other_dimensions():
    with pytest.raises(ValueError):
        mrl(np.zeros((1, 768), dtype=np.float32), 384)
    with pytest.raises(ValueError):
        mrl(np.zeros((1, 384), dtype=np.float32), 32)


def test_normalize_zero_vector_is_finite():
    result = normalize([[0.0, 0.0]])
    assert np.isfinite(result).all()
    assert np.linalg.norm(result[0]) == 0.0


def test_fifo_window_exclusions_include_current_and_recent_turns():
    assert window_exclusions({"turn": 19, "window_turns": 3}) == {17, 18, 19}
    assert window_exclusions({"turn": 1, "window_turns": 1}) == {1}


def synthetic_run():
    log = [
        {"turn": 1, "text": "запомни красный канал", "reply": "принято"},
        {"turn": 2, "text": "говорим о погоде", "reply": "хорошо"},
        {"turn": 3, "text": "какой канал я назвал", "reply": "", "probe_for": "A1", "window_turns": 1},
    ]
    return {"log": log}


def test_retrieval_embed_and_hybrid_find_dropped_target():
    run = synthetic_run()
    run["log"][0]["anchor_id"] = "A1"
    documents = normalize([[1.0, 0.0], [0.0, 1.0], [0.0, 0.0]])
    queries = normalize([[1.0, 0.0]] * 3)

    assert retrieval_recall(run, documents, queries, "embed") == {"hits": 1, "probes": 1, "recall": 1.0}
    assert retrieval_recall(run, documents, queries, "hybrid")["recall"] == 1.0


def test_keyword_only_control_does_not_depend_on_vectors():
    run = synthetic_run()
    run["log"][0]["anchor_id"] = "A1"
    zeros = np.zeros((2, 2), dtype=np.float32)
    queries = np.zeros((3, 2), dtype=np.float32)

    first = retrieval_recall(run, zeros, queries, "kw")
    second = retrieval_recall(run, -zeros, queries, "kw")
    assert first == second == {"hits": 1, "probes": 1, "recall": 1.0}
