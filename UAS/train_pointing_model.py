"""
================================================================================
 TRAINING GESTUR MENUNJUK 4 ARAH  —  SIAP JALAN DI GOOGLE COLAB
================================================================================

 Dataset : pointing_data/  (dibangun oleh build_pointing_dataset.py)
           asalnya ShadiAbpeikar/HandGesture2Robot, kelas 'point' + 'release'
 Kelas   : ATAS, KANAN, BAWAH, KIRI, PALM   (5 kelas)
 Model   : SmallCNN dilatih DARI BOBOT ACAK (weights=None), 474.510 parameter
 Output  : gesture_pointing.pt  -> dipakai robot_gesture_v3.py

 Kenapa dataset ini dibangun ulang, bukan dipakai apa adanya?
   Dataset asal berisi 17 gestur kontrol robot, tetapi BUKAN gestur menunjuk
   murni. Terukur: 'move forward' jari-jarinya setengah menekuk, 'move
   backward' malah kepalan. Hanya kelas 'point' yang benar-benar telunjuk
   lurus. Jadi 4 arah dibangun dari kelas 'point' dengan label dari arah
   NYATA telunjuk (bukan rotasi 180 sintetis yang terbukti gagal).

 Cara pakai di Colab:
   1. Runtime -> Change runtime type -> T4 GPU
   2. !pip install -q torch torchvision opencv-python-headless scikit-learn pyarrow
   3. Upload pointing_data.zip (dibuat oleh  python build_pointing_dataset.py --zip)
   4. !unzip -q pointing_data.zip
   5. !python train_pointing_model.py --epochs 30

 Uji cepat di lokal (tanpa GPU):
   python train_pointing_model.py --smoke
================================================================================
"""

import argparse
import json
import os
import random
import sys
import time
from collections import Counter

import numpy as np
import torch
from torch import nn

IMG_SIZE = 224
BATCH_SIZE = 64
EPOCHS = 30
LR_MAX = 1.5e-3
WEIGHT_DECAY = 8e-4
PATIENCE = 12
SEED = 42
NUM_WORKERS = 2

OUT_MODEL = "gesture_pointing.pt"
OUT_CLASSES = "pointing_classes.json"

# Kelas dataset -> perintah robot (protokol Robot.ino)
#   1 = maju, 2 = belok kiri, 3 = belok kanan, 4 = mundur, 0 = berhenti
CLASS_TO_COMMAND = {
    "ATAS":  "1",     # menunjuk atas  -> maju
    "KIRI":  "2",     # menunjuk kiri  -> belok kiri
    "KANAN": "3",     # menunjuk kanan -> belok kanan
    "BAWAH": "4",     # menunjuk bawah -> mundur
    "PALM":  "0",     # telapak terbuka -> berhenti
}
MODEL_CLASSES = ["ATAS", "KANAN", "BAWAH", "KIRI", "PALM"]

random.seed(SEED)
np.random.seed(SEED)
torch.manual_seed(SEED)


def log(msg=""):
    print(msg, flush=True)


