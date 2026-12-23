//! Gateway Zigbee snapshot. Node numbers are positions within one report.
//! Integers are strict: no coercion.

use std::collections::HashSet;

use serde::{Deserialize, Serialize};

use crate::DateTime;
use crate::lax::required;
use crate::model::{Validate, ValidationError, ensure, range};

pub const MAX_NODES: u16 = 500;
pub const MAX_LINKS: usize = 5000;
pub const MAX_REPORT_BYTES: usize = 256 * 1024;
pub const WEAK_BELOW: u8 = 60;
pub const GOOD_FROM: u8 = 130;

str_enum!(NodeRole {
    Coordinator = "coordinator",
    Router = "router",
    EndDevice = "end_device",
});

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct TopologyNode {
    pub role: NodeRole,
    #[serde(deserialize_with = "required")]
    pub depth: Option<u16>,
    #[serde(deserialize_with = "required")]
    pub lqi: Option<u8>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct TopologyLink {
    pub source: u16,
    pub target: u16,
    pub lqi: u8,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct ZigbeeTopology {
    pub taken_at: DateTime,
    pub nodes: Vec<TopologyNode>,
    pub links: Vec<TopologyLink>,
}

model!(TopologyNode, TopologyLink, ZigbeeTopology);

fn index(field: &str, value: u16) -> Result<(), ValidationError> {
    range(field, value, 0, MAX_NODES - 1)
}

impl Validate for TopologyNode {
    fn validate(&self) -> Result<(), ValidationError> {
        self.depth.map_or(Ok(()), |depth| index("depth", depth))
    }
}

impl Validate for TopologyLink {
    fn validate(&self) -> Result<(), ValidationError> {
        index("source", self.source)?;
        index("target", self.target)
    }
}

impl Validate for ZigbeeTopology {
    fn validate(&self) -> Result<(), ValidationError> {
        ensure(self.taken_at.is_aware(), "taken_at: needs an offset")?;
        ensure(
            self.nodes.len() <= usize::from(MAX_NODES),
            "nodes: too many",
        )?;
        ensure(self.links.len() <= MAX_LINKS, "links: too many")?;
        self.nodes.iter().try_for_each(Validate::validate)?;
        let mut pairs = HashSet::new();
        for link in &self.links {
            link.validate()?;
            let pair = (link.source.min(link.target), link.source.max(link.target));
            ensure(
                pair.0 != pair.1 && usize::from(pair.1) < self.nodes.len() && pairs.insert(pair),
                "links: invalid or duplicate link",
            )?;
        }
        Ok(())
    }
}

impl ZigbeeTopology {
    pub fn measured_lqi(&self) -> Vec<u8> {
        self.nodes
            .iter()
            .filter(|node| node.role != NodeRole::Coordinator)
            .filter_map(|node| node.lqi)
            .collect()
    }

    pub fn worst_lqi(&self) -> Option<u8> {
        self.measured_lqi().into_iter().min()
    }
}
