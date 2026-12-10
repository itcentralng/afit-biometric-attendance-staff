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
MAX_TEMPLATES_PER_BATCH = 50
DEVICE_ERROR_REPORT_COOLDOWN_SECONDS = 300
_last_fingerprint_sync = time.monotonic()
_loaded_template_batch = None
_loaded_template_paths = ()
_last_device_error_reports = {}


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


def report_device_error(message, category='device'):
    now = time.monotonic()
    last_reported = _last_device_error_reports.get(category, 0)
    if now - last_reported < DEVICE_ERROR_REPORT_COOLDOWN_SECONDS:
        return False
    _last_device_error_reports[category] = now

    details = str(message).strip()[:3000]
    print(f'Device error: {details}')
    try:
        response = requests.post(
            f'{API_URL}/biometric/report-error',
            json={'message': details},
            headers={
                'Authorization': getserial(),
                'Content-Type': 'application/json',
            },
            timeout=(5, 15),
        )
        response.raise_for_status()
    except requests.RequestException as error:
        print(f'Unable to forward device error to Slack admins: {error}')
        return False

    try:
        payload = response.json()
    except ValueError as error:
        print(f'Device error report endpoint returned invalid JSON: {error}')
        return False

    if not isinstance(payload, dict) or not payload.get('received'):
        print(f'Device error report was not accepted: {response.text[:1000]}')
        return False
    if not payload.get('notified'):
        print('Device error was logged by the API but Slack admins were not notified.')
        return False
    return True


