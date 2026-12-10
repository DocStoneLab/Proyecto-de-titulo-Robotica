#include <Arduino.h>
#include <ctype.h>

// ── PUENTES H MOTORES DC (Tracción 4WD) ──
const int M1_A = 2; const int M1_B = 3;
const int M3_A = 4; const int M3_B = 5;
const int M2_A = 6; const int M2_B = 7;
const int M4_A = 8; const int M4_B = 9;

// ── MOTOR PASO A PASO (Paneo Cámara 28BYJ-48 con ULN2003) ──
// Mapeo físico exacto obtenido del diagnóstico LED Z (secuencia D A C B):
// Pin 11 -> IN1 (LED A)
// Pin 13 -> IN2 (LED B)
// Pin 12 -> IN3 (LED C)
// Pin 10 -> IN4 (LED D)
const int PIN_IN1 = 11;
const int PIN_IN2 = 13;
const int PIN_IN3 = 12;
const int PIN_IN4 = 10;

const int SWITCH_PIN      = A5;
const int MAX_PAN_STEPS   = 450;  // Límite seguro (~79° a cada lado, 11° antes del tope de 180° y 0°)
const int BUSQUEDA_HOMING = 250;  // Búsqueda suave de homing: ±250 pasos (~44° de ventana)
const int MAX_TRACK_STEP  = 40;   // Límite de pasos por comando individual

// Secuencia de 8 medios pasos para 28BYJ-48 (máximo torque, movimiento ultra suave, sin vibración)
const uint8_t halfStepLUT[8] = {
  0b1000, // Paso 0: IN1
  0b1100, // Paso 1: IN1 + IN2
  0b0100, // Paso 2: IN2
  0b0110, // Paso 3: IN2 + IN3
  0b0010, // Paso 4: IN3
  0b0011, // Paso 5: IN3 + IN4
  0b0001, // Paso 6: IN4
  0b1001  // Paso 7: IN4 + IN1
};

int  stepIndex    = 0;
bool autoPan      = false;
int  panDirection = -1;
int  currentPos   = 0; // Posición actual en pasos (-450 a +450, 0 = 90° centro)
bool invertDir    = false;

String inputBuffer = "";

// ── CONFIGURACIÓN PWM EMULADO POR TIMER2 (Pines 2..9) ──
const uint8_t VELOCIDAD_NORMAL = 153; // 60% de 255 (equivale a 19/32 ≈ 59.4% en Timer2)

volatile uint8_t pwmMaskD = 0; // Bits 2..7 -> Pines 2..7 (no toca TX/RX 0..1)
volatile uint8_t pwmMaskB = 0; // Bits 0..1 -> Pines 8..9 (no toca Stepper 10..13)
volatile uint8_t pwmDuty  = 19; // 0..32 (0 = apagado, 32 = 100% continuo)
volatile uint8_t pwmTick  = 0;

void configurarTimer2PWM() {
  noInterrupts();
  TCCR2A = (1 << WGM21);  // Modo CTC
  TCCR2B = (1 << CS22);   // Prescaler 64 -> 250 kHz
  OCR2A  = 15;            // 250 kHz / 16 = 15.625 kHz (64 us/tick, 32 ticks = ~488 Hz)
  TIMSK2 = (1 << OCIE2A); // Habilitar interrupción por comparación
  interrupts();
}

ISR(TIMER2_COMPA_vect) {
  pwmTick = (pwmTick + 1) & 0x1F; // Ciclo de 32 ticks (0..31)
  if (pwmTick == 0) {
    if (pwmDuty > 0) {
      PORTD = (PORTD & 0x03) | (pwmMaskD & 0xFC);
      PORTB = (PORTB & 0xFC) | (pwmMaskB & 0x03);
    } else {
      PORTD &= 0x03;
      PORTB &= 0xFC;
    }
  } else if (pwmTick == pwmDuty) {
    PORTD &= 0x03; // Apagar pines 2..7 sin alterar Serial (0..1)
    PORTB &= 0xFC; // Apagar pines 8..9 sin alterar Stepper (10..13)
  }
}

void setVelocidadPWM(int vel255) {
  vel255 = constrain(vel255, 0, 255);
  uint8_t nuevoDuty = (vel255 == 0) ? 0 : (uint8_t)((vel255 * 32 + 127) / 255);
  if (vel255 > 0 && nuevoDuty == 0) {
    nuevoDuty = 1;
  }
  noInterrupts();
  pwmDuty = nuevoDuty;
  if (pwmDuty == 0) {
    PORTD &= 0x03;
    PORTB &= 0xFC;
  }
  interrupts();
  Serial.print(F("VEL:"));
  Serial.print(vel255);
  Serial.print(F(" (PWM "));
  Serial.print((nuevoDuty * 100) / 32);
  Serial.println(F("%)"));
}

