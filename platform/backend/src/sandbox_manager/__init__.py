# SPDX-License-Identifier: MPL-2.0
"""DEPRECATED (VFY-0.3): sandbox-manager stub superseded by services.tofu_runner.TofuRunner (argv-only, structured StageResult). Kept for backward compatibility; scheduled for removal in a later cleanup task."""
from .container_provisioner import ContainerProvisioner, SandboxProvisionError, ContainerNotFoundError
from .command_executor import CommandExecutor
