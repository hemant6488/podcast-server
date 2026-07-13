"""Ad detection using Claude API (two-pass: detect, then verify boundaries)."""
import logging
import json
import os
from typing import List, Dict, Optional
from anthropic import Anthropic

logger = logging.getLogger(__name__)

DETECT_SYSTEM = "You are an ad detection specialist with extensive experience in identifying all forms of advertisements, sponsorships, and promotional content in podcasts. Your users absolutely cannot tolerate ads - they find them disruptive and want them completely removed. Be extremely aggressive in detecting ads. When in doubt, mark it as an ad. It's better to remove a few seconds of content than to leave any advertisement in the podcast."

VERIFY_SYSTEM = "You verify ad-removal cut boundaries in podcast transcripts. You are precise: promotional content must be fully inside the cut, and actual show content must never be cut."

DETECT_INSTRUCTIONS = """INSTRUCTIONS:
Analyze this podcast transcript and identify ALL advertisement segments. Look for:
- Product endorsements, sponsored content, or promotional messages
- Promo codes, special offers, or calls to action
- Clear transitions to/from ads (e.g., "This episode is brought to you by...")
- Host-read advertisements
- Pre-roll, mid-roll, or post-roll ads
- Long intro sections filled with multiple ads before actual content begins
- Mentions of other podcasts/shows from the network (cross-promotion)
- Sponsor messages about credit cards, apps, products, or services
- ANY podcast promos (e.g., "Listen to X on iHeart Radio app")

CRITICAL MERGING RULES:
1. Analyze the FULL transcript before deciding segment boundaries - don't stop at gaps
2. Multiple ads separated by gaps of 15 seconds or less should be treated as ONE CONTINUOUS SEGMENT
3. Brief transitions, silence, or gaps between ads do NOT count as content - they're part of the same ad block
4. Only split ads if there's REAL SHOW CONTENT (actual discussion, interview, topic content) for at least 30 seconds between them
5. Consider the entire context: if ads at 1500s, 1520s, 1540s are all promotional content, return ONE segment from 1500-1560, not three separate ones
6. When in doubt, merge the segments - better to remove too much than leave ads in
7. If there's a gap followed by content that doesn't continue the previous discussion but instead introduces a completely new topic/person/show, it's likely still part of the ad block

IMPORTANT - WHAT IS NOT AN AD:
- Hosts announcing or returning from a break ("we're going to take a little break", "welcome back", "hopefully you're refreshed by that ad break") is SHOW CONTENT, not an advertisement. Do not mark it.
- Hosts casually mentioning brands, websites, or products as part of the discussion is content.
- The show's own outro (asking listeners to send questions to the show's email, subscribe, or comment) is content.
Only mark actual promotional material: sponsor reads, product advertisements, and cross-promotions for other shows.

EXAMPLES:
Ad (mark it): "This episode is brought to you by Cancer Research UK..."
Ad (mark it): "Care for your skin, like you care for the game. Dove Men Plus Care is an official sponsor..."
Ad (mark it): "Hello and welcome to Doing It Anyway, a brand new series from Goal Hanger..."
Content (do NOT mark): "We are going to go for a little break. When we come back..."
Content (do NOT mark): "Welcome back. Hopefully you are suitably refreshed by that ad break."
Content (do NOT mark): "You can send us your questions to therestisscience@goalhanger.com"

Return ONLY a JSON array of ad segments with start/end times in seconds. Be aggressive in detecting ads.

OUTPUT CONTRACT:
Your entire response must be a single JSON array and nothing else. Start with [ and end with ]. Even one ad segment must be wrapped in an array. No prose, no explanation, no markdown fences.

Format:
[{"start": 0.0, "end": 240.0, "reason": "Continuous ad block: multiple sponsors"}, ...]

If no ads are found, return an empty array: []"""

# Verify-pass guardrails
VERIFY_RETRIES = 3
MAX_BOUNDARY_SHIFT = 120.0  # seconds a verified boundary may move from the detected one
MERGE_GAP = 15.0  # blocks closer than this are unioned after verification
SNAP_MAX_PAD = 15.0  # seconds an ad boundary may extend into flanking non-speech (jingle music)


