"""Synapse: Event-sourced delta-push cortex & cross-engine adversarial swarm."""

__version__ = "0.1.0"

from .cortex import Cortex
from .swarm import SwarmOrchestrator

__all__ = ["__version__", "Cortex", "SwarmOrchestrator"]
