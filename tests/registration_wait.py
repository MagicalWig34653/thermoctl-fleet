"""Waiting for a device's registration request from the landlord side of a test."""

from __future__ import annotations

import time
from typing import Any

from fleet.storage import Storage


def wait_for_submission(storage: Storage, device_id: str) -> Any:
    """Returns the active registration once `POST /v1/registration` has finished.

    The server stores the public key first and the `external_id` it answers with last; a test
    that confirms the device in between makes the server refuse that very request (400).
    """

    deadline = time.monotonic() + 30
    while True:
        registration = storage.get_active_registration_for_device(device_id)
        if registration is not None and registration.external_id is not None:
            return registration
        assert time.monotonic() < deadline, "the registration request never arrived"
        time.sleep(0.01)
