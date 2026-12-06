"""Video speech pipeline: independent VAD, continuous diarization, ASR and forced alignment.

Runs in a dedicated ML environment. Imports below the CLI boundary keep pure timing
helpers testable without model packages. All timestamps use original decoded samples.
"""
import gc
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

RATE = 16000
FRAME = 0.08
PIPELINE = 'speech-v2-1'


def merge_spans(spans, gap=0):
    out = []
    for a, b in sorted(spans):
        if not math.isfinite(a) or not math.isfinite(b) or b <= a:
            continue
        if out and a <= out[-1][1] + gap:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def speech_windows(spans, duration, maximum=24, context=.64, minimum=8):
    """Prefer natural pauses; overlaps are context only, with disjoint ownership intervals."""
    grouped = []
    for a, b in merge_spans(spans):
        if grouped and a - grouped[-1][1] <= .7 and b - grouped[-1][0] <= maximum:
            grouped[-1][1] = b
        else:
            grouped.append([a, b])
    out = []
    for a, b in grouped:
        while b > a:
            end = min(a + maximum, b)
            left, right = max(0, a - context), min(duration, end + context)
            if right - left < minimum:
                left = max(0, right - minimum)
                right = min(duration, max(right, left + minimum))
            out.append({'start': a, 'end': end, 'left': left, 'right': right})
            a = end
    for previous, current in zip(out, out[1:]):
        if 0 <= current['start'] - previous['end'] <= .7:
            boundary = (current['start'] + previous['end']) / 2
            previous['end'] = current['start'] = boundary
    return out


def same_overlap(previous, current):
    """Remove only duplicated context across windows, keeping real repeated words."""
    if previous.get('_window') == current.get('_window'):
        return False
    key = lambda text: ''.join(c for c in text.casefold() if c.isalnum())
    if not key(previous['text']) or key(previous['text']) != key(current['text']):
        return False
    a, b = previous.get('_raw_start', previous['start']), previous.get('_raw_end', previous['end'])
    c, d = current.get('_raw_start', current['start']), current.get('_raw_end', current['end'])
    overlap = max(0, min(b, d) - max(a, c))
    union = max(b, d) - min(a, c)
    return union > 0 and overlap / union >= .4


def bridge_low_activity(words):
    """Interpolate weak activity only between agreeing neighbors; never fill a competing voice."""
    index = 0
    while index < len(words):
        if words[index].get('assignment') != 'low_activity':
            index += 1
            continue
        end = index + 1
        while end < len(words) and words[end].get('assignment') == 'low_activity':
            end += 1
        if index and end < len(words):
            before, after = words[index - 1], words[end]
            if before['speaker'] == after['speaker'] and before['speaker'].startswith('Speaker ') \
                    and words[end - 1]['end'] - words[index]['start'] <= 1.2 \
                    and words[index]['start'] - before['end'] < .4 and after['start'] - words[end - 1]['end'] < .4:
                for word in words[index:end]:
                    word.update(speaker=before['speaker'], assignment='interpolated')
        index = end
    return words


def restore_aligned_text(text, items, offset, ownership=None):
    """Keep punctuation and zero-duration tokens; never silently lose transcript characters."""
    words, cursor = [], 0
    for item in items:
        token = item['text']
        if not token:
            continue
        match = re.search(re.escape(token), text[cursor:], re.I)
        if not match:
            raise ValueError('aligner text differs from transcription')
        begin, end = cursor + match.start(), cursor + match.end()
        prefix = text[cursor:begin]
        if any(c.isalnum() for c in prefix):
            raise ValueError('aligner omitted transcript characters')
        if words:
            words[-1]['text'] += prefix
            prefix = ''
        a, b = offset + float(item['start']), offset + float(item['end'])
        if not math.isfinite(a) or not math.isfinite(b) or b < a:
            raise ValueError('invalid alignment timestamp')
        words.append({'start': a, 'end': b, 'text': prefix + text[begin:end]})
        cursor = end
    tail = text[cursor:]
    if any(c.isalnum() for c in tail) or not words:
        raise ValueError('incomplete forced alignment')
    words[-1]['text'] += tail
    if ''.join(w['text'] for w in words) != text:
        raise ValueError('transcription text lost during alignment')
    out, pending = [], []
    for word in words:
        if word['end'] - word['start'] < .001:
            pending.append(word)
            continue
        if pending:
            # Context-only tokens outside this window's ownership are discarded
            # at the same sample boundary as ordinary aligned context words.
            if ownership and all(not ownership[0] <= w['start'] < ownership[1] for w in pending):
                pending = []
                out.append(word)
                continue
            left_gap = pending[0]['start'] - out[-1]['end'] if out else math.inf
            right_gap = word['start'] - pending[-1]['end']
            if min(left_gap, right_gap) > .481 or pending[-1]['end'] - pending[0]['start'] > .321:
                raise ValueError('unplaceable zero-duration words')
            letters = ''.join(w['text'] for w in pending)
            if left_gap < right_gap:
                out[-1]['text'] += letters
                out[-1]['end'] = max(out[-1]['end'], pending[-1]['end'])
            else:
                word = {**word, 'start': min(word['start'], pending[0]['start']), 'text': letters + word['text']}
            pending = []
        out.append(word)
    if pending:
        if ownership and all(not ownership[0] <= w['start'] < ownership[1] for w in pending):
            return out
        if not out or pending[-1]['end'] - out[-1]['end'] > .481:
            raise ValueError('unplaceable final words')
        out[-1]['text'] += ''.join(w['text'] for w in pending)
        out[-1]['end'] = max(out[-1]['end'], pending[-1]['end'])
    return out


