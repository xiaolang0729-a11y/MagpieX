"""Decode bounded iLink voice bytes offline in the restricted media worker only."""

import wave
from io import BytesIO

RATE = 16_000
SECONDS = 60
PCM_RATES = (8000, 12000, RATE, 24000, 32000, 44100, 48000)
MAX_PCM = SECONDS * RATE * 2


def _silk(payload):
    # Tencent prepends 0x02 to the SILK header. Decode each internal 20 ms
    # frame, including multi-frame packets, instead of trusting playtime.
    from pysilk.backends.cffi._silk import ffi, lib

    size = ffi.new("int32_t *")
    if lib.SKP_Silk_SDK_Get_Decoder_Size(size) or not 0 < size[0] <= 1024 * 1024:
        raise ValueError
    state = ffi.new("uint8_t[]", size[0])
    if lib.SKP_Silk_SDK_InitDecoder(state):
        raise ValueError
    control = ffi.new("SKP_SILK_SDK_DecControlStruct *")
    control.API_sampleRate = RATE
    frame = ffi.new("int16_t[480]")  # maximum 20 ms frame at 24 kHz
    count = ffi.new("int16_t *")
    result = bytearray()
    pos = 10 if payload[0] == 2 else 9
    while pos < len(payload):
        if pos + 2 > len(payload):
            raise ValueError
        length = int.from_bytes(payload[pos : pos + 2], "little")
        pos += 2
        if length == 0xFFFF and pos == len(payload):
            break
        if not 1 <= length <= 1024 or pos + length > len(payload):
            raise ValueError
        packet = ffi.from_buffer("uint8_t[]", payload[pos : pos + length])
        pos += length
        for _ in range(5):  # A SILK packet contains at most five 20 ms frames.
            if len(result) >= MAX_PCM:
                raise ValueError
            if lib.SKP_Silk_SDK_Decode(state, control, 0, packet, length, frame, count):
                raise ValueError
            if count[0] != RATE // 50:
                raise ValueError
            result.extend(ffi.buffer(frame, count[0] * 2))
            if not control.moreInternalDecoderFrames:
                break
        else:
            raise ValueError
    return bytes(result)


def _audio(payload, pcm_rate):
    import av

    from .visuals import _AUDIO_FORMATS, _open_media

    if payload.startswith((b"#!AMR\n", b"#!AMR-WB\n")):
        demuxer, codecs = "amr", ("amrnb", "amrwb")
    elif payload.startswith(b"OggS"):
        demuxer, codecs = "ogg", ("speex", "opus")
    elif payload.startswith(b"RIFF") and payload[8:12] == b"WAVE":
        if int.from_bytes(payload[4:8], "little") > len(payload) - 8:
            raise ValueError
        demuxer, codecs = _AUDIO_FORMATS[".wav"]
    elif payload.startswith(b"ID3") or len(payload) > 2 and payload[0] == 255 and payload[1] & 0xE6 == 0xE2:
        demuxer, codecs = _AUDIO_FORMATS[".mp3"]
    elif pcm_rate in PCM_RATES and len(payload) % 2 == 0 and len(payload) <= pcm_rate * SECONDS * 2:
        # Only raw mono PCM explicitly declared by iLink gets this fallback.
        wav = BytesIO()
        with wave.open(wav, "wb") as dest:
            dest.setparams((1, 2, pcm_rate, 0, "NONE", ""))
            dest.writeframes(payload)
        payload = wav.getvalue()
        demuxer, codecs = _AUDIO_FORMATS[".wav"]
    else:
        raise ValueError

    with _open_media(payload, demuxer, codecs) as container:
        (stream,) = container.streams.audio
        codec = stream.codec_context
        channels = codec.channels
        if len(container.streams) != 1 or codec.name not in codecs or channels not in (1, 2):
            raise ValueError
        rate = codec.sample_rate
        if not 8000 <= rate <= 96000:
            raise ValueError
        codec.thread_count = 1
        resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
        pcm = bytearray()
        total = 0

        def append(source):
            for frame in resampler.resample(source):
                if len(pcm) + frame.samples * 2 > MAX_PCM:
                    raise ValueError
                pcm.extend(bytes(frame.planes[0])[: frame.samples * 2])

        for frame in container.decode(stream):
            if frame.sample_rate != rate or frame.layout.nb_channels != channels or frame.samples <= 0:
                raise ValueError
            total += frame.samples
            if total > rate * SECONDS:
                raise ValueError
            frame.pts = None
            append(frame)
        append(None)
        return bytes(pcm)


def decode(payload, pcm_rate):
    if not 0 < len(payload) <= 10 << 20:
        raise ValueError
    if payload.startswith((b"\x02#!SILK_V3", b"#!SILK_V3")):
        pcm = _silk(payload)
    else:
        pcm = _audio(payload, pcm_rate)
    if not 0 < len(pcm) <= MAX_PCM or len(pcm) % 2:
        raise ValueError
    return pcm