// ── FUNCIONES DE MOTORES DC ──
void actualizarMotores(bool m1a, bool m1b, bool m2a, bool m2b, bool m3a, bool m3b, bool m4a, bool m4b) {
  uint8_t maskD = 0;
  uint8_t maskB = 0;

  if (m1a) maskD |= (1 << M1_A);
  if (m1b) maskD |= (1 << M1_B);
  if (m3a) maskD |= (1 << M3_A);
  if (m3b) maskD |= (1 << M3_B);
  if (m2a) maskD |= (1 << M2_A);
  if (m2b) maskD |= (1 << M2_B);
  if (m4a) maskB |= (1 << (M4_A - 8));
  if (m4b) maskB |= (1 << (M4_B - 8));

  noInterrupts();
  pwmMaskD = maskD;
  pwmMaskB = maskB;
  if (maskD == 0 && maskB == 0) {
    // Frenado inmediato sin esperar al siguiente ciclo PWM
    PORTD &= 0x03;
    PORTB &= 0xFC;
  }
  interrupts();
}

void procesarComando(char tecla) {
  switch (tolower(tecla)) {
    case 'w': actualizarMotores(LOW, HIGH, LOW, HIGH, HIGH, LOW, HIGH, LOW); break;
    case 's': actualizarMotores(HIGH, LOW, HIGH, LOW, LOW, HIGH, LOW, HIGH); break;
    case 'a': actualizarMotores(LOW, HIGH, HIGH, LOW, HIGH, LOW, LOW, HIGH); break;
    case 'd': actualizarMotores(HIGH, LOW, LOW, HIGH, LOW, HIGH, HIGH, LOW); break;
    case ' ': actualizarMotores(LOW, LOW, LOW, LOW, LOW, LOW, LOW, LOW);     break;
  }
}

// ── CONTROL NATIVO HALF-STEP MOTOR STEPPER 28BYJ-48 ──
void setCoils(uint8_t mask) {
  digitalWrite(PIN_IN1, (mask & 0b1000) ? HIGH : LOW);
  digitalWrite(PIN_IN2, (mask & 0b0100) ? HIGH : LOW);
  digitalWrite(PIN_IN3, (mask & 0b0010) ? HIGH : LOW);
  digitalWrite(PIN_IN4, (mask & 0b0001) ? HIGH : LOW);
}

void apagarBobinas() {
  digitalWrite(PIN_IN1, LOW);
  digitalWrite(PIN_IN2, LOW);
  digitalWrite(PIN_IN3, LOW);
  digitalWrite(PIN_IN4, LOW);
}

bool switchPressed() {
  return digitalRead(SWITCH_PIN) == LOW;
}

// Ejecuta un medio paso individual respetando inversión de giro físico
void doOneHalfStep(int dir, unsigned int delayMicros) {
  int effectiveDir = invertDir ? -dir : dir;
  if (effectiveDir > 0) {
    stepIndex = (stepIndex + 1) & 0x07;
  } else {
    stepIndex = (stepIndex + 7) & 0x07; // (stepIndex - 1) mod 8
  }
  setCoils(halfStepLUT[stepIndex]);
  delayMicroseconds(delayMicros);
}

// Ejecuta N pasos completos (cada paso son 2 medios pasos) con rampa de aceleración
void stepMotorHalf(int steps) {
  if (steps == 0) return;
  int dir = (steps > 0) ? 1 : -1;
  int totalHalfSteps = abs(steps) * 2;

  for (int i = 0; i < totalHalfSteps; i++) {
    // Si llega una orden de freno (' ') por Serial a mitad de un paneo largo, frenar chasis al instante
    if (Serial.available() && Serial.peek() == ' ') {
      Serial.read();
      procesarComando(' ');
    }
    // Rampa suave de arranque: los primeros medios pasos arrancan lento para no perder pasos
    unsigned int d = 1400; // ~1400 µs por medio paso (~10 RPM, torque masivo)
    if (i < 8) {
      d = 2500 - (i * 120);
    }
    doOneHalfStep(dir, d);
  }
  apagarBobinas();
  currentPos += steps;
}