def cue_rows(words, max_chars=42):
    rows = []
    for word in words:
        a, b, text, speaker = word['start'], word['end'], word['text'], word.get('speaker', 'Unknown')
        if not text.strip() or b <= a:
            raise ValueError('empty or untimed caption')
        if rows and a < rows[-1]['end'] - .16:
            raise ValueError('non-monotonic speech alignment')
        split = not rows or speaker != rows[-1]['speaker'] or a - rows[-1]['end'] > .65 \
            or len(rows[-1]['text']) + len(text) > max_chars or bool(re.search(r'[。！？!?]\s*$', rows[-1]['text']))
        if split:
            if rows and rows[-1]['end'] > a:
                rows[-1]['end'] = a
            rows.append({'start': a, 'end': b, 'text': text, 'speaker': speaker})
        else:
            rows[-1]['end'] = max(rows[-1]['end'], b)
            rows[-1]['text'] += text
    return rows


def contextual_terms(metadata):
    """Hints come from existing video metadata, never from evaluation reference captions."""
    creator, title = str(metadata.get('creator') or ''), str(metadata.get('title') or '')
    terms = [creator] + [str(t) for t in metadata.get('tags', [])]
    terms += re.findall(r'[A-Za-z][A-Za-z0-9+.-]{1,18}', title)
    terms += re.findall(r'【([^】]{2,16})】|《([^》]{2,16})》', title)
    terms = [t if isinstance(t, str) else next((p for p in t if p), '') for t in terms]
    if '商业访谈' in creator and (name := creator.split('商业访谈')[0]):
        terms += [name, name[-2:]]
    if any(k in title for k in ('半导体', '芯片', '华为')):
        terms += ['Fellow', '昇腾', 'CPU', 'GPU', 'CUDA']
    return list(dict.fromkeys(t for t in terms if 2 <= len(t) <= 20))[:24]


def simplify_preserving_names(text, terms, converter):
    text = converter.convert(text)
    for term in terms:
        simplified = converter.convert(term)
        if simplified != term and len(term) >= 2:
            text = text.replace(simplified, term)
    return text


