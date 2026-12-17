import gc
import math
import time
from machine import I2S, Pin, SPI
import network
import st7789py as st7789
import vga2_8x8

try:
    import urequests as requests
except ImportError:
    import requests

from umqtt.simple import MQTTClient
import secrets

gc.collect()

# --- 1. Display Initialization (SPI1) ---
bl_pin = Pin("PB1", Pin.OUT)
bl_pin.on()

spi = SPI(1, baudrate=36_000_000, polarity=0, phase=0)
lcd = st7789.ST7789(
    spi,
    240,
    320,
    reset=Pin("PC5", Pin.OUT),
    dc=Pin("PB0", Pin.OUT),
    cs=Pin("PC4", Pin.OUT),
    backlight=bl_pin,
    rotation=0,
)
lcd.inversion_mode(False)

# --- 2. Buttons PF13 (Mode) & PF11 (Reset History) ---
btn_mode = Pin("PF13", Pin.IN, Pin.PULL_UP)
btn_reset = Pin("PF11", Pin.IN, Pin.PULL_UP)
ACTIVE_STATE = 0
DEBOUNCE_MS = 200

# --- 3. I2S Microphone Initialization (J11 / I2S3) ---
SAMPLE_RATE = 16000
BUFFER_SAMPLES = 256  # 512 bytes per read (reduces heap pressure)

audio_in = I2S(
    3,
    sck=Pin("PB3"),
    ws=Pin("PA15"),
    sd=Pin("PB5"),
    mode=I2S.RX,
    bits=16,
    format=I2S.MONO,
    rate=SAMPLE_RATE,
    ibuf=2048,
)

# --- 4. Ethernet Initialization (SPI2) ---
ETH_SPI_ID = 2
ETH_SPI_BAUD = 10_000_000
ETH_CS_PIN = "PB12"
ETH_RST_PIN = "PD9"
nic = None
net_ready = False

# --- 5. Layout, Calibration & Alert Constants ---
BG_COLOR = st7789.BLACK
TEXT_COLOR = st7789.WHITE
DB_MIN, DB_MAX = 30.0, 95.0
DB_OFFSET = 115.0

BAR_X, BAR_Y = 20, 140
BAR_W, BAR_H = 200, 32

PLOT_X, PLOT_Y = 20, 65
PLOT_W, PLOT_H = 200, 170
HISTORY_LEN = PLOT_W

LOUD_THRESHOLD_DB = 75.0
SUSTAINED_MS = 7000
ALERT_COOLDOWN_MS = 45000
MQTT_PUBLISH_MS = 5000

y_70 = PLOT_Y + int((1.0 - (70.0 - DB_MIN) / (DB_MAX - DB_MIN)) * PLOT_H)
y_50 = PLOT_Y + int((1.0 - (50.0 - DB_MIN) / (DB_MAX - DB_MIN)) * PLOT_H)
prev_heights = [0] * PLOT_W
history = []


def clamp_db(val):
    if val < DB_MIN:
        return DB_MIN
    if val > DB_MAX:
        return DB_MAX
    return val


def db_to_ratio(val):
    return (clamp_db(val) - DB_MIN) / (DB_MAX - DB_MIN)


def get_level_info(db):
    if db < 55:
        return "QUIET", st7789.GREEN
    elif db < 75:
        return "MODERATE", st7789.YELLOW
    else:
        return "LOUD!", st7789.RED


def calc_rms_16le(buf, num_bytes):
    count = num_bytes >> 1
    if count <= 0:
        return 0.0

    total = 0
    for i in range(0, count << 1, 2):
        val = buf[i] | (buf[i + 1] << 8)
        if val & 0x8000:
            val -= 0x10000
        total += val

    mean = total / count
    sum_sq = 0.0
    for i in range(0, count << 1, 2):
        val = buf[i] | (buf[i + 1] << 8)
        if val & 0x8000:
            val -= 0x10000
        diff = val - mean
        sum_sq += diff * diff

    return math.sqrt(sum_sq / count)


