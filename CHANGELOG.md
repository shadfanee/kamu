# Changelog

All notable changes are listed here. Versions follow [Semantic Versioning](https://semver.org/).
Deployments pin a tag; read this before bumping.

## [Unreleased]

### Added
- `kamu.toml` schema with strict validation (ports, users, paths, unit names, model flags).
- Policy file: tiers (read, draft, act, never), allowlist, toolsets.
- Renderer for llama-swap config, systemd units (gateway, sockets, model server,
  helper, firewall) and nftables rules, with overridable templates and golden-file tests.
- Socket protocol documentation, canonical JSON, approval and control signature
  verification, shared test vectors.
- Fake OpenAI-compatible model server (with llama-swap lifecycle emulation) and fake MCP server.
- CI: lint, type check, tests, nftables syntax check, secret and personal-data scans.
