"""音频播放测试：本地文件格式转换 + MCI 调用顺序。

重点回归：MCI 的 ``play`` 是异步的，必须 ``play ... wait`` 播完再 ``close``。
以前是 play 之后立刻 close，等于把声音掐断，表现为「换了本地音源但不响」。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
import wave
from array import array
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import audio as audio_mod  # noqa: E402
from core.audio import AudioPlayer  # noqa: E402
from core.models import normalize_sound_source, sound_source_label  # noqa: E402
from core.resources import bundled_sound_path  # noqa: E402


def write_wav(path: Path, *, rate: int = 44100, width: int = 2, channels: int = 1,
              seconds: float = 0.2) -> Path:
    frames = int(rate * seconds)
    if width == 1:
        data = bytes([128] * frames * channels)
    elif width == 2:
        samples = array("h", [1000] * (frames * channels))
        data = samples.tobytes()
    else:  # 24bit
        data = b"\x01\x02\x03" * frames * channels
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(width)
        writer.setframerate(rate)
        writer.writeframes(data)
    return path


class FakeMci:
    """记录 mciSendStringW 的命令序列，不真的发声。"""

    def __init__(self) -> None:
        self.commands: list[str] = []

    def mciSendStringW(self, command, buf, size, callback):  # noqa: ANN001, N802
        self.commands.append(command)
        return 0


class AudioTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.player = AudioPlayer()
        self.tmp = Path(tempfile.mkdtemp(prefix="kcd-audio-test-"))

    def tearDown(self) -> None:
        self.player.shutdown()
        for item in self.tmp.glob("*"):
            item.unlink(missing_ok=True)
        self.tmp.rmdir()


class TestWavConversion(AudioTestCase):
    def test_keeps_source_sample_rate(self):
        """采样率必须沿用源文件，否则音调会被拉快/拉慢。"""
        src = write_wav(self.tmp / "a.wav", rate=44100)
        out = self.player._scaled_wav(str(src), 0.8)
        self.assertIsNotNone(out)
        with wave.open(out, "rb") as reader:
            self.assertEqual(reader.getframerate(), 44100)
            self.assertEqual(reader.getsampwidth(), 2)
            self.assertEqual(reader.getnchannels(), 1)

    def test_22050_stays_22050(self):
        src = write_wav(self.tmp / "b.wav", rate=22050)
        out = self.player._scaled_wav(str(src), 1.0)
        with wave.open(out, "rb") as reader:
            self.assertEqual(reader.getframerate(), 22050)

    def test_eight_bit_is_upgraded_to_sixteen(self):
        src = write_wav(self.tmp / "c.wav", rate=8000, width=1)
        out = self.player._scaled_wav(str(src), 0.5)
        self.assertIsNotNone(out)
        with wave.open(out, "rb") as reader:
            self.assertEqual(reader.getsampwidth(), 2)
            self.assertEqual(reader.getframerate(), 8000)

    def test_stereo_is_downmixed(self):
        src = write_wav(self.tmp / "d.wav", rate=44100, channels=2)
        out = self.player._scaled_wav(str(src), 1.0)
        with wave.open(out, "rb") as reader:
            self.assertEqual(reader.getnchannels(), 1)

    def test_24bit_falls_back_to_mci(self):
        """24bit winsound 播不了，应返回 None 交给 MCI。"""
        src = write_wav(self.tmp / "e.wav", width=3)
        self.assertIsNone(self.player._scaled_wav(str(src), 1.0))

    def test_volume_scales_samples(self):
        src = write_wav(self.tmp / "f.wav", rate=22050)
        out = self.player._scaled_wav(str(src), 0.5)
        with wave.open(out, "rb") as reader:
            samples = array("h")
            samples.frombytes(reader.readframes(reader.getnframes()))
        self.assertEqual(max(abs(v) for v in samples), 500)


class TestPlaybackPath(AudioTestCase):
    def test_missing_file_reports_error(self):
        ok = self.player._play_once("file:Z:/nowhere/none.mp3", 0.8)
        self.assertFalse(ok)
        self.assertIn("不存在", self.player.last_error or "")

    def test_mci_waits_before_close(self):
        """回归：必须是 play ... wait 之后才 close，否则声音被掐断。"""
        fake = FakeMci()
        src = write_wav(self.tmp / "g.wav", width=3)  # 走 MCI 分支
        with mock.patch.object(audio_mod, "_winmm", return_value=fake):
            ok = self.player._play_mci(str(src), 0.8)
        self.assertTrue(ok)
        joined = " | ".join(fake.commands)
        self.assertTrue(any(cmd.startswith("play") and "wait" in cmd for cmd in fake.commands),
                        f"play 必须带 wait：{joined}")
        play_index = next(i for i, c in enumerate(fake.commands) if c.startswith("play"))
        close_index = next(i for i, c in enumerate(fake.commands) if c.startswith("close"))
        self.assertLess(play_index, close_index, f"close 必须在 play 之后：{joined}")

    def test_mci_open_failure_sets_error(self):
        class BrokenMci:
            def mciSendStringW(self, command, buf, size, callback):  # noqa: ANN001, N802
                return 1

        with mock.patch.object(audio_mod, "_winmm", return_value=BrokenMci()):
            ok = self.player._play_mci("whatever.mp3", 0.8)
        self.assertFalse(ok)
        self.assertIn("无法打开", self.player.last_error or "")

    def test_preset_still_plays(self):
        self.assertTrue(self.player._play_once("preset:ding", 0.5))
        self.assertIsNone(self.player.last_error)


class TestBundledSounds(unittest.TestCase):
    """随程序分发的两个 mp3（assets/sounds/）。"""

    def test_files_exist(self):
        for key in ("30min", "60min"):
            path = bundled_sound_path(key)
            self.assertIsNotNone(path, f"缺少内置音频 {key}")
            self.assertTrue(Path(path).is_file())
            self.assertGreater(Path(path).stat().st_size, 1000)

    def test_unknown_key_returns_none(self):
        self.assertIsNone(bundled_sound_path("nope"))

    def test_label(self):
        self.assertEqual(sound_source_label("bundle:30min"), "内置：30 分钟到啦")
        self.assertEqual(sound_source_label("bundle:60min"), "内置：60 分钟到啦")

    def test_legacy_file_path_is_migrated(self):
        """老配置指向桌面同名 mp3 时，自动改成内置版本，不再依赖外部文件。"""
        self.assertEqual(
            normalize_sound_source("file:D:/desktop/价格行为/30分钟到啦.mp3"),
            "bundle:30min",
        )
        self.assertEqual(
            normalize_sound_source(r"file:C:\Users\x\Desktop\60分钟到啦.mp3"),
            "bundle:60min",
        )
        # 其它文件保持原样
        self.assertEqual(
            normalize_sound_source("file:D:/music/other.mp3"),
            "file:D:/music/other.mp3",
        )

    def test_bundled_goes_through_mci(self):
        fake = FakeMci()
        player = AudioPlayer()
        try:
            with mock.patch.object(audio_mod, "_winmm", return_value=fake):
                ok = player._play_once("bundle:30min", 0.8)
        finally:
            player.shutdown()
        self.assertTrue(ok)
        self.assertTrue(any(cmd.startswith("play") and "wait" in cmd for cmd in fake.commands))


if __name__ == "__main__":
    unittest.main(verbosity=2)
