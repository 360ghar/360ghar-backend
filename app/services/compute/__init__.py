"""Compute adapters for tour jobs that run outside the API worker.

``gpu`` sends GPU jobs to a GPU backend (``workers/gpu``) and applies its
signed events. ``contract`` is the API copy of the GPU job contract.

This package imports nothing at load time: ``gpu`` imports the tour job
queue, and the queue handlers import ``gpu``.
"""
