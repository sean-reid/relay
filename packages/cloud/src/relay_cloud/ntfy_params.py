"""The parameters that hold ntfy's settings, which the notify function reads for each notice."""

TOPIC = "/relay/secrets/ntfy-topic"
URL = "/relay/secrets/ntfy-url"
TOKEN = "/relay/secrets/ntfy-token"
ALL = (TOPIC, URL, TOKEN)
# The notify function's settings carry this name once it can send to ntfy.
SENDS = "RELAY_NTFY_TOPIC_PARAMETER"
