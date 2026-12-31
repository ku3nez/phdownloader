import unittest

import diarization


class _KaldiV014Stub:
    def __init__(self, name):
        assert name in ("kaldi_vosk", "kaldi_hamming", "kaldi_povey")
        self.name = name


class _KaldiV013Stub:
    def __init__(self, name):
        assert name in ("kaldi", "wespeaker", "firered")
        self.name = name


class DiarizationPreprocessorTests(unittest.TestCase):
    def test_uses_kaldi_hamming_for_onnx_asr_014(self):
        preprocessor = diarization._wespeaker_preprocessor(_KaldiV014Stub)
        self.assertEqual(preprocessor.name, "kaldi_hamming")

    def test_falls_back_to_wespeaker_for_onnx_asr_013(self):
        preprocessor = diarization._wespeaker_preprocessor(_KaldiV013Stub)
        self.assertEqual(preprocessor.name, "wespeaker")


if __name__ == "__main__":
    unittest.main()
