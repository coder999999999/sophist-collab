"""Tests for turning a pyannote 4 DiarizeOutput into a DiarizationResult.

Uses fake Annotation/DiarizeOutput objects shaped like pyannote.core's, so
no GPU, no model download, and no pyannote import.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from sophist.diarization.pyannote import (
    COMMUNITY_1,
    LEGACY_3_1,
    _gated_error_message,
    _result_from_output,
    required_repos,
)


@dataclass(frozen=True)
class FakeSegment:
    start: float
    end: float


class FakeAnnotation:
    """Mimics pyannote.core.Annotation's itertracks()/labels()."""

    def __init__(self, tracks: list[tuple[float, float, str]]) -> None:
        self._tracks = tracks

    def itertracks(self, yield_label: bool = False) -> Any:
        for i, (start, end, label) in enumerate(self._tracks):
            yield FakeSegment(start, end), f"T{i}", label

    def labels(self) -> list[str]:
        return sorted({label for _, _, label in self._tracks})


@dataclass
class FakeDiarizeOutput:
    speaker_diarization: FakeAnnotation
    exclusive_speaker_diarization: FakeAnnotation
    speaker_embeddings: np.ndarray | None = None


def _overlapping_output() -> FakeDiarizeOutput:
    # Full diarization: SPEAKER_01 backchannels over SPEAKER_00 (2.0-3.0).
    full = FakeAnnotation([
        (0.0, 4.0, "SPEAKER_00"),
        (2.0, 3.0, "SPEAKER_01"),
        (4.5, 7.0, "SPEAKER_01"),
    ])
    # Exclusive: the overlap is resolved to one speaker at a time.
    exclusive = FakeAnnotation([
        (0.0, 2.0, "SPEAKER_00"),
        (2.0, 3.0, "SPEAKER_01"),
        (3.0, 4.0, "SPEAKER_00"),
        (4.5, 7.0, "SPEAKER_01"),
    ])
    emb = np.array([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]], dtype=np.float32)
    return FakeDiarizeOutput(full, exclusive, emb)


def _spans(result: Any) -> list[tuple[str, float, float]]:
    return [(s.speaker_label, s.start_seconds, s.end_seconds) for s in result.segments]


def test_exclusive_output_is_used_by_default():
    result = _result_from_output(_overlapping_output())
    assert _spans(result) == [
        ("SPEAKER_00", 0.0, 2.0),
        ("SPEAKER_01", 2.0, 3.0),
        ("SPEAKER_00", 3.0, 4.0),
        ("SPEAKER_01", 4.5, 7.0),
    ]
    # No two returned segments overlap in time.
    for a, b in zip(result.segments, result.segments[1:], strict=False):
        assert a.end_seconds <= b.start_seconds


def test_exclusive_false_returns_overlapping_segments():
    result = _result_from_output(_overlapping_output(), exclusive=False)
    assert _spans(result) == [
        ("SPEAKER_00", 0.0, 4.0),
        ("SPEAKER_01", 2.0, 3.0),
        ("SPEAKER_01", 4.5, 7.0),
    ]


def test_embeddings_follow_full_annotation_label_order():
    result = _result_from_output(_overlapping_output())
    assert set(result.embeddings) == {"SPEAKER_00", "SPEAKER_01"}
    np.testing.assert_array_equal(result.embeddings["SPEAKER_00"], [1.0, 0.0, 0.0])
    np.testing.assert_array_equal(result.embeddings["SPEAKER_01"], [0.0, 1.0, 0.0])


def test_zero_padded_and_nan_embedding_rows_are_skipped():
    out = _overlapping_output()
    out.speaker_embeddings = np.array(
        [[0.0, 0.0, 0.0], [np.nan, np.nan, np.nan]], dtype=np.float32
    )
    assert _result_from_output(out).embeddings == {}


def test_embeddings_dropped_for_labels_removed_by_postprocessing():
    full = FakeAnnotation([(0.0, 3.0, "SPEAKER_00"), (3.1, 3.3, "SPEAKER_01")])
    out = FakeDiarizeOutput(full, full, np.eye(2, dtype=np.float32))
    result = _result_from_output(out)
    # SPEAKER_01's only segment is a 200 ms blip -> dropped with its embedding.
    assert [s.speaker_label for s in result.segments] == ["SPEAKER_00"]
    assert set(result.embeddings) == {"SPEAKER_00"}


def test_missing_exclusive_annotation_falls_back_to_full():
    out = _overlapping_output()
    out.exclusive_speaker_diarization = None  # type: ignore[assignment]
    result = _result_from_output(out)
    assert len(result.segments) == 3


def test_legacy_bare_annotation_is_accepted():
    ann = FakeAnnotation([(0.0, 1.0, "SPEAKER_00"), (1.5, 3.0, "SPEAKER_01")])
    result = _result_from_output(ann)
    assert [s.speaker_label for s in result.segments] == ["SPEAKER_00", "SPEAKER_01"]
    assert result.embeddings == {}


def test_empty_output():
    empty = FakeAnnotation([])
    out = FakeDiarizeOutput(empty, empty, np.zeros((0, 256)))
    result = _result_from_output(out)
    assert result.segments == []
    assert result.embeddings == {}


def test_required_repos_name_the_gated_pages():
    assert required_repos(COMMUNITY_1) == [COMMUNITY_1]
    assert required_repos(LEGACY_3_1) == [LEGACY_3_1, "pyannote/segmentation-3.0"]


def test_gated_error_names_exact_accept_url():
    msg = (
        "403 Client Error.\nCannot access gated repo for url "
        "https://huggingface.co/pyannote/speaker-diarization-community-1/resolve/main/config.yaml."
    )
    text = _gated_error_message(COMMUNITY_1, msg)
    assert text is not None
    assert "https://huggingface.co/pyannote/speaker-diarization-community-1 " in text
    assert LEGACY_3_1 in text  # tells the user how to fall back


def test_gated_error_for_3_1_points_at_segmentation_repo():
    msg = (
        "403 Client Error. Cannot access gated repo for url "
        "https://huggingface.co/pyannote/segmentation-3.0/resolve/main/pytorch_model.bin."
    )
    text = _gated_error_message(LEGACY_3_1, msg)
    assert text is not None
    assert "https://huggingface.co/pyannote/segmentation-3.0 " in text


def test_invalid_token_error():
    text = _gated_error_message(COMMUNITY_1, "401 Client Error: Unauthorized")
    assert text is not None
    assert "https://huggingface.co/settings/tokens" in text


def test_unrelated_error_is_not_rewritten():
    assert _gated_error_message(COMMUNITY_1, "CUDA out of memory") is None
