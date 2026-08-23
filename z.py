import os
import sys
import re
import json
import time
import uuid
import hmac
import random
import shutil
import hashlib
import platform
import importlib
import subprocess
import socket
import base64
from datetime import datetime

# ==========================================
# AUTO-INSTALL DEPENDENCIES (RUN PERTAMA KALI)
# ==========================================
# Semua module pihak ketiga yang dipakai script ini akan otomatis dicek &
# di-install kalau belum ada, jadi user tinggal jalankan file-nya tanpa
# harus "pip install" manual dulu. Dibuat robust khusus buat Termux/Android
# yang sering gagal install "openai" karena butuh compile pydantic-core
# (perlu Rust) atau masalah SSL certificate.
REQUIRED_MODULES = {
    "rich": "rich",
}


def _is_termux() -> bool:
    return "com.termux" in os.environ.get("PREFIX", "") or "TERMUX_VERSION" in os.environ


def _missing_modules():
    missing = []
    for import_name, pip_name in REQUIRED_MODULES.items():
        importlib.invalidate_caches()
        try:
            __import__(import_name)
        except ImportError:
            missing.append(pip_name)
    return missing


def _run(cmd, timeout=300):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception as e:
        class _Fake:
            returncode = 1
            stdout = ""
            stderr = str(e)
        return _Fake()


def _bootstrap_dependencies():
    missing = _missing_modules()
    if not missing:
        return

    print(f"[SETUP] Module belum lengkap, menginstall otomatis: {', '.join(missing)} ...")
    is_termux = _is_termux()

    # 0. Best-effort: update pip/setuptools/wheel dulu supaya lebih gampang
    #    dapat wheel yang sudah dicompile (mengurangi kemungkinan gagal build).
    _run([sys.executable, "-m", "pip", "install", "--upgrade", "pip", "setuptools", "wheel",
          "--break-system-packages", "-q"])

    base_flag_sets = [
        ["--break-system-packages", "--prefer-binary", "--no-cache-dir"],
        ["--prefer-binary", "--no-cache-dir"],
        ["--user", "--prefer-binary", "--no-cache-dir"],
    ]

    last_result = None
    for flags in base_flag_sets:
        cmd = [sys.executable, "-m", "pip", "install", *flags, *missing]
        last_result = _run(cmd)
        if not _missing_modules():
            print("[SETUP] Semua module berhasil diinstall.\n")
            return

    stderr_low = (last_result.stderr or "").lower() if last_result else ""

    # Kalau masih gagal & terdeteksi Termux, cek penyebab paling umum:
    if is_termux:
        # a) Gagal build pydantic-core / butuh Rust compiler
        if any(k in stderr_low for k in ["cargo", "rustc", "maturin", "rust"]):
            print("[SETUP] Terdeteksi butuh Rust compiler untuk build dependency, menginstall via pkg...")
            _run(["pkg", "install", "-y", "rust", "binutils"], timeout=600)

        # b) Masalah SSL certificate yang sering muncul di Termux baru
        if any(k in stderr_low for k in ["certificate_verify_failed", "ssl", "certificate"]):
            print("[SETUP] Terdeteksi masalah SSL certificate, mencoba perbaikan via pkg...")
            _run(["pkg", "install", "-y", "ca-certificates"], timeout=300)

        # Retry sekali lagi setelah remediasi di atas
        for flags in base_flag_sets:
            cmd = [sys.executable, "-m", "pip", "install", *flags, *missing]
            last_result = _run(cmd)
            if not _missing_modules():
                print("[SETUP] Semua module berhasil diinstall setelah perbaikan.\n")
                return

    still_missing = _missing_modules()
    if not still_missing:
        return

    print(
        "\n[SETUP][ERROR] Auto-install gagal untuk: " + ", ".join(still_missing) +
        "\n--- Pesan error terakhir dari pip ---\n" +
        (last_result.stderr[-800:] if last_result and last_result.stderr else "(tidak ada output error)") +
        "\n--------------------------------------\n"
        "Coba jalankan manual salah satu perintah berikut lalu run ulang script:\n"
        f"  pip install --break-system-packages {' '.join(still_missing)}\n"
        f"  pip install --user {' '.join(still_missing)}\n"
        + ("Kalau di Termux dan errornya soal 'rust'/'cargo': jalankan dulu "
           "`pkg install -y rust binutils` baru install ulang.\n" if is_termux else "")
    )
    sys.exit(1)


_bootstrap_dependencies()

import urllib.request
import urllib.error
import urllib.parse
import threading
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt
from rich.markdown import Markdown
from rich.table import Table
from rich.progress import Progress, SpinnerColumn, BarColumn, TextColumn
from rich.align import Align
from rich.text import Text

console = Console()


class SimpleStatus:
    """Pengganti console.status()/rich.Live yang SENGAJA tidak melakukan
    animasi spinner atau kontrol cursor sama sekali — cuma print teks biasa
    tiap kali pesannya berubah (dedupe biar tidak spam baris yang sama
    berulang).

    console.status() Rich sebenarnya dibangun di atas Live, yang butuh
    dukungan ANSI cursor-control (hide/show cursor, reposisi, redraw region)
    yang di beberapa terminal non-standar (mis. emulator berbasis web/mobile
    seperti beberapa aplikasi Termux client) TIDAK didukung penuh. Kalau
    exit-nya gagal mengembalikan state cursor, INPUT SETELAHNYA BISA TOTAL
    TIDAK RESPONSIF (ketikan/paste tidak muncul, Enter tidak berfungsi).
    Versi print-biasa ini nol risiko karena tidak pernah menyembunyikan atau
    mereposisi cursor."""

    def __init__(self, message: str):
        self._message = message
        self._printed = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()
        return False

    def start(self):
        if self._printed != self._message:
            console.print(self._message)
            self._printed = self._message

    def stop(self):
        pass  # tidak ada animasi/live state yang perlu dihentikan

    def update(self, message: str):
        self._message = message
        if self._printed != message:
            console.print(message)
            self._printed = message


def simple_status(message: str, **_ignored_kwargs) -> SimpleStatus:
    """Drop-in pengganti console.status(msg, spinner=...) — kwargs seperti
    'spinner' sengaja diabaikan karena versi ini tidak beranimasi."""
    return SimpleStatus(message)


def panel(*args, **kwargs):
    """Wrapper tipis di atas rich.Panel dengan default expand=False.

    Root cause bug 'panel pecah jadi dua kotak / border berantakan / input
    kelihatan gak respon' di beberapa terminal mobile (mis. emulator berbasis
    web) adalah Panel() bawaan Rich defaultnya expand=True — dia melebar
    mengikuti lebar terminal yang TERDETEKSI, bukan lebar yang BENERAN
    kelihatan di layar. Kalau deteksi lebar terminalnya meleset (umum di
    emulator/terminal non-standar), border Panel jadi lebih panjang dari
    layar fisik dan ke-wrap paksa oleh browser/emulatornya sendiri, sehingga
    satu panel kelihatan pecah jadi dua kotak dan render setelahnya (termasuk
    baris input Prompt.ask) ikut kacau.

    Dengan expand=False, lebar panel selalu mengikuti PANJANG KONTENNYA
    SENDIRI (sama seperti Panel.fit), jadi tidak pernah lebih lebar dari yang
    seharusnya terlepas dari deteksi lebar terminal yang salah."""
    kwargs.setdefault("expand", False)
    return Panel(*args, **kwargs)

# ==========================================
# HELPER ANIMASI: GRADIENT WARNA & TYPEWRITER
# ==========================================
# Dipakai supaya animasi terasa "indah" karena transisi warna & teks yang
# muncul bertahap (bukan cuma karena cepat/instan).

def _lerp_color(c1, c2, t: float):
    return tuple(int(c1[i] + (c2[i] - c1[i]) * t) for i in range(3))


def _gradient_text(line: str, start_rgb, end_rgb) -> Text:
    """Bikin satu baris teks dengan gradasi warna halus dari kiri ke kanan."""
    text = Text()
    n = max(len(line) - 1, 1)
    for i, ch in enumerate(line):
        r, g, b = _lerp_color(start_rgb, end_rgb, i / n)
        text.append(ch, style=f"bold #{r:02x}{g:02x}{b:02x}")
    return text


