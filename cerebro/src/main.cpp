#include <Arduino.h>

// ==========================================
// ARDUINO 1: NODO DE SENSORES (US + LÍNEA)
// Conectado directamente por USB a la Raspberry Pi (115200 baudios)
// ==========================================

// Pines Sensores
const int trigPinFrente = 9;
const int echoPinFrente = 8;
const int linePinS1     = A0; // Extremo Izquierdo
const int linePinS2     = A1; // Izquierdo
const int linePinS3     = A2; // Centro
const int linePinS4     = A3; // Derecho
const int linePinS5     = A4; // Extremo Derecho

const unsigned long TIMEOUT_US = 6000; // ~100 cm de alcance maximo en ultrasonido

// Variables de sensado
int16_t distFrente = 999;
uint8_t lineaS1    = 0;
uint8_t lineaS2    = 0;
uint8_t lineaS3    = 0;
uint8_t lineaS4    = 0;
uint8_t lineaS5    = 0;

// Lectura de distancia ultrasónica
int16_t calcular_distancia(unsigned long duracion) {
  if (duracion == 0) return 999;
  return (int16_t)(duracion / 58); // 58 us/cm ida y vuelta
}

void medir_distancias() {
  unsigned long duracion = 0;
  digitalWrite(trigPinFrente, LOW);  delayMicroseconds(2);
  digitalWrite(trigPinFrente, HIGH); delayMicroseconds(10); 
  digitalWrite(trigPinFrente, LOW);
  
  duracion = pulseIn(echoPinFrente, HIGH, TIMEOUT_US); 
  if (duracion == 0) {
    pinMode(echoPinFrente, OUTPUT); digitalWrite(echoPinFrente, LOW);
    delayMicroseconds(50); pinMode(echoPinFrente, INPUT);
  }
  distFrente = calcular_distancia(duracion);
}

void leer_entorno() {
  lineaS1 = digitalRead(linePinS1);
  lineaS2 = digitalRead(linePinS2);
  lineaS3 = digitalRead(linePinS3);
  lineaS4 = digitalRead(linePinS4);
  lineaS5 = digitalRead(linePinS5);
}

// Envío de telemetría a Raspberry Pi cada 40 ms (25 Hz)
// Se mide el ultrasonido al mismo ritmo (40 ms) para evitar rebote acústico (crosstalk)
// ya que el HC-SR04 requiere mínimo ~30-50 ms entre disparos para disipar ecos secundarios.
void actualizarSensoresYTelemetria() {
  static unsigned long ultimaActualizacion = 0;
  if (millis() - ultimaActualizacion >= 40) {
    ultimaActualizacion = millis();

    medir_distancias();
    leer_entorno();

    // Formato de telemetría HW-871 (5 canales): TLM:<distancia_cm>,<s1>,<s2>,<s3>,<s4>,<s5>
    Serial.print(F("TLM:"));
    Serial.print(distFrente); Serial.print(',');
    Serial.print(lineaS1);    Serial.print(',');
    Serial.print(lineaS2);    Serial.print(',');
    Serial.print(lineaS3);    Serial.print(',');
    Serial.print(lineaS4);    Serial.print(',');
    Serial.println(lineaS5);
  }
}

void setup() {
  Serial.begin(115200); // UART Hardware hacia Raspberry Pi por USB
  
  pinMode(trigPinFrente, OUTPUT);
  pinMode(echoPinFrente, INPUT);
  
  pinMode(linePinS1, INPUT);
  pinMode(linePinS2, INPUT);
  pinMode(linePinS3, INPUT);
  pinMode(linePinS4, INPUT);
  pinMode(linePinS5, INPUT);

  Serial.println(F("Arduino Sensores 5CH Iniciado (USB 115200 baud)."));
}

void loop() {
  actualizarSensoresYTelemetria();
}