def init_ethernet(timeout_s=12):
    global nic, net_ready
    gc.collect()
    try:
        eth_spi = SPI(ETH_SPI_ID, baudrate=ETH_SPI_BAUD, polarity=0, phase=0)
        if hasattr(network, "WIZNET5K"):
            nic = network.WIZNET5K(eth_spi, Pin(ETH_CS_PIN), Pin(ETH_RST_PIN))
        else:
            nic = network.LAN(
                0,
                phy_type=getattr(network, "PHY_W5500", 1),
                phy_addr=0,
                spi=eth_spi,
                cs=Pin(ETH_CS_PIN),
                rst=Pin(ETH_RST_PIN),
            )
        nic.active(True)
        try:
            nic.ifconfig("dhcp")
        except Exception:
            pass

        deadline = time.ticks_add(time.ticks_ms(), timeout_s * 1000)
        while time.ticks_diff(deadline, time.ticks_ms()) > 0:
            ip = nic.ifconfig()[0]
            if ip and ip != "0.0.0.0":
                net_ready = True
                print("Ethernet ready:", nic.ifconfig())
                gc.collect()
                return True
            time.sleep_ms(200)

        net_ready = False
        print("Ethernet DHCP timeout:", nic.ifconfig())
    except Exception as e:
        net_ready = False
        print("Ethernet init failed:", e)
    gc.collect()
    return False


# --- MQTT Client (Adafruit IO) ---
mqtt_client = None
mqtt_connected = False
last_mqtt_publish_ms = 0


def connect_mqtt():
    global mqtt_client, mqtt_connected
    if not net_ready:
        mqtt_connected = False
        return False
    if not secrets.AIO_USERNAME or not secrets.AIO_KEY or "your_" in secrets.AIO_KEY:
        return False
    gc.collect()
    try:
        client = MQTTClient(
            client_id="w55mh32_noise",
            server=secrets.AIO_SERVER,
            port=secrets.AIO_PORT,
            user=secrets.AIO_USERNAME,
            password=secrets.AIO_KEY,
            keepalive=60,
        )
        client.connect()
        mqtt_client = client
        mqtt_connected = True
        gc.collect()
        return True
    except Exception as e:
        mqtt_connected = False
        print("MQTT connect error:", e)
        gc.collect()
        return False


def publish_adafruit_io(db_spl, now_ms):
    global last_mqtt_publish_ms, mqtt_connected
    if time.ticks_diff(now_ms, last_mqtt_publish_ms) < MQTT_PUBLISH_MS:
        return
    if not mqtt_connected and not connect_mqtt():
        return

    gc.collect()
    topic_db = (secrets.AIO_USERNAME + "/f/" + secrets.AIO_FEED_DB).encode()
    try:
        mqtt_client.publish(topic_db, "{:.1f}".format(db_spl).encode())
        last_mqtt_publish_ms = now_ms
    except Exception as e:
        mqtt_connected = False
        print("MQTT publish error:", e)
    gc.collect()


# --- HTTP Alert (ntfy) ---
alert_count = 0
last_alert_text = "None"
last_alert_ms = -ALERT_COOLDOWN_MS
loud_start_ms = None
loud_alert_sent_for_streak = False


def get_ntfy_http_url():
    topic = getattr(secrets, "NTFY_TOPIC", "").strip()
    if topic:
        return "http://ntfy.sh/" + topic
    url = getattr(secrets, "NTFY_URL", "").strip()
    if url.startswith("https://"):
        return "http://" + url[len("https://") :]
    return url


