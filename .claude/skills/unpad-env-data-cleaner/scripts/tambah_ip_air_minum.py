"""Tambahkan titik-tahun Air Minum ke water_quality_ip.json dari transkrip LHU.

`water_quality_ip.json` tidak punya parser dan tidak bisa dibangun ulang. Skrip ini
BUKAN parser penuh: ia hanya MENAMBAH titik-tahun baru dari satu transkrip sertifikat
air minum, dan menolak bekerja bila hasilnya mengubah satu pun titik-tahun lama.

Pengaman (semuanya gagal-keras):
  1. Rumus IP diuji ulang terhadap SELURUH titik-tahun air minum yang sudah tayang;
     rasio, R, M, dan IP hasil hitung ulang harus sama persis dengan yang tersimpan.
  2. Setiap tanda `^` (tidak memenuhi baku mutu) di LHU harus sama dengan `exceed`
     hasil hitungan. Selisih berarti salah transkripsi atau salah tafsir baku mutu.
  3. Titik-tahun yang sudah ada tidak boleh ditimpa.
  4. Setelah penambahan, setiap titik-tahun lama dibandingkan dengan aslinya: harus
     identik.

Pakai (tidak pernah menulis ke data\\ secara langsung):
    python tambah_ip_air_minum.py --source "<transkrip>.md" --base data\\water_quality_ip.json --out <scratch>\\water_quality_ip.json
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _utils import read_json  # noqa: E402

# ─── Keputusan pemetaan titik ────────────────────────────────────────────────
# Titik LHU -> (id, nama). Tiga titik 2025 berjarak < 25 m dari titik 2024 yang
# bernama sama, sehingga digabung ke id lama agar tren antartahun tersambung.
# Titik baru diberi id baru. Koordinat SELALU dibaca dari LHU; titik yang LHU-nya
# tidak mencantumkan koordinat diterbitkan dengan lat/lon null (tidak dikarang).
PETA_TITIK = {
    "Perpustakaan Outdoor": ("am-perpustakaan", "Air Minum — Perpustakaan"),
    "Gor Jati": ("am-gor-jati", "Air Minum — GOR Jati"),
    "FISIP Outdoor": ("am-fisip", "Air Minum — FISIP"),
    "FIB Outdoor": ("am-fib", "Air Minum — FIB"),
    "Bale Santika Outdoor": ("am-bale-santika", None),
    "Teknik Geologi Indoor": ("am-teknik-geologi", "Air Minum — Teknik Geologi"),
    "FMIPA Outdoor": ("am-fmipa", None),
    "FAPERTA Indoor": ("am-faperta", "Air Minum — FAPERTA"),
    "FTIP Outdoor": ("am-ftip", "Air Minum — FTIP"),
    "Rektorat 2 Outdoor": ("am-rektorat", None),
}
JARAK_GABUNG_MAKS_M = 25.0

# Parameter LHU -> (kunci param, label, kategori). Urutan keluaran mengikuti 2024.
PARAM = {
    "Suhu": ("Suhu", "Suhu", "fisika"),
    "Total Dissolved Solid": ("TDS", "TDS", "fisika"),
    "Kekeruhan": ("Kekeruhan", "Kekeruhan", "fisika"),
    "Warna": ("Warna", "Warna", "fisika"),
    "pH": ("pH", "pH", "kimia"),
    "Nitrat (Sebagai NO3)": ("NO3", "Nitrat (NO₃)", "kimia"),
    "Nitrit (Sebagai NO2)": ("NO2", "Nitrit (NO₂)", "kimia"),
    "Kromium valensi 6 (Cr6+)": ("Cr6", "Krom VI (Cr⁶⁺)", "kimia"),
    "Besi (Fe)": ("Fe", "Besi (Fe)", "kimia"),
    "Mangan (Mn)": ("Mn", "Mangan (Mn)", "kimia"),
    "Sisa khlor": ("SisaKhlor", "Sisa Khlor", "kimia"),
    "Arsen (As)": ("As", "Arsen (As)", "kimia"),
    "Kadmium (Cd)": ("Cd", "Kadmium (Cd)", "kimia"),
    "Timbal (Pb)": ("Pb", "Timbal (Pb)", "kimia"),
    "Flourida (F)": ("Fluorida", "Fluorida (F)", "kimia"),
    "Aluminium (Al)": ("Al", "Aluminium (Al)", "kimia"),
    "Escherichia coli": ("Ecoli", "E. coli", "biologi"),
    "Total Coliform": ("Coliform", "Total Coliform", "biologi"),
}
# Kualitatif, tidak punya nilai numerik: dicatat di transkrip, tidak masuk IP.
KUALITATIF = {"Bau"}

STATUS = [(1.0, "baik", "Baik"), (5.0, "ringan", "Cemar Ringan"),
          (10.0, "sedang", "Cemar Sedang"), (math.inf, "berat", "Cemar Berat")]


def gagal(msg: str) -> None:
    print(f"GAGAL: {msg}", file=sys.stderr)
    sys.exit(1)


# ─── Rumus IP (KepMenLH 115/2003 Lampiran II) ────────────────────────────────
def koreksi(r: float) -> float:
    return 1 + 5 * math.log10(r) if r > 1 else r


def rasio(nilai: float, maks: float | None, rentang: tuple[float, float] | None) -> float:
    if rentang:
        lo, hi = rentang
        avg = (lo + hi) / 2
        r = (nilai - avg) / ((lo if nilai <= avg else hi) - avg)
    else:
        r = nilai / maks
    return koreksi(r)


def status_dari(ip: float) -> tuple[str, str]:
    for batas, key, label in STATUS:
        if ip <= batas:
            return key, label
    raise AssertionError


def hitung_ip(ms: list[dict]) -> dict:
    rs = [(m["ratio"], m["label"]) for m in ms if m["ratio"] is not None]
    if not rs:
        gagal("tidak ada parameter yang bisa masuk IP")
    M, dom = max(rs, key=lambda x: x[0])
    R = sum(r for r, _ in rs) / len(rs)
    ip = math.sqrt((M * M + R * R) / 2)
    key, label = status_dari(round(ip, 2))
    return {"ip": round(ip, 2), "R": round(R, 2), "M": round(M, 2),
            "status": label, "status_key": key, "dominant": dom}


def ambang_dari_display(s: str) -> tuple[float | None, tuple[float, float] | None]:
    if "–" in s:
        a, b = s.split("–")
        return None, (float(a), float(b))
    return float(s), None


def uji_rumus(base: dict) -> int:
    """Hitung ulang semua titik-tahun air minum yang sudah tayang; harus identik."""
    n = 0
    for p in base["points"]:
        if p["type"] != "minum":
            continue
        for th, yy in p["years"].items():
            for m in yy["measurements"]:
                if m["ratio"] is None or m["category"] == "biologi":
                    continue
                maks, rg = ambang_dari_display(m["threshold_display"])
                r = round(rasio(m["value"], maks, rg), 3)
                if abs(r - m["ratio"]) > 0.0015:
                    gagal(f"uji rumus: {p['id']} {th} {m['param']} hitung {r} ≠ tersimpan {m['ratio']}")
            h = hitung_ip(yy["measurements"])
            for k in ("ip", "R", "M", "status_key", "dominant"):
                if h[k] != yy[k]:
                    gagal(f"uji rumus: {p['id']} {th} {k} hitung {h[k]} ≠ tersimpan {yy[k]}")
            n += 1
    return n


# ─── Membaca transkrip ───────────────────────────────────────────────────────
def angka(s: str) -> float:
    return float(s.replace(".", "").replace(",", ".")) if s.count(",") else float(s)


def dms(s: str) -> tuple[float | None, float | None]:
    m = re.findall(r"([SN])\s*(\d+)°\s*(\d+)'\s*([\d.]+)\"", s) + \
        re.findall(r"([EW])\s*(\d+)°\s*(\d+)'\s*([\d.]+)\"", s)
    if not m:
        if s.strip() in ("—", "-", ""):
            return None, None
        gagal(f"koordinat tak terbaca: {s!r}")
    out = {}
    for h, d, mi, se in m:
        v = int(d) + int(mi) / 60 + float(se) / 3600
        out[h] = -v if h in "SW" else v
    return round(out["S" if "S" in out else "N"], 6), round(out["E" if "E" in out else "W"], 6)


def jarak_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    dy = (a[0] - b[0]) * 111_320
    dx = (a[1] - b[1]) * 111_320 * math.cos(math.radians(a[0]))
    return math.hypot(dx, dy)


def baca_transkrip(path: Path) -> tuple[dict, list[dict]]:
    teks = path.read_text(encoding="utf-8")
    kepala = {}
    for k, pola in {"lhu_no": r"\*\*Nomor sertifikat:\*\*\s*(\S+)",
                    "baku": r"\*\*Baku mutu:\*\*\s*(.+)"}.items():
        m = re.search(pola, teks)
        if not m:
            gagal(f"kepala transkrip tanpa {k}")
        kepala[k] = m.group(1).strip()
    if "Kesehatan No. 2 Tahun 2023" not in kepala["baku"]:
        gagal(f"baku mutu bukan Permenkes 2/2023: {kepala['baku']}")

    contoh = []
    for blok in re.split(r"\n## ", teks)[1:]:
        f = lambda pola: (re.search(pola, blok) or gagal(f"blok tanpa {pola}")).group(1).strip()
        c = {"kode": f(r"\*\*Kode contoh uji:\*\*\s*(.+)"),
             "titik": f(r"\*\*Titik pengambilan:\*\*\s*(.+)"),
             "koordinat": f(r"\*\*Koordinat:\*\*\s*(.+)"),
             "ambien": angka(f(r"\*\*Suhu udara ambien saat pengambilan:\*\*\s*([\d,]+)")),
             "baris": []}
        for ln in blok.splitlines():
            sel = [s.strip() for s in ln.strip().strip("|").split("|")]
            if len(sel) == 5 and sel[0].isdigit():
                c["baris"].append(dict(zip(("no", "param", "satuan", "baku", "hasil"), sel)))
        contoh.append(c)
    if not contoh:
        gagal("transkrip tidak memuat satu pun contoh uji")
    return kepala, contoh


def fmt_ambang(baku: str) -> tuple[str, float | None, tuple[float, float] | None]:
    b = baku.replace("<", "").strip()
    if "-" in b:
        lo, hi = (angka(x.strip()) for x in b.split("-"))
        return f"{lo:g}–{hi:g}", None, (lo, hi)
    v = angka(b)
    return f"{v:g}", v, None


def ukur(c: dict) -> list[dict]:
    keluar = {}
    for b in c["baris"]:
        nama = b["param"]
        if nama in KUALITATIF:
            if b["hasil"] != b["baku"]:
                gagal(f"{c['titik']}: {nama} = {b['hasil']!r}, berbeda dari baku mutu")
            continue
        if nama not in PARAM:
            gagal(f"{c['titik']}: parameter belum terdaftar: {nama!r}")
        key, label, kat = PARAM[nama]
        hasil = b["hasil"].replace(" ", "")
        lab_tms = hasil.endswith("^")
        hasil = hasil.rstrip("^")
        bdl = hasil.startswith("<")
        nilai = angka(hasil.lstrip("<"))
        disp = ("<" if bdl else "") + hasil.lstrip("<")

        if key == "Suhu":
            # Baku mutu deviasi terhadap suhu udara saat sampling; dikecualikan dari IP.
            exceed = abs(nilai - c["ambien"]) > 3
            thr_disp = f"{c['ambien']:g} ± 3".replace(".", ",")
            m = dict(threshold_display=thr_disp, threshold_value=None, ratio=None, exceed=exceed)
        elif kat == "biologi":
            if b["baku"] != "0":
                gagal(f"{c['titik']}: baku mutu {nama} bukan 0")
            if bdl:
                # "< 1" = tidak ditemukan aktivitas mikroorganisme (keterangan d LHU).
                m = dict(threshold_display="0", threshold_value=None, ratio=0.0, exceed=False)
            else:
                # Baku mutu 0 tidak bisa dibagi: tidak masuk IP, ditandai Mikrobiologi TMS.
                m = dict(threshold_display="0", threshold_value=None, ratio=None, exceed=nilai > 0)
        else:
            thr_disp, maks, rg = fmt_ambang(b["baku"])
            r = rasio(nilai, maks, rg)
            m = dict(threshold_display=thr_disp, threshold_value=maks,
                     ratio=round(r, 3), exceed=r > 1)
        if m["exceed"] != lab_tms:
            gagal(f"{c['titik']}: {nama} exceed hitung={m['exceed']} ≠ tanda lab `^`={lab_tms}")
        keluar[key] = {"param": key, "label": label, "unit": b["satuan"], "category": kat,
                       "value": int(nilai) if nilai.is_integer() and kat == "biologi" else nilai,
                       "value_display": disp, "below_detection": bdl, **m}
    urut = [v[0] for v in PARAM.values()]
    hilang = set(urut) - set(keluar)
    if hilang:
        gagal(f"{c['titik']}: parameter tidak ada di transkrip: {sorted(hilang)}")
    return [keluar[k] for k in urut]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", required=True, type=Path)
    ap.add_argument("--base", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--tahun", default="2025")
    ap.add_argument("--bulan-sampling", default="Agustus 2025")
    a = ap.parse_args()

    if a.out.resolve().parent.name in ("data", "docs") or "docs" in a.out.resolve().parts:
        gagal("--out harus folder scratch, bukan data\\ atau docs\\")

    base = read_json(a.base)
    asli = copy.deepcopy(base)
    n_uji = uji_rumus(base)
    print(f"uji rumus: {n_uji} titik-tahun air minum tayang dihitung ulang — identik")

    kepala, contoh = baca_transkrip(a.source)
    if int(a.tahun) not in base["years"]:
        gagal(f"tahun {a.tahun} belum ada di years; menambah tahun bukan tugas skrip ini")

    idx = {p["id"]: p for p in base["points"]}
    for c in contoh:
        if c["titik"] not in PETA_TITIK:
            gagal(f"titik belum dipetakan: {c['titik']!r} — tambahkan ke PETA_TITIK")
        pid, nama = PETA_TITIK[c["titik"]]
        lat, lon = dms(c["koordinat"])
        ms = ukur(c)
        h = hitung_ip(ms)
        py = {"lat": lat, "lon": lon, "baku_mutu": "Permenkes 2/2023", "matrix": "Air Minum",
              **{k: h[k] for k in ("ip", "R", "M", "status", "status_key", "dominant")},
              "micro_fail": any(m["category"] == "biologi" and m["exceed"] for m in ms),
              "sampling_month": a.bulan_sampling, "lhu_no": kepala["lhu_no"],
              "sample_code": c["kode"], "sample_point": c["titik"], "ambient_temp_c": c["ambien"],
              "measurements": ms}
        if pid in idx:
            p = idx[pid]
            if nama is not None:
                gagal(f"{pid} sudah ada tetapi PETA_TITIK memberi nama baru")
            if a.tahun in p["years"]:
                gagal(f"{pid} {a.tahun} sudah ada — skrip ini tidak pernah menimpa")
            lama = [(v["lat"], v["lon"]) for v in p["years"].values() if v.get("lat") is not None]
            if lat is None or not lama or min(jarak_m((lat, lon), x) for x in lama) > JARAK_GABUNG_MAKS_M:
                gagal(f"{pid}: titik LHU {c['titik']!r} terlalu jauh dari titik lama untuk digabung")
            p["years"][a.tahun] = py
        else:
            if nama is None:
                gagal(f"{pid} baru tetapi tanpa nama")
            p = {"id": pid, "name": nama, "type": "minum", "years": {a.tahun: py}}
            base["points"].append(p)
            idx[pid] = p

    # Metadata: satuan mikrobiologi 2024 (MPN, JPT) dan 2025 (CFU) berbeda.
    base["parameters"].setdefault("Suhu", {"label": "Suhu", "unit": "°C", "category": "fisika"})
    base["parameters"]["Ecoli"] = {"label": "E. coli", "unit": "JPT atau CFU/100 mL", "category": "biologi"}
    base["parameters"]["Coliform"] = {"label": "Total Coliform", "unit": "JPT atau CFU/100 mL", "category": "biologi"}
    tambahan = (" Air minum Agustus 2025 (sertifikat 02809.25.05801, LPKL Perumda Tirtawening):"
                " mikrobiologi \"<1\" (tidak ditemukan) dihitung rasio 0; coliform >0 terhadap baku 0"
                " tak masuk IP dan ditandai \"Mikrobiologi TMS\"; suhu dan bau dikecualikan dari IP;"
                " dua titik indoor tanpa koordinat di LHU tidak tampil di peta.")
    if tambahan.strip() not in base["note"]:
        base["note"] += tambahan

    # ─── Bukti: tidak ada titik-tahun lama yang berubah ─────────────────────
    lama_n = 0
    for p in asli["points"]:
        for th, yy in p["years"].items():
            if idx[p["id"]]["years"][th] != yy:
                gagal(f"titik-tahun lama berubah: {p['id']} {th}")
            lama_n += 1
        if (idx[p["id"]]["name"], idx[p["id"]]["type"]) != (p["name"], p["type"]):
            gagal(f"nama/tipe titik lama berubah: {p['id']}")
    for k in asli:
        if k not in ("parameters", "note") and base[k] != asli[k] and k != "points":
            gagal(f"kunci tingkat atas berubah: {k}")
    baru_n = sum(len(p["years"]) for p in base["points"])
    print(f"titik-tahun lama utuh: {lama_n} · titik {len(asli['points'])} → {len(base['points'])}"
          f" · titik-tahun {lama_n} → {baru_n}")
    for c in contoh:
        pid = PETA_TITIK[c["titik"]][0]
        yy = idx[pid]["years"][a.tahun]
        print(f"  {pid:20s} {c['titik']:22s} IP {yy['ip']:5.2f}  {yy['status']:13s}"
              f" pemicu {yy['dominant']:11s} {'Mikrobiologi TMS' if yy['micro_fail'] else ''}"
              f"{'  (tanpa koordinat)' if yy['lat'] is None else ''}")

    # Format asli berkas ini: indent 1, tanpa baris baru di akhir. Dipertahankan
    # agar diff git hanya memuat tambahan, bukan format ulang seluruh berkas.
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_bytes(json.dumps(base, ensure_ascii=False, indent=1).encode("utf-8"))
    print(f"ditulis: {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
