"""Constants for the Heating Manager integration."""
DOMAIN = "heating_manager"

# Configuration keys
CONF_CONFIG_FILE = "config_file"
CONF_ZONES = "zones"
CONF_ROOMS = "rooms"
CONF_SCHEDULE = "schedule"
CONF_TRVS = "trvs"
CONF_SENSORS = "sensors"
CONF_TEMPERATURE_OFFSET = "temperature_offset"
CONF_UPDATE_INTERVAL = "update_interval"
CONF_FALLBACK_MODE = "fallback_mode"
CONF_SENSOR_TIMEOUT = "sensor_timeout"
CONF_FAILSAFE_MINUTES = "failsafe_minutes"
CONF_MINIMUM_TEMP = "minimum_temp"
CONF_FROST_PROTECTION_TEMP = "frost_protection_temp"
CONF_HEATING_DEMAND_MODE = "heating_demand_mode"
CONF_MONITORING_ONLY = "monitoring_only"
# Optional per zone: an entity that's on while the boiler/heat source heats this zone
CONF_HEAT_SOURCE = "heat_source"
CONF_BOOST_DURATION = "boost_duration"
CONF_HEATING_DEADBAND = "heating_deadband"
CONF_TRV_OVERSHOOT_ENABLED = "trv_overshoot_enabled"
CONF_TRV_OVERSHOOT_MAX = "trv_overshoot_max"
CONF_TRV_OVERSHOOT_THRESHOLD = "trv_overshoot_threshold"
CONF_TRV_COOLDOWN_OFFSET = "trv_cooldown_offset"
CONF_TRV_OFFSET_EMA_ALPHA = "trv_offset_ema_alpha"
CONF_MIN_BOILER_ON_TIME = "min_boiler_on_time"
CONF_MIN_BOILER_OFF_TIME = "min_boiler_off_time"

# Heating Analytics Configuration
CONF_ANALYTICS_ENABLED = "analytics_enabled"
CONF_ANALYTICS_HISTORY_SIZE = "analytics_history_size"   # no longer used (3.6); accepted in YAML
# Optional: a sensor or weather entity for the outdoor temperature (used by analytics)
CONF_OUTDOOR_TEMPERATURE = "outdoor_temperature"
CONF_ANALYTICS_MIN_SAMPLES = "analytics_min_samples"
CONF_DERIVATIVE_SMOOTHING = "derivative_smoothing_factor"

# Schedule keys
CONF_WEEKDAY = "weekday"
CONF_WEEKEND = "weekend"
# Optional per-day schedules (0 = Monday): a day with changes uses them instead of
# its weekday or weekend schedule
DAY_KEYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
CONF_DAYS = "days"  # zone form section holding them
CONF_START = "start"
CONF_END = "end"
CONF_TEMPERATURE = "temperature"

# Defaults
DEFAULT_UPDATE_INTERVAL = 60 # seconds
DEFAULT_MINIMUM_TEMP = 7.0  # degrees — used outside active schedule periods (frost protection level)
DEFAULT_FROST_PROTECTION_TEMP = 7.0 # degrees
DEFAULT_BOOST_DURATION = 30  # minutes
DEFAULT_BOOST_TEMP_INCREASE = 2.0  # degrees
MIN_TARGET_TEMP = 5.0               # Lowest and highest temperature a schedule may use (°C)
MAX_TARGET_TEMP = 30.0
MAX_ROOM_OFFSET = 5.0               # °C either way
MAX_BOOST_TEMP = 30.0              # Maximum allowed boost target temperature (°C)
MIN_BOOST_DURATION = 1             # minutes
MAX_BOOST_DURATION = 480           # minutes
# Minutes; a sensor that hasn't reported for this long isn't used. Not shorter: Home Assistant
# doesn't show that an MQTT sensor repeated the same reading, so a steady one looks silent
DEFAULT_SENSOR_TIMEOUT = 120
# Minutes of each hour to heat a zone with no temperature at all; 0 = off
DEFAULT_FAILSAFE_MINUTES = 0
DEFAULT_FALLBACK_MODE = "zone_average"
DEFAULT_HEATING_DEMAND_MODE = "any_room"
DEFAULT_HEATING_DEADBAND = 0.3  # degrees (°C)
DEFAULT_TRV_OVERSHOOT_ENABLED = True
DEFAULT_TRV_OVERSHOOT_MAX = 5.0  # degrees (°C)
DEFAULT_TRV_OVERSHOOT_THRESHOLD = 0.3  # degrees (°C)
DEFAULT_TRV_COOLDOWN_OFFSET = 1.0  # degrees (°C)
DEFAULT_TRV_OFFSET_EMA_ALPHA = 0.15   # EMA smoothing factor (0.1=stable, 0.2=responsive)
DEFAULT_TRV_DEFAULT_OFFSET = 0.0      # Initial assumed offset when no EMA history exists
# Minutes; 0 = no minimum. 5 + 5 allows at most 6 starts an hour, a usual limit for a gas boiler
DEFAULT_MIN_BOILER_ON_TIME = 5
DEFAULT_MIN_BOILER_OFF_TIME = 5

