"""Compatibility shim: provider/routing lives in router.py."""
from .router import *  # noqa: F401,F403
from .router import (Router, ProviderProfile, PrivacyBlocked,  # noqa: F401
                     ProviderError, default_profiles, gpu_info,
                     legacy_complete, validate_base)