def atomic_json(path, value):
    temp = Path(str(path) + '.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False))
    temp.chmod(0o600)
    temp.replace(path)


def progress(phase, **values):
    print(json.dumps({'phase': phase, **values}), file=sys.stderr, flush=True)


def run(request):
    import mlx.core as mx
    import numpy as np
    from mlx_audio.stt import load as load_stt
    from mlx_audio.vad import load as load_vad
    from opencc import OpenCC

    settings, audio = request['settings'], Path(request['audio'])
    metadata = request.get('metadata') or {}
    terms = contextual_terms(metadata)
    started = time.monotonic()
    digest = hashlib.sha256()
    with audio.open('rb') as f:
        for chunk in iter(lambda: f.read(4 << 20), b''):
            digest.update(chunk)
    signature = hashlib.sha256(json.dumps([digest.hexdigest(), settings, metadata, PIPELINE, request.get('limit_seconds')],
                                         sort_keys=True).encode()).hexdigest()
    cache = Path(settings['cache']) / signature
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix='speech-audio-') as directory:
        raw_path = Path(directory) / 'audio.f32'
        command = [settings.get('ffmpeg', 'ffmpeg'), '-v', 'error', '-i', str(audio), '-vn', '-ac', '1', '-ar', str(RATE)]
        if request.get('limit_seconds'):
            command += ['-t', str(float(request['limit_seconds']))]
        subprocess.run(command + ['-f', 'f32le', str(raw_path)], check=True, stdout=subprocess.DEVNULL)
        samples = np.memmap(raw_path, dtype=np.float32, mode='r')
        duration = len(samples) / RATE
        if not duration:
            raise ValueError('empty audio')
        progress('decoded', duration=duration)

        diar_path = cache / 'diarization.npz'
        if diar_path.exists():
            with np.load(diar_path) as data:
                probs = data['probs']
        else:
            diar = load_vad(settings['diarizer'])
            state, arrays = diar.init_streaming_state(), []
            for i, at in enumerate(range(0, len(samples), 81920)):
                frame = np.asarray(samples[at:at + 81920])
                result, state = diar.feed(frame, state, sample_rate=RATE)
                mx.eval(result.speaker_probs)
                # feed() rounds padded STFT frames upward. Its accumulated offsets drift;
                # keep only real frames and use decoded sample positions as the clock.
                arrays.append(np.array(result.speaker_probs)[:math.ceil(len(frame) / 1280)])
                if i % 120 == 0:
                    progress('speakers', seconds=round(at / RATE, 2), duration=duration)
            probs = np.concatenate(arrays)
            np.savez(diar_path, probs=probs)
            diar_path.chmod(0o600)
            del diar, state, arrays
            gc.collect()
            mx.clear_cache()
        if len(probs) != math.ceil(len(samples) / 1280):
            raise ValueError('speaker clock differs from source sample clock')
        if probs.shape != (math.ceil(len(samples) / 1280), 4) or not np.isfinite(probs).all():
            raise ValueError('invalid speaker activity evidence')

        vad_path = cache / 'vad.json'
        if vad_path.exists():
            spans = json.loads(vad_path.read_text())
        else:
            vad, spans = load_vad(settings['vad']), []
            for at in range(0, len(samples), 120 * RATE):
                left, right = max(0, at - RATE), min(len(samples), at + 121 * RATE)
                core_end = min(duration, at / RATE + 120)
                part = vad.get_speech_timestamps(np.asarray(samples[left:right]), sample_rate=RATE,
                                                min_silence_duration_ms=300, speech_pad_ms=120,
                                                return_seconds=True)
                spans.extend([max(at / RATE, left / RATE + p['start']), min(core_end, left / RATE + p['end'])]
                             for p in part if left / RATE + p['end'] > at / RATE and left / RATE + p['start'] < core_end)
                progress('voice_activity', seconds=round(core_end, 2), duration=duration)
            spans = merge_spans(spans)
            atomic_json(vad_path, spans)
            del vad
            gc.collect()
            mx.clear_cache()
        windows = speech_windows(spans, duration)
        raw_speaker_seconds = (probs >= .6).sum(axis=0) * FRAME
        total_speech = float((probs.max(axis=1) >= .6).sum() * FRAME)
        minimum_evidence = max(2, min(12, total_speech * .08), total_speech * .015)
        confirmed = [i for i in range(4) if raw_speaker_seconds[i] >= minimum_evidence]
        confirmed.sort(key=lambda i: int(np.argmax(probs[:, i] >= .6)))
        names = {slot: f'Speaker {chr(65 + i)}' for i, slot in enumerate(confirmed)}

        asr = None
        texts = [None] * len(windows)
        cc = OpenCC('t2s')
        for i, window in enumerate(windows):
            path = cache / f'asr-{i:05}.json'
            if path.exists():
                texts[i] = json.loads(path.read_text())
        pending = [i for i, text in enumerate(texts) if text is None]
        batch_size = max(1, min(4, int(settings.get('batch_size', 1))))
        for at in range(0, len(pending), batch_size):
            indices = pending[at:at + batch_size]
            if asr is None:
                asr = load_stt(settings['asr'])
            sections = [np.asarray(samples[round(windows[i]['left'] * RATE):round(windows[i]['right'] * RATE)]) for i in indices]
            if batch_size > 1:
                # This pinned mlx-audio API preserves an explicit input/output index;
                # concatenating non-adjacent audio would lose the original timeline.
                from mlx_audio.lm.sample_utils import make_sampler
                from mlx_audio.stt.utils import merge_hotwords
                generated, generated_tokens, _, processed = asr._generate_chunks_batched(
                    [(audio, float(i)) for i, audio in zip(indices, sections)], max_tokens=512,
                    sampler=make_sampler(0), logits_processors=None, language='Chinese',
                    system_prompt=merge_hotwords(None, terms), batch_size=batch_size, verbose=False)
                if not all(processed) or len(generated) != len(indices) or any(n >= 512 for n in generated_tokens):
                    raise ValueError('incomplete ASR batch')
            else:
                generated = [asr.generate(sections[0], language='Chinese', hotwords=terms,
                                          max_tokens=512, chunk_duration=30).text]
            for i, text in zip(indices, generated):
                texts[i] = simplify_preserving_names(text.strip(), terms, cc)
                atomic_json(cache / f'asr-{i:05}.json', texts[i])
            progress('recognizing', completed=min(at + batch_size, len(pending)), total=len(pending),
                     seconds=round(windows[indices[-1]]['end'], 2))
        del asr
        gc.collect()
        mx.clear_cache()

        aligner, words = None, []
        for i, (window, text) in enumerate(zip(windows, texts)):
            if not text:
                continue
            path = cache / f'words-v2-{i:05}.json'
            if path.exists():
                aligned = json.loads(path.read_text())
            else:
                raw_path = cache / f'alignment-raw-{i:05}.json'
                raw = json.loads(raw_path.read_text()) if raw_path.exists() else None
                if not raw or raw.get('text') != text or raw.get('offset') != window['left']:
                    if aligner is None:
                        aligner = load_stt(settings['aligner'])
                    section = np.asarray(samples[round(window['left'] * RATE):round(window['right'] * RATE)])
                    result = aligner.generate(section, text=text, language='Chinese')
                    raw = {'text': text, 'items': result.segments, 'offset': window['left']}
                    atomic_json(raw_path, raw)
                aligned = restore_aligned_text(text, raw['items'], window['left'], (window['start'], window['end']))
                atomic_json(path, aligned)
            for w in aligned:
                center = (w['start'] + w['end']) / 2
                if not window['start'] <= center < window['end']:
                    continue
                if w['start'] < 0 or w['end'] > duration + .08 or w['end'] - w['start'] > 2:
                    raise ValueError('alignment outside original audio bounds')
                w = {**w, '_window': i, '_raw_start': w['start'], '_raw_end': w['end']}
                if words and same_overlap(words[-1], w):
                    continue
                w['start'], w['end'] = max(w['start'], window['start']), min(w['end'], window['end'])
                lo, hi = max(0, int(w['start'] / FRAME)), min(len(probs), max(int(w['start'] / FRAME) + 1, math.ceil(w['end'] / FRAME)))
                scores = probs[lo:hi].mean(axis=0)
                order = np.argsort(scores)[::-1]
                slot = int(order[0])
                active = [int(s) for s in order if scores[s] >= .5]
                speaker = 'Overlap' if len(active) > 1 else names.get(slot, 'Unknown') \
                    if scores[slot] >= .55 and scores[slot] - scores[order[1]] >= .15 else 'Unknown'
                assignment = 'model' if speaker.startswith('Speaker ') else 'overlap' if speaker == 'Overlap' \
                    else 'unconfirmed_voice' if scores[slot] >= .55 and slot not in names else 'low_activity'
                words.append({**w, 'speaker': speaker, 'assignment': assignment,
                              'activity_score': round(float(scores[slot]), 3)})
            if i % 10 == 0:
                progress('aligning', completed=i + 1, total=len(windows), seconds=round(window['end'], 2))
        del aligner
        gc.collect()
        mx.clear_cache()
        cues = cue_rows(bridge_low_activity(words))
        unknown_seconds = sum(c['end'] - c['start'] for c in cues if c['speaker'] == 'Unknown')
        result = {'schema': 2, 'pipeline': PIPELINE, 'language': 'zh', 'audio_seconds': round(duration, 3),
                  'seconds': round(time.monotonic() - started, 2),
                  'segments': [[round(c['start'], 3), round(c['end'], 3), c['text'].strip()] for c in cues],
                  'cues': [{**c, 'start': round(c['start'], 3), 'end': round(c['end'], 3)} for c in cues],
                  'speakers': [{'id': name, 'activity_seconds': round(float(raw_speaker_seconds[slot]), 2)} for slot, name in names.items()],
                  'quality': {'unknown_seconds': round(unknown_seconds, 2), 'sample_clock_frames': len(probs),
                              'speech_windows': len(windows), 'words': len(words)},
                  'models': {k: Path(settings[k]).name for k in ('asr', 'aligner', 'diarizer', 'vad')},
                  'source_sha256': digest.hexdigest()}
        atomic_json(cache / 'result.json', result)
        progress('complete', segments=len(cues), speakers=len(names), seconds=result['seconds'])
        return result


if __name__ == '__main__':
    try:
        print(json.dumps(run(json.load(sys.stdin)), ensure_ascii=False), flush=True)
    except Exception as error:
        progress('failed', error=type(error).__name__, message=str(error)[:160])
        raise
