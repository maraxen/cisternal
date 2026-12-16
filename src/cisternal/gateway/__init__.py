"""Shared remote tool gateway (spec 261216_remote-tool-host).

This package imports FastMCP. Nothing in ``cisternal`` may import it at package load time:
import the submodules you need (``cisternal.gateway.server``, ``cisternal.gateway.config``) only
where a gateway is actually built. ``cisternal.gateway.config``, ``args`` and ``deny`` do not
import FastMCP at all.
"""