class AdDetector:
    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or os.environ.get('ANTHROPIC_API_KEY')
        if not self.api_key:
            logger.warning("No Anthropic API key found")
        self.model = os.getenv('CLAUDE_MODEL', 'claude-opus-4-8')
        self.client = None

    def initialize_client(self):
        """Initialize Anthropic client."""
        if self.client is None and self.api_key:
            try:
                self.client = Anthropic(api_key=self.api_key)
                logger.info("Anthropic client initialized")
            except Exception as e:
                logger.error(f"Failed to initialize Anthropic client: {e}")
                raise

    def _call(self, system: str, prompt: str, max_tokens: int) -> str:
        response = self.client.messages.create(
            model=self.model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": prompt}]
        )
        # First text block; content[0] can be a thinking block on some models
        return next((b.text for b in response.content if b.type == "text"), "")

    def detect_ads(self, segments: List[Dict], podcast_name: str = "Unknown", episode_title: str = "Unknown", slug: str = None, episode_id: str = None) -> Dict:
        """Detect ad segments using Claude API."""
        if not self.api_key:
            logger.warning("Skipping ad detection - no API key")
            return {"ads": []}

        try:
            self.initialize_client()

            transcript = "\n".join(
                f"[{s['start']:.1f}s - {s['end']:.1f}s] {s['text']}" for s in segments
            )

            logger.info(f"Sending transcript to Claude for ad detection: {podcast_name} - {episode_title}")

            prompt = f"Podcast: {podcast_name}\nEpisode: {episode_title}\n\nTranscript:\n{transcript}\n\n{DETECT_INSTRUCTIONS}"

            # Save the prompt for debugging
            if slug and episode_id:
                try:
                    from storage import Storage
                    storage = Storage()
                    storage.save_prompt(slug, episode_id, prompt)
                except Exception as e:
                    logger.warning(f"Could not save prompt: {e}")

            response_text = self._call(DETECT_SYSTEM, prompt, max_tokens=4000)
            logger.info(f"Claude response received: {len(response_text)} chars")

            try:
                start_idx = response_text.find('[')
                end_idx = response_text.rfind(']') + 1
                if start_idx >= 0 and end_idx > start_idx:
                    ads = json.loads(response_text[start_idx:end_idx])

                    if isinstance(ads, list):
                        valid_ads = []
                        for ad in ads:
                            if isinstance(ad, dict) and 'start' in ad and 'end' in ad:
                                valid_ads.append({
                                    'start': float(ad['start']),
                                    'end': float(ad['end']),
                                    'reason': ad.get('reason', 'Advertisement detected')
                                })

                        total_ad_time = sum(ad['end'] - ad['start'] for ad in valid_ads)
                        logger.info(f"Claude detected {len(valid_ads)} ad segments (total {total_ad_time/60:.1f} minutes)")

                        return {
                            "ads": valid_ads,
                            "raw_response": response_text,
                            "model": self.model
                        }
                else:
                    logger.warning("No JSON array found in Claude response")
                    return {"ads": [], "raw_response": response_text, "error": "No JSON found"}

            except json.JSONDecodeError as e:
                logger.error(f"Failed to parse JSON from Claude response: {e}")
                return {"ads": [], "raw_response": response_text, "error": str(e)}

        except Exception as e:
            logger.error(f"Ad detection failed: {e}")
            return {"ads": [], "error": str(e)}

    def verify_ad(self, segments: List[Dict], ad: Dict) -> Dict:
        """Verify one detected ad block's boundaries against the transcript."""

        def excerpt(lo: float, hi: float) -> str:
            return "\n".join(
                f"[{s['start']:.1f}s - {s['end']:.1f}s] {s['text']}"
                for s in segments if s['end'] >= lo and s['start'] <= hi
            )

        prompt = f"""An ad-detection system flagged this segment for removal from a podcast:
  cut_start = {ad['start']}
  cut_end = {ad['end']}
  reason: {ad['reason']}

Check both boundaries against the transcript excerpts below.

EXCERPT AROUND cut_start ({ad['start']}s):
{excerpt(ad['start'] - 45, ad['start'] + 45)}

EXCERPT AROUND cut_end ({ad['end']}s):
{excerpt(ad['end'] - 45, ad['end'] + 90)}

Questions:
1. Does promotional content actually begin at cut_start? If the ad begins earlier or later, correct it. Host banter, break announcements ("we'll be right back"), and episode content are NOT promotional.
2. Does actual show content resume at cut_end? If more promotional material (another sponsor read, another product ad, a podcast cross-promotion) continues after cut_end, extend cut_end to where real show content actually resumes.
3. Never move cut_end earlier than the point where actual show content resumes: trailing silence or music after the last ad belongs inside the cut. Only shrink a boundary if actual show content is being cut.

Respond with ONLY this JSON object:
{{"corrected_start": <number>, "corrected_end": <number>, "changed": <bool>, "why": "<one sentence>"}}"""

        for attempt in range(VERIFY_RETRIES):
            try:
                text = self._call(VERIFY_SYSTEM, prompt, max_tokens=2000)
                start_idx = text.find('{')
                end_idx = text.rfind('}') + 1
                if start_idx < 0 or end_idx <= start_idx:
                    raise ValueError(f"no JSON object in response: {text[:100]!r}")
                v = json.loads(text[start_idx:end_idx])
                corrected_start = float(v['corrected_start'])
                corrected_end = float(v['corrected_end'])

                if corrected_start >= corrected_end:
                    raise ValueError(f"corrected_start {corrected_start} >= corrected_end {corrected_end}")
                if abs(corrected_start - ad['start']) > MAX_BOUNDARY_SHIFT or abs(corrected_end - ad['end']) > MAX_BOUNDARY_SHIFT:
                    raise ValueError(f"boundary moved more than {MAX_BOUNDARY_SHIFT}s: {corrected_start}-{corrected_end}")

                return {
                    'corrected_start': corrected_start,
                    'corrected_end': corrected_end,
                    'changed': bool(v.get('changed', False)),
                    'why': v.get('why', '')
                }
            except Exception as e:
                logger.warning(f"Verify attempt {attempt + 1}/{VERIFY_RETRIES} failed for block {ad['start']}-{ad['end']}: {e}")

        logger.warning(f"Verify pass failed for block {ad['start']}-{ad['end']}, keeping detected boundaries")
        return {
            'corrected_start': ad['start'],
            'corrected_end': ad['end'],
            'changed': False,
            'why': 'verify unparseable, kept detection'
        }

    @staticmethod
    def snap_to_speech(ads: List[Dict], segments: List[Dict]) -> List[Dict]:
        """Extend each ad boundary into the flanking non-speech gap (jingle intro/outro
        music), up to the neighbouring speech segment. The detector only sees
        transcribed speech, so it cuts from the first ad word to the last ad word and
        leaves the ad's musical stings just outside the block. Capped by SNAP_MAX_PAD."""
        if not segments:
            return ads
        starts = [s['start'] for s in segments]
        ends = [s['end'] for s in segments]
        for ad in ads:
            prev_ends = [e for e in ends if e <= ad['start']]
            if prev_ends:
                ad['start'] = max(ad['start'] - SNAP_MAX_PAD, max(prev_ends))
            next_starts = [s for s in starts if s >= ad['end']]
            if next_starts:
                ad['end'] = min(ad['end'] + SNAP_MAX_PAD, min(next_starts))
        return ads

    @staticmethod
    def merge_ads(ads: List[Dict]) -> List[Dict]:
        """Union overlapping or near-adjacent blocks (verification can extend blocks into each other)."""
        merged = []
        for ad in sorted(ads, key=lambda a: a['start']):
            if merged and ad['start'] - merged[-1]['end'] <= MERGE_GAP:
                merged[-1]['end'] = max(merged[-1]['end'], ad['end'])
                if ad.get('reason') and ad['reason'] not in merged[-1].get('reason', ''):
                    merged[-1]['reason'] = merged[-1].get('reason', '') + '; ' + ad['reason']
            else:
                merged.append(dict(ad))
        return merged

    def process_transcript(self, segments: List[Dict], podcast_name: str = "Unknown", episode_title: str = "Unknown", slug: str = None, episode_id: str = None) -> Dict:
        """Two-pass ad detection: detect, verify each block's boundaries, merge."""
        result = self.detect_ads(segments, podcast_name, episode_title, slug, episode_id)
        detected = result.get('ads', [])
        if not detected:
            return result

        verifications = []
        verified_ads = []
        corrected = 0
        for ad in detected:
            v = self.verify_ad(segments, ad)
            verifications.append({'detected': ad, 'verified': v})
            if v['changed']:
                corrected += 1
                logger.info(f"Verify corrected block {ad['start']}-{ad['end']} -> {v['corrected_start']}-{v['corrected_end']}: {v['why']}")
            verified_ads.append({
                'start': v['corrected_start'],
                'end': v['corrected_end'],
                'reason': ad['reason']
            })

        snapped_ads = self.snap_to_speech(verified_ads, segments)
        final_ads = self.merge_ads(snapped_ads)
        logger.info(f"Verify pass done: {corrected}/{len(detected)} blocks corrected, {len(final_ads)} after merge")

        result['detected_ads'] = detected
        result['verifications'] = verifications
        result['ads'] = final_ads
        return result
