"""Bounded numeric stream accounting; no history, accumulated text or background jobs."""
from __future__ import annotations

import math
import re
from collections.abc import Mapping

_CJK = re.compile("[　-〿぀-ヿ㐀-䶿一-鿿豈-﫿＀-￯가-힯]")


class StreamEstimate:
    """Visit each incoming character once, rounding only the cumulative numeric total.

    This estimates visible, replayable output. Provider completion_tokens can include
    hidden reasoning and must not be added to the next context as retained history.
    """

    def __init__(self, parameters: Mapping[str, float], *, replay_reasoning: bool) -> None:
        scale = parameters["safety_margin"] * parameters["global_calibration"]
        self.cjk_weight = scale / parameters["cjk_chars_per_token"]
        self.other_weight = scale / parameters["latin_chars_per_token"]
        self.replay_reasoning = replay_reasoning
        self.characters = 0
        self.cjk_characters = 0

    def feed(self, text: str, *, reasoning: bool = False) -> None:
        if reasoning and not self.replay_reasoning:
            return
        self.characters += len(text)
        self.cjk_characters += sum(1 for _ in _CJK.finditer(text))

    @property
    def tokens(self) -> int:
        return math.ceil(self.cjk_characters * self.cjk_weight
                         + (self.characters - self.cjk_characters) * self.other_weight)
