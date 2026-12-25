"""Direct CSI admission still requires a verified assignment and a fresh observation."""

from copy import deepcopy
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from core.camera.admission import validate_gauge
from core.camera.csi import assigned
from core.camera.native_contract import SELECTED5
from core.camera.runtime_admission import configuration
from core.camera.runtime_wire import digest, wire

from .test_camera_cadence03 import configured, fixture


@pytest.mark.anyio
async def test_tag_assignment():
    session = AsyncMock()
    for tags, expected in [
        (["rpi"], True),
        (["openipc"], False),
        ([], False),
        (["rpi", "openipc"], False),
    ]:
        session.scalars.return_value = tags
        assert await assigned(session, 4627) is expected


def test_csi_authority():
    mac = "dc:a6:32:bf:69:b7"
    camera = {
        "camera_id": "cam:ip000001",
        "camera_contract_revision": "siplite-camera/1.0.0",
        "csi": {"sensor": "imx708", "board_mac": mac, "generation": 1},
        "enrollment_wake_v1": str(uuid4()),
    }
    config = configured("default", "h264", 15)
    descriptor, obs = config["descriptor"], config["observation"]
    track = {
        "track_id": "video-main",
        "kind": "video",
        "direction": "producer_to_viewers",
        "bit_depth": 8,
        "chroma": "420",
        "clock_rate": 90000,
        "payload_type": 96,
        "width": 1280,
        "height": 720,
        "fps": 15,
        "feedback": {"pli": False, "fir": False},
        "max_b_frames": 0,
        "keyframe_interval_ms": 1000,
        "repeat_parameter_sets": True,
        "codec": "h264",
        "codec_profile": "baseline",
        "packetization": "rfc6184",
        "profile_level_id": "428028",
        "packetization_mode": 1,
    }
    descriptor.update(tracks=[track], geometry_generation=1)
    obs.update(actual_track=track, geometry_generation=1)
    gauge = {"300": [{"450": {"cameras": [camera], "media_observations": [obs]}}]}
    validate_gauge(gauge)
    opts = {"selection": SELECTED5, "observation": obs}
    result = configuration(camera, descriptor, mac, **opts)
    assert result["binding"]["path_generation"] == "csi/1/1"
    offer = deepcopy(fixture("offer"))
    binding = dict(result["binding"], boot_id=offer["boot_id"])
    offer.update(descriptor=descriptor, binding=binding, binding_hash=digest(binding))
    wire(offer)
    with pytest.raises(ValueError):
        configuration(camera, descriptor, "dc:a6:32:bf:69:b6", **opts)
    with pytest.raises(ValueError):
        configuration(dict(camera, discovery={}), descriptor, mac, **opts)
    with pytest.raises(ValueError):
        configuration(
            dict(camera, csi=dict(camera["csi"], sensor="unknown")),
            descriptor,
            mac,
            **opts,
        )
