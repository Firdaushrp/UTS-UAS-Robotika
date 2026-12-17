"""
================================================================================
 KONTROL ROBOT DENGAN GESTUR MENUNJUK  v3
 CNN hasil training sendiri (train_pointing_model.py) + PySerial
================================================================================

 GESTUR -> PERINTAK (persis seperti MediaPipe hand landmarker, tetapi
 pengenalan gesturnya memakai model Anda sendiri, bukan aturan landmark):

     Telunjuk menunjuk ATAS   -> '1'  -> Robot MAJU
     Telunjuk menunjuk KIRI   -> '2'  -> Robot BELOK KIRI
     Telunjuk menunjuk KANAN  -> '3'  -> Robot BELOK KANAN
     Telunjuk menunjuk BAWAH  -> '4'  -> Robot MUNDUR
     Telapak terbuka (5 jari) -> '0'  -> Robot BERHENTI
     Tidak ada tangan         -> '0'  -> Robot BERHENTI

 Mode:
   python robot_gesture_v3.py                  jalankan kontrol robot
   python robot_gesture_v3.py --no-serial      uji kamera tanpa Arduino
   python robot_gesture_v3.py --collect ATAS   rekam dataset Anda sendiri
   python robot_gesture_v3.py --debug          tampilkan top-3 probabilitas

 CATATAN ORIENTASI
   Model dilatih TANPA flip horizontal (KIRI dan KANAN adalah kelas arah
   berlawanan, flip akan menukar maknanya). Karena itu gambar webcam juga
   TIDAK di-mirror. Hasil: menunjuk ke kiri di layar = robot belok KIRI.
================================================================================
"""

import argparse
import json
import os
import time
from collections import deque

import cv2
import numpy as np
import torch
import torch.nn as nn

# ----------------------------------------------------------------------------
# KONFIGURASI
# ----------------------------------------------------------------------------
PORT = "COM3"                 # sesuaikan dengan port Arduino Anda
BAUDRATE = 115200
CAM_INDEX = 0

MODEL_PATH = "gesture_pointing.pt"
CLASSES_PATH = "pointing_classes.json"

CONF_THRESHOLD = 0.55         # di bawah ini: tahan perintah terakhir
SMOOTH_WINDOW = 5             # jumlah frame untuk voting mayoritas
KEEPALIVE_SEC = 0.25
HAND_MODEL = "hand_landmarker.task"

CMD_STOP = "0"

FALLBACK_MAP = {
    "ATAS":  "1",
    "KIRI":  "2",
    "KANAN": "3",
    "BAWAH": "4",
    "PALM":  "0",
}

CMD_LABEL = {
    "0": "BERHENTI",
    "1": "MAJU",
    "2": "BELOK KIRI",
    "3": "BELOK KANAN",
    "4": "MUNDUR",
}


# ----------------------------------------------------------------------------
# MODEL
# ----------------------------------------------------------------------------
class SmallCNN(nn.Module):
    """
    HARUS identik dengan kelas SmallCNN di train_pointing_model.py.
    state_dict hanya menyimpan bobot, bukan struktur jaringan.
    """

    def __init__(self, num_classes, width=24):
        super().__init__()

        def block(ci, co, stride):
            g = 8 if co % 8 == 0 else 4
            return nn.Sequential(
                nn.Conv2d(ci, co, 3, stride, 1, bias=False),
                nn.GroupNorm(g, co),
                nn.SiLU(inplace=True),
                nn.Conv2d(co, co, 3, 1, 1, bias=False),
                nn.GroupNorm(g, co),
                nn.SiLU(inplace=True),
            )

        w = width
        self.features = nn.Sequential(
            block(3, w, 2),
            block(w, w * 2, 2),
            block(w * 2, w * 4, 2),
            block(w * 4, w * 6, 2),
            nn.AdaptiveAvgPool2d(1),
        )
        self.classifier = nn.Sequential(
            nn.Flatten(),
            nn.Dropout(0.25),
            nn.Linear(w * 6, num_classes),
        )

    def forward(self, x):
        return self.classifier(self.features(x))


