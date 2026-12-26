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
# Version the model inputs separately from the derived word timing rules.
INFERENCE_CACHE = 'speech-pcm-v1'
PIPELINE = 'speech-v2-6'
MAX_TOKEN_GAP = .481
MAX_TOKEN_SPAN = .321
ASR_LIMIT = 512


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


def _attach_untimed(pending, out, right, ownership, spans):
    """Join a run in order. Never let it bridge a long pause or a window boundary."""
    if not pending:
        return
    if any(a['start'] > b['start'] for a, b in zip(pending, pending[1:])):
        raise ValueError('non-monotonic speech alignment')
    left = out[-1] if out else None
    start, end = pending[0]['start'], pending[-1]['end']
    # Negative gaps cannot be used to bypass the distance check. Use the
    # same overlap tolerance as cue_rows and never cross a whole neighbor.
    if ((left and (start < left['start'] - .001 or start < left['end'] - .16))
            or (right and (end > right['end'] + .001 or end > right['start'] + .16))):
        raise ValueError('non-monotonic speech alignment')
    # A short, independently detected utterance can consist entirely of tokens
    # without duration. Use its real VAD interval once, never invent word times.
    if ownership and end - start <= MAX_TOKEN_SPAN:
        for a, b in spans:
            if not (ownership[0] <= a <= start <= end < b <= ownership[1]
                    and (not left or a >= left['end']) and (not right or b <= right['start'])):
                continue
            # A leading token can be stamped at the very end of the first
            # utterance. Only use the remaining voiced tail, never stretch it
            # to the next utterance or backwards across the rest of this one.
            if (not left and right and a == ownership[0] and 1 < b - a <= 2
                    and .001 <= b - start <= MAX_TOKEN_GAP and right['start'] - end > MAX_TOKEN_GAP
                    and any(b < c <= right['start'] < d for c, d in spans)):
                a = start
            if .001 <= b - a <= 1:
                out.append(dict(start=a, end=b, text=''.join(t['text'] for t in pending), timing='vad'))
                return

    # Split once at the closest anchor. Tokens at the same instant stay together.
    split = 0
    for token in pending:
        left_gap = token['start'] - left['end'] if left else math.inf
        right_gap = right['start'] - token['end'] if right else math.inf
        if left_gap >= right_gap:
            break
        split += 1
    before, after = pending[:split], pending[split:]
    if ((before and before[-1]['end'] - left['end'] > MAX_TOKEN_GAP)
            or (after and (not right or right['start'] - after[0]['start'] > MAX_TOKEN_GAP))
            or any(group and group[-1]['end'] - group[0]['start'] > MAX_TOKEN_SPAN
                   for group in (before, after))):
        raise ValueError('unplaceable zero-duration words' if right else 'unplaceable final words')
    if before:
        left['text'] += ''.join(w['text'] for w in before)
        if ownership and before[-1]['end'] > left['end']:
            left['_untimed_tail'] = True
        left['end'] = max(left['end'], before[-1]['end'])
    if after:
        right['text'] = ''.join(w['text'] for w in after) + right['text']
        right['start'] = min(right['start'], after[0]['start'])


def _owned_tokens(text, items, offset, ownership):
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
    # Validate the entire transcript first. Assign ownership before any merge:
    # context words cannot pull a neighboring token across the window boundary.
    if not ownership:
        return words
    first, limit = (round(t * RATE) for t in ownership)
    selected = []
    for word in words:
        untimed = word['end'] - word['start'] < .001
        anchor = word['start'] if untimed else (word['start'] + word['end']) / 2
        # Different context offsets can represent the same boundary sample
        # with different floats. Assign it exactly once on the source clock.
        if first <= round(anchor * RATE) < limit:
            selected.append(word)
    return selected


def restore_aligned_text(text, items, offset, ownership=None, spans=()):
    out, pending = [], []
    for word in _owned_tokens(text, items, offset, ownership):
        if word['end'] - word['start'] < .001:
            pending.append(word)
            continue
        _attach_untimed(pending, out, word, ownership, spans)
        pending = []
        out.append(word)
    _attach_untimed(pending, out, None, ownership, spans)
    return out


