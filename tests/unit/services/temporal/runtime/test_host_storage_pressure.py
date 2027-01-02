from pathlib import Path

import pytest

from moonmind.workflows.temporal.runtime.docker_storage_maintenance import (
    DiskUsageSnapshot, DockerStorageMaintenanceConfig, observe_storage_pressure,
    reclaim_docker_storage_under_pressure,
)

GIB = 1 << 30
GUEST = Path('/guest')
HOST = Path('/host')


def usage(free):
    return DiskUsageSnapshot(1000 * GIB, (1000 - free) * GIB, free * GIB)


@pytest.mark.parametrize('guest,host,limiting,critical', [
    (199, 2, 'host', True), (2, 141, 'workspace', True),
    (199, 141, 'host', False), (199, 80, 'host', False),
])
def test_observe_limiting_filesystem(guest, host, limiting, critical):
    result = observe_storage_pressure(
        DockerStorageMaintenanceConfig(data_path=GUEST, host_data_path=HOST),
        disk_usage=lambda path: usage(guest if path == GUEST else host),
    )
    assert result.limiting_filesystem == limiting
    assert result.critical is critical
    payload = result.to_dict()
    assert payload['workspaceFreeBytes'] == guest * GIB
    assert payload['hostFreeBytes'] == host * GIB


def test_unavailable_host_is_visible_and_uses_observed_guest():
    def probe(path):
        if path == HOST:
            raise OSError('unavailable')
        return usage(199)
    result = observe_storage_pressure(DockerStorageMaintenanceConfig(data_path=GUEST, host_data_path=HOST), disk_usage=probe)
    assert result.to_dict()['hostFreeBytes'] is None
    assert result.to_dict()['hostObservation'] == 'unavailable'
    assert not result.critical


@pytest.mark.asyncio
async def test_host_pressure_is_reported_without_new_blanket_image_prune():
    commands = []
    async def run(command):
        commands.append(tuple(command))
        return 0, '', ''
    result = await reclaim_docker_storage_under_pressure(
        config=DockerStorageMaintenanceConfig(data_path=GUEST, host_data_path=HOST),
        disk_usage=lambda path: usage(199 if path == GUEST else 2), command_runner=run,
    )
    assert result.critical_pressure_detected
    assert result.to_dict()['storagePressureAfter']['limitingFilesystem'] == 'host'
    assert ('docker', 'image', 'prune', '-af') not in commands
