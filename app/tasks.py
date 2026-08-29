"""The actual unit of work.

This is deliberately *light*: a bit of text parsing that finishes in well
under a millisecond for realistic inputs. That is the profile that makes
synchronous HTTP the right answer.

`delay_ms` exists only so you can make the task artificially slow and watch
the timeout ladder fire. Nothing else uses it.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import asdict, dataclass

_WORD = re.compile(r"[a-z0-9']+")


@dataclass(frozen=True)
class TextStats:
    characters: int
    words: int
    unique_words: int
    top_words: list[dict]
    checksum: str

    def as_dict(self) -> dict:
        return asdict(self)


async def analyze_text(text: str, delay_ms: int = 0) -> TextStats:
    """Summarize a blob of text.

    Note this is `async` but does no real I/O -- the work is CPU-bound and
    brief, so it runs inline on the event loop. That is fine *because it is
    brief*. If this ever grew into real CPU work (image resizing, parsing a
    large document), running it inline would block every other request on
    the same worker; it would need `asyncio.to_thread(...)` or a process
    pool instead. Knowing which side of that line you are on is most of the
    "is this task light?" question.
    """
    if delay_ms:
        await asyncio.sleep(delay_ms / 1000)

    words = _WORD.findall(text.lower())
    counts: dict[str, int] = {}
    for word in words:
        counts[word] = counts.get(word, 0) + 1

    # Most frequent first, ties broken alphabetically so output is stable.
    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5]

    return TextStats(
        characters=len(text),
        words=len(words),
        unique_words=len(counts),
        top_words=[{"word": w, "count": c} for w, c in top],
        checksum=hashlib.sha256(text.encode()).hexdigest()[:16],
    )