# ----------------------------------------------------------------------------
# DATASET
# ----------------------------------------------------------------------------
class PointingDataset(torch.utils.data.Dataset):
    """Membaca JPEG dari pointing_data/<split>/<KELAS>/*.jpg"""

    def __init__(self, root, train=True):
        self.items = []
        self.train = train
        for ci, cls in enumerate(MODEL_CLASSES):
            d = os.path.join(root, cls)
            if not os.path.isdir(d):
                continue
            for fn in sorted(os.listdir(d)):
                if fn.lower().endswith((".jpg", ".jpeg", ".png")):
                    self.items.append((os.path.join(d, fn), ci))
        if not self.items:
            raise RuntimeError(f"Tidak ada gambar di {root}")

    def __len__(self):
        return len(self.items)

    def __getitem__(self, i):
        import cv2
        path, label = self.items[i]
        arr = cv2.imread(path, cv2.IMREAD_COLOR)
        if arr is None:
            arr = np.zeros((IMG_SIZE, IMG_SIZE, 3), np.uint8)
        arr = cv2.cvtColor(arr, cv2.COLOR_BGR2RGB)
        arr = self._augment(arr) if self.train else self._eval(arr)

        x = torch.from_numpy(np.ascontiguousarray(arr)).permute(2, 0, 1)
        x = x.float().div_(255.0)
        mean = torch.tensor([0.485, 0.456, 0.406]).view(3, 1, 1)
        std = torch.tensor([0.229, 0.224, 0.225]).view(3, 1, 1)
        return (x - mean) / std, label

    def _eval(self, img):
        import cv2
        return cv2.resize(img, (IMG_SIZE, IMG_SIZE),
                          interpolation=cv2.INTER_AREA)

    def _augment(self, img):
        """
        Flip horizontal DISENGAJA TIDAK DIPAKAI.
        KIRI dan KANAN adalah kelas arah yang berlawanan; flip akan menukar
        maknanya dan merusak kedua kelas itu.
        """
        import cv2
        h, w = img.shape[:2]

        # crop acak ringan
        s = int(min(h, w) * random.uniform(0.85, 1.0))
        y0 = random.randint(0, max(0, h - s))
        x0 = random.randint(0, max(0, w - s))
        img = cv2.resize(img[y0:y0 + s, x0:x0 + s], (IMG_SIZE, IMG_SIZE),
                         interpolation=cv2.INTER_AREA)

        # rotasi kecil: menjaga label tetap sah (tidak melewati batas kuadran)
        if random.random() < 0.7:
            ang = random.uniform(-15, 15)
            M = cv2.getRotationMatrix2D((IMG_SIZE / 2, IMG_SIZE / 2), ang, 1.0)
            img = cv2.warpAffine(img, M, (IMG_SIZE, IMG_SIZE),
                                 borderMode=cv2.BORDER_REFLECT)

        # kecerahan / kontras di HSV
        if random.random() < 0.6:
            hsv = cv2.cvtColor(img, cv2.COLOR_RGB2HSV).astype(np.float32)
            hsv[..., 2] *= random.uniform(0.75, 1.25)
            hsv[..., 1] *= random.uniform(0.85, 1.15)
            img = cv2.cvtColor(np.clip(hsv, 0, 255).astype(np.uint8),
                               cv2.COLOR_HSV2RGB)

        if random.random() < 0.2:
            k = random.choice([3, 5])
            img = cv2.GaussianBlur(img, (k, k), 0)
        return img


