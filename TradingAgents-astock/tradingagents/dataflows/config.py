import tradingagents.default_config as default_config
from typing import Dict, Optional

# Use default config but allow it to be overridden
_config: Optional[Dict] = None


def initialize_config():
    """Initialize the configuration with default values."""
    global _config
    if _config is None:
        _config = default_config.DEFAULT_CONFIG.copy()


def set_config(config: Dict):
    """Update the configuration with custom values."""
    initialize_config()
    _config.update(config)


def get_config() -> Dict:
    """Get the current configuration."""
    initialize_config()
    return _config.copy()


# Initialize with default config
initialize_config()
