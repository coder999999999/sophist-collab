"""Optional integrations with external desktop apps.

Each module here is gated on a per-feature config flag and degrades
gracefully when the target app isn't running. Sophist's core pipeline
never depends on any of these — they enrich the experience when present.
"""