def window_words(aligned, window, spans, duration):
    """Check time bounds, including cached words, before assigning speakers."""
    for word in aligned:
        a, b = word['start'], word['end']
        if not 0 <= a < b <= duration + .08:
            raise ValueError('alignment outside original audio bounds')
        if b - a > 2:
            # A short isolated utterance can be padded on BOTH sides for the
            # model. Only clip when one owned token covers the entire detected
            # utterance, with no pause, another word or artificial boundary.
            start, end = window['start'], window['end']
            if not (len(aligned) == 1 and a <= start <= (a + b) / 2 < end <= b
                    and window['left'] <= a and b <= window['right'] and 0 < end - start <= 2
                    and any(x == start and y == end for x, y in spans)):
                raise ValueError('alignment outside original audio bounds')
            word = dict(word, start=start, end=end, timing='vad')
        yield word


def align_window(raw, window, spans, duration, realign):
    """Retry a timing failure locally, without moving text between neighboring windows."""
    bounds = window['start'], window['end']

    def restore(text, items, offset):
        aligned = restore_aligned_text(text, items, offset, bounds, spans)
        words = list(window_words(aligned, window, spans, duration))
        cue_rows(words, spans=spans)
        return words

    try:
        return restore(raw['text'], raw['items'], raw['offset']), False
    except ValueError as error:
        if str(error) not in ('unplaceable zero-duration words', 'unplaceable final words',
                              'alignment outside original audio bounds'):
            raise
        tokens = _owned_tokens(raw['text'], raw['items'], raw['offset'], bounds)
        if not tokens or any(t['start'] < 0 or t['end'] > duration + FRAME for t in tokens):
            raise
        expected = ''.join(w['text'] for w in tokens)
        # Preserve original ownership. Vary only the aligner's padding first.
        for pad in (.08, .48, .72):
            items, offset = realign(raw['text'], window['left'], window['right'], pad)
            try:
                retry = restore(raw['text'], items, offset)
            except ValueError:
                continue
            if retry and ''.join(w['text'] for w in retry) == expected:
                return retry, True
        # A single context token spanning several utterances can still make
        # every full-window pass unusable. Isolate independent speech spans
        # only when every original token has one unambiguous owner.
        groups = []
        for a, b in spans:
            if bounds[0] <= a < b <= bounds[1]:
                group = [t for t in tokens if a <= (t['start'] + t['end']) / 2 < b]
                if group:
                    groups.append((a, b, group))
        if len(groups) > 1 and [t for _, _, g in groups for t in g] == tokens:
            parts = []
            for a, b, group in groups:
                text = ''.join(t['text'] for t in group)
                # A dense run of untimed words can require a different frame
                # offset in each utterance. Never transfer words between them.
                part = []
                for pad in (None, .08, .32, .48):
                    items, offset = realign(text, a, b, pad)
                    try:
                        aligned = restore_aligned_text(text, items, offset, (a, b), [(a, b)])
                        attempt = [dict(t, start=max(a, t['start']), end=min(b, t['end']))
                                   for t in window_words(aligned, window, spans, duration)]
                        cue_rows(attempt)
                    except ValueError:
                        continue
                    if ''.join(t['text'] for t in attempt) == text:
                        part = attempt
                        break
                if not part and len(group) == 1 and group[0]['start'] <= a < b <= group[0]['end'] and b-a <= 2:
                    # A single token that covers the entire short utterance.
                    part = [dict(text=text, start=a, end=b, timing='vad')]
                if ''.join(t['text'] for t in part) != text:
                    break
                parts.extend(part)
            else:
                cue_rows(parts, spans=spans)
                return parts, True
        # Long continuous speech may have no independent break to split on.
        # Remove neighboring context and retry just the owned transcript.
        for pad in (None, .24, .16, .64):
            items, offset = realign(expected, *bounds, pad)
            try:
                retry = restore(expected, items, offset)
            except ValueError:
                continue
            if retry and ''.join(w['text'] for w in retry) == expected:
                return retry, True
        raise


