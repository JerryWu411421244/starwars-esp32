# ============================================
# 第 16 課（期末專題）：星際戰機智慧座艙（ESP32 控制器）
# ============================================
# 搭配電腦端 web/starwars.html 使用（Web Serial USB 連線）。
#
# 外接零件接線（擴充板空腳位）：
#   Keyes 雙軸按鍵搖桿模組：
#     VCC -> 3.3V（務必接 3.3V，勿接 5V）
#     GND -> GND
#     VRX -> IO9  (GPIO 32)
#     VRY -> IO8  (GPIO 35)
#     SW  -> IO10 (GPIO 17)
#
# 板載元件使用：
#   - 按鈕 A (GPIO 5)：模式一發射雷射 / 模式二按住加速衝刺
#   - 按鈕 B (GPIO 36)：模式一清場震波 / 模式二時間減速
#   - 光敏電阻 (GPIO 39)：手指遮住啟動能量護盾
#   - OLED 螢幕：顯示連線狀態、血量、分數、能量
#   - WS2812 RGB ×3：護盾藍光、衝刺金光、受傷紅閃、血量燈號
#   - 蜂鳴器：播放遊戲音效（可由網頁切換靜音）
#
# 使用方式：
#   1. VS Code 執行「ESP32: Upload lesson (pick one)」選 d16_starwars
#   2. 關閉 VS Code 的 Serial monitor（序列埠一次只能給一個程式用）
#   3. 用 Chrome / Edge 打開 web/starwars.html，按「連接板子」
# ============================================

from lib.ezkit import *
from machine import Pin, ADC
import sys
import select
import time

# ---- 外接 Keyes 雙軸搖桿腳位 ----
joy_x = ADC(Pin(32))          # 擴充板 IO9
joy_x.atten(ADC.ATTN_11DB)
joy_y = ADC(Pin(35))          # 擴充板 IO8（純輸入）
joy_y.atten(ADC.ATTN_11DB)
joy_sw = Pin(17, Pin.IN, Pin.PULL_UP)  # 擴充板 IO10（按下為 0）

# ---- 參數設定 ----
SEND_MS = 33                  # 約 30 FPS 回傳搖桿與按鍵狀態
OLED_MS = 220                 # OLED 更新間隔（避免 I2C 拖慢傳送）

# ---- 遊戲狀態（由網頁端 hud 指令同步） ----
hud_hp = 5
hud_max_hp = 5
hud_score = 0
hud_energy = 0
hud_shield = 0
hud_mode = "M1"
hud_view = "1P"
hud_state = "MENU"            # MENU / PLAY / PAUSE / OVER
muted = False

# ---- 非阻塞蜂鳴器音效序列 ----
sfx_queue = []
sfx_until = 0

SOUND_PRESETS = {
    "laser":  [(1200, 35), (800, 35)],
    "hit":    [(220, 90), (150, 110)],
    "boom":   [(320, 55), (210, 70), (130, 95)],
    "shield": [(660, 45), (880, 60)],
    "boost":  [(523, 50), (659, 50), (784, 70), (1046, 90)],
    "wave":   [(988, 60), (784, 60), (587, 80), (440, 110)],
    "slow":   [(784, 60), (523, 90)],
    "start":  [(523, 70), (659, 70), (784, 110)],
    "over":   [(392, 120), (330, 120), (262, 240)],
}

# ---- 非阻塞 RGB 閃爍覆蓋 ----
flash_rgb = None
flash_until = 0


def set_rgb(r, g, b):
    r, g, b = [max(0, min(255, int(v))) for v in (r, g, b)]
    np_fill(r, g, b)


def trigger_sfx(name):
    global sfx_queue, sfx_until
    if muted:
        return
    seq = SOUND_PRESETS.get(name)
    if not seq:
        return
    sfx_queue = list(seq)
    sfx_until = 0


def trigger_flash(r, g, b, ms):
    global flash_rgb, flash_until
    flash_rgb = (r, g, b)
    flash_until = time.ticks_add(time.ticks_ms(), ms)


def update_sfx(now):
    global sfx_queue, sfx_until
    if muted:
        sfx_queue = []
        buzzer.duty(0)
        return
    if sfx_until and time.ticks_diff(now, sfx_until) < 0:
        return
    if sfx_queue:
        freq, dur = sfx_queue.pop(0)
        buzzer.freq(freq)
        buzzer.duty(420)
        sfx_until = time.ticks_add(now, dur)
    else:
        buzzer.duty(0)
        sfx_until = 0


