"""Ordering for explicit physical hint requests from an authenticated browser."""

from collections import OrderedDict
from dataclasses import dataclass
from typing import Hashable
from uuid import UUID

Channel = tuple[Hashable, UUID]
Owner = tuple[Hashable, UUID, int]


@dataclass(frozen=True)
class HintIntent:
    channel: Channel
    revision: int
    source: tuple

    @property
    def owner(self) -> Owner:
        return (*self.channel, self.revision)


@dataclass
class ChannelState:
    revision: int
    intent: HintIntent | None = None
    submitted: HintIntent | None = None


class HintIntents:
    """A revision identifies work from request receipt through hardware submission.

    All mutations run synchronously on the API event loop. Keep recent channels
    bounded, including dismisses received before the corresponding show arrives.
    """

    def __init__(self):
        self._channels: OrderedDict[Channel, ChannelState] = OrderedDict()

    def _record(self, channel: Channel, state: ChannelState):
        self._channels[channel] = state
        self._channels.move_to_end(channel)
        if len(self._channels) > 256:
            self._channels.popitem(last=False)

    def begin(self, channel: Channel, revision: int, source: tuple) -> HintIntent | None:
        previous = self._channels.get(channel)
        if previous is not None and previous.revision >= revision:
            return None
        intent = HintIntent(channel, revision, source)
        self._record(channel, ChannelState(revision, intent, previous.submitted if previous else None))
        return intent

    def current(self, intent: HintIntent) -> bool:
        state = self._channels.get(intent.channel)
        return state is not None and state.intent is intent

    def submitted_owner(self, channel: Channel) -> Owner | None:
        state = self._channels.get(channel)
        return state.submitted.owner if state is not None and state.submitted is not None else None

    def prepare(self, intent: HintIntent) -> Owner | None:
        state = self._channels[intent.channel]
        previous = state.submitted
        state.submitted = intent
        if previous is not None and previous.source == intent.source:
            return previous.owner
        return None

    def dismiss(self, channel: Channel, revision: int) -> Owner:
        previous = self._channels.get(channel)
        if previous is None or previous.revision <= revision:
            self._record(channel, ChannelState(revision, submitted=previous.submitted if previous else None))
        return (*channel, revision)


def parse_candidate(move, width, height):
    import re

    from katrain.core.sgf_parser import Move

    match = re.fullmatch(r"([A-HJ-Z])([1-9][0-9]?)", move.upper()) if isinstance(move, str) else None
    if match is None:
        return None
    x, y = Move.GTP_COORD.index(match[1]), int(match[2]) - 1
    return (x, y) if x < width and y < height else None


def ranked_points(candidates, *, size, occupied):
    width, height = size
    points = []
    seen = set(occupied)
    for coords in candidates:
        if coords is None:
            continue
        x, y = coords
        if type(x) is not int or type(y) is not int or not (0 <= x < width and 0 <= y < height) or coords in seen:
            continue
        seen.add(coords)
        points.append((height - 1 - y, x))
        if len(points) == 7:
            break
    return points