def _pause_trials(words, i, a, b, align, duration):
    """Return local token positions in source ms. No generated text is ever copied to the transcript."""
    def key(text):
        return ''.join(c for c in text.lower() if c.isalnum())

    window = words[i].get('_window')
    seen = set()
    for context, margin in ((1.35, .02), (1.35, .16), (1.35, .36),
                            (2.8, .02), (2.8, .16), (2.8, .36),
                            (1.9, .08), (2.25, .24), (3.5, .04)):
        lo, hi = i, i + 1
        while lo and words[lo - 1].get('_window') == window and words[lo - 1]['start'] >= a - context:
            lo -= 1
        while hi < len(words) and words[hi].get('_window') == window and words[hi]['end'] <= b + context:
            hi += 1
        text = ''.join(w['text'] for w in words[lo:hi])
        target = len(key(''.join(w['text'] for w in words[lo:i])))
        if not target or len(text) > 128:
            return
        # Real surrounding audio, never synthesized padding. Clip to the source sample grid.
        start = max(0, round((words[lo]['start'] - margin) * RATE)) / RATE
        end = round(min(duration, words[hi - 1]['end'] + margin) * RATE) / RATE
        if (start, end) in seen or not 0 < end - start <= 8:
            continue
        seen.add((start, end))
        try:
            items, offset = align(text, start, end)
            if not math.isfinite(offset) or abs(offset - start) > 1 / RATE:
                return
            clocks, keys = [], []
            for item in items:
                token = key(item['text'])
                left, right = offset + float(item['start']), offset + float(item['end'])
                if not start - .001 <= left <= right <= end + .08 or len(clocks) + len(token) > len(text):
                    return
                keys.append(token)
                clocks.extend([(round(left * 1000), round(right * 1000))] * len(token))
            if ''.join(keys) != key(text):
                return
            yield clocks[target - 1], clocks[target], clocks[target + 1] if target + 1 < len(clocks) else None
        except (ValueError, TypeError, IndexError, KeyError, OverflowError):
            return