void goHome() {
  procesarComando(' '); // Asegurar que el chasis esté detenido durante el homing
  Serial.println(F("Homing: calibrando camara al frente (switch 90 deg)..."));

  // Si ya arranca presionado en el centro
  if (switchPressed()) {
    Serial.println(F("Switch ya presionado al inicio (centro 90 deg OK)."));
    currentPos = 0;
    Serial.println(F("POS:0"));
    apagarBobinas();
    return;
  }

  int pasos_dados = 0;

  // 1. Buscar hacia un lado suavemente (hasta BUSQUEDA_HOMING = 250 pasos = ~44°)
  for (int i = 0; i < BUSQUEDA_HOMING; i++) {
    if (switchPressed()) {
      Serial.println(F("Switch encontrado (calibrado en centro 90 deg)."));
      currentPos = 0;
      Serial.println(F("POS:0"));
      apagarBobinas();
      return;
    }
    doOneHalfStep(1, 1600);
    doOneHalfStep(1, 1600);
    pasos_dados++;
  }

  // 2. Buscar hacia el lado contrario (hasta BUSQUEDA_HOMING * 2 = 500 pasos = ~88° totales)
  for (int i = 0; i < (BUSQUEDA_HOMING * 2); i++) {
    if (switchPressed()) {
      Serial.println(F("Switch encontrado en barrido opuesto (calibrado en centro 90 deg)."));
      currentPos = 0;
      Serial.println(F("POS:0"));
      apagarBobinas();
      return;
    }
    doOneHalfStep(-1, 1600);
    doOneHalfStep(-1, 1600);
    pasos_dados--;
  }

  // 3. Si NO se detectó el switch dentro del rango seguro: regresar al inicio
  Serial.println(F("⚠️ Switch no detectado en rango +-250 pasos. Regresando a posicion inicial."));
  if (pasos_dados > 0) {
    for (int i = 0; i < pasos_dados; i++) {
      doOneHalfStep(-1, 1600);
      doOneHalfStep(-1, 1600);
    }
  } else if (pasos_dados < 0) {
    for (int i = 0; i < -pasos_dados; i++) {
      doOneHalfStep(1, 1600);
      doOneHalfStep(1, 1600);
    }
  }
  currentPos = 0;
  Serial.println(F("Posicion actual asumida como centro (0 pasos / 90 deg)."));
  Serial.println(F("POS:0"));
  apagarBobinas();
}

void runAutoPan() {
  doOneHalfStep(panDirection, 1800);
  doOneHalfStep(panDirection, 1800);
  currentPos += panDirection;

  if (currentPos <= -MAX_PAN_STEPS) {
    currentPos = -MAX_PAN_STEPS;
    panDirection = +1;
  }
  if (currentPos >= MAX_PAN_STEPS) {
    currentPos = MAX_PAN_STEPS;
    panDirection = -1;
  }
}

void trackStep(int steps) {
  autoPan = false;

  // Limitar incremento individual
  if (steps > MAX_TRACK_STEP)  steps = MAX_TRACK_STEP;
  if (steps < -MAX_TRACK_STEP) steps = -MAX_TRACK_STEP;

  // Clampear para no superar nunca el límite físico seguro [-MAX_PAN_STEPS, MAX_PAN_STEPS]
  int targetPos = constrain(currentPos + steps, -MAX_PAN_STEPS, MAX_PAN_STEPS);
  int effectiveSteps = targetPos - currentPos;

  if (effectiveSteps != 0) {
    stepMotorHalf(effectiveSteps);
    Serial.print(F("STEP:"));
    Serial.print(effectiveSteps);
    Serial.print(F(" POS:"));
    Serial.println(currentPos);
  } else {
    Serial.print(F("LIMITE POS:"));
    Serial.println(currentPos);
  }
}

// ── DESPACHO DE COMANDOS SIMPLES ──
char numericCmd = 0; // 0 = ninguno, 'T' = tracking stepper, 'V' = velocidad PWM (0..255)

