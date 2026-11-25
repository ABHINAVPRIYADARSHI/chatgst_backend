from slowapi import Limiter
from slowapi.util import get_remote_address
from app.core.config import get_settings

limiter = Limiter(key_func=get_remote_address, default_limits=[f"{get_settings().RATE_LIMIT_PER_MINUTE}/minute"])
