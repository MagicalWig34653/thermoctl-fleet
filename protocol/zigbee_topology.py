"""Gateway Zigbee snapshot. Node numbers are positions within one report."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

MAX_NODES = 500
MAX_LINKS = 5000
MAX_REPORT_BYTES = 256 * 1024
WEAK_BELOW = 60
GOOD_FROM = 130

Lqi = Annotated[int, Field(strict=True, ge=0, le=255)]
Index = Annotated[int, Field(strict=True, ge=0, lt=MAX_NODES)]


class TopologyNode(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["coordinator", "router", "end_device"]
    depth: Index | None
    lqi: Lqi | None


class TopologyLink(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Index
    target: Index
    lqi: Lqi


class ZigbeeTopology(BaseModel):
    model_config = ConfigDict(extra="forbid")
    taken_at: AwareDatetime
    nodes: list[TopologyNode] = Field(max_length=MAX_NODES)
    links: list[TopologyLink] = Field(max_length=MAX_LINKS)

    @model_validator(mode="after")
    def check_links(self) -> Self:
        pairs = set()
        for link in self.links:
            pair = tuple(sorted((link.source, link.target)))
            if pair[0] == pair[1] or pair[1] >= len(self.nodes) or pair in pairs:
                raise ValueError("Invalid or duplicate Zigbee link")
            pairs.add(pair)
        return self

    @property
    def measured_lqi(self) -> list[int]:
        return [n.lqi for n in self.nodes if n.role != "coordinator" and n.lqi is not None]

    @property
    def worst_lqi(self) -> int | None:
        return min(self.measured_lqi, default=None)
