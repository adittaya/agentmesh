"""Modular, additive features for AgentMesh.

Features own their request schemas, domain logic and adapters. They are wired
into the existing FastAPI app through routers and the integration registry;
they do not run separate servers or replace existing MCP integrations.
"""
