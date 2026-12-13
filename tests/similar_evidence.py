"""Regression for a high estimated containment with very unequal transcript lengths."""
import unittest
from playback_cache import fixtures
from shiguang import core, search


class SimilarEvidence(unittest.TestCase):
    client = fixtures.HomeSearchTests.client
    job = fixtures.HomeSearchTests.job
    collection = fixtures.HomeSearchTests.collection
    setUp = fixtures.HomeSearchTests.setUp

    def test_historical_estimate_and_real_overlap(self):
        # Unique characters give exactly 65 shared windows from a shared prefix of 70.
        text = ''.join(map(chr, range(0x4e00, 0x4e00 + 18000)))
        short = text[:543]
        long = text[:70] + text[543:543 + 17048 - 70]
        a, b = [self.job('user:alice', name) for name in ('short', 'long')]
        for jid, transcript, size in [(a, short, 538), (b, long, 17043)]:
            self.assertEqual(len(search.transcript_grams(transcript)), size)
            core.q('UPDATE jobs SET transcript=? WHERE id=?', (transcript, jid))
            core.q('INSERT INTO fingerprints(job_id, shingles) VALUES(?,?)', (jid, size))
        self.assertEqual(len(search.transcript_grams(short) & search.transcript_grams(long)), 65)
        core.q("INSERT INTO similar VALUES(?,?,'clip',0.748,0.024,1)", (a, b))
        for jid in (a, b):
            self.assertEqual(self.alice.get(f'/api/similar/{jid}?evidence=1').json, {'similar': []})
        core.q('UPDATE jobs SET transcript=? WHERE id=?', (text[:17048], b))
        for jid, current, other in [(a,538,17043), (b,17043,538)]:
            self.assertEqual(self.alice.get(f'/api/similar/{jid}').json, {'similar': []})
            row, = self.alice.get(f'/api/similar/{jid}?evidence=1').json['similar']
            self.assertEqual(row['mine'], 538/current)
            self.assertEqual(row['theirs'], 538/other)
            self.assertEqual(row['evidence'], dict(method='text', count=538, current=current,
                             other=other, examples=[short[i:i+6] for i in range(3)]))
            self.assertEqual(self.bob.get(f'/api/similar/{jid}?evidence=1').status_code, 404)


if __name__ == '__main__':
    unittest.main()