def update_lights(now):
    global flash_rgb
    if flash_rgb is not None:
        if time.ticks_diff(now, flash_until) < 0:
            set_rgb(*flash_rgb)
            return
        flash_rgb = None

    if hud_state == "MENU":
        set_rgb(10, 25, 45)
        led_red.off()
        led_yellow.off()
        led_blue.on()
    elif hud_state == "OVER":
        set_rgb(60, 0, 0)
        led_red.on()
        led_yellow.off()
        led_blue.off()
    elif hud_shield:
        # 護盾開啟：青藍色防護光
        set_rgb(0, 90, 180)
        led_blue.on()
        led_yellow.off()
        led_red.off()
    else:
        # 依血量顯示三顆 WS2812 燈號
        for i in range(NUM_PIXELS):
            threshold = (i + 1) * (hud_max_hp / NUM_PIXELS)
            if hud_hp >= threshold - 0.3:
                np[i] = (0, 50, 20) if hud_hp > 2 else (80, 35, 0)
            else:
                np[i] = (15, 0, 0)
        np.write()
        led_red.value(1 if hud_hp <= 2 else 0)
        led_yellow.value(1 if hud_energy >= 50 else 0)
        led_blue.value(1 if hud_state == "PLAY" else 0)


# ---- 非阻塞讀取 USB 指令 ----
poller = select.poll()
poller.register(sys.stdin, select.POLLIN)
line_buf = ""


def read_commands():
    global line_buf
    got = []
    for _ in range(128):
        if not poller.poll(0):
            break
        ch = sys.stdin.read(1)
        if not ch:
            break
        if ch == "\n" or ch == "\r":
            if line_buf.strip():
                got.append(line_buf.strip())
            line_buf = ""
        elif len(line_buf) < 80:
            line_buf += ch
    return got


def handle_command(text):
    global hud_hp, hud_max_hp, hud_score, hud_energy, hud_shield
    global hud_mode, hud_view, hud_state, muted
    parts = text.strip().split()
    if not parts:
        return False
    cmd = parts[0].lower()

    if cmd == "hud" and len(parts) >= 9:
        hud_hp = int(parts[1])
        hud_max_hp = max(1, int(parts[2]))
        hud_score = int(parts[3])
        hud_energy = int(parts[4])
        hud_shield = int(parts[5])
        hud_mode = parts[6]
        hud_view = parts[7]
        hud_state = parts[8]
        return True
    elif cmd == "sfx" and len(parts) >= 2:
        name = parts[1].lower()
        trigger_sfx(name)
        if name in ("hit", "boom", "over"):
            trigger_flash(180, 0, 0, 180)
        elif name == "boost":
            trigger_flash(180, 130, 0, 220)
        elif name == "wave":
            trigger_flash(0, 180, 180, 220)
        elif name == "slow":
            trigger_flash(120, 0, 180, 220)
    elif cmd == "mute" and len(parts) >= 2:
        muted = (parts[1] == "1")
        if muted:
            buzzer.duty(0)
        return True
    elif cmd == "rgb" and len(parts) == 4:
        trigger_flash(int(parts[1]), int(parts[2]), int(parts[3]), 250)
    elif cmd == "off":
        set_rgb(0, 0, 0)
        buzzer.duty(0)
        led_red.off()
        led_yellow.off()
        led_blue.off()
    return False


def draw_oled():
    oled.fill(0)
    if hud_state == "MENU":
        draw_text(oled, 0, 0, "網頁連線")
        oled.text("STAR WARS KIT", 0, 20, 1)
        oled.text("MODE:" + hud_mode + " VIEW:" + hud_view, 0, 34, 1)
        draw_text(oled, 0, 48, "準備開始")
    else:
        oled.text("STAR WARS " + hud_mode + " " + hud_view, 0, 0, 1)
        oled.text("HP:{}/{}  ENG:{}%".format(hud_hp, hud_max_hp, hud_energy), 0, 16, 1)
        oled.text("SCORE: {}".format(hud_score), 0, 30, 1)
        status_txt = "SHIELD ON" if hud_shield else hud_state
        if muted:
            status_txt += " [MUTE]"
        oled.text(status_txt[:16], 0, 48, 1)
    oled.show()


print("d16_starwars ready! Connect via web/starwars.html")

sent_at = time.ticks_ms()
drawn_at = time.ticks_add(sent_at, -OLED_MS)
need_draw = True

try:
    while True:
        now = time.ticks_ms()

        for c in read_commands():
            try:
                if handle_command(c):
                    need_draw = True
            except Exception:
                pass

        update_sfx(now)
        update_lights(now)

        if time.ticks_diff(now, sent_at) >= SEND_MS:
            sent_at = now
            jx = joy_x.read()
            jy = joy_y.read()
            sw = 0 if joy_sw.value() else 1
            a = 0 if btn_a.value() else 1
            b = 0 if btn_b.value() else 1
            light = light_sensor.read()
            print('{{"jx":{},"jy":{},"sw":{},"a":{},"b":{},"light":{}}}'.format(
                jx, jy, sw, a, b, light
            ))

        if need_draw and time.ticks_diff(now, drawn_at) >= OLED_MS:
            drawn_at = now
            need_draw = False
            draw_oled()

        time.sleep_ms(5)
except KeyboardInterrupt:
    buzzer.duty(0)
    set_rgb(0, 0, 0)
    led_red.off()
    led_yellow.off()
    led_blue.off()
    oled.fill(0)
    draw_text(oled, 0, 24, "已中斷")
    oled.show()
    print("stopped")
