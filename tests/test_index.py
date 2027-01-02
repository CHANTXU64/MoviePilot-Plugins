"""Only verified audio may precede the first independent video sample."""
import unittest
from fractions import Fraction
from types import SimpleNamespace as Object
from unittest.mock import patch

from trialstream.index import Gap, NoIndex, VerifiedIO, _entry, _landing


class IndexTests(unittest.TestCase):
    def test_sparse_cues_are_loaded_from_origin_before_selecting_a_verified_keyframe(self):
        video = Object(time_base=Fraction(1, 1000))

        def seek(timestamp, *, stream, backward):
            # Seeking forward beyond the last Cue would scan an unavailable cluster.
            self.assertIs(stream, video)
            self.assertTrue(backward)
            self.assertEqual(timestamp, 2000)
            stream.index_entries = [
                Object(timestamp=2000, pos=50, is_keyframe=True),
                Object(timestamp=5000, pos=95, is_keyframe=True),
                Object(timestamp=6000, pos=110, is_keyframe=True),
            ]

        def entry(at):
            return _entry(Object(seek=seek, format=Object(name="matroska,webm")), video,
                          Gap(90, at, 0, None, 4000),
                          100, 3000, Fraction(2), Object(check=lambda: None))

        self.assertEqual(entry(3000), (6000, 110))
        with self.assertRaises(NoIndex):
            entry(4100)

    def test_interleaved_audio_never_crosses_the_gap(self):
        tick = Fraction(1, 1000)
        video = Object(index=0, time_base=tick)
        audio = Object(index=1, time_base=tick)
        container = Object(start_time=0, streams=Object(video=[video], audio=[audio]),
                           seek=lambda *args, **kwargs: None)
        query = Gap(0, 3000, 0, 1, 4000)
        reader = Object(check=lambda: None)

        def landing(audio_start, video_start, *, all_audio=False):
            def packets(*tracks):
                for delta in range(0, 1001, 250):
                    for stream, pos in [(audio, audio_start), (video, video_start)]:
                        yield Object(stream=stream, pos=pos + delta, size=20, is_corrupt=False,
                                     pts=4000 + delta, time_base=tick)
            container.demux = packets
            with patch("trialstream.index._entry", return_value=(4000, 500)), \
                    patch("trialstream.index._independent", return_value=True):
                return _landing(container, reader, query, 100, 3000, all_audio=all_audio)

        self.assertEqual(landing(100, 500), 4000)
        self.assertIsNone(landing(99, 500))
        self.assertIsNone(landing(100, 499))
        self.assertIsNone(landing(2981, 500))
        # A player already on track 1 may skip. A new player whose selection
        # is unknown must wait when track 2 has no verified packets.
        container.streams.audio.append(Object(index=2, time_base=tick))
        self.assertEqual(landing(100, 500), 4000)
        self.assertIsNone(landing(100, 500, all_audio=True))

    def test_moov_can_extend_to_eof_but_no_box_can_escape_file(self):
        for length in (0, 12, 4, 13):
            data = length.to_bytes(4, "big") + b"moovtest"
            reader = VerifiedIO(Object(meta=Object(size=12), read=lambda a, b, block=data, **_: block[a:b]))
            if length in (0, 12):
                reader._moov()
                self.assertEqual(reader.tell(), 0)
            else:
                with self.assertRaises(NoIndex):
                    reader._moov()
