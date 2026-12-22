"""Offline Korean speech synthesis. Run in its own process for eSpeak's global state."""
import ctypes as c
import sys
import wave
from pathlib import Path


def synthesize(text, dest):
    model = Path(__file__).resolve().parent.parent/'models'/'supertonic-2'
    if model.is_dir():
        from supertonic import TTS
        import soundfile
        tts = TTS(model='supertonic-2', model_dir=model, auto_download=False, intra_op_num_threads=2)
        audio, _ = tts.synthesize(text, tts.get_voice_style('F1'), lang='ko', total_steps=5)
        soundfile.write(str(dest), audio.reshape(-1), tts.sample_rate)
        return
    _espeak(text, dest)


def _espeak(text, dest):
    import espeakng_loader as loader
    lib = c.CDLL(str(loader.get_library_path()))
    rate = lib.espeak_Initialize(2, 0, str(Path(loader.get_data_path()).parent).encode(), 0)
    if rate <= 0 or lib.espeak_SetVoiceByName(b'ko') != 0:
        raise RuntimeError('Korean voice unavailable')
    samples = []
    @c.CFUNCTYPE(c.c_int, c.POINTER(c.c_short), c.c_int, c.c_void_p)
    def collect(buf, count, events):
        if buf and count > 0:
            samples.append(c.string_at(buf, count * 2))
        return 0
    lib.espeak_SetSynthCallback(collect)
    data = text.strip().encode('utf-8')
    if not data or lib.espeak_Synth(data, c.c_size_t(len(data)+1), 0, 1, 0, 1, None, None) or not samples:
        raise RuntimeError('speech synthesis failed')
    with wave.open(str(dest), 'wb') as out:
        out.setparams((1, 2, rate, 0, 'NONE', 'NONE'))
        out.writeframes(b''.join(samples))


if __name__ == '__main__':
    synthesize(sys.stdin.read(1200), sys.argv[1])
