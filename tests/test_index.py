"""Only verified audio may precede the first independent video sample."""
import unittest
from fractions import Fraction
from types import SimpleNamespace as Object
from unittest.mock import patch

from trialstream.index import Gap, NoIndex, VerifiedIO, _landing


class IndexTests(unittest.TestCase):
    def test_interleaved_audio_never_crosses_the_gap(self):
        tick = Fraction(1, 1000)
        video = Object(index=0, time_base=tick)
        audio = Object(index=1, time_base=tick)
        container = Object(start_time=0, streams=Object(video=[video], audio=[audio]),
                           seek=lambda *args, **kwargs: None)
        query = Gap(0, 3000, 0, 1, 4000)
        reader = Object(check=lambda: None)

        def landing(audio_start, video_start):
            def packets(*tracks):
                for delta in range(0, 1001, 250):
                    for stream, pos in [(audio, audio_start), (video, video_start)]:
                        yield Object(stream=stream, pos=pos + delta, size=20, is_corrupt=False,
                                     pts=4000 + delta, time_base=tick)
            container.demux = packets
            with patch("trialstream.index._entry", return_value=(4000, 500)), \
                    patch("trialstream.index._independent", return_value=True):
                return _landing(container, reader, query, 100, 3000)

        self.assertEqual(landing(100, 500), 4000)
        self.assertIsNone(landing(99, 500))
        self.assertIsNone(landing(100, 499))
        self.assertIsNone(landing(2981, 500))

    def test_moov_can_extend_to_eof_but_no_box_can_escape_file(self):
        for length in (0, 12, 4, 13):
            data = length.to_bytes(4, "big") + b"moovtest"
            reader = VerifiedIO(Object(meta=Object(size=12), read=lambda a, b: data[a:b]))
            if length in (0, 12):
                reader._moov()
                self.assertEqual(reader.tell(), 0)
            else:
                with self.assertRaises(NoIndex):
                    reader._moov()