def send_ntfy_alert(peak_streak_db, duration_s):
    global alert_count, last_alert_text, last_alert_ms
    if not net_ready:
        return False

    url = get_ntfy_http_url()
    if not url or "your-unique-noise-topic" in url:
        return False

    gc.collect()
    message = f"Loud noise! Level: {peak_streak_db:.1f} dB for {duration_s:.1f}s"
    headers = {
        "Title": getattr(secrets, "NTFY_TITLE", "Noise Alert"),
        "Priority": "high",
        "Tags": "loud_sound,warning",
    }
    token = getattr(secrets, "NTFY_TOKEN", "")
    if token:
        headers["Authorization"] = "Bearer " + token

    response = None
    try:
        response = requests.post(url, data=message, headers=headers)
        ok = 200 <= response.status_code < 300
        if ok:
            alert_count += 1
            last_alert_text = "{:.1f}dB ({:.0f}s)".format(peak_streak_db, duration_s)
            last_alert_ms = time.ticks_ms()
        print("Alert sent. Status:", response.status_code)
        return ok
    except Exception as e:
        print("Failed to dispatch alert:", e)
        return False
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass
        response = None
        gc.collect()


def update_sustained_noise_alert(db_spl, now_ms):
    global loud_start_ms, loud_alert_sent_for_streak

    if db_spl >= LOUD_THRESHOLD_DB:
        if loud_start_ms is None:
            loud_start_ms = now_ms
            loud_alert_sent_for_streak = False

        elapsed_ms = time.ticks_diff(now_ms, loud_start_ms)
        cooldown_ready = time.ticks_diff(now_ms, last_alert_ms) >= ALERT_COOLDOWN_MS

        if elapsed_ms >= SUSTAINED_MS and not loud_alert_sent_for_streak and cooldown_ready:
            loud_alert_sent_for_streak = True
            send_ntfy_alert(db_spl, elapsed_ms / 1000.0)
    else:
        loud_start_ms = None
        loud_alert_sent_for_streak = False


# --- Display Helpers ---
def draw_plot_ref_lines():
    if PLOT_Y <= y_70 < PLOT_Y + PLOT_H:
        lcd.hline(PLOT_X, y_70, PLOT_W, st7789.YELLOW)
    if PLOT_Y <= y_50 < PLOT_Y + PLOT_H:
        lcd.hline(PLOT_X, y_50, PLOT_W, st7789.GREEN)


def reset_history(current_mode):
    history.clear()
    for i in range(PLOT_W):
        prev_heights[i] = 0

    if current_mode == 1:
        lcd.fill_rect(PLOT_X, PLOT_Y, PLOT_W, PLOT_H, BG_COLOR)
        draw_plot_ref_lines()
        lcd.text(vga2_8x8, "Now:  --.- dB   ", 110, 44, TEXT_COLOR, BG_COLOR)


def draw_header(title):
    lcd.fill(BG_COLOR)
    lcd.text(vga2_8x8, title, 20, 18, st7789.CYAN, BG_COLOR)
    lcd.hline(20, 34, 200, st7789.WHITE)

    label = "[PF13 Mode | PF11 Reset]"
    label_x = (240 - len(label) * 8) // 2
    lcd.text(vga2_8x8, label, label_x, 300, st7789.WHITE, BG_COLOR)


