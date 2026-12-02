// hil-pulse: a USB-serial pulse capture probe for hil_power_bridge's
// "serial_pulsein" pwm_input probe type. Any Arduino core with
// attachInterrupt(CHANGE) and micros(): ESP32, RP2040/RP2350 (Earle
// Philhower core), SAMD21/51, ...
//
// Protocol (one "\n"-terminated line each way):
//   *IDN?                        -> hil-pulse,arduino,1
//   CAP <pin> <window_us> <max>  -> CAP <initial 0|1> <n> <t1> ... <tn>
//   LVL? <pin>                   -> 0 | 1   (pull-down on where the core has one)
//   anything else                -> ERR <message>
// <pin> is a GPIO number or "D<n>". Edge times are microseconds from the
// moment the capture began, timestamped in the interrupt.
//
// Wire the DUT's PWM pin to <pin> and the grounds together. Keep the probe
// board's pins at the DUT's logic level (3.3V boards for 3.3V DUTs).

#include <Arduino.h>

#ifndef HIL_PULSE_MAX_EDGES
#define HIL_PULSE_MAX_EDGES 4096 ///< edge buffer (4 bytes each)
#endif

static volatile uint32_t edge_us[HIL_PULSE_MAX_EDGES];
static volatile uint32_t edge_count = 0;
static volatile uint32_t edge_limit = 0;

static void onEdge() {
  uint32_t now = micros();
  if (edge_count < edge_limit)
    edge_us[edge_count++] = now;
}

static int parsePin(const String &s) {
  String p = s;
  if (p.length() > 1 && (p[0] == 'D' || p[0] == 'd'))
    p = p.substring(1);
  for (unsigned i = 0; i < p.length(); i++)
    if (!isDigit(p[i]))
      return -1;
  return p.length() ? p.toInt() : -1;
}

static void capture(int pin, uint32_t window_us, uint32_t max_edges) {
  if (max_edges > HIL_PULSE_MAX_EDGES)
    max_edges = HIL_PULSE_MAX_EDGES;
  pinMode(pin, INPUT);
  int initial = digitalRead(pin);
  edge_count = 0;
  edge_limit = max_edges;
  uint32_t start = micros();
  attachInterrupt(digitalPinToInterrupt(pin), onEdge, CHANGE);
  while ((uint32_t)(micros() - start) < window_us && edge_count < max_edges)
    yield();
  detachInterrupt(digitalPinToInterrupt(pin));
  uint32_t n = edge_count;
  Serial.print("CAP ");
  Serial.print(initial ? 1 : 0);
  Serial.print(' ');
  Serial.print(n);
  for (uint32_t i = 0; i < n; i++) {
    Serial.print(' ');
    Serial.print((uint32_t)(edge_us[i] - start));
  }
  Serial.print('\n');
}

static void level(int pin) {
#ifdef INPUT_PULLDOWN
  pinMode(pin, INPUT_PULLDOWN);
#else
  pinMode(pin, INPUT);
#endif
  delay(10);
  Serial.print(digitalRead(pin) ? "1\n" : "0\n");
}

void setup() {
  Serial.begin(115200);
}

void loop() {
  if (!Serial.available())
    return;
  String line = Serial.readStringUntil('\n');
  line.trim();
  if (line == "*IDN?") {
    Serial.print("hil-pulse,arduino,1\n");
    return;
  }
  int sp1 = line.indexOf(' ');
  String cmd = sp1 < 0 ? line : line.substring(0, sp1);
  String rest = sp1 < 0 ? "" : line.substring(sp1 + 1);
  if (cmd == "CAP") {
    int sp2 = rest.indexOf(' '), sp3 = rest.indexOf(' ', sp2 + 1);
    if (sp2 < 0 || sp3 < 0) {
      Serial.print("ERR usage: CAP <pin> <window_us> <max>\n");
      return;
    }
    int pin = parsePin(rest.substring(0, sp2));
    if (pin < 0 || digitalPinToInterrupt(pin) < 0) {
      Serial.print("ERR bad pin\n");
      return;
    }
    capture(pin, (uint32_t)rest.substring(sp2 + 1, sp3).toInt(),
            (uint32_t)rest.substring(sp3 + 1).toInt());
  } else if (cmd == "LVL?") {
    int pin = parsePin(rest);
    if (pin < 0) {
      Serial.print("ERR bad pin\n");
      return;
    }
    level(pin);
  } else {
    Serial.print("ERR unknown command\n");
  }
}