# Analytics defaults
DEFAULT_ANALYTICS_ENABLED = True
DEFAULT_ANALYTICS_MIN_SAMPLES = 3    # Need at least 3 samples for derivative
DEFAULT_DERIVATIVE_SMOOTHING = 0.3   # EMA smoothing factor for derivatives
DEFAULT_MAX_TEMP_CHANGE_PER_MIN = 0.5  # Max plausible °C/min change

# Safety limits
DEFAULT_MAX_HEATING_DURATION = 240  # minutes of continuous zone demand before the watchdog checks rooms
CONF_MAX_HEATING_DURATION = "max_heating_duration"

# Heating logic constants
MINIMAL_DEADBAND = 0.1  # °C - for responsive heating
TARGET_REACHED_THRESHOLD = 0.1  # °C - when target is considered "reached"

# TRV setpoint calculation constants
TRV_MIN_SETPOINT = 5.0           # °C — absolute floor for any TRV command
# Learned TRV offsets are kept to this range (°C): beyond it, a sensor is wrong
MIN_TRV_OFFSET = -5.0
MAX_TRV_OFFSET = 10.0
# At most this much (°C) is taken off a TRV's reading when it stands in for the room's sensors
MAX_TRV_CORRECTION = 5.0
TRV_MAINTAIN_BOOST = 0.5         # °C — added above target when room is at temperature
TRV_DEFICIT_LARGE_THRESHOLD = 3.0   # °C — deficit above which maximum boost is applied
TRV_DEFICIT_MEDIUM_THRESHOLD = 1.5  # °C — deficit above which proportional boost is applied
TRV_DEFICIT_SMALL_THRESHOLD = 0.5   # °C — deficit above which moderate boost is applied
TRV_PROPORTIONAL_BOOST_FACTOR = 1.5 # multiplier applied to deficit for medium-deficit boost
TRV_SMALL_DEFICIT_BOOST = 1.5    # °C — fixed boost for small-deficit band

# Temperature validation
MIN_VALID_TEMP = -20.0  # °C - minimum plausible temperature
MAX_VALID_TEMP = 50.0   # °C - maximum plausible temperature

# Fallback modes
FALLBACK_MODE_ZONE_AVERAGE = "zone_average"
FALLBACK_MODE_TRV = "trv"
FALLBACK_MODE_LAST_KNOWN = "last_known"

# Heating demand modes
HEATING_DEMAND_MODE_ANY_ROOM = "any_room"
HEATING_DEMAND_MODE_ZONE_AVERAGE = "zone_average"

# Attributes
ATTR_BOOST_DURATION = "duration"
ATTR_BOOST_TEMP = "temperature"
ATTR_MODE = "mode"

# Services
SERVICE_SET_BOOST = "set_boost"
SERVICE_CLEAR_BOOST = "clear_boost"
SERVICE_SKIP_TO_NEXT = "skip_to_next"
SERVICE_SET_MODE = "set_mode"

# Storage
STORAGE_KEY = f"{DOMAIN}.storage"
STORAGE_VERSION = 2  # v2: room_heating_state now nested under {"room_heating_state": ..., "zone_avg_heating_active": ...}