# ----------------------------------------------------------------------------
# MODEL (dari bobot acak)
# ----------------------------------------------------------------------------
class SmallCNN(nn.Module):
    """
    CNN kecil, dirancang untuk training dari nol pada dataset kecil.

    Kenapa GroupNorm dan bukan BatchNorm?
      Dengan ribuan gambar, statistik batch terlalu berisik dan running stats
      BatchNorm tidak stabil (sudah dibuktikan pada eksperimen sebelumnya:
      akurasi eval 21,6% vs train-mode 20,8% untuk MobileNetV3 dari nol).

    Kenapa bukan MobileNetV3-Small (1,2 juta parameter)?
      Sudah diuji pada split yang sama: model itu mentok 6% (di bawah chance)
      selama 8 epoch baru melompat. SmallCNN naik mulus sejak epoch 1.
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
            block(3, w, 2),            # 112
            block(w, w * 2, 2),        # 56
            block(w * 2, w * 4, 2),    # 28
            block(w * 4, w * 6, 2),    # 14
            nn.AdaptiveAvgPool2d(1),
        )
        self.classifier = nn.Sequential(
            nn.Flatten(),
            nn.Dropout(0.25),
            nn.Linear(w * 6, num_classes),
        )

    def forward(self, x):
        return self.classifier(self.features(x))


def build_model(num_classes, width=24):
    return SmallCNN(num_classes, width=width)


def count_params(model):
    return sum(p.numel() for p in model.parameters())


# ----------------------------------------------------------------------------
# TRAINING
# ----------------------------------------------------------------------------
def run_epoch(model, loader, crit, opt, sched, device, train):
    model.train(train)
    tot_loss, correct, n = 0.0, 0, 0
    for x, y in loader:
        x = x.to(device, non_blocking=True)
        y = y.to(device, non_blocking=True)
        with torch.set_grad_enabled(train):
            out = model(x)
            loss = crit(out, y)
            if train:
                opt.zero_grad(set_to_none=True)
                loss.backward()
                opt.step()
                if sched is not None:
                    sched.step()
        tot_loss += loss.item() * x.size(0)
        correct += (out.argmax(1) == y).sum().item()
        n += x.size(0)
    return tot_loss / max(1, n), correct / max(1, n)


@torch.no_grad()
def evaluate(model, loader, device):
    from sklearn.metrics import confusion_matrix, f1_score
    model.eval()
    ys, ps, confs = [], [], []
    for x, y in loader:
        logits = model(x.to(device, non_blocking=True))
        prob = torch.softmax(logits, 1)
        c, p = prob.max(1)
        ps.extend(p.cpu().numpy().tolist())
        confs.extend(c.cpu().numpy().tolist())
        ys.extend(y.numpy().tolist())
    cm = confusion_matrix(ys, ps, labels=list(range(len(MODEL_CLASSES))))
    return (float(np.mean(np.array(ys) == np.array(ps))),
            float(f1_score(ys, ps, average="macro", zero_division=0)),
            cm, float(np.mean(confs)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--smoke", action="store_true", help="uji cepat: subset, 4 epoch")
    ap.add_argument("--epochs", type=int, default=EPOCHS)
    ap.add_argument("--data", default="pointing_data")
    ap.add_argument("--out-dir", default=".")
    args = ap.parse_args()

    epochs = 4 if args.smoke else args.epochs

    from torch.utils.data import DataLoader, Subset

    device = torch.device(
        "cuda" if (torch.cuda.is_available() and not args.smoke) else "cpu")

    log("=" * 78)
    log(" TRAINING GESTUR MENUNJUK 4 ARAH — SmallCNN (weights=None)")
    log("=" * 78)
    log(f" torch  : {torch.__version__} | device: {device}"
        + (f" ({torch.cuda.get_device_name(0)})" if device.type == "cuda" else ""))
    if args.smoke:
        log(" MODE SMOKE: subset kecil, 4 epoch")
    log(f" kelas  : {MODEL_CLASSES}")
    log(f" mapping: {CLASS_TO_COMMAND}")

    # ---- data ----
    log("\n[1/4] Memuat dataset ...")
    ds_train = PointingDataset(os.path.join(args.data, "train"), train=True)
    ds_val = PointingDataset(os.path.join(args.data, "val"), train=False)
    ds_test = PointingDataset(os.path.join(args.data, "test"), train=False)
    log(f"  train={len(ds_train)}  val={len(ds_val)}  test={len(ds_test)}")
    cnt = Counter(MODEL_CLASSES[l] for _, l in ds_train.items)
    for k in MODEL_CLASSES:
        log(f"    {k:6s} {cnt.get(k, 0):5d} gambar")

    if args.smoke:
        rng = random.Random(SEED)
        ds_train = Subset(ds_train, rng.sample(range(len(ds_train)),
                                               min(400, len(ds_train))))
        ds_val = Subset(ds_val, rng.sample(range(len(ds_val)),
                                           min(150, len(ds_val))))
        ds_test = Subset(ds_test, rng.sample(range(len(ds_test)),
                                             min(150, len(ds_test))))
        log(f"  [smoke] subset train={len(ds_train)} "
            f"val={len(ds_val)} test={len(ds_test)}")

    nw = 0 if args.smoke else NUM_WORKERS
    bs = 32 if args.smoke else BATCH_SIZE
    dl_train = DataLoader(ds_train, batch_size=bs, shuffle=True,
                          num_workers=nw, drop_last=True)
    dl_val = DataLoader(ds_val, batch_size=64, shuffle=False, num_workers=nw)
    dl_test = DataLoader(ds_test, batch_size=64, shuffle=False, num_workers=nw)

    # ---- model ----
    log("\n[2/4] Bangun model dari bobot acak ...")
    model = build_model(len(MODEL_CLASSES)).to(device)
    log(f"  parameter: {count_params(model):,} (seluruhnya dilatih)")

    crit = nn.CrossEntropyLoss(label_smoothing=0.08)
    opt = torch.optim.AdamW(model.parameters(), lr=LR_MAX,
                            weight_decay=WEIGHT_DECAY)
    sched = torch.optim.lr_scheduler.OneCycleLR(
        opt, max_lr=LR_MAX, epochs=epochs,
        steps_per_epoch=max(1, len(dl_train)), pct_start=0.3)

    best_f1, best_state, bad = -1.0, None, 0

    # ---- training ----
    log("\n[3/4] Training ...")
    log(f" {'ep':>3s} {'lr':>8s} {'tr_loss':>8s} {'tr_acc':>7s} "
        f"{'va_loss':>8s} {'va_acc':>7s} {'va_f1':>6s} {'detik':>6s}")
    log(" " + "-" * 66)

    for ep in range(1, epochs + 1):
        lr_now = opt.param_groups[0]["lr"]
        t0 = time.time()
        tr_loss, tr_acc = run_epoch(model, dl_train, crit, opt, sched, device, True)
        va_loss, va_acc = run_epoch(model, dl_val, crit, opt, None, device, False)
        _, va_f1, _, _ = evaluate(model, dl_val, device)
        dt = time.time() - t0

        tag = ""
        if va_f1 > best_f1:
            best_f1 = va_f1
            best_state = {k: v.detach().cpu().clone()
                          for k, v in model.state_dict().items()}
            bad = 0
            tag = "  <- terbaik"
        else:
            bad += 1

        log(f" {ep:3d} {lr_now:8.1e} {tr_loss:8.4f} {tr_acc:7.3f} "
            f"{va_loss:8.4f} {va_acc:7.3f} {va_f1:6.3f} {dt:6.1f}{tag}")

        if bad >= PATIENCE:
            log(f"  >> early stopping ({PATIENCE} epoch tanpa perbaikan)")
            break

    # ---- evaluasi ----
    log("\n[4/4] Evaluasi test set ...")
    if best_state is not None:
        model.load_state_dict(best_state)
    te_acc, te_f1, cm, te_conf = evaluate(model, dl_test, device)
    log(f"  akurasi test : {te_acc*100:.2f}%")
    log(f"  macro F1     : {te_f1:.4f}")
    log(f"  confidence rata-rata: {te_conf*100:.1f}%")
    log("\n  Confusion matrix (baris=asli, kolom=prediksi):")
    log(f"  {'':7s}" + "".join(f"{c:>8s}" for c in MODEL_CLASSES))
    for i, c in enumerate(MODEL_CLASSES):
        log(f"  {c:7s}" + "".join(f"{v:8d}" for v in cm[i]))

    # evaluasi per-kelas
    log("\n  Akurasi per kelas:")
    for i, c in enumerate(MODEL_CLASSES):
        tot = cm[i].sum()
        if tot:
            log(f"    {c:6s} {cm[i][i]:3d}/{tot:3d} = {100*cm[i][i]/tot:5.1f}%"
                f"  -> perintah {CLASS_TO_COMMAND[c]}")

    # ---- simpan ----
    os.makedirs(args.out_dir, exist_ok=True)
    payload = {
        "model_state_dict": best_state if best_state is not None
                            else model.state_dict(),
        "arch": "smallcnn",
        "width": 24,
        "img_size": IMG_SIZE,
        "model_classes": MODEL_CLASSES,
        "class_to_command": CLASS_TO_COMMAND,
        "normalize_mean": [0.485, 0.456, 0.406],
        "normalize_std": [0.229, 0.224, 0.225],
        "metrics": {"test_accuracy": te_acc, "test_macro_f1": te_f1,
                    "best_val_f1": best_f1, "test_mean_confidence": te_conf},
        "trained_from_scratch": True,
        "dataset": "pointing_data (dari ShadiAbpeikar/HandGesture2Robot, kelas point+release)",
        "gesture_meanings": {
            "ATAS": "telunjuk menunjuk ke atas",
            "KANAN": "telunjuk menunjuk ke kanan layar",
            "BAWAH": "telunjuk menunjuk ke bawah",
            "KIRI": "telunjuk menunjuk ke kiri layar",
            "PALM": "telapak terbuka menghadap kamera",
        },
        "augmentation": "rotasi +/-15 derajat; TANPA flip horizontal",
    }
    mp = os.path.join(args.out_dir, OUT_MODEL)
    cp = os.path.join(args.out_dir, OUT_CLASSES)
    torch.save(payload, mp)
    with open(cp, "w") as f:
        json.dump({"model_classes": MODEL_CLASSES,
                   "class_to_command": CLASS_TO_COMMAND,
                   "img_size": IMG_SIZE}, f, indent=2, ensure_ascii=False)

    log(f"\n  [OK] {mp} ({os.path.getsize(mp)/1e6:.2f} MB)")
    log(f"  [OK] {cp}")
    log("\n Di Colab, unduh lewat panel Files atau:")
    log("   from google.colab import files")
    log(f"   files.download('{OUT_MODEL}')")


if __name__ == "__main__":
    main()