def refine_pauses(words, spans, probs, align, duration):
    """Only repair a stretched syllable or an untimed final token with corroborating local evidence."""
    from statistics import median

    if not words or not spans or len(probs) != math.ceil(round(duration * RATE) / 1280):
        return 0
    # A linear scan and cheap gates first. Bound the number of optional model passes on long recordings.
    budget = max(2, math.ceil(duration / 300))
    i = fixes = 0
    for (_, a), (b, stop) in zip(spans, spans[1:]):
        if not 250 <= round((b - a) * 1000) <= 700:
            continue
        while i < len(words) and words[i]['end'] <= a:
            i += 1
        if i == len(words) or not budget:
            break
        if not i:
            continue
        w = words[i]
        if (w.get('speaker') != 'Unknown' or w.get('assignment') != 'low_activity'
                or w.get('timing') == 'vad' or words[i - 1].get('_window') != w.get('_window')):
            continue
        start, end = round(w['start'] * 1000), round(w['end'] * 1000)
        left, right = round(a * 1000), round(b * 1000)
        previous = round(words[i - 1]['end'] * 1000)
        following = words[i + 1]['start'] if i + 1 < len(words) else duration
        if not 0 <= previous <= start < right < end <= round(min(stop, following) * 1000):
            continue
        letters = sum(c.isalnum() for c in w['text'])
        stretched = letters == 1 and start < left and end - start >= 600
        paired = letters == 2 and start < left and end - start >= 900
        tail = (letters == 2 and w.get('_untimed_tail') and left <= start and previous < left
                and start - previous >= 250 and end - right <= 240)
        if not (stretched or paired or tail):
            continue
        # A fading voice can leave a weak tail. For a very long single syllable
        # require at least six quiet frames and unanimous votes on the side.
        frames = probs[(left + 79) // 80:right // 80]
        if not len(frames) or any(not all(0 <= score < .25 for score in frame) for frame in frames):
            continue
        peaks = [float(max(frame)) for frame in frames]
        fading = max(peaks) >= .12
        if fading and (not stretched or end - start < 1250 or len(peaks) < 6 or sum(peaks) > .18 * len(peaks)):
            continue
        voices = {k for frame in probs[start // 80:(end + (80 if tail else 0) + 79) // 80]
                  for k, score in enumerate(frame) if score >= .5}
        neighbors = {x.get('speaker') for x in words[i - 1:i + 2] if
                     x['end'] >= w['start'] - .4 and x['start'] <= w['end'] + .4} - {'Unknown'}
        if len(voices) > 1 or len(neighbors) > 1 or 'Overlap' in neighbors:
            continue
        budget -= 1
        votes = list(_pause_trials(words, i, a, b, align, duration))
        if len(votes) != 9:
            continue
        if stretched:
            onsets = [u for prev, (u, v), _ in votes if prev[1] <= (left if fading else min(left, previous + 80))
                      and right - 40 <= u <= end - 80 and v - u >= 79 and v <= end + 80]
            if len(onsets) >= (9 if fading else 8) and max(onsets) - min(onsets) <= 100:
                w['start'] = round(median(onsets)) / 1000
                fixes += 1
            elif (all(start - 80 <= u <= v <= left - 40 and nxt and nxt[0] >= right
                      for _, (u, v), nxt in votes)
                  and sum(abs(u - start) <= 80 for _, (u, v), _ in votes) >= 6
                  and sum(v - u >= 79 for _, (u, v), _ in votes) >= 5):
                # All contexts put the syllable before the pause. Keep the
                # latest supported ending so the sound is never cut short.
                latest = max(v for _, (_, v), _ in votes)
                if latest >= start + 80:
                    w['end'] = latest / 1000
                    fixes += 1
        elif paired:
            # Two characters can share a timestamp. Only shorten their joint
            # interval when every local reading ends before the same pause.
            if (all(last and first[0] <= first[1] <= last[0] <= last[1] <= left - 40
                    and last[1] - first[0] >= 79 for _, first, last in votes)
                    and sum(abs(first[0] - start) <= 80 for _, first, _ in votes) >= 6):
                latest = max(last[1] for _, _, last in votes)
                if latest >= start + 120:
                    w['end'] = latest / 1000
                    fixes += 1
        else:
            if not all(last and left - 80 <= first[0] < right < last[0] and
                       first[1] <= last[0] and end - 80 <= last[0] <= end for _, first, last in votes):
                continue
            ends = [last[1] for _, _, last in votes]
            # Include zero-duration votes in the median. Never extend across the next word or speech span.
            proposed = median(ends) / 1000
            if (sum(last[1] - last[0] >= 79 for _, _, last in votes) >= 6
                    and max(ends) - min(ends) <= 80 and 0 < median(ends) - end <= 80
                    and proposed <= min(duration, following, stop)):
                w['end'] = proposed
                fixes += 1
    return fixes


def cue_rows(words, max_chars=42, spans=()):
    """Never preview the next utterance while a confirmed pause is still ahead."""
    # VAD already includes 120 ms padding on both sides. Leave the remaining
    # quarter-second or longer gap blank if word centers straddle it.
    gaps = iter((b, c) for (_, b), (c, _) in zip(spans, spans[1:]) if c - b >= .25)
    gap = next(gaps, None)
    previous_center = None
    previous_window = None
    rows = []
    for word in words:
        a, b, text, speaker = word['start'], word['end'], word['text'], word.get('speaker', 'Unknown')
        if not text.strip() or b <= a:
            raise ValueError('empty or untimed caption')
        if rows and a < rows[-1]['end'] - .16:
            raise ValueError('non-monotonic speech alignment')
        center = (a + b) / 2
        paused = False
        # Padded VAD can contain an audible edge on either side. Preserve the
        # aligned times there, splitting only at a natural punctuation break.
        if rows and gap and not (previous_center <= gap[0] and gap[1] <= center):
            delta = round(1000 * (a - rows[-1]['end']))
            punctuation = (delta >= 80 and rows[-1]['end'] < gap[1] and round(a * 1000) >= round(gap[0] * 1000)
                           and rows[-1]['text'].rstrip().endswith(tuple('，、,：:；;')))
            # Adjacent input windows own disjoint utterances. A short word
            # may begin one model frame before the padded right edge.
            boundary = (previous_window is not None and word.get('_window') is not None
                        and previous_window != word['_window'] and delta >= 250
                        and rows[-1]['end'] <= gap[0]
                        and round((gap[1] - a) * RATE) <= round(FRAME * RATE))
            if punctuation or boundary:
                paused = True
                gap = next(gaps, None)
        while gap and gap[1] <= center:
            if previous_center is not None and previous_center <= gap[0]:
                rows[-1]['end'] = min(rows[-1]['end'], gap[0])
                a = max(a, gap[1])
                paused = True
            gap = next(gaps, None)
        previous_center = center
        previous_window = word.get('_window')
        split = not rows or paused or speaker != rows[-1]['speaker'] or a - rows[-1]['end'] > .65 \
            or b - rows[-1]['start'] > 5 \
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


def repetition_loop(text):
    """Detect long exact decoding loops, not a speaker repeating a short phrase."""
    if len(text) < 24:
        return False
    return bool(re.search(r'(.)\1{23,}|(.{2,12})\2{11,}', text, re.S))


def decode_sections(ids, audio, generate):
    """Stop obvious loops early. A busy short utterance still gets the full token budget."""
    limit = min(ASR_LIMIT, max(96, math.ceil(max(map(len, audio)) / RATE * 12)))
    texts, counts, _, processed = generate(ids, audio, limit)
    if not len(ids) == len(texts) == len(counts) == len(processed):
        raise ValueError('incomplete ASR batch')
    if limit < ASR_LIMIT:
        for i, count in enumerate(counts):
            if count >= limit and not repetition_loop(texts[i]):
                more, sizes, _, flags = generate([ids[i]], [audio[i]], ASR_LIMIT)
                if not len(more) == len(sizes) == len(flags) == 1:
                    raise ValueError('incomplete ASR batch')
                texts[i], counts[i], processed[i] = more[0], sizes[0], flags[0]
    return texts, counts, processed


def recognize_batch(indices, sections, decode, save, core_audio=None):
    """Persist good members first. Retry only suspect inputs, dropping hints and then context."""
    def checked(ids, audio, attempt):
        if len(audio) != len(ids):
            raise ValueError('incomplete ASR batch')
        texts, counts, processed = decode(ids, audio, attempt)
        if not len(ids) == len(texts) == len(counts) == len(processed):
            raise ValueError('incomplete ASR batch')
        return zip(ids, audio, texts, counts, processed)

    pending = []
    for i, audio, text, count, complete in checked(indices, sections, 0):
        if not complete or count >= ASR_LIMIT or repetition_loop(text):
            pending.append((i, audio))
        else:
            save(i, text)
    for i, audio in pending:
        for attempt in ((1, 2, 3) if core_audio else (1, 2)):
            # The eight-second context of an isolated utterance may be almost
            # entirely background noise. Try just the owned samples last.
            section = core_audio(i) if attempt == 3 else audio
            _, _, text, count, complete = next(checked([i], [section], attempt))
            if complete and count < ASR_LIMIT and not repetition_loop(text):
                save(i, text)
                break
        else:
            raise ValueError('unresolved ASR decoding loop')
    return [i for i, _ in pending]


def coverage(duration, words, windows, vad_seconds):
    # An empty transcript is a separate, non-publishable outcome. If VAD
    # heard substantial speech, keep treating a missing result as a failure.
    if not words and (not windows or (len(windows) <= 2 and vad_seconds <= min(3, duration * .01))):
        return 'unrecognized'
    if duration >= 120 and (len(words) <= 5 or vad_seconds < duration * .01):
        return 'sparse'
    return 'normal'


def atomic_json(path, value):
    temp = Path(str(path) + '.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False))
    temp.chmod(0o600)
    temp.replace(path)


def progress(phase, **values):
    print(json.dumps({'phase': phase, **values}), file=sys.stderr, flush=True)


def inference_key(samples, settings, metadata, limit):
    pcm = hashlib.sha256(samples).hexdigest()
    return hashlib.sha256(json.dumps([pcm, settings, metadata, INFERENCE_CACHE, limit],
                                     sort_keys=True).encode()).hexdigest()


def decode_command(request, output):
    # The task MKA has already been normalized against the original video's
    # start. Rebasing to the first audio packet would remove leading silence.
    command = [request['settings'].get('ffmpeg', 'ffmpeg'), '-v', 'error']
    if request.get('task_clock'):
        command.append('-copyts')
    command += ['-i', str(request['audio']), '-map', '0:a:0', '-vn',
                '-af', 'aresample=16000:async=1:first_pts=0', '-ac', '1', '-ar', str(RATE)]
    limit = request.get('limit_seconds')
    if not limit and request.get('task_clock') and request.get('duration'):
        # Bound silence inserted for broken PTS without padding a truncated file.
        limit = float(request['duration']) + 1
    if limit:
        command += ['-t', str(float(limit))]
    return command + ['-f', 'f32le', str(output)]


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
    with tempfile.TemporaryDirectory(prefix='speech-audio-') as directory:
        raw_path = Path(directory) / 'audio.f32'
        subprocess.run(decode_command(request, raw_path), check=True, stdout=subprocess.DEVNULL)
        samples = np.memmap(raw_path, dtype=np.float32, mode='r')
        duration = len(samples) / RATE
        if not duration:
            raise ValueError('empty audio')
        progress('decoded', duration=duration)
        # A Matroska remux can have a fresh segment UID on every retry. The ML
        # inputs are the decoded samples. Retain the transport digest for provenance.
        signature = inference_key(samples, settings, metadata, request.get('limit_seconds'))
        cache = Path(settings['cache']) / signature
        cache.mkdir(parents=True, exist_ok=True, mode=0o700)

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
                cached = json.loads(path.read_text())
                if not repetition_loop(cached):
                    texts[i] = cached
        pending = [i for i, text in enumerate(texts) if text is None]
        batch_size = max(1, min(4, int(settings.get('batch_size', 1))))
        retried = []

        def decode(ids, audio, attempt):
            from mlx_audio.lm.sample_utils import make_sampler
            from mlx_audio.stt.utils import merge_hotwords
            # The pinned batch interface exposes the token count and completion
            # flag per input, including for a single section.
            def generate(indices, sections, limit):
                return asr._generate_chunks_batched(
                    list(zip(sections, map(float, indices))), max_tokens=limit, sampler=make_sampler(0),
                    logits_processors=None, language=None if attempt >= 2 else 'Chinese',
                    system_prompt=None if attempt else merge_hotwords(None, terms),
                    batch_size=len(indices), verbose=False)

            generated, counts, processed = decode_sections(ids, audio, generate)
            if attempt >= 2:
                generated = [asr.extract_language(t)[1] for t in generated]
            return generated, counts, processed

        def save_text(i, text):
            texts[i] = simplify_preserving_names(text.strip(), terms, cc)
            atomic_json(cache / f'asr-{i:05}.json', texts[i])

        def core_audio(i):
            window = windows[i]
            return np.asarray(samples[round(window['start'] * RATE):round(window['end'] * RATE)])

        for at in range(0, len(pending), batch_size):
            indices = pending[at:at + batch_size]
            if asr is None:
                asr = load_stt(settings['asr'])
            sections = [np.asarray(samples[round(windows[i]['left'] * RATE):round(windows[i]['right'] * RATE)]) for i in indices]
            retried.extend(recognize_batch(indices, sections, decode, save_text, core_audio))
            progress('recognizing', completed=min(at + batch_size, len(pending)), total=len(pending),
                     seconds=round(windows[indices[-1]]['end'], 2))
        del asr
        gc.collect()
        mx.clear_cache()

        aligner, words = None, []
        recovered = 0

        def align(text, start, end, pad=None):
            nonlocal aligner
            if aligner is None:
                aligner = load_stt(settings['aligner'])
            lo, hi = round(start * RATE), round(end * RATE)
            section = np.asarray(samples[lo:hi])
            if pad is not None:
                padding = round(pad * RATE)
                section = np.pad(section, (padding, round(.16 * RATE)))
                start = (lo - padding) / RATE
            return aligner.generate(section, text=text, language='Chinese').segments, start

        for i, (window, text) in enumerate(zip(windows, texts)):
            if not text:
                continue
            path = cache / f'words-v6-{i:05}.json'
            saved = json.loads(path.read_text()) if path.exists() else None
            if saved and saved['text'] == text:
                aligned, retried_window = saved['words'], saved['retried']
            else:
                raw_path = cache / f'alignment-raw-{i:05}.json'
                raw = json.loads(raw_path.read_text()) if raw_path.exists() else None
                if not raw or raw.get('text') != text or raw.get('offset') != window['left']:
                    items, offset = align(text, window['left'], window['right'])
                    raw = {'text': text, 'items': items, 'offset': offset}
                    atomic_json(raw_path, raw)
                aligned, retried_window = align_window(raw, window, spans, duration, align)
                atomic_json(path, dict(text=text, words=aligned, retried=retried_window))
            recovered += int(retried_window)
            for w in window_words(aligned, window, spans, duration):
                # Membership was decided before joining tokens. Do not reassign
                # them based on the midpoint of the combined phrase.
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
        bridge_low_activity(words)
        corrected = refine_pauses(words, spans, probs, align, duration)
        del aligner
        gc.collect()
        mx.clear_cache()
        cues = cue_rows(words, spans=spans)
        vad_seconds = sum(b - a for a, b in spans)
        activity = coverage(duration, words, windows, vad_seconds)
        unknown_seconds = sum(c['end'] - c['start'] for c in cues if c['speaker'] == 'Unknown')
        result = {'schema': 2, 'pipeline': PIPELINE, 'language': 'zh', 'audio_seconds': round(duration, 3),
                  'seconds': round(time.monotonic() - started, 2),
                  'segments': [[round(c['start'], 3), round(c['end'], 3), c['text'].strip()] for c in cues],
                  'cues': [{**c, 'start': round(c['start'], 3), 'end': round(c['end'], 3)} for c in cues],
                  'speakers': [{'id': name, 'activity_seconds': round(float(raw_speaker_seconds[slot]), 2)} for slot, name in names.items()],
                  'quality': {'unknown_seconds': round(unknown_seconds, 2), 'sample_clock_frames': len(probs),
                              'vad_seconds': round(vad_seconds, 3), 'coverage': activity,
                              'speech_windows': len(windows), 'words': len(words),
                              'recognition_retries': len(retried),
                              'realigned_windows': recovered, 'pause_refinements': corrected,
                              'vad_timed_phrases': sum(w.get('timing') == 'vad' for w in words)},
                  'models': {k: Path(settings[k]).name for k in ('asr', 'aligner', 'diarizer', 'vad')},
                  'source_sha256': digest.hexdigest()}
        atomic_json(cache / 'result.json', result)
        progress('complete', segments=len(cues), speakers=len(names), seconds=result['seconds'])
        return result


if __name__ == '__main__':
    try:
        print(json.dumps(run(json.load(sys.stdin)), ensure_ascii=False), flush=True)
    except Exception as error:
        # Only pass fixed categories to the worker. Exceptions can contain media text.
        code = {
            'incomplete ASR batch': 'ASR_INCOMPLETE',
            'unresolved ASR decoding loop': 'ASR_REPETITION',
            'unplaceable zero-duration words': 'ALIGN_ZERO_DURATION',
            'unplaceable final words': 'ALIGN_UNPLACED_FINAL',
            'aligner text differs from transcription': 'ALIGN_TEXT_MISMATCH',
            'aligner omitted transcript characters': 'ALIGN_MISSING_TEXT',
            'non-monotonic speech alignment': 'ALIGN_ORDER',
            'invalid alignment timestamp': 'ALIGN_TIMESTAMP',
            'incomplete forced alignment': 'ALIGN_INCOMPLETE',
            'alignment outside original audio bounds': 'ALIGN_BOUNDS',
        }.get(str(error), type(error).__name__)
        progress('failed', error=code)
        raise SystemExit(1) from None