class PointingClassifier:
    def __init__(self, model_path=MODEL_PATH):
        if not os.path.exists(model_path):
            raise FileNotFoundError(
                f"'{model_path}' tidak ditemukan.\n"
                f"Latih dulu dengan train_pointing_model.py "
                f"(lihat train_pointing_colab.ipynb), lalu salin ke folder ini.")

        ckpt = torch.load(model_path, map_location="cpu", weights_only=False)
        self.classes = ckpt["model_classes"]
        self.label_to_cmd = ckpt.get("class_to_command", FALLBACK_MAP)
        self.img_size = ckpt.get("img_size", 224)
        self.mean = np.array(ckpt.get("normalize_mean", [0.485, 0.456, 0.406]),
                             np.float32)
        self.std = np.array(ckpt.get("normalize_std", [0.229, 0.224, 0.225]),
                            np.float32)

        model = SmallCNN(len(self.classes), width=ckpt.get("width", 24))
        model.load_state_dict(ckpt["model_state_dict"])
        model.eval()
        self.model = model

        m = ckpt.get("metrics", {})
        print(f"[OK] Model: {len(self.classes)} kelas {self.classes}")
        print(f"     test_acc={m.get('test_accuracy', float('nan'))*100:.2f}% "
              f"| F1={m.get('test_macro_f1', float('nan')):.3f} "
              f"| input {self.img_size}px")

    def predict(self, bgr_crop):
        img = cv2.cvtColor(bgr_crop, cv2.COLOR_BGR2RGB)
        img = cv2.resize(img, (self.img_size, self.img_size),
                         interpolation=cv2.INTER_AREA)
        x = img.astype(np.float32) / 255.0
        x = (x - self.mean) / self.std
        x = np.ascontiguousarray(x.transpose(2, 0, 1))[None, ...]

        with torch.no_grad():
            prob = torch.softmax(self.model(torch.from_numpy(x)), 1)[0].numpy()
        order = np.argsort(-prob)
        return [(self.classes[i], float(prob[i])) for i in order]


# ----------------------------------------------------------------------------
# LOKASI TANGAN
# ----------------------------------------------------------------------------
class HandLocator:
    """
    MediaPipe dipakai HANYA untuk mencari kotak tangan dan menentukan
    'ada tangan / tidak'. Pengenalan gesturnya oleh model Anda.

    Margin 1.55 SENGAJA disamakan dengan margin crop saat membangun dataset
    (CROP_MARGIN 2.10 di build_pointing_dataset.py menghasilkan tampilan
    yang setara setelah resize), supaya model melihat pola yang sama
    seperti saat training.
    """

    def __init__(self, model_file=HAND_MODEL, margin=1.55):
        import mediapipe as mp
        from mediapipe.tasks import python as mp_python
        from mediapipe.tasks.python import vision

        self.mp = mp
        self.margin = margin
        if not os.path.exists(model_file):
            import urllib.request
            url = ("https://storage.googleapis.com/mediapipe-models/"
                   "hand_landmarker/hand_landmarker/float16/1/"
                   "hand_landmarker.task")
            print("[*] Mengunduh hand_landmarker.task ...")
            urllib.request.urlretrieve(url, model_file)

        opts = vision.HandLandmarkerOptions(
            base_options=mp_python.BaseOptions(model_asset_path=model_file),
            running_mode=vision.RunningMode.VIDEO,
            num_hands=1,
            min_hand_detection_confidence=0.55,
            min_hand_presence_confidence=0.55,
            min_tracking_confidence=0.55,
        )
        self.det = vision.HandLandmarker.create_from_options(opts)
        self._ts = 0

    def locate(self, frame, timestamp_ms=None):
        if timestamp_ms is None:
            timestamp_ms = int(time.time() * 1000)
        if timestamp_ms <= self._ts:
            timestamp_ms = self._ts + 1
        self._ts = timestamp_ms

        res = self.det.detect_for_video(
            self.mp.Image(image_format=self.mp.ImageFormat.SRGB,
                          data=cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)),
            timestamp_ms)
        if not res.hand_landmarks:
            return None

        lm = res.hand_landmarks[0]
        h, w = frame.shape[:2]
        xs = [p.x * w for p in lm]
        ys = [p.y * h for p in lm]
        side = max(max(xs) - min(xs), max(ys) - min(ys)) * self.margin
        cx = (min(xs) + max(xs)) / 2.0
        cy = (min(ys) + max(ys)) / 2.0

        half = max(8, int(side / 2))
        x0, y0 = int(cx) - half, int(cy) - half
        x1, y1 = int(cx) + half, int(cy) + half

        pad = half * 2
        canvas = cv2.copyMakeBorder(frame, pad, pad, pad, pad,
                                    cv2.BORDER_REFLECT)
        patch = canvas[y0 + pad:y1 + pad, x0 + pad:x1 + pad]
        if patch.size == 0:
            return None
        return patch, (x0, y0, x1, y1)