def fetch_fingerprints():
    global _last_fingerprint_sync, _loaded_template_batch, _loaded_template_paths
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
            report_device_error(
                f'Fingerprint template download returned HTTP '
                f'{response.status_code}: {body}',
                category='template-download',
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
        _loaded_template_batch = None
        _loaded_template_paths = ()
        return True
    except requests.RequestException as error:
        print(f"Unable to download fingerprint templates: {error}")
        report_device_error(
            f'Fingerprint template download failed: {error}',
            category='template-download',
        )
        return False
    except (OSError, RuntimeError, zipfile.BadZipFile) as error:
        print(f"Unable to extract fingerprint templates: {error}")
        report_device_error(
            f'Fingerprint template extraction failed: {error}',
            category='template-extraction',
        )
        return False
    finally:
        if response is not None:
            response.close()


def refresh_fingerprints_if_due():
    if time.monotonic() - _last_fingerprint_sync >= FINGERPRINT_SYNC_INTERVAL_SECONDS:
        return fetch_fingerprints()
    return False


def get_template_batches():
    if not finger.library_size:
        finger.read_sysparam()
    capacity = min(finger.library_size, MAX_TEMPLATES_PER_BATCH)
    if not capacity:
        raise RuntimeError('Fingerprint sensor did not report a template capacity')

    template_paths = sorted(TEMPLATES_DIR.glob('*.dat'))
    return [
        template_paths[index:index + capacity]
        for index in range(0, len(template_paths), capacity)
    ]


def load_template_batch(batch_index, template_paths):
    global _loaded_template_batch, _loaded_template_paths
    _loaded_template_batch = None
    _loaded_template_paths = ()

    if finger.empty_library() != adafruit_fingerprint.OK:
        raise RuntimeError('Unable to clear fingerprint sensor template storage')

    for slot, template_path in enumerate(template_paths, start=1):
        with template_path.open('rb') as template_file:
            data = template_file.read()
        finger.send_fpdata(list(data), 'char', 2)
        if finger.store_model(slot, 2) != adafruit_fingerprint.OK:
            raise RuntimeError(
                f'Unable to store fingerprint template in sensor slot {slot}'
            )

    _loaded_template_batch = batch_index
    _loaded_template_paths = tuple(template_paths)
    print(
        f"Loaded template batch {batch_index + 1} with "
        f"{len(template_paths)} templates into the fingerprint sensor"
    )


def find_fingerprint_match():
    """Search active staff fingerprint templates in sensor-capacity-sized batches."""
    global _loaded_template_batch
    print("Waiting for finger print...")
    batches = None
    while True:
        if refresh_fingerprints_if_due():
            batches = get_template_batches()
            first_batch = batches[0] if batches else []
            load_template_batch(0, first_batch)
        elif batches is None or _loaded_template_batch is None:
            batches = get_template_batches()
            if _loaded_template_batch is None:
                first_batch = batches[0] if batches else []
                load_template_batch(0, first_batch)

        image_status = finger.get_image()
        if image_status == adafruit_fingerprint.OK:
            break
        if image_status != adafruit_fingerprint.NOFINGER:
            report_device_error(
                f'Fingerprint sensor image capture failed with status {image_status}',
                category='sensor-image-capture',
            )
    print("Templating...")
    template_status = finger.image_2_tz(1)
    if template_status != adafruit_fingerprint.OK:
        report_device_error(
            f'Fingerprint image could not be converted to a template '
            f'(status {template_status})',
            category='sensor-template-conversion',
        )
        return False

    if not batches:
        print("No active fingerprint templates are available.")
        return False

    probe_template = finger.get_fpdata('char', 1)
    start_batch = (
        _loaded_template_batch
        if _loaded_template_batch is not None
        and _loaded_template_batch < len(batches)
        else 0
    )
    batch_indices = [
        (start_batch + offset) % len(batches)
        for offset in range(len(batches))
    ]
    for batch_index in batch_indices:
        template_paths = batches[batch_index]
        if _loaded_template_batch != batch_index:
            load_template_batch(batch_index, template_paths)
            finger.send_fpdata(probe_template, 'char', 1)

        result = finger.finger_fast_search()
        if result == adafruit_fingerprint.OK:
            slot = finger.finger_id
            if slot is None or not 1 <= slot <= len(_loaded_template_paths):
                raise RuntimeError(
                    f'Fingerprint sensor returned invalid template slot {slot}'
                )
            template_path = _loaded_template_paths[slot - 1]
            print(f"Fingerprint found: {template_path.stem}")
            threading.Thread(
                target=submit_attendance,
                args=(template_path.name,),
            ).start()
            return True
        if result != adafruit_fingerprint.NOTFOUND:
            raise RuntimeError(
                f'Fingerprint sensor search failed with status {result}'
            )
    return False


def reset_fingerprint_connection():
    global uart, finger, _loaded_template_batch, _loaded_template_paths
    try:
        finger.close_uart()
    except (AttributeError, OSError):
        pass
    time.sleep(1)
    uart = serial.Serial("/dev/ttyS0", baudrate=57600, timeout=1)
    finger = adafruit_fingerprint.Adafruit_Fingerprint(uart)
    _loaded_template_batch = None
    _loaded_template_paths = ()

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
        response = requests.post(
            url,
            json=payload,
            headers=headers,
            timeout=(5, 15),
        )
    except requests.RequestException as error:
        report_device_error(
            f'Unable to submit attendance for {fingerprint}: {error}',
            category='attendance-submit',
        )
        return

    if not response.ok:
        report_device_error(
            f'Attendance API returned HTTP {response.status_code} for '
            f'{fingerprint}: {response.text[:2000]}',
            category='attendance-submit',
        )
        return

    try:
        result = response.json()
    except ValueError as error:
        report_device_error(
            f'Attendance API returned invalid JSON for {fingerprint}: '
            f'{response.text[:1000]} ({error})',
            category='attendance-submit',
        )
        return

    if not isinstance(result, dict):
        report_device_error(
            f'Attendance API returned an unexpected response for {fingerprint}: '
            f'{response.text[:1000]}',
            category='attendance-submit',
        )
        return

    if result.get('success'):
        print(f'Attendance submitted for {fingerprint}.')
    else:
        report_device_error(
            f'Attendance API rejected {fingerprint}: {result}',
            category='attendance-submit',
        )

fetch_fingerprints()
_last_fingerprint_sync = time.monotonic()
while True:
    try:
        find_fingerprint_match()
    except (RuntimeError, OSError) as error:
        report_device_error(
            f'Fingerprint sensor communication error: {error}',
            category='sensor-communication',
        )
        try:
            reset_fingerprint_connection()
        except (RuntimeError, OSError) as reset_error:
            report_device_error(
                f'Unable to reset fingerprint sensor connection: {reset_error}',
                category='sensor-reset',
            )
            time.sleep(5)