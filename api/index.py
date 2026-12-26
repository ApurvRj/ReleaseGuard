"""Vercel serverless entrypoint exposing the FastAPI application."""

from app.api import app  # noqa: F401
