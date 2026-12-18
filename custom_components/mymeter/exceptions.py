"""Exceptions for the MyMeter client and integration.

This module intentionally has zero Home Assistant imports so the API client
can be used and tested standalone in plain Python.
"""

from __future__ import annotations


class MyMeterError(Exception):
    """Base exception for MyMeter errors."""


class CannotConnect(MyMeterError):
    """Raised when the MyMeter portal cannot be reached or returns an unexpected error."""


class InvalidAuth(MyMeterError):
    """Raised when credentials are rejected or authentication fails."""


class AuthChallengeRequired(InvalidAuth):
    """Raised when the portal requires an interactive challenge (secret question, MFA, or CAPTCHA)."""


class PasswordExpired(InvalidAuth):
    """Raised when the portal reports that the user's password has expired."""
