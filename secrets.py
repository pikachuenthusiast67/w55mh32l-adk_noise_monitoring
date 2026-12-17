# secrets.py — Keep tokens and keys out of main application logic

# --- ntfy HTTP Notification Settings ---
NTFY_URL = "http://ntfy.sh/enter_topic"
NTFY_TITLE = "enter_title"
NTFY_TOKEN = ""  # Optional bearer token if using a protected ntfy topic

# --- Adafruit IO MQTT Settings ---
AIO_SERVER = "io.adafruit.com"
AIO_PORT = 1883
AIO_USERNAME = "Enter_username"
AIO_KEY = "Enter_key"
AIO_FEED_DB = "noise-db"          # Topic becomes: <username>/f/noise-db