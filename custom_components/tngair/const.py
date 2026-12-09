"""Constants for the TnG-Air integration."""

DOMAIN = "tngair"

CONF_USERNAME = "username"
CONF_PASSWORD = "password"

CONF_SCAN_INTERVAL = "scan_interval"

# The portal samples once a minute; poll a bit slower than that by default.
# Configurable per config entry via the options flow.
DEFAULT_SCAN_INTERVAL = 120  # seconds
MIN_SCAN_INTERVAL = 30
MAX_SCAN_INTERVAL = 1800

MANUFACTURER = "TnG-Air"
VERSION = "0.8.0"

# Connection modes & local/hybrid server configuration.
CONF_CONNECTION_MODE = "connection_mode"
MODE_CLOUD = "cloud"
MODE_LOCAL_READ_CLOUD_WRITE = "local_read_cloud_write"
MODE_HYBRID = "hybrid"
MODE_LOCAL_OFFLINE = "local_offline"
CONNECTION_MODES = (
    MODE_CLOUD,
    MODE_LOCAL_READ_CLOUD_WRITE,
    MODE_HYBRID,
    MODE_LOCAL_OFFLINE,
)

CONF_LOCAL_HOST = "local_host"
DEFAULT_LOCAL_HOST = "0.0.0.0"

CONF_LOCAL_PORT = "local_port"
DEFAULT_LOCAL_PORT = 80

CONF_CLOUD_IP = "cloud_ip"
DEFAULT_CLOUD_IP = "81.2.194.227"

CONF_ENABLE_HTTPS_RELAY = "enable_https_relay"
DEFAULT_ENABLE_HTTPS_RELAY = False

HYBRID_FORWARD_TIMEOUT = 3  # seconds
LOCAL_PENDING_MAX_CYCLES = 3
LOCAL_STATE_STORE_VERSION = 1
DEFAULT_POOL_TEMP = 37

# Heat pump HeatingMode numeric codes on the tngsmart.cz portal.
HEATING_MODE_CONSTANT = 0
HEATING_MODE_EQUITHERM = 1
HEATING_MODE_TO_OPTION: dict[int, str] = {
    HEATING_MODE_CONSTANT: "constant",
    HEATING_MODE_EQUITHERM: "equitherm",
}
OPTION_TO_HEATING_MODE: dict[str, int] = {
    option: code for code, option in HEATING_MODE_TO_OPTION.items()
}

# Heat pump EquitCurve numeric codes (1..5 presets, 6 = custom curve).
EQUIT_CURVE_CUSTOM = 6
EQUIT_CURVE_TO_OPTION: dict[int, str] = {
    1: "curve_1",
    2: "curve_2",
    3: "curve_3",
    4: "curve_4",
    5: "curve_5",
    EQUIT_CURVE_CUSTOM: "custom",
}
OPTION_TO_EQUIT_CURVE: dict[str, int] = {
    option: code for code, option in EQUIT_CURVE_TO_OPTION.items()
}

# Climate presets.
PRESET_STANDARD = "standard"
PRESET_VACATION = "vacation"
PRESET_BOOST = "boost"
PRESET_SCHEDULE = "schedule"

# Vacation mode persistence & defaults.
DEFAULT_VACATION_TEMP = 16.0
MIN_VACATION_TEMP = 10.0
MAX_VACATION_TEMP = 25.0
VACATION_STORE_VERSION = 1

# Domain services.
SERVICE_SET_EQUITHERM_CURVE = "set_equitherm_curve"
SERVICE_UPDATE_SETTINGS = "update_settings"
SERVICE_SET_DIAGNOSTICS = "set_diagnostics"

# Bundled Lovelace card static serving.
FRONTEND_URL_BASE = "/tngair_static"
CARD_FILENAME = "tngair-heatpump-card.js"