# ----------------------------------------------------------------------------
# REKAM DATASET SENDIRI
# ----------------------------------------------------------------------------
def mode_collect(label, n_target):
    out_dir = os.path.join("my_data", label.upper().replace(" ", "_"))
    os.makedirs(out_dir, exist_ok=True)

    loc = HandLocator()
    cap = cv2.VideoCapture(CAM_INDEX)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
    if not cap.isOpened():
        print("[X] Webcam tidak bisa dibuka.")
        return

    print(f"[*] Merekam '{label}' -> {out_dir}  (target {n_target})")
    n, skip, t_last = 0, 0, 0.0
    while n < n_target:
        ok, frame = cap.read()
        if not ok:
            break
        now = time.time()
        if now - t_last < 0.10:
            if cv2.waitKey(1) & 0xFF == ord("q"):
                break
            continue
        t_last = now

        res = loc.locate(frame)
        if res is None:
            skip += 1
            skip_txt = f" (tangan tak terdeteksi: {skip})"
        else:
            patch, _ = res
            cv2.imwrite(os.path.join(out_dir, f"{n:05d}.jpg"), patch,
                        [cv2.IMWRITE_JPEG_QUALITY, 92])
            n += 1
            skip_txt = ""

        cv2.putText(frame, f"{label}: {n}/{n_target}{skip_txt}  (q=stop)",
                    (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.6,
                    (0, 255, 255), 2)
        cv2.imshow("Rekam dataset", frame)
        if cv2.waitKey(1) & 0xFF == ord("q"):
            break

    cap.release()
    cv2.destroyAllWindows()
    print(f"[OK] {n} gambar tersimpan di {out_dir} ({skip} frame tanpa tangan)")


# ----------------------------------------------------------------------------
# SERIAL
# ----------------------------------------------------------------------------
def buka_serial():
    import serial
    for attempt in range(1, 4):
        try:
            ser = serial.Serial(PORT, BAUDRATE, timeout=1)
            time.sleep(2)
            ser.reset_input_buffer()
            print(f"[OK] Serial {PORT} @ {BAUDRATE}.")
            return ser
        except Exception as e:
            print(f"[!] Gagal buka {PORT} (percobaan {attempt}): {e}")
            time.sleep(1)
    print("[X] Port serial gagal. Pakai --no-serial untuk uji tanpa Arduino.")
    return None


# ----------------------------------------------------------------------------
# PROGRAM UTAMA
# ----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--collect", metavar="LABEL",
                    help="rekam dataset Anda, mis. ATAS / KIRI / KANAN / BAWAH / PALM")
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--no-serial", action="store_true")
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()

    if args.collect:
        mode_collect(args.collect, args.n)
        return

    ser = None if args.no_serial else buka_serial()
    if not args.no_serial and ser is None:
        return

    clf = PointingClassifier()
    loc = HandLocator()

    cap = cv2.VideoCapture(CAM_INDEX)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
    if not cap.isOpened():
        print("[X] Webcam tidak bisa dibuka.")
        if ser:
            ser.close()
        return

    history = deque(maxlen=SMOOTH_WINDOW)
    perintah_aktif = CMD_STOP
    waktu_kirim = 0.0
    label_terakhir = "TIDAK ADA TANGAN"
    mulai = time.time()
    fps, n_frame, t_fps = 0.0, 0, time.time()

    print("[*] Kamera aktif. 'q' keluar.")
    print("[*] Menunjuk: ATAS=maju KIRI=belok kiri KANAN=belok kanan "
          "BAWAH=mundur PALM=berhenti")

    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                print("[!] Gagal membaca frame.")
                break

            # TIDAK di-mirror (model dilatih tanpa flip)
            ts = int((time.time() - mulai) * 1000)
            res = loc.locate(frame, ts)

            if res is None:
                label_terakhir = "TIDAK ADA TANGAN"
                history.clear()
                perintah_baru = CMD_STOP
                box = None
            else:
                patch, box = res
                preds = clf.predict(patch)
                label, prob = preds[0]
                label_terakhir = f"{label} {prob*100:.0f}%"

                if prob < CONF_THRESHOLD:
                    # tidak yakin: tahan perintah terakhir, jangan berhenti
                    history.clear()
                    perintah_baru = perintah_aktif
                else:
                    history.append(clf.label_to_cmd.get(label, CMD_STOP))
                    perintah_baru = max(set(history), key=history.count)

            # --- kirim ke Arduino ---
            now = time.time()
            if (perintah_baru != perintah_aktif) or \
               (now - waktu_kirim >= KEEPALIVE_SEC):
                if ser is not None:
                    try:
                        ser.write(perintah_baru.encode())
                        ser.flush()
                    except Exception as e:
                        print(f"[!] Gagal kirim serial: {e}")
                perintah_aktif = perintah_baru
                waktu_kirim = now

            # --- overlay ---
            n_frame += 1
            if now - t_fps >= 1.0:
                fps = n_frame / (now - t_fps)
                n_frame, t_fps = 0, now

            if box is not None:
                x0, y0, x1, y1 = box
                cv2.rectangle(frame, (x0, y0), (x1, y1), (0, 255, 0), 2)
                if args.debug:
                    for i, (lb, pr) in enumerate(preds[:3]):
                        cv2.putText(frame, f"{lb}: {pr*100:.1f}%",
                                    (x0, max(16, y0 - 8 - i * 17)),
                                    cv2.FONT_HERSHEY_SIMPLEX, 0.45,
                                    (200, 255, 200), 1)

            h, w = frame.shape[:2]
            cv2.rectangle(frame, (0, 0), (w, 92), (20, 20, 20), -1)
            cv2.putText(frame, f"Gesture : {label_terakhir}", (10, 26),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.65, (0, 255, 255), 2)
            cv2.putText(frame,
                        f"Command : {CMD_LABEL.get(perintah_aktif, '-')}",
                        (10, 54), cv2.FONT_HERSHEY_SIMPLEX, 0.65,
                        (0, 255, 0), 2)
            cv2.putText(frame,
                        f"FPS {fps:.1f} | conf>={CONF_THRESHOLD:.2f} | q=keluar",
                        (10, 80), cv2.FONT_HERSHEY_SIMPLEX, 0.45,
                        (200, 200, 200), 1)

            legenda = [
                "Telunjuk ATAS  -> maju",
                "Telunjuk KIRI  -> belok kiri",
                "Telunjuk KANAN -> belok kanan",
                "Telunjuk BAWAH -> mundur",
                "Telapak (PALM) -> berhenti",
            ]
            y0 = h - 18 * len(legenda) - 8
            for i, t in enumerate(legenda):
                cv2.putText(frame, t, (10, y0 + i * 18),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.45,
                            (255, 255, 255), 1)

            cv2.imshow("Robot Gesture Control v3 - Pointing", frame)
            if cv2.waitKey(1) & 0xFF == ord("q"):
                break

    finally:
        if ser is not None:
            try:
                ser.write(CMD_STOP.encode())
                ser.flush()
                time.sleep(0.1)
            except Exception:
                pass
            ser.close()
        cap.release()
        cv2.destroyAllWindows()
        print("[*] Selesai. Perintah '0' (berhenti) sudah dikirim.")


if __name__ == "__main__":
    main()