def draw_mode_frame(mode):
    if mode == 0:
        draw_header("Noise Meter")
        lcd.rect(BAR_X - 2, BAR_Y - 2, BAR_W + 4, BAR_H + 4, st7789.WHITE)
        lcd.text(vga2_8x8, f"{int(DB_MIN)}", BAR_X, BAR_Y + BAR_H + 10, st7789.WHITE, BG_COLOR)
        lcd.text(vga2_8x8, "62", BAR_X + 92, BAR_Y + BAR_H + 10, st7789.WHITE, BG_COLOR)
        lcd.text(vga2_8x8, f"{int(DB_MAX)} dB", BAR_X + 152, BAR_Y + BAR_H + 10, st7789.WHITE, BG_COLOR)
    elif mode == 1:
        draw_header("HISTORY PLOT")
        lcd.rect(PLOT_X - 1, PLOT_Y - 1, PLOT_W + 2, PLOT_H + 2, st7789.WHITE)
        draw_plot_ref_lines()
        lcd.text(vga2_8x8, f"{int(DB_MAX)} dB", PLOT_X, PLOT_Y - 12, st7789.WHITE, BG_COLOR)
        lcd.text(vga2_8x8, f"{int(DB_MIN)} dB", PLOT_X, PLOT_Y + PLOT_H + 6, st7789.WHITE, BG_COLOR)

        for i in range(PLOT_W):
            prev_heights[i] = 0
        start_idx = max(0, len(history) - PLOT_W)
        visible = history[start_idx:]
        for i, val in enumerate(visible):
            col_h = max(1, int(db_to_ratio(val) * PLOT_H))
            prev_heights[i] = col_h
            draw_history_column(PLOT_X + i, col_h)
    elif mode == 2:
        draw_header("STATS & ALERTS")


def render_bar_mode(db_spl, peak_db):
    status_text, bar_color = get_level_info(db_spl)
    net_tag = "MQTT:OK " if mqtt_connected else ("ETH:UP  " if net_ready else "ETH:DOWN")

    lcd.text(vga2_8x8, f"Level: {db_spl:5.1f} dB   ", 20, 54, TEXT_COLOR, BG_COLOR)
    lcd.text(vga2_8x8, f"Peak : {peak_db:5.1f} dB   ", 20, 72, st7789.CYAN, BG_COLOR)
    lcd.text(vga2_8x8, f"State: {status_text:<10}", 20, 90, bar_color, BG_COLOR)
    lcd.text(vga2_8x8, f"Net  : {net_tag:<10}", 20, 108, st7789.WHITE, BG_COLOR)

    fill_w = int(db_to_ratio(db_spl) * BAR_W)
    if fill_w > 0:
        lcd.fill_rect(BAR_X, BAR_Y, fill_w, BAR_H, bar_color)
    if fill_w < BAR_W:
        lcd.fill_rect(BAR_X + fill_w, BAR_Y, BAR_W - fill_w, BAR_H, BG_COLOR)

    peak_x = BAR_X + int(db_to_ratio(peak_db) * (BAR_W - 2))
    lcd.fill_rect(peak_x, BAR_Y, 2, BAR_H, st7789.WHITE)


def draw_history_column(x, col_h):
    lcd.vline(x, PLOT_Y, PLOT_H, BG_COLOR)
    if PLOT_Y <= y_50 < PLOT_Y + PLOT_H:
        lcd.pixel(x, y_50, st7789.GREEN)
    if PLOT_Y <= y_70 < PLOT_Y + PLOT_H:
        lcd.pixel(x, y_70, st7789.YELLOW)
    if col_h > 0:
        approx_db = DB_MIN + (col_h / PLOT_H) * (DB_MAX - DB_MIN)
        _, col = get_level_info(approx_db)
        lcd.vline(x, PLOT_Y + PLOT_H - col_h, col_h, col)


def render_history_mode(history):
    lcd.text(vga2_8x8, f"Now: {history[-1]:5.1f} dB   ", 110, 44, TEXT_COLOR, BG_COLOR)

    start_idx = max(0, len(history) - PLOT_W)
    visible = history[start_idx:]

    if len(history) <= PLOT_W:
        idx = len(visible) - 1
        col_h = max(1, int(db_to_ratio(visible[idx]) * PLOT_H))
        prev_heights[idx] = col_h
        draw_history_column(PLOT_X + idx, col_h)
    else:
        for i in range(PLOT_W - 1):
            prev_heights[i] = prev_heights[i + 1]
        prev_heights[-1] = max(1, int(db_to_ratio(visible[-1]) * PLOT_H))

        for i in range(PLOT_W):
            new_h = max(1, int(db_to_ratio(visible[i]) * PLOT_H))
            if i == PLOT_W - 1 or new_h != prev_heights[i]:
                draw_history_column(PLOT_X + i, new_h)
                prev_heights[i] = new_h