void ejecutarComandoSimple(char c) {
  switch (toupper(c)) {
    case 'W': case 'S': case 'A': case 'D': case ' ':
      procesarComando(c);
      break;

    case '<': // Girar 30 pasos a la izquierda
      trackStep(-30);
      break;

    case '>': // Girar 30 pasos a la derecha
      trackStep(30);
      break;

    case 'C': // Centrar cámara al frente (0)
      autoPan = false;
      if (currentPos != 0) {
        stepMotorHalf(-currentPos);
      }
      currentPos = 0;
      Serial.println(F("POS:0"));
      break;

    case 'L': { // Ir al extremo izquierdo seguro (-MAX_PAN_STEPS)
      autoPan = false;
      int delta = -MAX_PAN_STEPS - currentPos;
      if (delta != 0) {
        stepMotorHalf(delta);
      }
      Serial.print(F("POS:"));
      Serial.println(currentPos);
      break;
    }

    case 'R': { // Ir al extremo derecho seguro (+MAX_PAN_STEPS)
      autoPan = false;
      int delta = MAX_PAN_STEPS - currentPos;
      if (delta != 0) {
        stepMotorHalf(delta);
      }
      Serial.print(F("POS:"));
      Serial.println(currentPos);
      break;
    }

    case 'P':
      autoPan = !autoPan;
      if (autoPan) {
        panDirection = -1;
      } else {
        apagarBobinas();
      }
      break;

    case 'H':
      autoPan = false;
      goHome();
      break;

    case 'Q': // Query de posición actual
      Serial.print(F("POS:"));
      Serial.println(currentPos);
      break;

    case 'K': // Diagnóstico de switch
      Serial.print(F("SWITCH:"));
      Serial.println(digitalRead(SWITCH_PIN) == LOW ? F("PRESIONADO_LOW") : F("LIBRE_HIGH"));
      break;

    case 'Z': // Diagnóstico secuencial de bobinas / LEDs del ULN2003
      Serial.println(F("TEST_COILS: Probando LEDs A->B->C->D..."));
      apagarBobinas();
      digitalWrite(PIN_IN1, HIGH); delay(400); digitalWrite(PIN_IN1, LOW);
      digitalWrite(PIN_IN2, HIGH); delay(400); digitalWrite(PIN_IN2, LOW);
      digitalWrite(PIN_IN3, HIGH); delay(400); digitalWrite(PIN_IN3, LOW);
      digitalWrite(PIN_IN4, HIGH); delay(400); digitalWrite(PIN_IN4, LOW);
      apagarBobinas();
      Serial.println(F("TEST_COILS_FIN"));
      break;

    case 'I': // Invertir sentido de giro (útil si la dirección física está invertida)
      invertDir = !invertDir;
      Serial.print(F("INVERT:"));
      Serial.println(invertDir ? F("ON") : F("OFF"));
      break;

    case '\n': case '\r':
      break;

    default:
      break;
  }
}

// ── SETUP ──
void setup() {
  Serial.begin(9600); // UART Hardware hacia Raspberry Pi (USB)

  const int pinesMotores[] = {M1_A, M1_B, M2_A, M2_B, M3_A, M3_B, M4_A, M4_B};
  for (int i = 0; i < 8; i++) {
    pinMode(pinesMotores[i], OUTPUT);
    digitalWrite(pinesMotores[i], LOW);
  }
  setVelocidadPWM(VELOCIDAD_NORMAL);
  configurarTimer2PWM();

  pinMode(SWITCH_PIN, INPUT_PULLUP);
  pinMode(PIN_IN1, OUTPUT);
  pinMode(PIN_IN2, OUTPUT);
  pinMode(PIN_IN3, OUTPUT);
  pinMode(PIN_IN4, OUTPUT);
  apagarBobinas();

  Serial.println(F("Iniciando Arduino Motores y Stepper Half-Step..."));
  Serial.print(F("Estado inicial Switch A5: "));
  Serial.println(digitalRead(SWITCH_PIN) == LOW ? F("PRESIONADO (LOW)") : F("LIBRE (HIGH)"));

  // Posición inicial asumida al frente (0 pasos / 90° centro)
  // Evita giros bruscos o choques contra topes al energizar el robot
  currentPos = 0;
  apagarBobinas();
  Serial.println(F("Posicion inicial asumida al frente (POS:0, calibracion manual con 'H')."));
  Serial.println(F("Listo para recibir comandos desde Raspberry Pi (USB)."));
}

// ── LOOP ──
void loop() {
  // Lectura directa desde Raspberry Pi por USB Serial
  while (Serial.available()) {
    char c = Serial.read();

    if (numericCmd != 0) {
      if (c == '\n' || c == '\r') {
        if (inputBuffer.length() > 0) {
          if (numericCmd == 'T') {
            trackStep(inputBuffer.toInt());
          } else if (numericCmd == 'V') {
            setVelocidadPWM(inputBuffer.toInt());
          }
          inputBuffer = "";
        }
        numericCmd = 0;
      } else {
        inputBuffer += c;
      }
      continue;
    }

    char upperC = toupper(c);
    if (upperC == 'T' || upperC == 'V') {
      numericCmd = upperC;
      inputBuffer = "";
      continue;
    }

    ejecutarComandoSimple(c);
  }

  // Paneo automático si está activo
  if (autoPan) runAutoPan();
}