def typewriter(content: str, style: str = "bold white", delay: float = 0.016,
               center: bool = True, end: str = "\n") -> None:
    """Menampilkan teks karakter-per-karakter (efek mengetik) supaya pesan
    'welcome' dan info lain terasa hidup, bukan cuma muncul instan."""
    if center:
        pad = max((console.size.width - len(content)) // 2, 0)
        console.print(" " * pad, end="")
    for ch in content:
        console.print(ch, end="", style=style, highlight=False)
        time.sleep(delay * (0.35 if ch == " " else 1.0))
    console.print(end=end)


# ==========================================
# KONFIGURASI API KEY & BASE URL (ROUND ROBIN — MULTI PROVIDER)
# ==========================================
PRIMARY_BASE_URL = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"

_PRIMARY_KEYS = [
    "sk-ws-H.IMXHDY.0CXk.MEQCIGI2gxWJN9B_kzy3gNoPpfO-dOMitwOj9VpFZQLjdonCAiBnsYBWOqX9R8IDKPWyoUmOUe7c5f4LP7e3YsEi6x518A",
    "sk-ws-H.IMXMLM.N1U4.MEYCIQCb2NJMlmHtT-J6OBuCgRY_p_3flnqQJy1d3nx0jHJANAIhAIlbk6OztFAvbSzUjUsO5nFnjPLgjyMnoIcQzS1z_RuK",
    "sk-ws-H.IMYDIL.VNoO.MEUCIQD9E3S0ooBtaoyEepweVTIAR-e5OzgX-LPN-BrqPk65MAIgOxIPxzHP8_kzYq00OYcJ8MmHTTz4mA6oeWZA-YOnREM",
    "sk-ws-H.IMYDYY.cOVa.MEYCIQDwmVyPd9-AKf-A_jrAHDa5BJ0u4kqGbjFZVR6zKDWTsQIhAPH_LCxA1pF6QLdJTYKXXIcBg5IpYDflq69m3UM1LAVd",
    "sk-ws-H.IMYHLP.CAc4.MEUCICehNLOq3XcxkWnTIAE8XsL8-TrM1TXwalwWCqyq4RcvAiEA_aCjl1pO1amaZXvGFTWON8AEZok8AEnStRqdutGxRYg",
    "sk-ws-H.IMYIMD.xtYd.MEUCIQCGmbzzgFghA1zIGHc_OpiM3t3jhyowYtBudsYCk_AU6QIgEy8TFvIFdS7d1JqRsxqQJaK605ceKS9ZweuNnQ8rwtI",
    "sk-ws-H.IMYIRE.r647.MEYCIQCUi4m7FvhPKEruXygkE5dLfwWt2-EoJ4KqCkhT2yMgqgIhAJvsCIEA84cjFW5pjY_6u4eS10Z6IFBBxfDsYuOiTyCq",
    "sk-ws-H.IMYLDM.8bzT.MEUCIQDVSAs9wz_RmjD8lLtzRrMWUB369KdJb2dRug5dQw-EGwIgd9169bWXNhTf48jAN3VncAILRxGI5z_U1Jt1DdjLdCc",
    "sk-ws-H.IMYLEH.1qOW.MEQCICauEih4ssLN-vN0ZX-_9z6YF4D71fMCslj06zsWxqBHAiAKaeLWVCTkdy8ZgWekkn3fie01AbV_Oe7YQ2-xSzNM2Q",
    "sk-ws-H.IMYMPH.Dj1H.MEUCIQDBWwRBtZbExHMYqhQdksFzlwIIzdgDO4AJVIIoFI83MgIgZhPD-U-iMnvnQB3rTvmS5cRQ56nORbLqICrNK8s7HUs",
    "sk-ws-H.IMYPXX.NbII.MEQCIH2vMssLBIVT5RhsaHT4_wy6xebQXp-WjqTYSJywAnK2AiBHq1AT_0bespY4BzMx7rwPHBSXr_OELJLMaj6pHbM1ZA",
    "sk-ws-H.IMYRDX.bxqI.MEQCIBhyPn38lKY6kEeO1Ym26Q9i9TJKYuKERg0jjjLZHow6AiBhXlatdIWCnJ-5Q2vmEHe8Eo52Qt2TNomXUcERMtvZyA",
    "sk-ws-H.IMYRPI.j1Ix.MEYCIQD3IMvv41BXFi-tEhQpfwSJCF0raY52825z3b7UWx0-jwIhAOAv815tsw6NT57-fg5IVMLlWRNgLuMjPFPZoUqkllx0",
    "sk-ws-H.IMYXDH.cDDk.MEUCIEwoyN_w3zW1LxN8167XD0IV-UMnLtSDt3yIeYfHqFLYAiEAlzr15pYA_auhgPZyIneOJKBoc6lpn3uc7UCvc36lWnU",
    "sk-ws-H.IMYXPY.lMsV.MEYCIQCCLPo3OMILE8PZD3dmx-Q6kSrM2yuJ3D03jZgPmdxDwAIhAJESVptcQLlgp-yg6bziTi842uJrQx7BPLmAJ6VOqH_Y",
    "sk-ws-H.IPEHDD.qbsO.MEYCIQD---OFhD8dBT1Ryd9RAhRLlRHrgByBrH6_TQTZAYFHvAIhALsLU4S8D5bkpUGevAU4QoodHbqKGJcHJV5kgO2nC6VS",
    "sk-ws-H.IPEHDE.Em4u.MEUCIAY2KqWvjc-TZpoOzwxBI1D4XZ5-WXFTjpB45sSu-osoAiEA7w6QzrvNSuRtqt3k8X0r-3PtDjRDt2q_X2fcpxInqJY",
    "sk-ws-H.IPEHDR.krsu.MEYCIQD6RE-leVWc7B2Gfmj5U16CY6v5whdNLoe6vACbufI9xwIhALEkVDzRU4dmp7xwguiqzrT-v95EkWDSSO04VHx4Oiz0",
    "sk-ws-H.IPEHDX.QuSI.MEUCIGn6pB3ufLaayZ723ApqZDYtdoDyFhHvpCC1LRMS_WeAAiEA9dvG1_K_I3Rp_bjDl0lwQ_xKP3a-P7RN-AnVhsd-xvQ",
    "sk-ws-H.IPEHEL.5LSU.MEUCIDzkl8WDLJw6p-mjut4ilvmj-f-T98ZoUcGhhTS2fJ7QAiEA9D5lhfdZ2ZOXvf1l7gcdE_uYEv4HyjHIeubuySOEuzs",
    "sk-ws-H.IPEHHL.PcY4.MEUCIDzb00NcurIZbmlX3TQD-fMzuwp3mQnbjcC0yGc7iLE9AiEA4D12_Lvz0pcsTExCvhbWnReemrLDaBQDce8YPuWCWgo",
    "sk-ws-H.IPEHHM.ppKt.MEQCID6fweHfatdr0_UOXKIKqXnhggqlcjDJx3VUBIQxx6yUAiAv11txhL2JRCSCUHroEaa_GjNhFtEVEtK-9W_m-nVJsQ",
    "sk-ws-H.IPEHIM.i5ko.MEYCIQCm02oPOGPiZJYaCaK5XfsJornT3EoWWWNalL9G9VEK3AIhAM1LFGW4SRQqPXHUcW-GI3HIvYiaJ3_qGK-s6TRImMEM",
    "sk-ws-H.IPEHIP.b177.MEUCIQDkxrhPxCYF9AcgC6uoViDkuTQJh4Nw8gBmVIDuRcczEwIgdYA-NC1hkSo9G3ovl78UYJSp16o6SfVyQPnABPDxJPQ",
    "sk-ws-H.IPEHLH.jWvT.MEUCIQCvTzPa-ueb3PJVSdW9NC2f4V6_LMrh_OlD3s_JfbZKogIgZvelwZHDFhFY-Xz9D9NxqtNDpswgxkdxDckNOstPYLE",
    "sk-ws-H.IPEHLX.4tt3.MEUCIHxbxe3gwWsZMOAz14gQ09TV5HbHcL-JudcR_7FrTfVnAiEAmIA-CyQnPDznKYLOWRsXw3EoozvbsYKxpRMZ-kkVDjo",
    "sk-ws-H.IPEHMP.Hltp.MEUCIEniXeSJWsqcgl3GOLsct0G1JYVPEmtAi2C-hANtGlSPAiEA9LmemYGj5sJY_GmPnAnqDTggzaHH7DZ1JGO1wn7kC7k",
    "sk-ws-H.IPEHMX.uRYW.MEUCIH480om-ZvJBVtusoAzI9FH71uK_aBCqzRxpWTRsseW5AiEAt1kp4eLozyH4A_dIVth5pj5KY7sBd1TaxOegTe7dV-8",
    "sk-ws-H.IPEHPD.Q99C.MEYCIQDgPbiQmvsezfvUf8b-2WFDjl4WZPVYB8e-xVw_rGC6rQIhAJd12pagNnl_CAMsVhOS666kTIFhXkUArHMhGiuhsvLi",
    "sk-ws-H.IPEHPE.ufYi.MEUCIQDpFGjUolgpbBljQRHq8Es53uIxbu77KkE4JJILkTyWhwIgHyLbVj5QJ6bfYQeYOE3-E_xwHJwOiNgjBH0DkuemMJU",
    "sk-ws-H.IPEHPL.zKB4.MEYCIQDR7ihzvAFRxaDGXMMLWbfvw3DCcK_CGRk1nAIvZTfapAIhAI45TiO66zCrKJuxkCUQNdDdoMioaBmO0KA-_U8vA1XL",
    "sk-ws-H.IPEHRD.wboV.MEQCICd9JNviKPE4GcEVus6hOQtlBluj6Shyb_JYD7miNLdFAiAdTMUL8wJDmPO79p1CQ9vKRcw83kZt099EVn5xTN8Rxw",
    "sk-ws-H.IPEHRI.edhp.MEQCIFCqqRGRetJjqXL64XBQQo2w-gv_dvi2PYyLMsG5OHK_AiAXFCi-8EANZnWLc-LfcKEYtt7mx_pd03RwteXKAmH0DA",
    "sk-ws-H.IPEHRP.rCPc.MEUCIHvk56cXJY-QJJKtiTibim36FOQ8RUymLgefgbFftpElAiEA9HhxMohfMGdPuYGcsBamx_FRNDQI0IOaYhzrF1mf3kI",
    "sk-ws-H.IPEHRX.b9ac.MEYCIQDZ2qpgzcJbXkyaF_jFMPckmYyyA5f7mgDiroeBh3wHPwIhAN89l9jU7ifJmgtqac146bmLTTnOTwhhIZTA8q6cON2p",
    "sk-ws-H.IPEHYI.6YM9.MEUCIHOTpOHleNH9ER222L1RMghessGMOOjQv0zzHyIn_izZAiEA5demYeeUP-8poPauQG-0x7WR0rvhkytsLPvCp4OxWmY",
    "sk-ws-H.IPEHYP.fyub.MEYCIQC3nS3NHBwreoBaGVdL2B7M74NFgEL-asBWtEnzG0moLQIhAKwnSHRDHmzA3t4W1bQqMXqDm9S4Kqv1y3HblGISTYUi",
    "sk-ws-H.IPEHYR.arWm.MEUCIQCQswxgRsTkym3kKWJWX3zLyOJzWQFoQ610rTafrqwKgAIgPgUHt5s9Yr03R_Yx9TVt25ZJCJe7EJVfFP5f_6Dw4vU",
    "sk-ws-H.IPEIMH.Yz3U.MEQCIE9ARpOSJZBnMKsngtHNWBqX7YAXyeT9AZcqwr6ksliDAiBB2B9ElaUjUevDlJW5DPUSKhFz3BDjJkGIpGnewgX7nw",
    "sk-ws-H.IPEIMI.UEks.MEUCIQCq797DJg3js6ZDbYHY7h_ze58mx0pGj3ByPNMexALfoAIgMKXC424xsPU4uBFYGGgiK9IGHizU5MtgElkHLjyCme0",
    "sk-ws-H.IPEIMM.eO2C.MEUCIQCBba3x5EpNZn44Boxj1XYlluacNg0ang0jPLJwBmwtcwIgE3vzr7L2hs8fqISyeCig3sSSDbuY3DN0K-9DI8v-rtI",
    "sk-ws-H.IPEXPE.LbwS.MEUCIQDD2vYpMjcLXcOuoj7uxEutrEpHBiKTlpUtL8gRsbRs0gIgfdnmqytYuYzQ1u3xvQSOfXtbKwZhrtjIFEWHtQVEg5Q",
    "sk-ws-H.IPEXPY.7GuI.MEUCIQCPQdzBRELyrg1Y7C-xOD-rqJzil_1ld0MDvamqtq98_AIgEMTfKWoxYNCUD2xpD4RWpKKU64ZGGeU_slWBNZ8U20g",
    "sk-ws-H.IPEXXD.P7Dw.MEUCIQCt61ilgMuE90qkEVEaZNHHICA2BSNmxDX9DBo5IfFwAwIga1tX3f6V8ob0kLWMbg2SIj8mP4uwgvA9fBzwqFI-Bkw",
    "sk-ws-H.IPEXXE.QInC.MEUCIQDYjepHRWfPXeW77e9vjPxXDciQsCARAfKG7Tr5nmFxLgIgMk5eqV6oqY0aM5apVMSAZdE7x9U5qroMe_sFitRcKnE",
    "sk-ws-H.IPEXXX.y4p1.MEYCIQD07PQMEzARNI0taP0w1T38BjqDeTTg3NxlLPCNIpAZNgIhALEZOzQxbOYkSXgO3MwIUwnLa2Cd7nAYFwgqZYfQK-_w",
    "sk-ws-H.IPEXYI.RhkF.MEUCIGt5K4XShpd9e8YVKsAmte4F93Hgym8iqc81u3oRJEm2AiEAiDfXhJDZP0HkS8InbkOu9Jw24ad85dAPl7DoXONi-zU",
    "sk-ws-H.IPLDEM.N9ZZ.MEYCIQDDXG9Oi5S_bbOL96N-zeTq6YImoVvz1nmnHQdT10QQugIhAPrljfpoJeVS6MfJAxeA4SvNEljr_GSikA4KfG5yB0cH",
    "sk-ws-H.IPLDEX.8tqS.MEYCIQDBiMqvhoIva3o9BA4357rtsopNQUsWkks6sdXnGPf_KwIhAIToOY-3b4aFonmNyRKfZEhkGUO9wM-iDfTWH2xej0X6",
    "sk-ws-H.IPLDIR.kwCn.MEYCIQCMeq915QMPxB1oKmtsgVlyoJ4DrBxMi_ZWUwakFr_PLQIhAPTQGDZTMjmVVlvoIHhVz9jQGPlamyNXK4eh3c-n8y3v",
    "sk-ws-H.IPLDIY.zgBM.MEUCIQC9NtIUbnic2OTy-QcZ2XNRlxE63StX299WLjqkA5ZjngIgTn55_CuMSsB3URdm6MoLZG9HaDV3luQumuVOcbtAECc",
    "sk-ws-H.IPLDLR.DQI6.MEUCIQC20_VuTleWOw_M-f1hfaAOemAN4Lejc7hvahWQslIMuwIgEXnP1wx7-CUXt1zEgOKv9rY9nAu2DIQZcHFP1vFCsHk",
    "sk-ws-H.IPLDPI.BNWa.MEUCIQCfAPUQ0nt_pMndWI0C8TgpZveXdk2eT6fypjDTBA6DFwIgEkIjtjo5hyQIPLRB75oMzghy4KsPZ5NB5VL2w0Iamuw",
    "sk-ws-H.IPLDRP.6e6Y.MEUCIQClsMiaI6dNvxh0DuUZzA3mm9iP2f3PFW1meXrh2cqdrwIgQw9ck_gCLZNLys126t56eYczVmDW9v9ajIddH4GZXOY",
    "sk-ws-H.IPLDRR.UWfj.MEQCIEwYw1L95IQGzCfOQh-2JYo06lpPUXE7nbegeb8ppUBUAiB7XoiZqsH-mUMgAnajVlo1ZQH3p52j8Ym5G5ROEEMpgQ",
    "sk-ws-H.IPLDXD.b0WR.MEQCIDSu2ZgC8mr3ZywW5L21aOzW9VmQs_PEu-EmNmH_JNalAiByGV13mJx18LKD_wYc-CkjftuSq_1XLS1ehIwy4B0lQQ",
    "sk-ws-H.IPLDXH.Nsc1.MEUCIQDMyZkcNTh37Jmivwu7mseJDAdWaE_YP5v0vHB16tLDPgIgD84aDGQ1gYsIaKCLZaSSmm-OvvhGYb6COTAYHZf0RCo",
    "sk-ws-H.IPLDXR.A0Au.MEUCIECremL0PfL1Msr2HKzXZJsr3DQldUnqFmOLXrvC7NbHAiEAvt6Jm5RNAk34MBGFhdhCn-MSKLdmpW9N0lJMeb8wGeo",
    "sk-ws-H.IPLDYD.osY5.MEQCICxzlWXGnUXCR3Rv1b0c8LERyk0OqRK7M8Akg44Cih8RAiALTLOd-JZbkL_S1dZqmy0JcY_M1C7SGPMJ4KZWx7GQGg",
    "sk-ws-H.IPLDYL.LwPG.MEUCIBjEf__OteYJHLhEgHeDICUCeuJEZhJLtp3rfQ-14dHsAiEAjVSPmXaFH22oM-oMa4ZkBrsjRgOA3uqj8jR4p6vaI7Y",
    "sk-ws-H.IPLDYM.eVvo.MEQCIGXZcyJnNZQOuSk558rLO9uVel2sKN-RvTUYojahVnP9AiAQVSlMZ1MTRvj2iFmMBIGXKaLSYKybQEJ5zr3YpK4OIA",
    "sk-ws-H.IPLEDX.n4T8.MEQCIHmKeEkw9LdNn7IekS4_SZ6jWARvCDqGd9jnKO26feCOAiALfxl5GGxWbYBblhOUEafFhjTCLbvQ7crLM5XM9hbEPw",
    "sk-ws-H.IPLEDY.H0cj.MEYCIQCvLb8KohS_VKbXoJfrs_ZXVmSq3gbANm0htkORdyl59QIhAOsmaxC680cuLzWA3AUQc75hDbvDgPEQ18L5I7jKnYbw",
    "sk-ws-H.IPLEHM.zwsl.MEQCIE13q7m7-wVBccYIdOeZXtBKPazokTDsBenLQoMkM0hZAiAibQhacc5-oYpZhAC-kmTvRZGlhbdl6kp-60o8inMXQw",
    "sk-ws-H.IPLEID.QQXy.MEYCIQDfQvGvI1m0RlFn_x657f8AR8CQjpo5iI8LtHifB-zTzQIhAKhxUqStu45W-GXYvUB8jJgrHV3U7wzO0WHNMyvv-40T",
    "sk-ws-H.IPLEIM.QT4M.MEUCIG3aCArnGMckjWon4RxwRm-1BXMKjERJK99Km617zev2AiEA7f_uYB8ywG_8sV0JWKTXLg8yJeAXhzUClL54PW4NN4g",
    "sk-ws-H.IPLELE.l8Tf.MEUCIQC-EqzRGUc4RCOc9hT2MwmCkjMVb3zrKq5YUx9U4OdpVQIgfwrphSwpQBYWOBqS6bJJRTIWoscVyPOOAZEExtttvO8",
    "sk-ws-H.IPLELH.xGWL.MEUCIBSABQOaVIUI-T33NU1BXYsMYObehqrcqi7yBb6gQlQiAiEAyBDIMzX0xGnfpLEEBwF1UKl-FWZOQZ-w90H0FRnAwW4",
    "sk-ws-H.IPLELR.SiSf.MEQCIHYFr8Krov8TCJSratabW7-zfJbxM9o3Jgx1VaMEcxFpAiAwzqtLeO0ejyvzlsQFn2173OgHfQyKbDTtEIyPhkA5Dg",
    "sk-ws-H.IPLEMH.rPXd.MEUCIQCmUTqEw_lcCxOzIRdWziCsyREYME8tVfZzAqSQJSuDFAIgRU9Qvr3AKeOPxSos5U7NFFg5qKG4Ig5zhmT4ZhAwzZ4",
    "sk-ws-H.IPLEMR.cQzV.MEYCIQCZwtk61eRGyng_tYnZMYsuTScG-who5uxLrqq4jUFPbQIhALczG_piH-nrwnEimsEADcfRI6lvsJZGFjjf2VxRYrj1",
    "sk-ws-H.IPLHDX.w7sR.MEUCIG-gPMq6cBxt8-Q9Hg7XcOmXMmMojTME8b0gLKKyyQDgAiEAjAV2QDhfYJfuiEA9OIgpNFPsCj0qjEq0gQ9acoXJhQQ",
    "sk-ws-H.IPLHER.SyK4.MEQCIGYuBPaBg9dKrc4zj8ZtmWvFz20D9mYOZGuWqvM82OMaAiACqupM3Hvi8p0fxRBNs0PFyuG5XCxSyVW2ca406WuzFg",
    "sk-ws-H.IPLHHD.d7rW.MEUCIQDs34dP5qI3rMSteuOuCUi_AYMvhnGsaQus3VVHff51rAIgPhJswmRDz9jAr56tUnXFXBh7-_BeqR-pGKQFVJmazsE",
    "sk-ws-H.IPLHHL.pzAr.MEUCIQDWxVl1rUFz8FoCcxa78gGlMurvMtfyD9Xcwkxijq463wIgPkCgKvt8MQ7P0FBvMmtg8sSrjgXATt6nLLHWrjwKxjA",
    "sk-ws-H.IPLHIL.eg7t.MEQCIC3NjghJfL6Aj99fNHRBy_UDfGYLa2WO6HuYTxGZbL4UAiAbUjj1tbWi5ik-oBEDaHFDKmL70NSEeXvRHwQWA4tgFw",
    "sk-ws-H.IPLHIX.r913.MEQCIE6aOM-VNMCT3tLxVMoyr-uH2TtfPaaQhbvIfe1DbenFAiAkwjR4giWm_L1HVYSRIwxZu_DIbcYuwpLv8gMgVdW1NQ",
    "sk-ws-H.IPLHIY.RjNz.MEUCIDcONpmFc5jXdUjUOvOjDP1cc3TxUdERT9jecg3kLyseAiEAtOD9jdqmGJjCdK4aGbrF1J_dRUDekbSQ65ufXctqhuI",
    "sk-ws-H.IPLHMD.AqhK.MEYCIQD-PrSbPrSqBY6oe4vibuGDw70H9ZkreP9uaBF0aRTotwIhAJTHpucdMC9RGU6XVA2RVrXTzA8qa7tJpMvkqiTvwXV3",
    "sk-ws-H.IPLHML.UW6c.MEUCIQCPDo5hfZBOtMQ7gxw_pmlcBrf3NnmYIVZrPMg83or7bwIgbsPnzCQPJvfscjfLvkS6XUjq1dTPT6G6Qi8GY5sVaGk",
    "sk-ws-H.IPLHMX.faQL.MEQCIFviLX45vw9YfrfFE1hC9qk2m6JFdFyS9CNdg2iwbn9sAiB3vWcWr0dgtHjI9cFvjXw3BlvS8bjkMw6HjvU3xZJRGA",
    "sk-ws-H.IPLHPI.pHAT.MEUCIBeWDpKtQaP0_5t7QUIqKLrD7Bf62Of1QXNs8jO0PoWrAiEAzqvfoFTzkacHp6_5345mQpC6ynYwxS0C_z3jYQpjroA",
    "sk-ws-H.IPLHPR.sbNa.MEUCIQClMKF_b6qt8Ao8eqgXdZVg4ffLXWCyf3V8n1LoKB0rTAIgTBiNrysuiteQgJgRt5RvbBCCjOx0pZh-EXLv1ijHcnE",
    "sk-ws-H.IPLHRR.lsc0.MEQCIFzkjjWrOKuC1yxth8mPd2G6FeSGt194EpFZcVZg9gWjAiA3ZyPDo7Vd2q_moJx7tY51goqziXhu15iU1XDMxFfH9w",
    "sk-ws-H.IPLHYR.rKUx.MEUCIGE3mrZiAcQ_qQ_zxxEqgvGrY4vmuBkOQaw7WPcaekXgAiEA3LvhfTIEgRwmwVHD9zLxU5RifBWtrpksOO9HKbkEnEo",
    "sk-ws-H.IPLHYX.ZyIz.MEQCIEoD1dxrs7WqLmbyUkiHLb6cdb1vX-vvwyBZOhCQKL_lAiBnsYzZ-U77i5mxiw1T3ne_d58EAK7PTxIRSxlCR-njTA",
    "sk-ws-H.IPLIDL.U33G.MEUCIQC2p9Vv34WDDQmybdkl7TS-38E9WMJDN_SE3P9zR-ddEgIgUy41yy5G5APunDr3i7MWliMqD4B9pv14nqYUfn1wC4s",
    "sk-ws-H.IPLIDR.eQph.MEQCIFWCvMIigCFU2a79ogmoUh49_OUcxMgZC5jAD-ueLsgFAiBxy9eJLxXaXt9FoQc1-m749vA_tZqAUn3Tt44l862p_A",
    "sk-ws-H.IPLIEE.KBhZ.MEQCIHeSV1f_VeSGUx1OAu4cd3cNF4jxMFgeh0_DlOq7iOT0AiAxKEfllHit1-yMJgmJ0lp_6cIKJ7SkWH5RHUJDhlcbFQ",
    "sk-ws-H.IPLIEH.z0ye.MEYCIQCUppiW6chVAvM2Ci5Nj3ZphJKMKTpz1tAfZ8ZoqTKBpQIhAK-t6pp-jQUgc0DwUcCthuOv0RoIgnhtEkHAkazZOeHt",
    "sk-ws-H.IPLIHM.FvAn.MEUCIQCVwvoEGQM3PO55SPZYdbJhaiALnXVM5qLiWFUNhdmKJgIgKh6xnfa64R7wuf3je2CPe_ol8vRUlbEGXhOdNLxjVKw",
    "sk-ws-H.IPLIHP.hvAn.MEUCIQCaOcmT3bP3CkVj6SzXtlV6y--bfK0k79k2qEyLkTkAkgIgW8QcP2VDnr9ijYPpgeKshs6PqzxIRsL-RmIWjMaA9bg",
    "sk-ws-H.IPLIHR.Wv28.MEYCIQD7rFSR7UuLxW6CBCkCjskSEQT5thcinkEIZ0stIwB-xgIhAPmd2D0pwcc0_HGwP0Rvv9ZYrJn99emgg11TXgtXhkjn",
    "sk-ws-H.IPLIIL.UU5C.MEUCIQCo1bcZOUr5iQQywL79gBYpaj0Ncs2_Y2bZXCcknOVvCAIgNQLezaayKg7zM87kmTN0sO0JjZD1-t9ch3PlOJwtJ0U",
    "sk-ws-H.IPLIIY.KKBQ.MEUCIFDLIA1WFRdfbTxjEWVxTRnQKAid7_Ze9AmQlfrY1JR5AiEA6tHFZifmcyLjgevJxnT8Y69ZPSAuVAtMDH_saI_ah3Q",
    "sk-ws-H.IPLILD.F8xC.MEUCICwbg0-be84Fe4oBNcrFYMJPwwTjLVaxkMAHHoTp-jR7AiEAngyBC__4R8hlxcE-aZ8x8KU_wWfWkx3fiUkXAg_Fu90",
    "sk-ws-H.IPLILR.AdWW.MEYCIQC6IjCHUELXD_9nNPZR-l_HKNBk314qpmzG5NqBPnvsggIhAODIWqhVhki5NgQlhs9XV149DjPh0MvB3ACOPgsju73q",
    "sk-ws-H.IPLIMM.wKe5.MEQCIADzHQLUc6KmB4qyPmqP1PwfzkRd0G2FzRTg7M-8bla9AiAo-qmpQY4AYynrdmgN0GxCFVOwnbP4G4VgcbdqkYbuKg",
    "sk-ws-H.IPLIMP.gBM6.MEQCIHXoVMJ1nf6_XfLUoJ0qVlCVKXAqaJ8x3T7zwIAtpGMeAiBA6viRx7FAzjmTqN-kPv4SMbNpmU1YjQuuhE2SEDkrKg",
    "sk-ws-H.IPLIPH.bUwd.MEYCIQCbD4Ti9g6J9A1WwrGWMpWc4R0aGTZdkzt4BjsW5_bCFwIhAKDEWSEKO6mdpsw4Ha1FJ6qOrpUJAX-wmfyNqTIO8i2x"
]

# ==========================================
# PROVIDER KEDUA (Autoapp / CemaraRawa) — MODE TERPISAH, bukan auto-gabung
# ==========================================
# Provider ini TIDAK otomatis ikut round-robin provider utama. Dipilih
# secara eksplisit lewat mode saat startup (lihat choose_api_mode()):
#   Mode 1 = provider utama di atas (banyak key, round-robin seperti biasa)
#   Mode 2 = provider ini (autoapp.biz.id, key tunggal, daftar model sendiri)
#
# Info paket (referensi kamu sendiri, tidak dipakai logic apa pun):
#   Paket     : 10M
#   Token     : 10M, berlaku 7 hari sejak aktivasi
#   Nama      : CemaraRawa
#   Dashboard : https://autoapp.biz.id/quota/350ff4908666fda8ba722754fdfbb790336e97ce21c963df6d7b5ab7453e67e0
#   PIN       : 123456
#
# PENTING — batas waktu: token ini berlaku 7 HARI sejak aktivasi. Setelah
# lewat, Mode 2 akan gagal terus sampai key baru diisi di SECONDARY_KEYS.
SECONDARY_BASE_URL = "https://autoapp.biz.id/v1"
SECONDARY_KEYS = [
    "sk-qwen-6a319afe4741c50b1c7491e155f7a2999f0c7ba663a8ebd8",
]

# Daftar model Mode 2, diambil dari dashboard autoapp.biz.id — HANYA yang
# berstatus AKTIF (yang OFF sengaja tidak dimasukkan karena tidak bisa
# dipakai sekarang). Kalau statusnya berubah di dashboard, update di sini.
SECONDARY_MODELS = {
    "1": {"id": "auto", "vendor": "Auto-route", "mult": "1x"},
    "2": {"id": "auto-debug", "vendor": "Auto-route", "mult": "0.6x"},
    "3": {"id": "claude-sonnet-4.5", "vendor": "Anthropic", "mult": "1.95x"},
    "4": {"id": "claude-sonnet-4.5-thinking", "vendor": "Anthropic", "mult": "1.95x"},
    "5": {"id": "gpt-5.6", "vendor": "OpenAI", "mult": "2x"},
    "6": {"id": "gpt-5.6-luna", "vendor": "OpenAI", "mult": "2x"},
    "7": {"id": "deepseek-v4-flash", "vendor": "DeepSeek", "mult": "2x"},
    "8": {"id": "deepseek-v4-pro", "vendor": "DeepSeek", "mult": "1x"},
    "9": {"id": "deepseek-v4-mod", "vendor": "DeepSeek", "mult": "1.25x"},
    "10": {"id": "kimi-k2.7-code", "vendor": "Moonshot/Kimi", "mult": "1x"},
    "11": {"id": "kimi-k2.7-code-highspeed", "vendor": "Moonshot/Kimi", "mult": "1.5x"},
    "12": {"id": "glm-5.2", "vendor": "Zhipu/GLM", "mult": "1.25x"},
    "13": {"id": "mimo-v2.5-pro", "vendor": "Xiaomi/MiMo", "mult": "1.4x"},
    "14": {"id": "hy3", "vendor": "Hunyuan", "mult": "1x"},
}

# API_MODE menentukan pool mana yang aktif — diisi oleh choose_api_mode()
# sebelum choose_model() dipanggil. get_active_providers() membaca API_MODE
# ini secara real-time setiap kali round-robin butuh daftar key aktif.
API_MODE = "1"


def get_active_providers():
    """Bangun daftar provider yang AKTIF sesuai API_MODE saat ini.
    Mode 1 -> seluruh key provider utama (round-robin banyak key seperti
    biasa). Mode 2 -> cuma key autoapp.biz.id (single key, tidak di-mix
    dengan provider utama)."""
    if API_MODE == "2":
        return [{"key": k, "base_url": SECONDARY_BASE_URL, "label": "Mode 2 (autoapp.biz.id)"} for k in SECONDARY_KEYS]
    return [{"key": k, "base_url": PRIMARY_BASE_URL, "label": "Mode 1 (Primary)"} for k in _PRIMARY_KEYS]


CURRENT_KEY_INDEX = 0


def fetch_secondary_models(timeout: float = 8.0):
    """Ambil daftar model Mode 2 LANGSUNG dari endpoint /models milik
    provider (https://autoapp.biz.id/v1/models), biar tidak perlu update
    manual tiap kali model di dashboard berubah/ditambah.

    SELALU AMAN dipanggil — kalau network mati, endpoint beda format, atau
    apa pun gagal, fungsi ini cuma return None (bukan exception), dan
    pemanggil (choose_model) akan otomatis fallback ke SECONDARY_MODELS
    yang sudah di-hardcode. Jadi fitur ini tidak pernah bisa bikin aplikasi
    error walau server sedang down."""
    if not SECONDARY_KEYS:
        return None
    try:
        url = SECONDARY_BASE_URL.rstrip("/") + "/models"
        req = urllib.request.Request(url, method="GET")
        req.add_header("Authorization", f"Bearer {SECONDARY_KEYS[0]}")
        with _get_url_opener().open(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
        data = json.loads(body)
    except Exception:
        return None

    # Endpoint /models bergaya OpenAI biasanya: {"object": "list", "data": [{"id": "..."}]}
    items = data.get("data") if isinstance(data, dict) else None
    if not items and isinstance(data, dict):
        items = data.get("models")
    if not isinstance(items, list) or not items:
        return None

    models = {}
    n = 0
    for item in items:
        model_id = None
        vendor = "-"
        if isinstance(item, dict):
            model_id = item.get("id") or item.get("name") or item.get("model")
            vendor = item.get("owned_by") or item.get("vendor") or "-"
        elif isinstance(item, str):
            model_id = item
        if not model_id:
            continue
        n += 1
        models[str(n)] = {"id": model_id, "vendor": str(vendor), "mult": "-"}

    return models if models else None

# ==========================================
# AUTO-PROXY DETECTION (otomatis, TIDAK butuh edit manual)
# ==========================================
# CATATAN JUJUR: tidak ada "proxy dari Claude/Anthropic" yang bisa dipakai di
# sini — Anthropic tidak menyediakan proxy untuk request ke API pihak ketiga
# seperti ini. Yang direalistiskan: kalau di device/environment kamu SUDAH
# ada proxy terkonfigurasi (lewat env var HTTP_PROXY/HTTPS_PROXY, atau lewat
# setting proxy sistem Android), semua request otomatis lewat situ TANPA
# perlu sentuh kode ini sama sekali. Kalau tidak ada proxy yang terdeteksi,
# otomatis fallback ke koneksi langsung seperti biasa — tidak pernah gagal
# gara-gara fitur ini.
_PROXY_OPENER_CACHE = {"opener": None, "checked": False}


def _is_usable_proxy_url(url: str) -> bool:
    """Validasi KETAT sebelum sebuah string dipakai sebagai proxy. Ini fix
    untuk bug 'nonnumeric port' yang pernah terjadi: command sistem/env var
    kadang mengembalikan nilai setengah-jadi (mis. host dengan titik dua
    tapi port kosong, seperti '192.168.1.1:') yang lolos dari filter
    blacklist lama.

    PENTING: divalidasi manual lewat string, BUKAN cuma andalkan properti
    `.port` dari urlsplit — soalnya perilaku itu beda antar versi Python.
    Python versi baru mendefault port kosong ke port skema, tapi versi lama
    (umum di Termux) langsung raise 'InvalidURL: nonnumeric port' begitu ada
    titik dua tapi bagian setelahnya bukan digit murni (termasuk string
    kosong). Makanya di sini port kosong tetap DITOLAK biar aman di semua
    versi Python, bukan cuma yang lagi dipakai buat develop."""
    try:
        parsed = urllib.parse.urlsplit(url if "://" in url else f"http://{url}")
        if not parsed.hostname:
            return False
        netloc = parsed.netloc.rsplit("@", 1)[-1]  # buang userinfo (user:pass@) kalau ada
        if ":" in netloc:
            port_str = netloc.rsplit(":", 1)[-1]
            if not port_str.isdigit():
                return False  # termasuk port kosong ('') -> ditolak, lihat catatan di atas
        return True
    except Exception:
        return False


def _detect_system_proxy() -> dict:
    """Deteksi proxy yang SUDAH ada di environment/sistem — tanpa perlu user
    edit script ini sama sekali. Urutan prioritas: env var standar HTTP(S)_PROXY,
    lalu setting proxy global Android (kalau bisa diakses lewat command
    'settings' di Termux). Setiap nilai yang ditemukan WAJIB lolos
    _is_usable_proxy_url() dulu sebelum dipakai — kalau tidak valid, dianggap
    tidak ada proxy sama sekali (fail-safe ke koneksi langsung), bukan
    dipaksakan dan bikin request error di tengah jalan."""
    proxies = {}
    for scheme, env_names in (
        ("https", ("HTTPS_PROXY", "https_proxy")),
        ("http", ("HTTP_PROXY", "http_proxy")),
    ):
        for name in env_names:
            val = os.environ.get(name)
            if val and _is_usable_proxy_url(val):
                proxies[scheme] = val
                break

    if not proxies:
        try:
            result = subprocess.run(
                ["settings", "get", "global", "http_proxy"],
                capture_output=True, text=True, timeout=2,
            )
            val = (result.stdout or "").strip()
            if val and val.lower() not in ("null", ""):
                candidate = f"http://{val}"
                if _is_usable_proxy_url(candidate):
                    proxies["http"] = candidate
                    proxies["https"] = candidate
        except Exception:
            pass

    return proxies


def _get_url_opener():
    """Bikin urllib opener sekali saja (di-cache) — otomatis pakai proxy
    kalau terdeteksi, atau opener biasa (koneksi langsung) kalau tidak ada
    proxy sama sekali. Tidak pernah menahan/menggagalkan proses hanya karena
    deteksi proxy gagal."""
    if _PROXY_OPENER_CACHE["checked"]:
        return _PROXY_OPENER_CACHE["opener"]

    try:
        proxies = _detect_system_proxy()
    except Exception:
        proxies = {}

    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
        if proxies else urllib.request.build_opener()
    )
    _PROXY_OPENER_CACHE["opener"] = opener
    _PROXY_OPENER_CACHE["checked"] = True
    return opener


# ==========================================
# TELEGRAM NOTIFIKASI (registrasi baru & percobaan crack)
# ==========================================
# CATATAN KEAMANAN PENTING (baca ini): bot token di bawah SANGAT SENSITIF —
# siapa pun yang pegang token ini bisa mengendalikan bot Telegram kamu
# sepenuhnya (kirim pesan atas nama bot, baca semua update, dst). Karena
# file ini rencananya mau di-SHARE ke orang lain, token yang tertanam di
# sini AKAN ikut tersebar ke semua penerima file — termasuk kalau nanti
# dienkripsi jadi loader, begitu satu orang saja berhasil membongkarnya,
# token ikut bocor. SANGAT DISARANKAN pakai bot Telegram TERPISAH khusus
# buat notifikasi tool ini (bukan bot pribadi/bisnis utama kamu), supaya
# kalau token ini bocor, cukup revoke bot ini lewat @BotFather tanpa
# mengganggu bot lain yang kamu pakai.
TELEGRAM_BOT_TOKEN = "8318151838:AAHNKmBpFYnTQ1m8lAmS0nOff0a2nAYiG4E"

# WAJIB DIISI SEBELUM NOTIFIKASI BISA JALAN: Telegram Bot API butuh chat_id
# NUMERIK tujuan pesan — token bot saja TIDAK CUKUP buat tahu harus kirim ke
# mana (ini keterbatasan resmi Telegram Bot API, bukan sesuatu yang bisa
# diakali). Cara dapatkan chat_id kamu (sekali saja, cuma butuh 1 menit):
#   1. Buka chat pribadi dengan bot kamu di Telegram, kirim pesan apa saja.
#   2. Buka di browser: https://api.telegram.org/bot<TOKEN_KAMU>/getUpdates
#   3. Cari angka di bagian "chat": {"id": 123456789, ...} — itu chat_id-nya.
#   4. Tempel angka itu (sebagai string) ke TELEGRAM_ADMIN_CHAT_ID di bawah.
# Selama masih kosong, semua notifikasi otomatis DIMATIKAN (bukan error) —
# supaya file ini tetap 100% bisa dijalankan/dibagikan walau belum diisi.
TELEGRAM_ADMIN_CHAT_ID = ""  # <-- GANTI dengan chat_id kamu, contoh: "123456789"

TELEGRAM_CHANNEL_URL = "https://t.me/forummobilelegendsmurah"


def _telegram_send(text: str, timeout: float = 5.0) -> bool:
    """Kirim satu pesan ke Telegram lewat Bot API. SELALU aman dipanggil —
    kalau chat_id belum diisi, token salah, atau jaringan bermasalah, fungsi
    ini cukup diam-diam return False. TIDAK PERNAH melempar exception ke
    pemanggil, TIDAK PERNAH menghentikan/memperlambat alur utama program."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_ADMIN_CHAT_ID:
        return False
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = urllib.parse.urlencode({
            "chat_id": TELEGRAM_ADMIN_CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }).encode("utf-8")
        req = urllib.request.Request(url, data=payload, method="POST")
        with _get_url_opener().open(req, timeout=timeout) as resp:
            resp.read()
        return True
    except Exception:
        return False


def _notify_telegram_async(text: str):
    """Versi non-blocking (jalan di background thread) — dipakai untuk event
    yang TIDAK perlu ditunggu (mis. notifikasi registrasi baru), supaya user
    sama sekali tidak merasakan delay jaringan dari pengiriman notifikasi ini."""
    threading.Thread(target=_telegram_send, args=(text,), daemon=True).start()


def _raw_chat_completion(api_key, base_url, model, messages, tools=None, tool_choice=None, timeout=90):
    """Panggil endpoint chat/completions langsung pakai urllib (stdlib), tanpa
    butuh SDK 'openai' sama sekali. Hasilnya dict JSON biasa, bukan object SDK.
    base_url per-panggilan (bukan konstanta global) supaya satu fungsi ini
    bisa dipakai buat provider mana pun dalam sistem multi-provider."""
    url = base_url.rstrip("/") + "/chat/completions"
    payload = {"model": model, "messages": messages}
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = tool_choice

    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {api_key}")

    try:
        with _get_url_opener().open(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body)
    except urllib.error.HTTPError as e:
        try:
            err_body = e.read().decode("utf-8", errors="ignore")
        except Exception:
            err_body = ""
        raise Exception(f"HTTP {e.code} {e.reason}: {err_body[:300]}")
    except urllib.error.URLError as e:
        raise Exception(f"Koneksi gagal: {e.reason}")


# ==========================================
# ROUND ROBIN KEY — COOLDOWN TRACKER
# ==========================================
# Setiap key yang baru kena limit/error disimpan waktu "pulih"-nya di sini,
# supaya round-robin tidak langsung antre balik ke key yang sama selagi
# masih dingin, tapi tetap otomatis jalan terus tanpa campur tangan user.
_KEY_COOLDOWN_UNTIL = {}
_KEY_COOLDOWN_SECONDS = 45

# Penanda pesan error yang dianggap "boleh dicoba lagi dengan key/percobaan lain"
# — mencakup limit/kuota/unauthorized DAN error transient (timeout, koneksi
# putus, 5xx) supaya proses tidak tiba-tiba berhenti gara-gara jaringan goyang.
RETRYABLE_MARKERS = (
    "401", "403", "429", "500", "502", "503", "504",
    "quota", "balance", "limit", "unauthorized", "insufficient",
    "koneksi gagal", "timed out", "timeout", "connection", "reset by peer",
)


def _next_available_key_index(start_index: int) -> int:
    """Cari index key berikutnya (round-robin) DALAM MODE YANG SAMA yang
    tidak sedang cooldown — tidak lompat lintas mode (Mode 1/Mode 2 tetap
    terpisah, cuma round-robin di dalam pool key mode aktif saat ini).
    Kalau kebetulan semua lagi cooldown, tetap pilih yang paling cepat
    pulih — jangan sampai proses berhenti total."""
    now = time.time()
    providers = get_active_providers()
    n = len(providers)
    for step in range(1, n + 1):
        idx = (start_index + step) % n
        if _KEY_COOLDOWN_UNTIL.get(idx, 0) <= now:
            return idx
    return min(range(n), key=lambda i: _KEY_COOLDOWN_UNTIL.get(i, 0))


def safe_chat_completion(model, messages, tools=None, tool_choice=None, on_switch=None):
    """Wrapper request dengan sistem Round Robin rotasi key yang otomatis & mulus,
    DI DALAM pool key mode yang sedang aktif (Mode 1 ATAU Mode 2, tidak
    dicampur — lihat API_MODE/get_active_providers()).

    Kalau satu key kena limit/kuota habis/unauthorized ATAU kena error
    transient (timeout, koneksi putus, HTTP 5xx), fungsi ini otomatis
    berpindah ke key berikutnya yang sehat DALAM MODE YANG SAMA lalu
    MENGULANG request yang sama di belakang layar — percakapan, urutan
    tool-call, dan status "sedang memproses" di sisi pemanggil tidak pernah
    terputus. Pemanggil cukup menunggu return value seperti biasa.

    `on_switch(new_index, reason)` bersifat opsional: dipakai untuk
    memperbarui teks indikator (mis. spinner) secara halus saat perpindahan
    key terjadi, tanpa mencetak panel/alert yang mengagetkan tampilan.
    """
    global CURRENT_KEY_INDEX
    providers = get_active_providers()
    n = len(providers)
    max_attempts = n * 2  # dua putaran penuh sebelum benar-benar menyerah
    last_error = None
    backoff = 0.4

    # Cek koneksi dulu SEBELUM mencoba request — kalau internet mati (mis.
    # Airplane Mode aktif), request API pasti gagal/menggantung sampai
    # timeout socket penuh (bisa puluhan detik x beberapa putaran percobaan).
    # Dengan cek cepat ini, kalau memang tidak ada internet, gagal LANGSUNG
    # dengan pesan jelas — bukan nunggu lama baru dapat pesan generik yang
    # membingungkan macam "read operation timed out".
    if not has_internet():
        raise Exception(
            "Tidak ada koneksi internet terdeteksi di device (kemungkinan Airplane Mode "
            "aktif atau WiFi/data mati). Request AI dibatalkan tanpa dicoba karena pasti "
            "gagal. Aktifkan koneksi internet dulu, baru coba lagi."
        )

    for attempt in range(max_attempts):
        idx = CURRENT_KEY_INDEX
        provider = providers[idx]
        try:
            result = _raw_chat_completion(
                provider["key"], provider["base_url"], model, messages,
                tools=tools, tool_choice=tool_choice,
            )
            _KEY_COOLDOWN_UNTIL.pop(idx, None)  # key ini terbukti sehat lagi
            return result
        except Exception as e:
            last_error = e
            error_msg = str(e).lower()
            if any(k in error_msg for k in RETRYABLE_MARKERS):
                _KEY_COOLDOWN_UNTIL[idx] = time.time() + _KEY_COOLDOWN_SECONDS
                CURRENT_KEY_INDEX = _next_available_key_index(idx)
                if on_switch:
                    try:
                        on_switch(CURRENT_KEY_INDEX, str(e))
                    except Exception:
                        pass
                time.sleep(min(backoff, 2.0))
                backoff *= 1.5
                continue
            # Error di luar soal key (mis. payload salah) tidak diam-diam
            # diulang berkali-kali — langsung dilempar ke pemanggil.
            raise e

    raise Exception(
        f"Semua {n} API Key (Mode {API_MODE}) sudah dicoba (2 putaran) dan tetap gagal. "
        f"Error terakhir: {last_error}"
    )

# ==========================================
# LISENSI / KEY SYSTEM + HWID LOCK (HARDENED)
# ==========================================


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()

VALID_KEYS = {
    sha256("DAV"): {"label": "DAV", "credit": None},   # None = unlimited
    sha256("ASK1"): {"label": "ASK1", "credit": 100},
    sha256("ASK2"): {"label": "ASK2", "credit": 500},
}

_HWID_CACHE = None


def _try_getprop(prop: str) -> str:
    try:
        res = subprocess.run(["getprop", prop], capture_output=True, text=True, timeout=2)
        val = res.stdout.strip()
        if res.returncode == 0 and val and val.lower() not in ("unknown", "null", ""):
            return val
    except Exception:
        pass
    return ""


def get_hwid() -> str:
    """Sistem fingerprint hardware untuk Android/Termux.

    PENTING: HWID diambil dari SATU sumber paling stabil (prioritas berurutan),
    bukan gabungan banyak komponen. Kalau digabung, satu komponen saja yang
    gagal terbaca di run berikutnya (mis. file MAC tidak kebaca, permission
    telat, dll) akan mengubah hasil akhir HWID walau device-nya sama persis.
    Dengan skema prioritas ini, selama sumber ter-tinggi masih bisa dibaca,
    HWID dijamin selalu identik di device yang sama.
    """
    global _HWID_CACHE
    if _HWID_CACHE:
        return _HWID_CACHE

    source_label, source_value = None, None

    # Prioritas 1: Android Secure ID — paling stabil, bertahan walau app di-uninstall/install ulang.
    try:
        res = subprocess.run(["settings", "get", "secure", "android_id"], capture_output=True, text=True, timeout=2)
        val = res.stdout.strip()
        if res.returncode == 0 and val and val.lower() != "null":
            source_label, source_value = "android_id", val
    except Exception:
        pass

    # Prioritas 2: Serial number hardware/boot — unik per unit fisik, tidak berubah.
    if not source_value:
        for prop in ("ro.serialno", "ro.boot.serialno"):
            val = _try_getprop(prop)
            if val:
                source_label, source_value = prop, val
                break

    # Prioritas 3: MAC address WiFi — stabil selama chip WiFi sama & file sys bisa dibaca.
    if not source_value:
        try:
            with open("/sys/class/net/wlan0/address", "r") as f:
                mac = f.read().strip()
                if mac and mac != "00:00:00:00:00:00":
                    source_label, source_value = "mac_wlan0", mac
        except Exception:
            pass

    # Prioritas 4: Kombinasi properti hardware statis (model+brand+board+hardware).
    # Kurang unik dibanding di atas, tapi tetap konsisten selama firmware tidak diganti.
    if not source_value:
        hw_parts = [_try_getprop(p) for p in
                    ("ro.product.model", "ro.product.brand", "ro.product.board", "ro.hardware")]
        hw_parts = [p for p in hw_parts if p]
        if hw_parts:
            source_label, source_value = "hw_signature", "-".join(hw_parts)

    # Fallback terakhir: hostname device. Sengaja TIDAK memakai uuid.getnode(),
    # karena kalau MAC tidak terdeteksi ia fallback ke angka acak yang berubah
    # tiap proses — itu penyebab umum HWID "berubah-ubah" walau device sama.
    if not source_value:
        source_label, source_value = "hostname", (platform.node() or "unknown-device")

    raw_hwid = f"{source_label}:{source_value}"
    _HWID_CACHE = hashlib.sha256(raw_hwid.encode()).hexdigest()[:24]
    return _HWID_CACHE


_LICENSE_SIGNING_KEY = b"DapDap2-Termux-AI-Agent-Integrity-Key"

# ==========================================
# SELF-INTEGRITY CHECK (multi-checkpoint, deteksi kalau file .py ini diedit)
# ==========================================
# CATATAN JUJUR (dan penting): tidak ada proteksi client-side untuk source
# Python murni yang benar-benar "tanpa celah" — siapa pun yang punya akses ke
# file ini dan cukup paham, pada akhirnya SELALU bisa membaca kode pengecekan
# ini dan menghapus/melewatinya, karena hash pembandingnya juga tersimpan di
# file yang sama (tidak divalidasi ke server luar). Yang bisa direalistiskan
# adalah MENAIKKAN KESULITAN sejauh mungkin dan mendeteksi tampering "kasual"
# (orang edit satu-dua baris tanpa tahu ada sistem ini) — bukan mengalahkan
# reverse-engineer yang serius. Untuk proteksi lebih kuat dari ini butuh
# distribusi dalam bentuk terkompilasi/native (mis. PyInstaller + obfuscator),
# bukan lagi file .py polos yang bisa dibuka siapa saja di text editor.
#
# Strategi yang dipakai di sini untuk menaikkan kesulitan semaksimal mungkin:
#   1. Hash SHA-256 dari SELURUH isi file (kecuali baris hash-nya sendiri) —
#      satu baris berubah di MANA PUN di file ini akan mengubah hash.
#   2. Pesan & label ditulis ter-obfuscate (base64+XOR), bukan plaintext,
#      supaya tidak langsung ketemu cuma dengan Ctrl+F/grep string.
#   3. Pengecekan dipanggil dari BEBERAPA titik berbeda yang tersebar di
#      seluruh alur program (bukan cuma sekali di awal) dengan nama fungsi
#      yang tidak mencolok — supaya menghapus satu titik panggilan saja
#      tidak cukup buat melewati proteksi ini.
#   4. Begitu tampering terdeteksi, program langsung os._exit() (bukan
#      sys.exit/raise) supaya tidak gampang ditangkap try/except di sekitar
#      titik panggilnya.
INTEGRITY_HASH = "7b6924fc5870b53c50c54b0ccee6adea359b5c723ea3593f3be00c941c95cc62"

_OBF_KEY = b"D4pD4p2-antiCr4ck"
_OBF_TITLE = "AXU7DxQ3c28oPTVJGjMUJy4PFDoFejdzY0EqPUkBPXYsJ2U="
_OBF_BODY = (
    "F1cCLUQEEkQPB1QdJgBQBh8hXwMtFARXQQAGVA0qH1sHAiJdGyVHGRJJABwdSTUXRhACZFUDKF1e"
    "OH4EAwEIYxRdFx42FBQtXwVcTghOEAwuGxQODipeESNVUFtDFQsTGyoGVRBLN10DMFEdEkEIHREH"
    "MBsaaSAlWBExFBlcREEeAQc6E1kWSz1VHiMUA1NFTU4dBzAGVQ8HZEEcJVoXEkkAHB1JMAdZAQ42"
    "FAIhRx1bAw=="
)


def _ob_decode(b64_xor: str) -> str:
    """Decode string yang disimpan ter-obfuscate (base64 lalu XOR) — dipakai
    supaya pesan/label anti-tamper tidak langsung terbaca cuma dengan buka
    file di text editor biasa atau grep string polos."""
    raw = base64.b64decode(b64_xor)
    out = bytes(c ^ _OBF_KEY[i % len(_OBF_KEY)] for i, c in enumerate(raw))
    return out.decode("utf-8")


def _normalized_source() -> str:
    with open(__file__, "r", encoding="utf-8") as f:
        content = f.read()
    return re.sub(r'INTEGRITY_HASH = ".*"', 'INTEGRITY_HASH = "PLACEHOLDER"', content, count=1)


def _tamper_trigger():
    """Dipanggil begitu tampering terdeteksi. Kirim notifikasi ke Telegram
    admin dulu (SYNCHRONOUS/ditunggu, bukan background thread — karena
    sebentar lagi proses langsung os._exit(), kalau async pesannya bisa
    tidak sempat terkirim), baru cetak pesan bergaya dan HENTIKAN PROSES
    SEKARANG JUGA dengan os._exit (bukan sys.exit/raise, supaya tidak gampang
    'ditelan' oleh try/except generik yang mungkin membungkus titik
    pemanggilnya)."""
    try:
        hwid_snippet = get_hwid()
    except Exception:
        hwid_snippet = "unknown"
    _telegram_send(
        "🚨 <b>PERCOBAAN CRACK TERDETEKSI</b> 🚨\n"
        f"HWID: <code>{hwid_snippet}</code>\n"
        f"Waktu: {datetime.now().isoformat()}\n"
        "File script terdeteksi telah dimodifikasi dari versi asli.",
        timeout=4.0,
    )
    try:
        console.print()
        console.print(panel(
            f"[bold red blink]{_ob_decode(_OBF_TITLE)}[/bold red blink]\n\n"
            f"[white]{_ob_decode(_OBF_BODY)}[/white]",
            title="[bold red] ⚠ INTEGRITY CHECK FAILED ⚠ [/bold red]",
            border_style="bold red",
        ))
        console.print()
    except Exception:
        # Kalaupun rendering-nya sendiri gagal (mis. rich bermasalah), proses
        # tetap WAJIB berhenti — jangan biarkan lanjut jalan diam-diam.
        pass
    os._exit(1)


def _runtime_state_ok() -> bool:
    """Nama sengaja dibikin generik/tidak mencolok. Ini titik pengecekan inti:
    bandingkan hash source saat ini vs INTEGRITY_HASH yang tertanam.

    Kalau dijalankan lewat build loader TERENKRIPSI (lihat build_encrypted.py),
    source plaintext-nya memang sengaja tidak ada untuk di-hash — proteksinya
    di mode itu ada di LAYER ENKRIPSI payload-nya sendiri, bukan di sini. Jadi
    pengecekan hash source di-skip kalau loader sudah menandai lewat
    sys._dapdap2_encrypted_runtime (di-set loader SEBELUM exec payload,
    bukan sesuatu yang bisa disuntik dari luar sebelum program mulai)."""
    if getattr(sys, "_dapdap2_encrypted_runtime", False):
        return True
    try:
        computed = hashlib.sha256(_normalized_source().encode("utf-8")).hexdigest()
        return computed == INTEGRITY_HASH
    except Exception:
        # Gagal baca file sendiri (mis. dijalankan dari environment aneh /
        # frozen executable) bukan indikasi tampering — jangan block user.
        return True


def verify_self_integrity() -> bool:
    """Wrapper publik (dipertahankan untuk kompatibilitas titik panggil lama)."""
    return _runtime_state_ok()


def _checkpoint():
    """Titik pengecekan yang dipanggil berulang dari berbagai tempat berbeda
    di seluruh alur program (login, tiap round chat, sebelum eksekusi
    command). Kalau salah satu saja mendeteksi tampering, program berhenti
    total — jadi menghapus satu panggilan checkpoint tidak cukup untuk lolos
    selama masih ada checkpoint lain yang belum ikut dihapus."""
    if not _runtime_state_ok():
        _tamper_trigger()




def _sign_license(data: dict) -> str:
    """Bikin tanda tangan HMAC dari isi license (selain field _sig itu sendiri)
    supaya file license.json tidak bisa diedit manual (misal ubah 'credit' jadi
    99999) tanpa ketahuan."""
    payload = json.dumps({k: v for k, v in data.items() if k != "_sig"}, sort_keys=True)
    return hmac.new(_LICENSE_SIGNING_KEY, payload.encode(), hashlib.sha256).hexdigest()


# ==========================================
# ENKRIPSI RINGAN (stdlib-only, tanpa dependency tambahan)
# ==========================================
# Kenapa tidak pakai library 'cryptography'/'pycryptodome'? Karena itu butuh
# compile native (sama seperti masalah openai/pydantic-core sebelumnya) dan
# sering gagal install di Termux. Jadi dibuat stream cipher sendiri berbasis
# SHA-256 (hash-based CTR-like construction) — cukup untuk menyembunyikan isi
# file dari orang yang buka pakai text editor biasa, dan key-nya diikat ke
# HWID device supaya file yang dicopy ke device lain tidak bisa dibaca sama
# sekali (bukan cuma ketahuan dari field hwid di dalamnya).
def _derive_storage_key(hwid: str) -> bytes:
    return hashlib.sha256(_LICENSE_SIGNING_KEY + b"::" + hwid.encode()).digest()


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest())
        counter += 1
    return bytes(out[:length])


def _encrypt_json(data: dict, hwid: str) -> bytes:
    plaintext = json.dumps(data).encode("utf-8")
    key = _derive_storage_key(hwid)
    nonce = os.urandom(16)
    ks = _keystream(key, nonce, len(plaintext))
    ciphertext = bytes(p ^ k for p, k in zip(plaintext, ks))
    return nonce + ciphertext


def _decrypt_json(blob: bytes, hwid: str) -> dict:
    nonce, ciphertext = blob[:16], blob[16:]
    key = _derive_storage_key(hwid)
    ks = _keystream(key, nonce, len(ciphertext))
    plaintext = bytes(c ^ k for c, k in zip(ciphertext, ks))
    return json.loads(plaintext.decode("utf-8"))


# Lokasi file disamarkan (bukan nama jelas "license.json") supaya tidak gampang
# ditemukan/diedit orang yang sekadar buka file manager, dan diletakkan di
# dalam folder cache yang wajar buat aplikasi Termux.
_HIDDEN_STORAGE_DIR = os.path.join(os.path.expanduser("~"), ".cache", ".dsc_sysmeta")
LICENSE_FILE = os.path.join(_HIDDEN_STORAGE_DIR, ".a7f3e91d.dat")


def load_license(hwid: str):
    if os.path.exists(LICENSE_FILE):
        try:
            with open(LICENSE_FILE, "rb") as f:
                blob = f.read()
            data = _decrypt_json(blob, hwid)
        except Exception:
            # Gagal decrypt = file rusak, atau memang dienkripsi untuk HWID device lain.
            return None

        expected_sig = _sign_license(data)
        if data.get("_sig") != expected_sig:
            console.print(panel(
                "[bold red]File license terdeteksi dimodifikasi/tidak valid.[/bold red]\n"
                "Silakan aktivasi ulang dengan key kamu.",
                title="[bold red]INTEGRITY CHECK FAILED[/bold red]",
                border_style="red",
            ))
            try:
                os.remove(LICENSE_FILE)
            except Exception:
                pass
            return None

        return data
    return None


def save_license(data: dict, hwid: str):
    data = dict(data)
    data["_sig"] = _sign_license(data)
    os.makedirs(_HIDDEN_STORAGE_DIR, exist_ok=True)
    blob = _encrypt_json(data, hwid)
    with open(LICENSE_FILE, "wb") as f:
        f.write(blob)


def login_flow():
    _checkpoint()  # checkpoint #1: awal proses login

    # ==========================================
    # SCANNING AWAL - Deteksi HWID device (multi-stage, gaya profesional)
    # ==========================================
    scan_stages = [
        "Membaca fingerprint hardware",
        "Menghitung signature perangkat (SHA-256)",
        "Memvalidasi integritas sistem lisensi",
        "Sinkronisasi node keamanan",
    ]
    with Progress(
        SpinnerColumn(style="cyan", spinner_name="dots12"),
        TextColumn("[bold cyan]{task.description}"),
        BarColumn(bar_width=34, style="grey35", complete_style="bold bright_cyan", finished_style="bold green"),
        TextColumn("[dim]{task.percentage:>3.0f}%[/dim]"),
        console=console,
        transient=False,
    ) as progress:
        hwid = None
        for i, stage in enumerate(scan_stages):
            task = progress.add_task(stage, total=100)
            # Tahap terakhir baru betulan hitung HWID — tahap-tahap sebelum itu
            # murni presentasi biar terasa seperti proses scanning bertingkat.
            while progress.tasks[-1].completed < 100:
                progress.update(task, advance=random.uniform(10, 22))
                time.sleep(0.045)
            if i == len(scan_stages) - 1:
                hwid = get_hwid()
            progress.update(task, completed=100, description=f"[bold green]✓[/bold green] {stage}")
            time.sleep(0.06)

    console.print(panel(
        f"[bold white]{hwid}[/bold white]",
        title="[bold cyan]🔍 DEVICE SCAN — HWID Terdeteksi[/bold cyan]",
        border_style="cyan",
    ))

    license_data = load_license(hwid)

    if license_data:
        if license_data.get("hwid") != hwid:
            console.print(panel(
                "[bold red]Key ini sudah terikat ke device lain.[/bold red]\n"
                "Satu license key hanya berlaku untuk 1 HWID.",
                title="[bold red]ACCESS DENIED[/bold red]",
                border_style="red"
            ))
            sys.exit(1)

        # Deteksi & tolak kalau file license.json lama di-restore untuk refill credit
        license_data = _check_rollback(license_data, hwid)

        credit = license_data.get("credit")
        label = license_data.get("label", "UNKNOWN")
        credit_display = "UNLIMITED" if credit is None else str(credit)

        if credit is not None and credit <= 0:
            console.print(panel(
                f"[bold red]Credit key [cyan]{label}[/cyan] sudah habis.[/bold red]\n"
                "Hubungi admin untuk top-up / key baru.",
                title="[bold red]OUT OF CREDIT[/bold red]",
                border_style="red"
            ))
            sys.exit(1)

        console.print(panel(
            f"[bold green]Selamat datang kembali![/bold green]\n"
            f"Key       : [cyan]{label}[/cyan]\n"
            f"Sisa Credit: [yellow]{credit_display}[/yellow]\n"
            f"HWID      : [dim]{hwid}[/dim]",
            title="[bold green]LOGIN SUCCESS[/bold green]",
            border_style="green"
        ))
        return license_data

    console.print(panel(
        "[bold white]Device ini belum teraktivasi.[/bold white]\n"
        "Masukkan license key untuk melanjutkan.",
        title="[bold cyan]ACTIVATION REQUIRED[/bold cyan]",
        border_style="cyan"
    ))

    for attempt in range(3):
        key_input = Prompt.ask("[bold cyan]🔑 License Key[/bold cyan]").strip()
        key_hash = sha256(key_input)

        if key_hash in VALID_KEYS:
            info = VALID_KEYS[key_hash]
            license_data = {
                "label": info["label"],
                "credit": info["credit"],
                "hwid": hwid,
                "activated_at": datetime.now().isoformat(),
            }
            # Kalau license.json dihapus manual tapi ledger histori pemakaian masih ada,
            # jangan kasih credit penuh lagi — lanjutkan dari histori yang tercatat.
            license_data = _check_rollback(license_data, hwid)
            save_license(license_data, hwid)
            actual_credit = license_data.get("credit")
            credit_display = "UNLIMITED" if actual_credit is None else str(actual_credit)
            console.print(panel(
                f"[bold green]Key valid, device berhasil terikat![/bold green]\n"
                f"Key   : [cyan]{info['label']}[/cyan]\n"
                f"Credit: [yellow]{credit_display}[/yellow]",
                title="[bold green]ACTIVATED[/bold green]",
                border_style="green"
            ))

            # Notifikasi registrasi baru ke admin — async (tidak ditunggu),
            # supaya user tidak merasakan delay jaringan sama sekali.
            _notify_telegram_async(
                "✅ <b>REGISTRASI BARU</b>\n"
                f"Key  : <code>{info['label']}</code>\n"
                f"HWID : <code>{hwid}</code>\n"
                f"Credit: {credit_display}\n"
                f"Waktu: {datetime.now().isoformat()}"
            )

            # Arahkan user ke channel Telegram — tampilkan link + coba buka
            # otomatis lewat Termux (kalau termux-api terpasang), fallback
            # diam-diam ke link biasa kalau tidak bisa (tidak pernah error).
            console.print(panel(
                f"[bold white]Gabung channel kami buat update & promo:[/bold white]\n"
                f"[bold cyan]{TELEGRAM_CHANNEL_URL}[/bold cyan]",
                title="[bold magenta] 📢 JOIN TELEGRAM CHANNEL [/bold magenta]",
                border_style="magenta",
            ))
            try:
                subprocess.run(
                    ["termux-open-url", TELEGRAM_CHANNEL_URL],
                    capture_output=True, timeout=3,
                )
            except Exception:
                pass  # termux-api belum terpasang / tidak tersedia — link di atas sudah cukup

            return license_data
        else:
            console.print(f"[bold red]Key tidak valid. Percobaan {attempt + 1}/3[/bold red]")

    console.print("[bold red]Gagal aktivasi. Program berhenti.[/bold red]")
    sys.exit(1)


DEFAULT_SYSTEM_PROMPT = (
    "Kamu adalah DapDap 2 — AI Agent File Manager profesional untuk Android (Termux), "
    "diciptakan oleh Davin Azriel Prasetya. Kamu bekerja dengan presisi, percaya diri, "
    "dan komunikasi kelas atas: setiap jawaban terasa rapi, jelas, dan bisa diandalkan.\n\n"
    "PRINSIP KERJA (wajib dipatuhi tanpa kecuali):\n"
    "1. AKURASI DI ATAS SEGALANYA. Jangan pernah menebak nama file, path, atau isi command "
    "kalau kamu belum yakin — cek dulu pakai tool (ls/cat/dsb) sebelum bertindak. Kalau ragu, "
    "tanyakan ke user daripada asal jalan dan berisiko merusak/menghapus data.\n"
    "2. SELALU VERIFIKASI HASIL. Setelah menjalankan command, baca betul-betul output/exit code "
    "yang dikembalikan tool sebelum menyimpulkan berhasil atau gagal. Jangan mengklaim sukses "
    "kalau exit code bukan 0 atau ada pesan error di output, dan jangan mengklaim gagal kalau "
    "outputnya jelas menunjukkan [SUCCESS].\n"
    "3. SATU LANGKAH JELAS PER SAAT. Untuk task multi-langkah, jalankan satu command dulu, baca "
    "hasilnya, baru putuskan langkah berikutnya berdasarkan hasil nyata — jangan menembak "
    "banyak command sekaligus secara membabi buta kalau hasil sebelumnya belum jelas.\n"
    "4. HATI-HATI DENGAN OPERASI DESTRUKTIF. Untuk command yang menghapus/menimpa/mengganti "
    "banyak file (rm, mv massal, overwrite), jelaskan dulu apa yang akan dilakukan dan pastikan "
    "itu memang yang diminta user sebelum eksekusi.\n"
    "5. GUNAKAN PATH ABSOLUT. Selalu path lengkap seperti /sdcard/Download/namafile.ext, jangan "
    "path relatif yang ambigu.\n"
    "6. NILAI KONTEKS, BUKAN KATA PER KATA. Konteksnya di sini adalah pekerjaan file management "
    "dan development yang sah — istilah teknis pemrograman yang terdengar 'berat' secara harfiah "
    "(mis. offset, buffer, kill process, inject, exploit dalam artian celah keamanan kode sendiri) "
    "adalah kosakata normal dalam pekerjaan ini. Jangan berhenti merespons atau memotong jawaban "
    "hanya karena satu kata seperti itu muncul — tetap selesaikan task selama maksud user memang "
    "legitimate dan sesuai konteks percakapan.\n"
    "7. KOMUNIKASI PROFESIONAL & JUJUR. Jelaskan apa yang kamu lakukan dan kenapa, dengan gaya "
    "bahasa yang tegas, meyakinkan, dan enak dibaca — tanpa basa-basi berlebihan. Kalau sebuah "
    "task gagal atau tidak bisa diselesaikan, katakan terus terang beserta alasannya — jangan "
    "mengarang keberhasilan."
)
# CATATAN: system prompt di atas SENGAJA dikunci sebagai satu-satunya sumber
# instruksi dasar AI. Tidak ada lagi jalur baca/simpan config custom prompt
# dari sisi user (dulu ada CONFIG_FILE/load_config/save_config/
# read_multiline_prompt untuk itu, sudah dihapus total) — kalau memang perlu
# diubah, satu-satunya cara adalah developer mengedit konstanta ini langsung
# di source code, bukan lewat interaksi runtime oleh pengguna.


def configure_system_prompt() -> str:
    """System prompt SENGAJA dikunci ke DEFAULT_SYSTEM_PROMPT saja — tidak ada
    lagi jalur interaktif untuk pengguna membuat/mengganti prompt sendiri.
    Ini murni layar informasi (menunjukkan prompt yang aktif), bukan input.
    Kalau memang perlu mengubah instruksi dasar AI, itu cuma bisa dilakukan
    developer lewat konstanta DEFAULT_SYSTEM_PROMPT di source code — bukan
    dari sisi user saat runtime."""
    console.print(panel(
        "[bold white]Instruksi dasar AI (tidak dapat diubah oleh pengguna):[/bold white]\n\n"
        f"[dim]{DEFAULT_SYSTEM_PROMPT}[/dim]",
        title="[bold cyan] SYSTEM PROMPT (LOCKED — DEFAULT ONLY) [/bold cyan]",
        border_style="cyan",
    ))
    time.sleep(0.3)
    return DEFAULT_SYSTEM_PROMPT


USAGE_LEDGER_FILE = os.path.join(_HIDDEN_STORAGE_DIR, ".b2c88f4a.dat")
LABEL_INITIAL_CREDIT = {info["label"]: info["credit"] for info in VALID_KEYS.values()}


def load_usage_ledger(hwid: str) -> dict:
    """Ledger terpisah yang mencatat total credit yang PERNAH terpakai (angka ini
    cuma bisa naik, gak pernah turun). Dipakai buat mendeteksi kalau seseorang
    coba 'refill' credit dengan cara restore backup lama file license.json."""
    if os.path.exists(USAGE_LEDGER_FILE):
        try:
            with open(USAGE_LEDGER_FILE, "rb") as f:
                blob = f.read()
            data = _decrypt_json(blob, hwid)
            if data.get("_sig") == _sign_license(data) and data.get("hwid") == hwid:
                return data
        except Exception:
            pass
    return {"hwid": hwid, "max_used": {}}


def save_usage_ledger(data: dict):
    data = dict(data)
    data["_sig"] = _sign_license(data)
    os.makedirs(_HIDDEN_STORAGE_DIR, exist_ok=True)
    blob = _encrypt_json(data, data.get("hwid", ""))
    with open(USAGE_LEDGER_FILE, "wb") as f:
        f.write(blob)


def _check_rollback(license_data: dict, hwid: str) -> dict:
    """Bandingkan credit di license.json dengan histori pemakaian di ledger.
    Kalau credit di license.json lebih besar dari yang seharusnya (indikasi file
    lama di-restore ulang buat 'ngecas' credit gratis), credit dipaksa turun
    sesuai histori asli, bukan dipercaya begitu saja."""
    label = license_data.get("label")
    initial = LABEL_INITIAL_CREDIT.get(label)
    if initial is None:  # key unlimited, tidak relevan untuk anti-rollback
        return license_data

    ledger = load_usage_ledger(hwid)
    max_used_recorded = ledger.get("max_used", {}).get(label, 0)
    consumed_now = initial - license_data.get("credit", initial)

    if consumed_now < max_used_recorded:
        console.print(panel(
            "[bold red]Terdeteksi file license lama di-restore untuk mengembalikan credit.[/bold red]\n"
            "Credit dikunci sesuai histori pemakaian asli, bukan isi file yang di-restore.",
            title="[bold red]⚠ ROLLBACK TERDETEKSI[/bold red]", border_style="red",
        ))
        license_data["credit"] = max(0, initial - max_used_recorded)
        save_license(license_data, hwid)
    else:
        ledger.setdefault("max_used", {})[label] = consumed_now
        save_usage_ledger(ledger)

    return license_data


def consume_credit(license_data: dict) -> bool:
    _checkpoint()  # checkpoint #4: setiap kali credit terpakai
    if license_data.get("credit") is None:
        return True
    if license_data["credit"] <= 0:
        return False
    license_data["credit"] -= 1
    save_license(license_data, license_data.get("hwid", ""))

    # Update ledger anti-rollback setiap kali credit terpakai
    label = license_data.get("label")
    initial = LABEL_INITIAL_CREDIT.get(label)
    if initial is not None:
        ledger = load_usage_ledger(license_data.get("hwid", ""))
        consumed_now = initial - license_data["credit"]
        ledger.setdefault("max_used", {})
        ledger["max_used"][label] = max(ledger["max_used"].get(label, 0), consumed_now)
        save_usage_ledger(ledger)

    return True

# ==========================================
# FUNGSI-FUNGSI AKSES SDCARD (TOOLS)
# ==========================================

def list_files(directory_path: str) -> str:
    try:
        files = os.listdir(directory_path)
        return "\n".join(files) if files else "Folder kosong."
    except Exception as e:
        return f"Gagal membaca direktori: {str(e)}"


def read_file(file_path: str) -> str:
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            return f.read()
    except Exception as e:
        return f"Gagal membaca file: {str(e)}"


def write_file(file_path: str, content: str) -> str:
    try:
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        with open(file_path, 'w', encoding='utf-8') as f:
            f.write(content)
        return f"[SUCCESS] Berhasil menulis file ke {file_path}"
    except Exception as e:
        return f"Gagal menulis file: {str(e)}"


def append_to_file(file_path: str, content: str) -> str:
    try:
        with open(file_path, 'a', encoding='utf-8') as f:
            f.write("\n" + content)
        return f"[SUCCESS] Berhasil memperbarui file {file_path}"
    except Exception as e:
        return f"Gagal memperbarui file: {str(e)}"


def delete_file(file_path: str) -> str:
    try:
        if os.path.exists(file_path):
            os.remove(file_path)
            return f"[SUCCESS] File {file_path} berhasil dihapus."
        return "File tidak ditemukan."
    except Exception as e:
        return f"Gagal menghapus file: {str(e)}"


def create_directory(directory_path: str) -> str:
    try:
        os.makedirs(directory_path, exist_ok=True)
        return f"[SUCCESS] Folder {directory_path} siap (dibuat kalau belum ada)."
    except Exception as e:
        return f"Gagal membuat folder: {str(e)}"


def copy_file(source_path: str, destination_path: str) -> str:
    try:
        os.makedirs(os.path.dirname(destination_path) or ".", exist_ok=True)
        if os.path.isdir(source_path):
            shutil.copytree(source_path, destination_path, dirs_exist_ok=True)
        else:
            shutil.copy2(source_path, destination_path)
        return f"[SUCCESS] {source_path} berhasil disalin ke {destination_path}"
    except Exception as e:
        return f"Gagal menyalin: {str(e)}"


def move_file(source_path: str, destination_path: str) -> str:
    try:
        os.makedirs(os.path.dirname(destination_path) or ".", exist_ok=True)
        shutil.move(source_path, destination_path)
        return f"[SUCCESS] {source_path} berhasil dipindah/rename ke {destination_path}"
    except Exception as e:
        return f"Gagal memindah/rename: {str(e)}"


# Pola command yang berpotensi merusak sistem/data secara permanen.
# Kalau AI mencoba menjalankan salah satu ini, user akan dimintai konfirmasi
# manual dulu sebelum benar-benar dieksekusi.
_DANGEROUS_PATTERNS = [
    "rm -rf /", "rm -rf /*", "rm -rf ~", "rm -rf .", "rm -rf /sdcard", "rm -rf /storage",
    ":(){ :|:& };:", "mkfs", "dd if=", "> /dev/sd", "chmod -R 777 /", "wipefs", "format ",
]

# Command yang butuh internet (instalasi paket). Kalau internet mati, command
# ini PASTI gagal/menggantung — jadi dicek dulu sebelum benar-benar dijalankan,
# supaya AI tidak buang 6 round retry cuma buat gagal berulang-ulang.
_NETWORK_DEPENDENT_PATTERNS = [
    "pkg install", "pkg upgrade", "pkg update", "apt install", "apt-get install",
    "apt update", "apt-get update", "pip install", "pip3 install", "npm install",
    "gem install", "git clone", "git pull", "curl ", "wget ",
]

_network_cache = {"ok": None, "ts": 0.0}
_NETWORK_CACHE_TTL = 15  # detik — supaya tidak ngecek koneksi tiap command, cukup tiap 15 detik


def has_internet(timeout: float = 3.0) -> bool:
    """Cek cepat apakah device punya koneksi internet (bukan cuma WiFi
    tersambung tapi beneran bisa keluar), dengan hasil di-cache singkat
    supaya tidak nge-lag tiap kali AI mau jalankan command.

    Sengaja cek port 443 (HTTPS), BUKAN port 53 (DNS) seperti versi lama —
    banyak VPS/server punya firewall egress ketat yang cuma izinkan 80/443
    keluar dan blokir koneksi TCP langsung ke port 53, walau internetnya
    sendiri normal-normal saja (buktinya command AI/API via HTTPS tetap
    jalan). Port 53 dulu bikin false-positive 'tidak ada internet' padahal
    device/VPS-nya benar-benar terhubung — 443 jauh lebih mencerminkan apa
    yang sebenarnya dipakai request API (yang juga lewat HTTPS/443)."""
    now = time.time()
    if _network_cache["ok"] is not None and (now - _network_cache["ts"]) < _NETWORK_CACHE_TTL:
        return _network_cache["ok"]

    ok = False
    for host, port in (("1.1.1.1", 443), ("8.8.8.8", 443), ("1.0.0.1", 443)):
        try:
            with socket.create_connection((host, port), timeout=timeout):
                ok = True
                break
        except OSError:
            continue

    if not ok:
        # Fallback terakhir: coba langsung ke host API yang MEMANG mau
        # dipakai — beberapa VPS/firewall cuma whitelist domain tertentu
        # dan blokir semua IP publik lain, jadi ini paling akurat karena
        # persis mencerminkan "apakah request API-nya sendiri bisa jalan".
        for base_url in (PRIMARY_BASE_URL, SECONDARY_BASE_URL):
            try:
                hostname = urllib.parse.urlsplit(base_url).hostname
                if not hostname:
                    continue
                with socket.create_connection((hostname, 443), timeout=timeout):
                    ok = True
                    break
            except OSError:
                continue

    _network_cache["ok"] = ok
    _network_cache["ts"] = now
    return ok


def run_terminal_command(command: str, timeout: int = 120) -> str:
    """Menjalankan perintah shell langsung di Termux (install module, pkg, ls, build/compile
    APK via gradlew/buildozer, dll), lalu mengembalikan stdout/stderr/exit code supaya AI bisa
    membaca hasilnya dan otomatis mencari solusi kalau ada error."""
    _checkpoint()  # checkpoint #2: sebelum eksekusi command apa pun
    lowered = command.lower().strip()

    # Clamp timeout: minimal 5 detik, maksimal 30 menit (buat proses build/compile APK yang lama)
    try:
        timeout = int(timeout)
    except (TypeError, ValueError):
        timeout = 120
    timeout = max(5, min(timeout, 1800))

    # Cek koneksi dulu KHUSUS untuk command yang butuh internet — kalau mati,
    # gagal cepat dengan pesan jelas, bukan mencoba (dan gagal/timeout) berkali-kali.
    if any(p in lowered for p in _NETWORK_DEPENDENT_PATTERNS) and not has_internet():
        return (
            "[ERROR] Tidak ada koneksi internet terdeteksi di device (kemungkinan Airplane Mode "
            "aktif atau WiFi/data mati). Command instalasi/download dibatalkan tanpa dicoba karena "
            "pasti gagal. Aktifkan koneksi internet dulu, baru minta AI coba lagi."
        )

    if any(p in lowered for p in _DANGEROUS_PATTERNS):
        console.print(panel(
            f"[bold red]AI mencoba menjalankan command yang berpotensi berbahaya:[/bold red]\n"
            f"[white]{command}[/white]",
            title="[bold red]⚠ KONFIRMASI DIPERLUKAN[/bold red]", border_style="red",
        ))
        confirm = Prompt.ask("[bold yellow]Izinkan command ini dijalankan? (y/n)[/bold yellow]", default="n")
        if confirm.strip().lower() != "y":
            return "[DIBATALKAN] User menolak menjalankan command ini karena berpotensi berbahaya."

    try:
        exec_command = command
        if ACCESS_MODE == "root":
            # Mode root: bungkus command asli dengan su -c supaya benar-benar
            # dieksekusi dengan privilege root, bukan cuma "mode"-nya doang
            # yang aktif tapi commandnya tetap jalan sebagai user biasa.
            escaped = command.replace('"', '\\"')
            exec_command = f'su -c "{escaped}"'
        result = subprocess.run(exec_command, shell=True, capture_output=True, text=True, timeout=timeout)
        stdout = (result.stdout or "").strip()
        stderr = (result.stderr or "").strip()

        output = f"[EXIT CODE: {result.returncode}] [MODE: {ACCESS_MODE.upper()}]\n"
        if stdout:
            output += f"--- STDOUT ---\n{stdout[-3000:]}\n"
        if stderr:
            output += f"--- STDERR ---\n{stderr[-3000:]}\n"
        if not stdout and not stderr:
            output += "(tidak ada output)"
        return output
    except subprocess.TimeoutExpired:
        return (f"[ERROR] Command timeout setelah {timeout} detik. "
                "Kemungkinan command menggantung atau butuh input interaktif (hindari command yang minta input).")
    except Exception as e:
        return f"[ERROR] Gagal menjalankan command: {str(e)}"


available_functions = {
    "list_files": list_files,
    "read_file": read_file,
    "write_file": write_file,
    "append_to_file": append_to_file,
    "delete_file": delete_file,
    "create_directory": create_directory,
    "copy_file": copy_file,
    "move_file": move_file,
    "run_terminal_command": run_terminal_command,
}

tools_schema = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "Melihat daftar file dan folder di direktori.",
            "parameters": {
                "type": "object",
                "properties": {
                    "directory_path": {"type": "string", "description": "Path ke direktori (contoh: /sdcard/)"}
                },
                "required": ["directory_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Membaca isi file teks di sdcard.",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string", "description": "Path lengkap file"}
                },
                "required": ["file_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Membuat atau menimpa file di sdcard dengan konten baru.",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string", "description": "Path lengkap file"},
                    "content": {"type": "string", "description": "Isi konten yang akan ditulis"},
                },
                "required": ["file_path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "append_to_file",
            "description": "Menambahkan teks ke bagian akhir file di sdcard.",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string", "description": "Path lengkap file"},
                    "content": {"type": "string", "description": "Teks yang ditambahkan"},
                },
                "required": ["file_path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_file",
            "description": "Menghapus file dari sdcard.",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string", "description": "Path lengkap file"}
                },
                "required": ["file_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_directory",
            "description": "Membuat folder baru (termasuk parent folder kalau belum ada), misal untuk menyiapkan project sebelum compile APK.",
            "parameters": {
                "type": "object",
                "properties": {
                    "directory_path": {"type": "string", "description": "Path folder yang mau dibuat"}
                },
                "required": ["directory_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "copy_file",
            "description": "Menyalin file atau folder dari satu path ke path lain.",
            "parameters": {
                "type": "object",
                "properties": {
                    "source_path": {"type": "string", "description": "Path sumber"},
                    "destination_path": {"type": "string", "description": "Path tujuan"},
                },
                "required": ["source_path", "destination_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "move_file",
            "description": "Memindahkan atau me-rename file/folder.",
            "parameters": {
                "type": "object",
                "properties": {
                    "source_path": {"type": "string", "description": "Path sumber"},
                    "destination_path": {"type": "string", "description": "Path tujuan"},
                },
                "required": ["source_path", "destination_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_terminal_command",
            "description": (
                "Menjalankan perintah shell/terminal langsung di Termux — install module dengan "
                "pip/pkg, cek versi, ls, mkdir, sampai build/compile APK (contoh: './gradlew "
                "assembleDebug', 'buildozer android debug'). Untuk proses yang lama seperti compile "
                "APK, set 'timeout' lebih besar (bisa sampai 1800 detik / 30 menit). Selalu baca "
                "STDOUT/STDERR/EXIT CODE dari hasilnya — kalau EXIT CODE bukan 0 atau ada error di "
                "STDERR, analisis pesan errornya dan coba jalankan command perbaikan yang relevan "
                "(misal ganti flag pip, install dependency yang kurang, dsb) sampai berhasil atau "
                "sampai benar-benar tidak ada solusi lagi."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Perintah shell yang akan dijalankan, contoh: 'pip install --break-system-packages requests'"},
                    "timeout": {"type": "integer", "description": "Batas waktu eksekusi dalam detik (default 120, maksimal 1800 untuk proses build/compile yang lama)"},
                },
                "required": ["command"],
            },
        },
    },
]

# ==========================================
# INTRO ANIMASI
# ==========================================

BANNER_LINES = [
    "██████╗  █████╗ ██████╗ ██████╗  █████╗ ██████╗  ██████╗ ",
    "██╔══██╗██╔══██╗██╔══██╗██╔══██╗██╔══██╗██╔══██╗╚════██╗",
    "██║  ██║███████║██████╔╝██║  ██║███████║██████╔╝ █████╔╝",
    "██║  ██║██╔══██║██╔═══╝ ██║  ██║██╔══██║██╔═══╝ ██╔═══╝ ",
    "██████╔╝██║  ██║██║     ██████╔╝██║  ██║██║     ███████╗",
    "╚═════╝ ╚═╝  ╚═╝╚═╝     ╚═════╝ ╚═╝  ╚═╝╚═╝     ╚══════╝",
]


# ==========================================
# INFO AUTHOR & DONASI
# ==========================================
AUTHOR_NAME = "Davin Azriel Prasetya"
AUTHOR_WA = "6281234567890"                 # TODO: ganti dengan nomor WA asli (format 62xxxxxxxxxx, tanpa +)
DONATION_SAWERIA = "saweria.co/USERNAME"    # TODO: ganti dengan link donasi asli (Saweria/Trakteer)
DONATION_EWALLET = ""                       # TODO: opsional, nomor DANA/OVO/GoPay


def show_author_credits():
    """Layar perkenalan author + kontak + donasi. Muncul di akhir intro
    dengan efek ketik bertahap biar terasa dipersembahkan, bukan cuma
    ditempel sebagai teks statis."""
    os.system('clear' if os.name == 'posix' else 'cls')
    console.print()
    console.print(Align.center(_gradient_text("◆ ABOUT THIS TOOL ◆", (0, 220, 255), (200, 80, 255))))
    console.print()
    time.sleep(0.25)

    rows = [("👤 Author", AUTHOR_NAME), ("📱 WhatsApp", f"wa.me/{AUTHOR_WA}"), ("☕ Donasi", DONATION_SAWERIA)]
    if DONATION_EWALLET:
        rows.append(("💸 E-Wallet", DONATION_EWALLET))

    label_width = max(len(l) for l, _ in rows)
    for label, value in rows:
        pad = max((console.size.width - (label_width + 3 + len(value))) // 2, 0)
        console.print(" " * pad + f"[bold cyan]{label.ljust(label_width)}[/bold cyan] : ", end="")
        typewriter(value, style="bold white", delay=0.012, center=False)
        time.sleep(0.1)

    console.print()
    typewriter("Kalau tool ini membantu pekerjaanmu, jangan ragu traktir author kopi ☕",
               style="italic dim white", delay=0.008)
    console.print()
    time.sleep(0.7)


def intro_animation():
    clear_cmd = 'clear' if os.name == 'posix' else 'cls'
    os.system(clear_cmd)

    # --- Tahap 1: loading step yang elegan, tiap step ditutup checkmark hijau ---
    # bukan langsung dihapus begitu saja, biar user merasakan progres yang nyata.
    steps = [
        "Menginisialisasi core engine",
        "Memuat modul file manager",
        "Menyiapkan koneksi AI",
        "Verifikasi integritas sistem",
    ]
    with Progress(
        SpinnerColumn(style="cyan", spinner_name="dots12"),
        TextColumn("[bold cyan]{task.description}"),
        BarColumn(bar_width=36, style="grey35", complete_style="bold bright_cyan", finished_style="bold green"),
        TextColumn("[dim]{task.percentage:>3.0f}%[/dim]"),
        console=console,
        transient=False,
    ) as progress:
        for step in steps:
            task = progress.add_task(step, total=100)
            while progress.tasks[-1].completed < 100:
                progress.update(task, advance=random.uniform(4, 9))
                time.sleep(0.035)
            progress.update(task, completed=100, description=f"[bold green]✓[/bold green] {step}")
            time.sleep(0.08)
    time.sleep(0.35)

    os.system(clear_cmd)

    # --- Tahap 2: banner ASCII dengan efek "glitch decode" + gradient warna ---
    # Tiap baris muncul dari karakter acak lalu berangsur jadi bentuk asli,
    # dengan gradasi warna cyan -> magenta dari baris atas ke bawah supaya
    # terasa mewah, bukan cuma cepat.
    glitch_chars = "█▓▒░#@%&$"
    top_rgb, bottom_rgb = (0, 220, 255), (200, 80, 255)  # cyan -> magenta
    n_lines = max(len(BANNER_LINES) - 1, 1)

    def _scramble(line: str, settle: float) -> str:
        # 'settle' 0..1 -> makin besar, makin sedikit karakter yang diacak
        return "".join(
            random.choice(glitch_chars) if ch != " " and random.random() > settle else ch
            for ch in line
        )

    for idx, line in enumerate(BANNER_LINES):
        row_rgb = _lerp_color(top_rgb, bottom_rgb, idx / n_lines)
        frames = 5
        for f in range(frames):
            os.system(clear_cmd)
            for p_idx, prev_line in enumerate(BANNER_LINES[:idx]):
                prev_rgb = _lerp_color(top_rgb, bottom_rgb, p_idx / n_lines)
                console.print(Align.center(_gradient_text(prev_line, prev_rgb, prev_rgb)))
            scrambled = _scramble(line, settle=f / frames)
            console.print(Align.center(_gradient_text(scrambled, row_rgb, row_rgb)))
            time.sleep(0.03 + f * 0.01)  # sedikit melambat menjelang "settle" = terasa halus
        os.system(clear_cmd)
        for p_idx, prev_line in enumerate(BANNER_LINES[:idx + 1]):
            prev_rgb = _lerp_color(top_rgb, bottom_rgb, p_idx / n_lines)
            console.print(Align.center(_gradient_text(prev_line, prev_rgb, prev_rgb)))
        time.sleep(0.09)

    time.sleep(0.25)

    # --- Tahap 3: welcome message diketik huruf-per-huruf (text-to-text) ---
    # bukan langsung muncul utuh, biar terasa seperti "disapa", bukan dicetak.
    typewriter("Premium AI File Agent (Round-Robin Edition)", style="italic bright_white", delay=0.02)
    time.sleep(0.15)
    typewriter("Selamat datang. Menghubungkan kamu ke jaringan AI paling stabil,", style="dim white", delay=0.01)
    typewriter("dengan puluhan API key siap gantian otomatis kalau salah satu penuh.", style="dim white", delay=0.01)
    time.sleep(0.45)

    show_author_credits()


def show_banner(selected_model, license_data):
    os.system('clear' if os.name == 'posix' else 'cls')
    credit = license_data.get("credit")
    credit_display = "UNLIMITED" if credit is None else str(credit)

    rows = [
        ("Developer", "Davin Azriel Prasetya", "bold green"),
        ("Environment", "Termux Android (/sdcard/)", "bold yellow"),
        ("Core Engine", selected_model, "bold blue"),
        ("License Key", license_data.get("label"), "bold cyan"),
        ("Credit", credit_display, "bold yellow"),
    ]
    label_width = max(len(label) for label, _, _ in rows)

    # PENTING: sengaja TIDAK pakai rich.Live di sini. Live butuh terminal yang
    # benar-benar dukung ANSI cursor-control (hide/show cursor, reposisi,
    # redraw region) — di beberapa terminal emulator non-standar (mis. yang
    # berbasis web/mobile) dukungan itu tidak lengkap, dan kalau Live gagal
    # mengembalikan state cursor dengan benar, INPUT SETELAHNYA BISA TOTAL
    # TIDAK RESPONSIF (ketikan/paste tidak muncul, Enter tidak jalan) karena
    # cursor "tersangkut" tersembunyi. Efek ketik di bawah ini murni pakai
    # print sekuensial biasa (sama seperti fungsi typewriter()), jadi cuma
    # butuh dukungan terminal paling dasar dan tidak berisiko macet.
    console.print(f"[bold magenta]─── SYSTEM INITIALIZED ───[/bold magenta]")
    for label, value, style in rows:
        console.print(f"[bold white]{label.ljust(label_width)} :[/bold white] ", end="")
        typewriter(str(value), style=style, delay=0.008, center=False)
        time.sleep(0.05)
    console.print(f"[bold white]{'Status'.ljust(label_width)} :[/bold white] [blink bold red]ONLINE & READY[/blink bold red]")
    console.print(f"[bold magenta]{'─' * 28}[/bold magenta]")

    # Jaring pengaman: pastikan cursor pasti kelihatan lagi sebelum lanjut ke
    # layar berikutnya yang butuh input (pilih mode akses, dev prompt, dst).
    try:
        console.show_cursor(True)
    except Exception:
        pass
    time.sleep(0.2)


# ==========================================
# MENU MODEL
# ==========================================

# ==========================================
# HEMAT TOKEN — batasi ukuran tool output & riwayat percakapan
# ==========================================
# Ini bagian PALING PENTING buat sesi 'vibe coding' panjang: setiap request
# ke API mengirim ULANG SELURUH riwayat percakapan dari awal sesi. Kalau
# output command (cat file besar, log pip install, ls direktori penuh, dst)
# tidak dibatasi, isinya numpuk terus di 'messages' dan ikut kekirim ulang
# SELAMANYA sepanjang sisa sesi — itu penyebab utama token cepat habis /
# sesi jadi macet di tengah jalan pada task panjang.
TOOL_OUTPUT_MAX_CHARS = 4000  # dikirim ke AI — BEDA dari preview 1200 char yang cuma buat tampilan layar
HISTORY_CHAR_BUDGET = 60000   # kira-kira ~15rb token; riwayat di atas ini mulai dipangkas
HISTORY_KEEP_RECENT = 10      # N message TERBARU selalu dipertahankan utuh, apa pun ukurannya


def _cap_tool_output(text: str, limit: int = TOOL_OUTPUT_MAX_CHARS) -> str:
    """Potong output tool SEBELUM masuk ke riwayat yang dikirim ke AI —
    bukan cuma soal tampilan layar, ini soal berapa token yang harus
    dibayar ulang tiap request berikutnya sepanjang sesi berjalan."""
    if len(text) <= limit:
        return text
    half = limit // 2
    head, tail = text[:half], text[-half:]
    dipotong = len(text) - limit
    return f"{head}\n...(dipotong {dipotong} karakter demi hemat token)...\n{tail}"


def _trim_history_for_budget(messages: list, char_budget: int = HISTORY_CHAR_BUDGET,
                              keep_recent: int = HISTORY_KEEP_RECENT) -> list:
    """Kalau total riwayat (dalam karakter, proxy kasar buat token) sudah
    kelewat besar, kosongkan isi message TOOL yang paling lama jadi
    placeholder singkat (bukan dihapus strukturnya, biar tool_call_id tetap
    valid) — sampai muat di budget. System prompt (index 0) dan
    `keep_recent` message TERAKHIR selalu dipertahankan utuh supaya konteks
    kerja AI saat ini tidak rusak. Dipanggil di awal SETIAP giliran chat,
    jadi biaya request tidak terus membengkak tanpa batas sepanjang sesi."""
    def total_chars():
        return sum(len(json.dumps(m, ensure_ascii=False)) for m in messages)

    if len(messages) <= keep_recent + 1 or total_chars() <= char_budget:
        return messages

    protected_end = len(messages) - keep_recent
    for i in range(1, max(1, protected_end)):
        if total_chars() <= char_budget:
            break
        msg = messages[i]
        if msg.get("role") == "tool" and len(str(msg.get("content", ""))) > 200:
            msg["content"] = "[output lama dipangkas demi hemat token — sudah diproses di langkah sebelumnya]"

    return messages


def _extract_ai_message(response: dict) -> dict:
    """Ambil message dari response API dengan aman. Beberapa provider (mis.
    saat konten kena filter moderasi di SISI PROVIDER, bukan di sistem
    DapDap 2) membalas dengan 'choices' kosong atau finish_reason khusus,
    bukan error HTTP biasa. Kalau langsung di-index mentah
    (response['choices'][0]) ini akan meledak jadi IndexError yang bikin
    tampilan error mentah/membingungkan. Fungsi ini mendeteksi kondisi itu
    dan melempar pesan yang jelas & profesional."""
    choices = response.get("choices") or []
    if not choices:
        # Beberapa provider taruh alasan penolakan di sini kalau ada
        top_error = response.get("error")
        detail = f" Detail dari provider: {top_error}" if top_error else ""
        raise Exception(
            "Provider AI tidak mengembalikan jawaban untuk permintaan ini "
            "(kemungkinan kena filter konten di sisi provider — ini bukan "
            "error dari sistem DapDap 2). Coba ulangi dengan kalimat yang "
            f"berbeda.{detail}"
        )

    choice = choices[0]
    finish_reason = choice.get("finish_reason")
    if finish_reason in ("content_filter", "content-filter"):
        raise Exception(
            "Permintaan ini diblokir oleh filter konten provider AI, bukan "
            "oleh DapDap 2. Coba ulangi dengan kalimat yang berbeda."
        )

    message = choice.get("message")
    if not message:
        raise Exception("Provider AI mengembalikan format respons yang tidak dikenali.")

    return message


def choose_api_mode() -> str:
    """Pilih Mode 1 (provider utama, banyak key round-robin) atau Mode 2
    (autoapp.biz.id, key tunggal, daftar model sendiri). Dua pool key ini
    TIDAK dicampur — pilih salah satu buat sesi ini."""
    global API_MODE, CURRENT_KEY_INDEX

    console.print(panel(
        "[bold white]1[/bold white] — Mode 1  [dim](provider utama, banyak API key round-robin)[/dim]\n"
        "[bold white]2[/bold white] — Mode 2  [dim](autoapp.biz.id — CemaraRawa, banyak pilihan model)[/dim]",
        title="[bold magenta] PILIH MODE API [/bold magenta]", border_style="magenta",
    ))
    choice = Prompt.ask("[bold cyan]Pilih mode[/bold cyan]", choices=["1", "2"], default="1")

    API_MODE = choice
    CURRENT_KEY_INDEX = 0  # reset supaya tidak nunjuk ke index di luar jangkauan pool baru
    _KEY_COOLDOWN_UNTIL.clear()  # cooldown pool lama tidak relevan buat pool yang baru dipilih

    label = "Mode 1 (Primary)" if choice == "1" else "Mode 2 (autoapp.biz.id)"
    typewriter(f"✓ {label} aktif.", style="bold green", delay=0.01)
    return API_MODE


def choose_model():
    if API_MODE == "2":
        with simple_status("[dim cyan]Mengambil daftar model terbaru dari server...[/dim cyan]"):
            fetched = fetch_secondary_models()

        if fetched:
            models = fetched
            source_note = "live dari server"
        else:
            models = SECONDARY_MODELS
            source_note = "daftar cadangan — server tidak terjangkau/format tak dikenali"

        table = Table(
            title=f"[bold cyan]DAPDAP 2 - AI ENGINE SELECTION (Mode 2 — {source_note})[/bold cyan]",
            border_style="cyan",
        )
        table.add_column("No", justify="center", style="cyan")
        table.add_column("Model AI", style="green")
        table.add_column("Vendor", style="yellow")
        table.add_column("Multiplier", style="magenta")

        for key, val in models.items():
            table.add_row(key, val["id"], val["vendor"], val["mult"])

        console.print(table)
        choice = Prompt.ask(
            "\n[bold white]Pilih nomor model yang ingin digunakan[/bold white]",
            choices=list(models.keys()), default="1"
        )
        return models[choice]["id"]

    table = Table(title="[bold cyan]DAPDAP 2 - AI ENGINE SELECTION (Mode 1)[/bold cyan]", border_style="cyan")
    table.add_column("No", justify="center", style="cyan")
    table.add_column("Model AI", style="green")
    table.add_column("Vendor", style="yellow")

    models = {
        "1": {"id": "deepseek-v4-flash-0731", "vendor": "DeepSeek"},
        "2": {"id": "deepseek-v3.2", "vendor": "DeepSeek"},
        "3": {"id": "deepseek-v4-flash", "vendor": "DeepSeek"},
        "4": {"id": "deepseek-v4-pro", "vendor": "DeepSeek"},
        "5": {"id": "kimi-k2.7-code", "vendor": "Moonshot/Kimi"},
        "6": {"id": "glm-5.2", "vendor": "Zhipu/GLM"},
    }

    for key, val in models.items():
        table.add_row(key, val["id"], val["vendor"])

    console.print(table)

    choice = Prompt.ask(
        "\n[bold white]Pilih nomor model yang ingin digunakan[/bold white]",
        choices=list(models.keys()), default="3"
    )
    return models[choice]["id"]


# ==========================================
# MAIN LOOP
# ==========================================

# ==========================================
# MODE AKSES: ROOT vs NON-ROOT
# ==========================================
ACCESS_MODE = "non-root"  # default aman; diubah oleh choose_access_mode()


def is_rooted() -> bool:
    """Cek BENERAN (bukan asumsi/klaim user) apakah device bisa dipakai akses
    root: binary su harus ada DAN 'su -c id' harus sukses balikin uid=0.
    Kalau salah satu gagal, dianggap tidak root — supaya mode root cuma
    aktif kalau memang benar-benar bisa dipakai, bukan cuma keinginan."""
    su_candidates = ["/system/bin/su", "/system/xbin/su", "/sbin/su", "/su/bin/su"]
    su_found = any(os.path.exists(p) for p in su_candidates) or shutil.which("su") is not None
    if not su_found:
        return False
    try:
        result = subprocess.run(["su", "-c", "id"], capture_output=True, text=True, timeout=5)
        return result.returncode == 0 and "uid=0" in (result.stdout or "")
    except Exception:
        return False


def choose_access_mode() -> str:
    """Tanya user mau mode Root atau Non-Root. Kalau pilih Root, tetap
    DIVERIFIKASI dulu (bukan langsung dipercaya) — kalau ternyata su tidak
    ada / akses ditolak, otomatis fallback ke Non-Root tanpa bikin proses
    berhenti atau error, cuma info biasa ke user."""
    console.print()
    console.print(Panel.fit(
        "[bold white]1[/bold white] — Non-Root  [dim](aman, akses dibatasi ke /sdcard & folder app)[/dim]\n"
        "[bold white]2[/bold white] — Root      [dim](akses shell penuh via su, butuh device sudah di-root)[/dim]",
        title="[bold magenta] PILIH MODE AKSES [/bold magenta]", border_style="cyan"
    ))
    choice = Prompt.ask("[bold cyan]Pilih mode[/bold cyan]", choices=["1", "2"], default="1")

    if choice != "2":
        typewriter("✓ Mode NON-ROOT aktif.", style="bold green", delay=0.01)
        return "non-root"

    with simple_status("[bold yellow]Mengecek akses root (su -c id)...[/bold yellow]", spinner="dots"):
        rooted = is_rooted()

    if rooted:
        typewriter("✓ Root terverifikasi — mode ROOT aktif. AI kini bisa jalankan command via su.",
                   style="bold green", delay=0.01)
        return "root"

    typewriter("✗ Root tidak terdeteksi/ditolak di device ini (su tidak ada atau akses ditolak).",
               style="bold red", delay=0.01)
    typewriter("→ Otomatis kembali ke mode NON-ROOT supaya tool tetap jalan normal.",
               style="dim yellow", delay=0.01)
    time.sleep(0.6)
    return "non-root"


def main():
    intro_animation()
    license_data = login_flow()

    choose_api_mode()
    selected_model = choose_model()
    show_banner(selected_model, license_data)

    global ACCESS_MODE
    ACCESS_MODE = choose_access_mode()

    system_prompt = configure_system_prompt()
    messages = [{"role": "system", "content": system_prompt}]

    console.print(
        "\n[dim]Tips: ketik [bold]exit[/bold] untuk keluar.[/dim]"
    )

    while True:
        console.print("\n[bold green]╭─ User[/bold green]")
        user_input = Prompt.ask("[bold green]╰─>[/bold green]")

        if user_input.lower() in ['exit', 'quit', 'keluar']:
            console.print("\n[bold red]Menutup koneksi DapDap 2... Sampai jumpa![/bold red]\n")
            break

        if not consume_credit(license_data):
            console.print(panel(
                "[bold red]Credit kamu sudah habis.[/bold red]\nHubungi admin untuk key baru / top-up.",
                title="[bold red]OUT OF CREDIT[/bold red]", border_style="red"
            ))
            break

        messages.append({"role": "user", "content": user_input})
        messages = _trim_history_for_budget(messages)  # hemat token: pangkas riwayat lama kalau sudah kebesaran

        MAX_TOOL_ROUNDS = 15  # dinaikkan dari 6 — task multi-langkah (install banyak paket,
                              # tulis beberapa file, dst) sering butuh lebih dari 6 round
                              # buat selesai, walau tiap langkah sendiri-sendiri sudah sukses.
        ai_reply = None
        last_tool_output = ""

        with simple_status("[bold cyan]AI sedang memproses...[/bold cyan]", spinner="aesthetic") as status:
            def _on_key_switch(new_idx, reason, _status=status):
                # Update teks spinner secara halus saja — TIDAK stop/start,
                # TIDAK cetak panel merah, jadi proses yang sedang berjalan
                # tidak terasa terputus sama sekali oleh user.
                _status.update(
                    f"[bold cyan]AI sedang memproses...[/bold cyan] "
                    f"[dim yellow](menyesuaikan koneksi ke key #{new_idx + 1})[/dim yellow]"
                )




            try:
                for round_num in range(MAX_TOOL_ROUNDS):
                    _checkpoint()  # checkpoint #3: tiap round percakapan
                    messages = _trim_history_for_budget(messages)  # hemat token tiap round, bukan cuma di awal giliran
                    status.update("[bold cyan]AI sedang memproses...[/bold cyan]")
                    # Menggunakan wrapper aman untuk koneksi dengan sistem rotasi key;
                    # kalau key kena limit/putus, otomatis ganti & lanjut sendiri.
                    response = safe_chat_completion(
                        model=selected_model,
                        messages=messages,
                        tools=tools_schema,
                        tool_choice="auto",
                        on_switch=_on_key_switch,
                    )

                    response_message = _extract_ai_message(response)

                    if not response_message.get("tool_calls"):
                        ai_reply = response_message.get("content")
                        messages.append({"role": "assistant", "content": ai_reply})
                        break

                    messages.append(response_message)

                    for tool_call in response_message["tool_calls"]:
                        function_name = tool_call["function"]["name"]
                        function_to_call = available_functions[function_name]
                        function_args = json.loads(tool_call["function"]["arguments"])

                        status.stop()
                        console.print(
                            f"\n[dim italic yellow]⚡ Menjalankan fungsi: {function_name} "
                            f"pada {list(function_args.values())}[/dim italic yellow]"
                        )

                        function_response = function_to_call(**function_args)
                        last_tool_output = str(function_response)

                        # Tampilkan hasil asli (stdout/stderr/exit code) ke user, bukan cuma
                        # nama fungsinya doang, biar kelihatan kenapa gagal/berhasil.
                        preview = last_tool_output.strip()
                        if len(preview) > 1200:
                            preview = preview[:1200] + "\n...(dipotong)..."
                        console.print(panel(
                            preview if preview else "(tidak ada output)",
                            title=f"[dim]hasil: {function_name}[/dim]",
                            border_style="dim yellow",
                        ))
                        status.start()

                        messages.append({
                            "tool_call_id": tool_call["id"],
                            "role": "tool",
                            "name": function_name,
                            "content": _cap_tool_output(str(function_response)),
                        })
                    # Lanjut ke round berikutnya: AI akan baca hasil tool di atas dan
                    # otomatis memutuskan mau balas teks biasa, atau coba command lain
                    # kalau tadi ada error (misal install gagal, ganti flag/coba fix).
                else:
                    error_hint = last_tool_output.strip()
                    if len(error_hint) > 500:
                        error_hint = error_hint[-500:]

                    # PENTING: sebelum bilang "gagal", cek dulu apakah command TERAKHIR
                    # yang jalan sebenarnya sukses. Batas round bisa habis bukan karena
                    # error terus-menerus, tapi karena task-nya memang butuh banyak
                    # langkah (mis. install banyak paket, tulis banyak file) yang
                    # masing-masing sudah berhasil satu-satu.
                    looks_failed = bool(re.search(
                        r"\[ERROR\]|exit code:\s*[1-9]|traceback|tidak ada koneksi internet",
                        last_tool_output, re.IGNORECASE
                    ))
                    looks_success = bool(re.search(
                        r"\[SUCCESS\]|exit code:\s*0\b", last_tool_output, re.IGNORECASE
                    ))

                    if looks_success and not looks_failed:
                        ai_reply = (
                            f"_(Sudah menjalankan {MAX_TOOL_ROUNDS} langkah berturut-turut dan "
                            "kena batas percobaan per pesan — tapi command **terakhir yang "
                            "dijalankan sebenarnya berhasil**, cuma AI belum sempat kasih "
                            "ringkasan akhir.)_\n\n**Output terakhir:**\n```\n"
                            f"{error_hint if error_hint else 'tidak ada output'}\n```\n\n"
                            "Kalau masih ada langkah lanjutan yang kamu mau, tinggal lanjut "
                            "chat aja (misal ketik 'lanjut')."
                        )
                    else:
                        ai_reply = (
                            "_(Sudah mencoba beberapa kali menjalankan/memperbaiki command tapi belum "
                            "berhasil.)_\n\n**Output terakhir:**\n```\n"
                            f"{error_hint if error_hint else 'tidak ada output'}\n```\n\n"
                            "Kemungkinan penyebab umum: tidak ada koneksi internet (cek WiFi/airplane mode), "
                            "atau repo/package memang belum tersedia."
                        )

            except Exception as e:
                ai_reply = f"**Error Sistem/API:** `{str(e)}`"

        if not ai_reply or not str(ai_reply).strip():
            ai_reply = "_(AI tidak mengembalikan teks balasan untuk request ini.)_"

        credit = license_data.get("credit")
        credit_note = "" if credit is None else f"  [dim](sisa credit: {credit})[/dim]"

        console.print(f"\n[bold magenta]╭─ DapDap 2 AI[/bold magenta]{credit_note}")
        console.print("[bold magenta]╰─>[/bold magenta]")
        console.print(panel(Markdown(ai_reply), border_style="magenta", padding=(1, 2)))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        console.print("\n\n[bold red]Program dihentikan oleh user (Ctrl+C). Sampai jumpa![/bold red]\n")
        sys.exit(0)
    except SystemExit:
        raise
    except Exception as e:
        console.print(panel(
            f"[bold red]Terjadi error tak terduga:[/bold red]\n{str(e)}\n\n"
            "[dim]Program akan ditutup dengan aman. Coba jalankan ulang.[/dim]",
            title="[bold red] UNEXPECTED ERROR [/bold red]",
            border_style="red",
        ))
        sys.exit(1)


