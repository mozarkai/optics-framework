"""Two devices of a pool meet over their pipes, each knowing only its own secrets, as their own processes do."""
import contextvars
import threading
from multiprocessing import Pipe

import pytest

from optics_framework.common.logging_config import mask_secrets, use_secrets
from optics_framework.helper.pool_worker import _meeting

pytestmark = pytest.mark.white_box


class _Cases:
    case = "Same Code"


def test_a_device_masks_the_secret_another_device_brings_to_a_meeting():
    # PH1 brings a code it stored under a secret name; PH2 brings a plain word and knows only a secret of its own.
    brought = {"PH1": ("73195284", {"73195284"}), "PH2": ("Taken", {"46820917"})}
    contexts, pool_ends, threads, shown = {}, {}, [], {}
    for device, (value, secrets) in brought.items():
        contexts[device] = contextvars.copy_context()
        contexts[device].run(use_secrets, secrets)
        pool_ends[device], device_end = Pipe()
        meet = contexts[device].run(_meeting, device_end, _Cases())

        def arrive(device=device, value=value, meet=meet):
            values = contexts[device].run(meet, "check: same", value, 10.0)
            shown[device] = contexts[device].run(mask_secrets, "; ".join(f"{v} on {d}" for d, v in values.items()))
        threads.append(threading.Thread(target=arrive))
        threads[-1].start()
    told = {device: end.recv() for device, end in pool_ends.items()}
    hidden = tuple(value for _, _, _, value, secret in told.values() if secret)
    values = {device: value for device, (_, _, _, value, _) in told.items()}
    for device, end in pool_ends.items():
        end.send((told[device][0], values, hidden))
    for thread in threads:
        thread.join(10)
    assert ({device: payload[4] for device, payload in told.items()}, shown) == (
        {"PH1": True, "PH2": False}, {"PH1": "**** on PH1; Taken on PH2", "PH2": "**** on PH1; Taken on PH2"})
