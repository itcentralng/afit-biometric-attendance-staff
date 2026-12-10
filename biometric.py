# SPDX-FileCopyrightText: 2021 ladyada for Adafruit Industries
# SPDX-License-Identifier: MIT

import requests
import shutil
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

import threading

import time
import adafruit_fingerprint


# If using with Linux/Raspberry Pi and hardware UART:
import serial
uart = serial.Serial("/dev/ttyS0", baudrate=57600, timeout=1)

finger = adafruit_fingerprint.Adafruit_Fingerprint(uart)

from config import API_URL

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
FINGERPRINT_SYNC_INTERVAL_SECONDS = 300
_last_fingerprint_sync = time.monotonic()


def getserial():
        # Extract serial from cpuinfo file
        cpuserial = "0000000000000000"
        try:
            f = open('/proc/cpuinfo','r')
            for line in f:
                if line[0:6]=='Serial':
                    cpuserial = line[10:26]
            f.close()
        except:
            cpuserial = "ERROR000000000"
        return cpuserial


def fetch_fingerprints():
    global _last_fingerprint_sync
    url = f'{API_URL}/biometric/fetch/staff'
    _last_fingerprint_sync = time.monotonic()
    response = None
    try:
        response = requests.get(
            url,
            headers={'Authorization': getserial()},
            timeout=(5, 30),
            stream=True,
        )
        if response.status_code != 200:
            body = next(response.iter_content(chunk_size=1024), b'')
            body = body.decode('utf-8', errors='replace').strip()
            print(
                f"Unable to download fingerprint templates: HTTP "
                f"{response.status_code}: {body}"
            )
            return False

        with TemporaryFile(dir=TEMPLATES_DIR.parent) as download_file:
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if chunk:
                    download_file.write(chunk)
            download_file.seek(0)

            with zipfile.ZipFile(download_file, 'r') as zip_file:
                template_entries = [
                    entry for entry in zip_file.infolist()
                    if not entry.is_dir()
                    and entry.filename.endswith('.dat')
                    and Path(entry.filename).name == entry.filename
                ]
                with TemporaryDirectory(dir=TEMPLATES_DIR.parent) as temporary_dir:
                    staging_dir = Path(temporary_dir)
                    for entry in template_entries:
                        with zip_file.open(entry) as source:
                            with (staging_dir / entry.filename).open('wb') as target:
                                shutil.copyfileobj(source, target, length=64 * 1024)

                    TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
                    template_names = {entry.filename for entry in template_entries}
                    for staged_file in staging_dir.iterdir():
                        staged_file.replace(TEMPLATES_DIR / staged_file.name)
                    for existing_file in TEMPLATES_DIR.glob('*.dat'):
                        if existing_file.name not in template_names:
                            existing_file.unlink()

        print(
            f"Synchronized {len(template_entries)} active fingerprint templates "
            f"to {TEMPLATES_DIR}"
        )
        return True
    except requests.RequestException as error:
        print(f"Unable to download fingerprint templates: {error}")
        return False
    except (OSError, RuntimeError, zipfile.BadZipFile) as error:
        print(f"Unable to extract fingerprint templates: {error}")
        return False
    finally:
        if response is not None:
            response.close()


def refresh_fingerprints_if_due():
    if time.monotonic() - _last_fingerprint_sync >= FINGERPRINT_SYNC_INTERVAL_SECONDS:
        fetch_fingerprints()


def find_fingerprint_match():
    """Compares a new fingerprint template to an existing template stored in a file
    This is useful when templates are stored centrally (i.e. in a database)"""
    print("Waiting for finger print...")
    while True:
        if finger.get_image() == adafruit_fingerprint.OK:
            break
        refresh_fingerprints_if_due()
    print("Templating...")
    if finger.image_2_tz(1) != adafruit_fingerprint.OK:
        return False

    print("Loading files...")
    for template_path in TEMPLATES_DIR.glob('*.dat'):
        with template_path.open("rb") as file:
            data = file.read()
        finger.send_fpdata(list(data), "char", 2)

        i = finger.compare_templates()
        if i == adafruit_fingerprint.OK:
            print("Fingerprint found")
            threading.Thread(
                target=submit_attendance,
                args=(template_path.name,),
            ).start()
            return True
        if i == adafruit_fingerprint.NOMATCH:
            pass
    return False


def reset_fingerprint_connection():
    global uart, finger
    try:
        finger.close_uart()
    except (AttributeError, OSError):
        pass
    time.sleep(1)
    uart = serial.Serial("/dev/ttyS0", baudrate=57600, timeout=1)
    finger = adafruit_fingerprint.Adafruit_Fingerprint(uart)

def submit_attendance(fingerprint):
    try:
        url = f'{API_URL}/attendance/staff'
        payload = {
            'staffid': fingerprint.split('.dat')[0]
        }
        headers = {
            'Content-Type': 'application/json',
            'Authorization': getserial()
        }
        # Make a GET request to the Flask endpoint
        response = requests.post(url, json=payload, headers=headers)
        if response.json().get('success'):
            print('success')
        else:
            print('failed')
            print(response.json())
    except Exception as e:
        print(e)

fetch_fingerprints()
_last_fingerprint_sync = time.monotonic()
while True:
    try:
        find_fingerprint_match()
    except (RuntimeError, OSError) as error:
        print(f'Fingerprint sensor communication error: {error}')
        reset_fingerprint_connection()