def render_summary_mode(min_db, avg_db, max_db, sample_count):
    lcd.text(vga2_8x8, f"MIN    : {min_db:5.1f} dB   ", 20, 58, st7789.GREEN, BG_COLOR)
    lcd.text(vga2_8x8, f"AVG    : {avg_db:5.1f} dB   ", 20, 82, st7789.CYAN, BG_COLOR)
    lcd.text(vga2_8x8, f"MAX    : {max_db:5.1f} dB   ", 20, 106, st7789.RED, BG_COLOR)
    lcd.text(vga2_8x8, f"SAMPLES: {sample_count:<8}", 20, 130, TEXT_COLOR, BG_COLOR)
    lcd.text(vga2_8x8, f"ALERTS : {alert_count:<8}", 20, 162, st7789.YELLOW, BG_COLOR)
    lcd.text(vga2_8x8, f"LAST   : {last_alert_text:<14}", 20, 186, TEXT_COLOR, BG_COLOR)


# --- 6. State & Main Loop ---
init_ethernet()
connect_mqtt()

mode = 0
last_btn_state = btn_mode.value()
last_press_time = time.ticks_ms()

last_reset_state = btn_reset.value()
last_reset_time = time.ticks_ms()

raw_buf = bytearray(BUFFER_SAMPLES * 2)
peak_db = DB_MIN
last_peak_time = time.ticks_ms()

min_db = DB_MAX
max_db = DB_MIN
sum_db = 0.0
sample_count = 0
loop_ticks = 0

draw_mode_frame(mode)
gc.collect()

try:
    while True:
        now = time.ticks_ms()
        loop_ticks += 1

        cur_btn = btn_mode.value()
        if (
            cur_btn == ACTIVE_STATE
            and last_btn_state != ACTIVE_STATE
            and time.ticks_diff(now, last_press_time) > DEBOUNCE_MS
        ):
            mode = (mode + 1) % 3
            last_press_time = now
            draw_mode_frame(mode)
        last_btn_state = cur_btn

        cur_reset = btn_reset.value()
        if (
            cur_reset == ACTIVE_STATE
            and last_reset_state != ACTIVE_STATE
            and time.ticks_diff(now, last_reset_time) > DEBOUNCE_MS
        ):
            reset_history(mode)
            last_reset_time = now
        last_reset_state = cur_reset

        num_bytes = audio_in.readinto(raw_buf)
        if num_bytes > 0:
            rms = calc_rms_16le(raw_buf, num_bytes)
            dbfs = 20 * math.log10(max(rms, 1.0) / 32768.0)
            db_spl = clamp_db(dbfs + DB_OFFSET)

            update_sustained_noise_alert(db_spl, now)
            publish_adafruit_io(db_spl, now)

            if db_spl >= peak_db or time.ticks_diff(now, last_peak_time) > 2000:
                peak_db = db_spl
                last_peak_time = now

            if db_spl < min_db:
                min_db = db_spl
            if db_spl > max_db:
                max_db = db_spl
            sum_db += db_spl
            sample_count += 1
            avg_db = sum_db / sample_count

            history.append(db_spl)
            if len(history) > HISTORY_LEN:
                history.pop(0)

            if mode == 0:
                render_bar_mode(db_spl, peak_db)
            elif mode == 1:
                render_history_mode(history)
            elif mode == 2:
                render_summary_mode(min_db, avg_db, max_db, sample_count)

        if loop_ticks % 25 == 0:
            gc.collect()

        time.sleep_ms(20)

except KeyboardInterrupt:
    if mqtt_client is not None:
        try:
            mqtt_client.disconnect()
        except Exception:
            pass
    audio_in.deinit()
    lcd.fill(st7789.BLACK)
