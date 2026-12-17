
// ======================================
// ROBOT BELA NEGARA BNU GEN 2
// Pengaturan kecepatan motor dengan PWM
// ======================================

char myData = 0;

// Motor kiri
const int motor1Pin1 = 22;
const int motor1Pin2 = 23;
const int enable1Pin = 21;

// Motor kanan
const int motor2Pin1 = 17;
const int motor2Pin2 = 18;
const int enable2Pin = 16;

// Konfigurasi PWM ESP32 (Arduino core 2.x)
const int freq = 30000;
const int pwmChannel1 = 0;
const int pwmChannel2 = 1;
const int resolution = 8;

// Pengaturan kecepatan
const int speedMotor = 230; // Coba 215, 230, 240, lalu 255

char lastCommand = '\0';

void setMotorSpeed(int speedLeft, int speedRight) {
  ledcWrite(pwmChannel1, constrain(speedLeft, 0, 255));
  ledcWrite(pwmChannel2, constrain(speedRight, 0, 255));
}

void stopRobot() {
  digitalWrite(motor1Pin1, LOW);
  digitalWrite(motor1Pin2, LOW);
  digitalWrite(motor2Pin1, LOW);
  digitalWrite(motor2Pin2, LOW);

  setMotorSpeed(0, 0);
}

void setup() {
  Serial.begin(115200);

  pinMode(motor1Pin1, OUTPUT);
  pinMode(motor1Pin2, OUTPUT);
  pinMode(enable1Pin, OUTPUT);

  pinMode(motor2Pin1, OUTPUT);
  pinMode(motor2Pin2, OUTPUT);
  pinMode(enable2Pin, OUTPUT);

  // Konfigurasi PWM masing-masing motor
  ledcSetup(pwmChannel1, freq, resolution);
  ledcSetup(pwmChannel2, freq, resolution);

  ledcAttachPin(enable1Pin, pwmChannel1);
  ledcAttachPin(enable2Pin, pwmChannel2);

  stopRobot();
}

void loop() {

  // Baca data hanya jika tersedia
  if (Serial.available() > 0) {
    myData = Serial.read();

    // Proses hanya jika perintah berubah
    if (myData != lastCommand) {

      if (myData == '1') {
        // MAJU
        digitalWrite(motor1Pin1, HIGH);
        digitalWrite(motor1Pin2, LOW);

        digitalWrite(motor2Pin1, HIGH);
        digitalWrite(motor2Pin2, LOW);

        setMotorSpeed(speedMotor, speedMotor);
      }

      else if (myData == '2') {
        // BELOK KIRI
        digitalWrite(motor1Pin1, LOW);
        digitalWrite(motor1Pin2, HIGH);

        digitalWrite(motor2Pin1, HIGH);
        digitalWrite(motor2Pin2, LOW);

        setMotorSpeed(speedMotor, speedMotor);
      }

      else if (myData == '3') {
        // BELOK KANAN
        digitalWrite(motor1Pin1, HIGH);
        digitalWrite(motor1Pin2, LOW);

        digitalWrite(motor2Pin1, LOW);
        digitalWrite(motor2Pin2, HIGH);

        setMotorSpeed(speedMotor, speedMotor);
      }

      else if (myData == '4') {
        // MUNDUR
        digitalWrite(motor1Pin1, LOW);
        digitalWrite(motor1Pin2, HIGH);

        digitalWrite(motor2Pin1, LOW);
        digitalWrite(motor2Pin2, HIGH);

        setMotorSpeed(speedMotor, speedMotor);
      }

      else if (myData == '0') {
        // BERHENTI
        stopRobot();
      }

      lastCommand = myData;
    }
  }
}
